import ctypes
import io
import os
import re
import threading
import time
from dataclasses import dataclass
from typing import Optional, Tuple
from urllib.parse import urlparse

import win32clipboard
import win32con
import win32gui
import win32process
from PIL import Image
from PyQt6.QtCore import QPoint, QRect
from PyQt6.QtGui import QCursor, QGuiApplication, QImage


BROWSER_PROCESSES = {"msedge.exe", "chrome.exe", "brave.exe", "arc.exe", "vivaldi.exe"}

IGNORED_WINDOW_CLASSES = {
    "Progman",
    "WorkerW",
    "Shell_TrayWnd",
    "Shell_SecondaryTrayWnd",
    "Windows.UI.Core.CoreWindow",
    "MultitaskingViewFrame",
    "TaskListThumbnailWnd",
}

DOMAIN_ORIGIN_MAP = [
    ("x.com", "X"),
    ("twitter.com", "X"),
    ("bbs.nga.cn", "NGA"),
    ("nga.178.com", "NGA"),
    ("ngabbs.com", "NGA"),
    ("xueqiu.com", "雪球"),
    ("jisilu.cn", "集思录"),
    ("zhihu.com", "知乎"),
    ("mp.weixin.qq.com", "公众号"),
    ("arxiv.org", "arXiv"),
    ("github.com", "GitHub"),
    ("tradingview.com", "TradingView"),
    ("reddit.com", "Reddit"),
    ("substack.com", "Substack"),
    ("news.ycombinator.com", "HackerNews"),
    ("wikipedia.org", "Wikipedia"),
]

PROCESS_ORIGIN_MAP = {
    "wechat.exe": "微信",
    "weixin.exe": "微信",
    "feishu.exe": "飞书",
    "lark.exe": "飞书",
    "telegram.exe": "Telegram",
    "discord.exe": "Discord",
    "slack.exe": "Slack",
    "cursor.exe": "Cursor",
    "code.exe": "VSCode",
    "obsidian.exe": "Obsidian",
    "acrobat.exe": "PDF",
    "acrord32.exe": "PDF",
    "foxitpdfreader.exe": "PDF",
    "sumatrapdf.exe": "PDF",
    "winword.exe": "Word",
    "excel.exe": "Excel",
    "powerpnt.exe": "PPT",
}


@dataclass
class ActiveContext:
    hwnd: int
    process_name: str
    window_title: str
    url: str
    origin: str
    speaker: str
    cursor_pos: QPoint
    needs_async_speaker: bool = False


def get_process_basename(pid: int) -> str:
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return "unknown"
    try:
        buf = ctypes.create_unicode_buffer(512)
        size = ctypes.c_ulong(512)
        if ctypes.windll.kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value)
        return "unknown"
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def _read_clipboard_text() -> Optional[str]:
    for _ in range(3):
        try:
            win32clipboard.OpenClipboard()
            try:
                if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                    return str(win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT))
                return None
            finally:
                win32clipboard.CloseClipboard()
        except Exception:
            time.sleep(0.015)
    return None


def _write_clipboard_text(text: str) -> None:
    for _ in range(3):
        try:
            win32clipboard.OpenClipboard()
            try:
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, text)
                return
            finally:
                win32clipboard.CloseClipboard()
        except Exception:
            time.sleep(0.015)


def grab_selected_text_safely(max_chars: int = 3600) -> str:
    """
    Non-destructive probe for currently selected text in any foreground Windows app:
    sends Ctrl+C, reads clipboard ONLY if sequence number changed, and restores prior clipboard text.
    """
    u32 = ctypes.windll.user32
    VK_MENU = 0x12
    VK_LMENU = 0xA4
    VK_RMENU = 0xA5
    VK_CONTROL = 0x11
    VK_C = 0x43
    KEYEVENTF_KEYUP = 0x0002

    deadline = time.monotonic() + 0.22
    while time.monotonic() < deadline:
        if not (u32.GetAsyncKeyState(VK_MENU) & 0x8000):
            break
        time.sleep(0.015)

    seq_before = int(u32.GetClipboardSequenceNumber())
    old_text = _read_clipboard_text()

    if u32.GetAsyncKeyState(VK_MENU) & 0x8000:
        u32.keybd_event(VK_LMENU, 0, KEYEVENTF_KEYUP, 0)
        u32.keybd_event(VK_RMENU, 0, KEYEVENTF_KEYUP, 0)
        time.sleep(0.015)

    u32.keybd_event(VK_CONTROL, 0, 0, 0)
    u32.keybd_event(VK_C, 0, 0, 0)
    time.sleep(0.015)
    u32.keybd_event(VK_C, 0, KEYEVENTF_KEYUP, 0)
    u32.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)

    selected = ""
    poll_end = time.monotonic() + 0.11
    while time.monotonic() < poll_end:
        time.sleep(0.018)
        seq_after = int(u32.GetClipboardSequenceNumber())
        if seq_after != seq_before:
            copied = _read_clipboard_text()
            if copied is not None:
                selected = copied.strip()
            if old_text is not None:
                _write_clipboard_text(old_text)
            break

    if len(selected) < 2:
        return ""
    if len(selected) > max_chars:
        selected = selected[:max_chars] + "..."
    return selected


def read_browser_url_uia(hwnd: int, timeout_sec: float = 0.22) -> str:
    """Reads Edge/Chrome address bar URL via Windows UI Automation with strict non-blocking timeout."""
    if not hwnd:
        return ""
    result = [""]

    def _worker():
        try:
            import comtypes
            import comtypes.client

            comtypes.CoInitialize()
            try:
                uia_mod = comtypes.client.GetModule("UIAutomationCore.dll")
                uia = comtypes.client.CreateObject(
                    "{ff48dba4-60ef-4201-aa87-54103eef594e}",
                    interface=uia_mod.IUIAutomation,
                )
                root = uia.ElementFromHandle(hwnd)
                if not root:
                    return
                cond = uia.CreatePropertyCondition(30003, 50004)
                edits = root.FindAll(4, cond)
                if not edits:
                    return
                for i in range(min(edits.Length, 12)):
                    el = edits.GetElement(i)
                    name = (el.CurrentName or "").lower()
                    if any(k in name for k in ("地址", "address", "search bar", "url", "搜索")):
                        try:
                            val_pat = el.GetCurrentPattern(10002)
                            if val_pat:
                                val_iface = val_pat.QueryInterface(uia_mod.IUIAutomationValuePattern)
                                val = (val_iface.CurrentValue or "").strip()
                                if val and ("." in val or "localhost" in val or val.startswith("http")):
                                    if not re.match(r"^https?://", val, flags=re.I):
                                        val = "https://" + val
                                    result[0] = val
                                    return
                        except Exception:
                            pass
            finally:
                comtypes.CoUninitialize()
        except Exception:
            pass

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    t.join(timeout=timeout_sec)
    return result[0]


def _parse_url_origin_and_speaker(url: str, window_title: str) -> Tuple[str, str]:
    if not url:
        return "", ""
    low = url.lower()
    origin = ""
    for key, label in DOMAIN_ORIGIN_MAP:
        if key in low:
            origin = label
            break

    speaker = ""
    try:
        parsed = urlparse(url)
        host = (parsed.netloc or "").lower()
        path = parsed.path or ""

        if "x.com" in host or "twitter.com" in host:
            origin = "X"
            m = re.match(r"^/([A-Za-z0-9_]{1,32})(?:/status/\d+|/?$)", path)
            if m and m.group(1).lower() not in {"home", "explore", "notifications", "messages", "search", "i", "settings"}:
                speaker = "@" + m.group(1)
            elif window_title:
                mt = re.match(r"^(.+?)\s+on X:", window_title)
                if mt:
                    speaker = mt.group(1).strip()
        elif not origin and host:
            origin = host.removeprefix("www.")
    except Exception:
        pass

    return origin, speaker


def _parse_speaker_from_selected_text(selected_text: str) -> str:
    if not selected_text:
        return ""
    first_line = selected_text.splitlines()[0].strip()
    m1 = re.match(r"^([^\s:：]{1,18})\s+\d{1,2}:\d{2}(?::\d{2})?$", first_line)
    if m1:
        return m1.group(1)
    m2 = re.match(r"^[【\[]([^】\]]{1,18})[】\]][:：]", first_line)
    if m2:
        return m2.group(1)
    return ""


def resolve_active_context(own_pid: int, selected_text: str = "") -> ActiveContext:
    """Zero-polling on-demand context resolver (window title, process, browser URL, X @handle)."""
    cursor_pos = QCursor.pos()
    fg = win32gui.GetForegroundWindow()
    hwnd = 0
    proc_name = ""
    title = ""

    if fg and win32gui.IsWindowVisible(fg):
        _, pid = win32process.GetWindowThreadProcessId(fg)
        cls_name = win32gui.GetClassName(fg) or ""
        if pid != own_pid and cls_name not in IGNORED_WINDOW_CLASSES:
            hwnd = fg
            proc_name = get_process_basename(pid)
            title = (win32gui.GetWindowText(fg) or "").strip()

    proc_low = proc_name.lower()
    url = ""
    if hwnd and proc_low in BROWSER_PROCESSES:
        url = read_browser_url_uia(hwnd)

    origin, speaker = _parse_url_origin_and_speaker(url, title)

    if not origin:
        origin = PROCESS_ORIGIN_MAP.get(proc_low, "")
    if not origin and title:
        low_t = title.lower()
        if " - x" in low_t or "/ x" in low_t:
            origin = "X"
        elif "reddit" in low_t:
            origin = "Reddit"
        elif "知乎" in title:
            origin = "知乎"
        elif "雪球" in title:
            origin = "雪球"
        elif proc_name:
            origin = os.path.splitext(proc_name)[0]
        else:
            origin = "桌面"

    if not speaker and origin in ("微信", "飞书") and title and title not in ("微信", "WeChat", "飞书", "Feishu"):
        origin = f"{origin} · {title[:18]}"

    if not speaker and selected_text:
        speaker = _parse_speaker_from_selected_text(selected_text)

    social_or_web = (
        proc_low in BROWSER_PROCESSES
        or origin.startswith(("微信", "飞书", "Telegram", "Discord", "Slack", "X", "NGA", "雪球", "知乎", "Reddit"))
    )
    needs_async_speaker = bool(selected_text and not speaker and social_or_web)

    return ActiveContext(
        hwnd=hwnd,
        process_name=proc_name,
        window_title=title,
        url=url,
        origin=origin or "手动笔记",
        speaker=speaker,
        cursor_pos=cursor_pos,
        needs_async_speaker=needs_async_speaker,
    )


def qimage_to_pil(qimg: QImage) -> Image.Image:
    converted = qimg.convertToFormat(QImage.Format.Format_RGBA8888)
    ptr = converted.bits()
    ptr.setsize(converted.sizeInBytes())
    pil_rgba = Image.frombuffer(
        "RGBA",
        (converted.width(), converted.height()),
        bytes(ptr),
        "raw",
        "RGBA",
        converted.bytesPerLine(),
        1,
    )
    return pil_rgba.convert("RGB")


def encode_pil_to_jpeg(img: Image.Image, max_edge: int = 960, quality: int = 72) -> bytes:
    work = img
    w, h = work.size
    longest = max(w, h)
    if longest > max_edge and longest > 0:
        scale = max_edge / float(longest)
        work = work.resize(
            (max(1, int(w * scale)), max(1, int(h * scale))),
            Image.Resampling.LANCZOS,
        )
    if work.mode != "RGB":
        work = work.convert("RGB")
    buf = io.BytesIO()
    work.save(buf, format="JPEG", quality=quality, optimize=True)
    return buf.getvalue()


def capture_ephemeral_context_crop(cursor_pos: QPoint) -> Optional[bytes]:
    """Captures a small in-memory JPEG crop around the cursor ONLY when needed for async speaker lookup."""
    try:
        screen = QGuiApplication.screenAt(cursor_pos) or QGuiApplication.primaryScreen()
        if not screen:
            return None
        s_geom = screen.geometry()
        roi = QRect(cursor_pos.x() - 360, cursor_pos.y() - 340, 780, 520).intersected(s_geom)
        if roi.width() < 80 or roi.height() < 80:
            return None
        pix = screen.grabWindow(0, roi.x() - s_geom.x(), roi.y() - s_geom.y(), roi.width(), roi.height())
        if pix.isNull():
            return None
        return encode_pil_to_jpeg(qimage_to_pil(pix.toImage()), max_edge=920, quality=70)
    except Exception:
        return None
