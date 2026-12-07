# -*- coding: utf-8 -*-
"""Read the selected editor and preserve the user's clipboard during a paste."""

from contextlib import contextmanager
import logging


class ReplyClipboardError(RuntimeError):
    """The reply could not be placed on the clipboard."""


def is_blank(value):
    return isinstance(value, str) and value.strip() == ''


def input_value(uia):
    """None is unavailable evidence, never an empty composer."""
    try:
        return editor_value(uia._chat_input())
    except Exception:
        return None


def editor_value(control):
    if control is None:
        return None
    for pattern in ('GetValuePattern', 'GetLegacyIAccessiblePattern'):
        try:
            value = getattr(control, pattern)().Value
            if isinstance(value, str):
                return value
        except Exception:
            pass
    for name in ('get_value', 'value'):
        try:
            value = getattr(control, name)
            value = value() if callable(value) else value
            if isinstance(value, str):
                return value
        except Exception:
            pass
    try:
        value = control.iface_value.Value
        return value if isinstance(value, str) else None
    except Exception:
        return None


@contextmanager
def reply_clipboard(text, *, copied_by=None):
    import ctypes
    import pythoncom
    import win32clipboard as clipboard
    import win32con
    import win32gui

    owner = None
    initialized = False
    sequence = None
    replaced = False

    copy_owner = None

    def current(verify_copy=False):
        nonlocal sequence, copy_owner
        if verify_copy:
            import win32process
            clipboard.OpenClipboard(owner)
            try:
                candidate = clipboard.GetClipboardOwner()
                changed = clipboard.GetClipboardSequenceNumber()
                if (not copied_by or not candidate or changed == sequence
                        or win32process.GetWindowThreadProcessId(candidate)[1] != copied_by
                        or not clipboard.IsClipboardFormatAvailable(clipboard.CF_UNICODETEXT)):
                    return False
                value = clipboard.GetClipboardData(clipboard.CF_UNICODETEXT)
                if value.replace('\r\n', '\n') != text.replace('\r\n', '\n'):
                    return False
                copy_owner = candidate
            finally:
                clipboard.CloseClipboard()
            # Reading delayed-rendered Qt text can publish the format on close.
            sequence = clipboard.GetClipboardSequenceNumber()
        return (sequence is not None and clipboard.GetClipboardSequenceNumber() == sequence
                and clipboard.GetClipboardOwner() == (copy_owner or owner))

    try:
        try:
            pythoncom.OleInitialize()
            initialized = True
            # EmptyClipboard must assign ownership to a window on this thread.
            owner = win32gui.CreateWindowEx(0, 'STATIC', '', 0, 0, 0, 0, 0, win32con.HWND_MESSAGE, 0, 0, None)
            before = clipboard.GetClipboardSequenceNumber()
            original = pythoncom.OleGetClipboard()
            clipboard.OpenClipboard(owner)
            try:
                if clipboard.GetClipboardSequenceNumber() != before:
                    raise ReplyClipboardError('clipboard_changed')
                clipboard.EmptyClipboard()
                replaced = True
                clipboard.SetClipboardText(text, clipboard.CF_UNICODETEXT)
            finally:
                clipboard.CloseClipboard()
                # Windows can advance the sequence when publishing on CloseClipboard.
                if replaced:
                    sequence = clipboard.GetClipboardSequenceNumber()
        except (OSError, RuntimeError, pythoncom.com_error, win32gui.error) as error:
            raise ReplyClipboardError('clipboard_write_failed') from error
        yield current
    finally:
        try:
            if current():
                try:
                    pythoncom.OleSetClipboard(original)
                except pythoncom.com_error:
                    logging.getLogger(__name__).warning('微信回复操作结束后未能还原剪贴板。')
        finally:
            if owner:
                win32gui.DestroyWindow(owner)
            if initialized:
                ctypes.windll.ole32.OleUninitialize()
