"""Send through a verified, visible WeChat composer when UIA exposes only a shell."""
import ctypes
import re
import time

import cv2
import numpy as np
import uiautomation as auto
import win32gui
from PIL import Image, ImageDraw, ImageFont, ImageGrab, ImageOps

from moments_ocr import MomentsOCR
from send_input import reply_clipboard
from bridge_log import log


def composer(image):
    gray = cv2.cvtColor(np.asarray(image), cv2.COLOR_RGB2GRAY)
    height, width = gray.shape
    contours, _ = cv2.findContours(cv2.Canny(gray, 12, 26), cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    boxes = []
    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        if (0.14 * width < x < 0.6 * width and x + w > width * .96 and
                y > height * .5 and y + h > height * .95 and h >= 60 and
                cv2.contourArea(contour) > .94 * w * h):
            boxes.append((x, y, w, h))
    if boxes and all(max(abs(a - b) for a, b in zip(boxes[0], box)) <= 6 for box in boxes):
        return max(boxes, key=lambda box: box[2] * box[3])


def chat_title_label(label, username):
    label = label.strip()
    if username.endswith('@chatroom'):
        # Windows OCR inserts spaces between the glyphs of “（ 3 ）”.
        label = re.sub(r'\s*[（(]\s*[0-9]+(?:\s+[0-9]+)*\s*[)）]$', '', label)
    return label


def short_sidebar_hits(sidebar, rows, name, dpi):
    """Windows OCR can omit a two-character name but still read its timestamp."""
    import os
    if not 1 <= len(name) <= 4:
        return []
    font_path = os.path.join(os.environ['WINDIR'], 'Fonts', 'msyh.ttc')
    try:
        font = ImageFont.truetype(font_path, 43)
    except OSError:
        return []
    left = round(113*dpi)
    hits = []
    anchors = [(x, y) for stamp, x, y, _, _ in rows
               if x >= .72*sidebar.width and y >= 75*dpi and x-left >= 40*dpi and len(stamp) <= 8]
    # A two-character timestamp can disappear together with the name. The
    # message preview sits on the line below the name at the same left edge.
    anchors.extend((round(.85*sidebar.width), y-round(18*dpi)) for _, x, y, _, _ in rows
                   if left <= x <= left+12*dpi and y >= 96*dpi)
    for x, y in anchors:
        top = max(0, y-round(9*dpi))
        crop = sidebar.crop((left, top, x-round(5*dpi), y+round(15*dpi))).convert('L')
        dark = crop.getpixel((crop.width-1, 0)) < 128
        crop = ImageOps.autocontrast(crop)
        if dark:
            crop = ImageOps.invert(crop)
        line = crop.resize((crop.width*3, crop.height*3), Image.Resampling.LANCZOS)
        sample = Image.new('L', (line.width+235, line.height+28), 255)
        sample.paste(line, (202, 14))
        # Context for the OCR engine only. The expected name is never rendered.
        ImageDraw.Draw(sample).text((12, 14+line.height//2), '微信名称', font=font, fill=0, anchor='lm')
        labels = MomentsOCR.recognize(sample.convert('RGB'))
        if (any(label == '微信名称'+name for label, *_ in labels)
                and all(abs(previous_y-(y+round(5*dpi))) > 8*dpi for _,previous_y in hits)):
            hits.append((left+round(10*dpi), y+round(5*dpi)))
    return hits


def send_visual(runtime, text, name, username, operation):
    hwnd = runtime.ACCOUNT['hwnd']
    pid = runtime.ACCOUNT['pid']
    # OCR can confuse Latin I/l and the digit 1. Reject colliding contacts even
    # if one of the OCR scales returns an exact spelling.
    def key(value):
        # Keep case: "Banan1ce" and "bananice" are distinct visible titles.
        return ''.join(value.split()).translate(str.maketrans({'I': '1', 'l': '1', 'O': '0'}))

    contacts = runtime.db.nickname_map(refresh=True).copy()
    if username == 'filehelper':
        contacts['filehelper'] = '文件传输助手'
    if {u for u, label in contacts.items() if key(label) == key(name)} != {username}:
        log('微信画面联系人显示名不唯一或已变化，本次未输入')
        return False

    def foreground():
        return (not operation.expired() and runtime.ACCOUNT['hwnd'] == hwnd
                and win32gui.GetForegroundWindow() == hwnd)

    def active():
        return (foreground()
                and runtime.account_send_allowed('微信画面复核')
                and runtime.send_policy_allows(username, name) and runtime.sticker_quarantine_allows(username, name))

    def capture():
        if not foreground():
            return None
        x, y = win32gui.ClientToScreen(hwnd, (0, 0))
        _, _, w, h = win32gui.GetClientRect(hwnd)
        if w < 500 or h < 360:
            return None
        im = ImageGrab.grab((x, y, x+w, y+h), all_screens=True)
        box = composer(im)
        if foreground():
            return im, box, (x, y)

    def hit(point):
        return win32gui.GetAncestor(win32gui.WindowFromPoint(point), 2) == hwnd

    verified_title = None

    def titled(frame):
        nonlocal verified_title
        if not frame or not frame[1]:
            return False
        im, (left, _, _, _), origin = frame
        dpi = ctypes.windll.user32.GetDpiForWindow(hwnd) / 96
        top, bottom = int(22.5*dpi), int(79.5*dpi)
        # Include padding around fine glyphs. At 125% scaling, a tight
        # left edge makes Windows OCR split or drop the leading character.
        start = max(0, left-round(23*dpi))
        title = im.crop((start, top, min(im.width, start+round(440*dpi)), bottom))
        if not hit((origin[0]+left+int(25*dpi), origin[1]+(top+bottom)//2)):
            return False
        signature = (origin, title.size, title.tobytes())
        if signature == verified_title:
            return True
        similar = False
        for scale in (1, 2.5, 1.5, 2, 3):
            region = title.resize((int(title.width*scale), int(title.height*scale))) if scale != 1 else title
            for label, x, _, _, _ in MomentsOCR.recognize(region, compact=False):
                label = chat_title_label(label, username)
                if x < (left-start)*scale or x >= (left-start+50*dpi)*scale:
                    continue
                if label == name or (' ' not in name and label.replace(' ', '') == name):
                    verified_title = signature
                    return True
                similar |= key(label.replace(' ', '')) == key(name)
        if similar:
            # Require recent messages from this specific chat as independent
            # evidence when OCR only agrees after a glyph substitution.
            pane = im.crop((left, bottom, im.width, frame[1][1]))
            visible = {t for t, *_ in MomentsOCR.recognize(pane) if len(t) >= 4}
            recent = {''.join(str(m.get('content') or '').split())
                      for m in runtime.db.get_messages(username, limit=25)}
            if len(visible & recent) >= 2:
                verified_title = signature
                return True
        return False

    def prepare():
        frame = capture()
        if not frame:
            log('微信画面未定位到前台聊天输入框')
            return False
        if not titled(frame):
            im, box, (ox, oy) = frame
            # A chat can be closed by clicking its selected sidebar row.
            # Even on an empty page the list is available for navigation.
            edge = box[0] if box else int(im.width * .32)
            sidebar = im.crop((0, 0, edge, im.height))
            rows = MomentsOCR.recognize(sidebar)
            hits = [(ox+x+w//2, oy+y+h//2) for t,x,y,w,h in rows
                    if key(t) == key(name) and y > 75 and .18*edge < x < .7*edge]
            if not hits:
                dpi = ctypes.windll.user32.GetDpiForWindow(hwnd) / 96
                hits = [(ox+x, oy+y) for x,y in short_sidebar_hits(sidebar, rows, name, dpi)]
            if not hits and active():
                # An older conversation can be outside the visible list. Use
                # WeChat's visible search box, then verify the opened title.
                dpi = ctypes.windll.user32.GetDpiForWindow(hwnd) / 96
                search_area = sidebar.crop((0, 0, edge, min(sidebar.height, round(84*dpi))))
                fields = [(ox+x+w//2, oy+y+h//2) for t,x,y,w,h in MomentsOCR.recognize(search_area)
                          if t.strip() in ('搜索', 'Search') and x > 45*dpi]
                if len(fields) == 1 and hit(fields[0]) and active():
                    auto.Click(*fields[0], waitTime=.12)
                    with reply_clipboard(name) as current:
                        if not current() or not active():
                            return False
                        auto.SendKeys('{Ctrl}v', waitTime=.15)
                    for _ in range(5):
                        time.sleep(.2)
                        found = capture()
                        if not found or found[2] != (ox, oy) or not active():
                            return False
                        results = found[0].crop((0, 0, edge, found[0].height))
                        words = MomentsOCR.recognize(results)
                        # Require the search text in the field, excluding it
                        # from candidate rows. Never submit a search by Enter.
                        if any(t == name and y < 80*dpi for t,x,y,w,h in words):
                            hits = [(ox+x+w//2, oy+y+h//2) for t,x,y,w,h in words
                                    if t == name and y > 80*dpi and x > 45*dpi]
                            if hits:
                                break
            if len(hits) != 1 or not active() or not hit(hits[0]):
                log('微信画面没有唯一可见的目标会话行')
                return False
            auto.Click(*hits[0])
            for _ in range(3):
                time.sleep(.25)
                frame = capture()
                if titled(frame):
                    break
            else:
                log('微信画面未能复核切换后的会话标题')
                return False
        im, (x, y, w, h), (ox, oy) = frame
        dpi = ctypes.windll.user32.GetDpiForWindow(hwnd) / 96
        point = (ox+x+int(35*dpi), oy+y+int(18*dpi))
        if not active() or not hit(point):
            return False
        # Focus dismisses the dim hint shown in an empty private-chat editor.
        # A click keeps any real draft intact.
        auto.Click(*point, waitTime=.15)
        focused = capture()
        if (not titled(focused) or focused[1:] != frame[1:] or not active()):
            return False
        im = focused[0]
        edit = im.crop((x+int(10*dpi), y+int(5*dpi), x+w-int(10*dpi), y+h-int(35*dpi)))
        if min(edit.size) < 10:
            return False
        pixels = np.asarray(edit, dtype=np.int16)
        contrast = np.max(np.abs(pixels - np.median(pixels, axis=(0, 1))), axis=2)
        marks = contrast > 25
        ys, xs = np.nonzero(marks)
        caret_only = (len(xs) and xs.max()-xs.min()+1 <= max(2, round(2.5*dpi))
                      and xs.max() <= 10*dpi and 10*dpi <= ys.max()-ys.min()+1 <= 24*dpi
                      and len(xs) == (xs.max()-xs.min()+1) * (ys.max()-ys.min()+1))
        hint = marks.any() and not caret_only
        if hint and np.count_nonzero(contrast > 65) > round(4*dpi)*round(24*dpi):
            log('微信画面输入框存在内容，本次未粘贴')
            return False
        with reply_clipboard(text, copied_by=pid) as current:
            if hint:
                # Dim placeholder text remains visible even with focus, but
                # WeChat cannot select or copy it. Preserve real draft text.
                if not active():
                    return False
                auto.SendKeys('{Ctrl}a', waitTime=.04)
                if not foreground():
                    return False
                auto.SendKeys('{Ctrl}c', waitTime=.15)
                if not foreground():
                    return False
                auto.SendKeys('{Ctrl}{End}', waitTime=.04)
                if not current() or not titled(capture()):
                    return False
            def paste():
                auto.SendKeys('{Ctrl}v', waitTime=.16)
                if not current() or not titled(capture()) or not active():
                    log('微信画面粘贴后，窗口、剪贴板或操作时限已变化')
                    return False
                auto.SendKeys('{Ctrl}a', waitTime=.06)
                if not foreground():
                    return False
                auto.SendKeys('{Ctrl}c', waitTime=.12)
                if not current(verify_copy=True):
                    log('微信画面无法从微信剪贴板核对完整正文')
                    return False
                if not titled(capture()) or not active():
                    log('微信画面正文匹配，但提交前窗口或操作时限已变化')
                    return False
                auto.SendKeys('{Enter}', waitTime=.05)
                return True
            return current() and active() and operation.opaque('wechat_visual_paste', paste)

    set_dpi = ctypes.windll.user32.SetThreadDpiAwarenessContext
    set_dpi.restype = ctypes.c_void_p
    previous = set_dpi(ctypes.c_void_p(-4))
    try:
        return runtime.force_send_foreground(prepare, require_foreground=True)
    finally:
        if previous:
            set_dpi(ctypes.c_void_p(previous))
