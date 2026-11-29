# -*- coding: utf-8 -*-
"""不合并输入队列的窗口激活兼容层。"""

import time


def activate(hwnd):
    import ctypes
    from ctypes import wintypes
    import win32gui

    if not hwnd or not win32gui.IsWindow(hwnd):
        return False
    # 同步恢复 + 合并输入队列会等待目标 GUI 线程；双开时会把另一个微信也拖住。
    user32 = ctypes.windll.user32
    show = user32.ShowWindowAsync
    show.argtypes = [wintypes.HWND, ctypes.c_int]
    show.restype = wintypes.BOOL
    if win32gui.IsIconic(hwnd):
        show(hwnd, 9)
    elif not win32gui.IsWindowVisible(hwnd):
        show(hwnd, 4)
    try:
        win32gui.SetForegroundWindow(hwnd)
    except Exception:
        pass
    if win32gui.GetForegroundWindow() == hwnd:
        return True
    # 前台锁不让后台进程抢焦点：临时并接输入队列再激活，这是浏览器类应用的常见做法。
    try:
        foreground = win32gui.GetForegroundWindow()
        current = ctypes.windll.kernel32.GetCurrentThreadId()
        target = user32.GetWindowThreadProcessId(foreground, None) if foreground else 0
        attached = False
        try:
            if target and target != current:
                attached = bool(user32.AttachThreadInput(current, target, True))
            win32gui.BringWindowToTop(hwnd)
            try:
                win32gui.SetForegroundWindow(hwnd)
            except Exception:
                pass
            try:
                user32.SwitchToThisWindow(hwnd, True)
            except Exception:
                pass
        finally:
            if attached:
                user32.AttachThreadInput(current, target, False)
    except Exception:
        pass
    if win32gui.GetForegroundWindow() == hwnd:
        return True
    try:
        win32gui.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002)
        win32gui.SetWindowPos(hwnd, -2, 0, 0, 0, 0, 0x0001 | 0x0002)
    except Exception:
        pass
    return win32gui.GetForegroundWindow() == hwnd


def await_attachment_foreground(hwnd, foreground, allowed, sleep=time.sleep):
    """Give the bound window time to restore before any attachment input."""
    for _ in range(3):
        if not allowed():
            return False
        if foreground(hwnd):
            return True
        activate(hwnd)
        # SetForegroundWindow may fail before ShowWindowAsync has been handled,
        # or the foreground handle may still name the previously active window.
        for _ in range(8):
            sleep(0.1)
            if foreground(hwnd):
                return bool(allowed())
    return False


def install():
    from wechatauto.guia import WeChatGUI
    from wechatauto.uia_driver import WeChatUIA

    def bring_to_front(self, keep_topmost=False):
        # 不能为抢焦点改全机前台锁，也不能把两个账号的输入线程绑在一起。
        return activate(self.main_hwnd)

    WeChatGUI.bring_to_front = bring_to_front
    WeChatUIA._force_foreground = staticmethod(activate)

    def activate_control(self, win):
        # 原来的 _activate 在失败后还会同步 ShowWindow/SetActive，不能再落回旧路径。
        return activate(win.NativeWindowHandle)

    WeChatUIA._activate = activate_control
