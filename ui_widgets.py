import ctypes
import ctypes.wintypes
import html
import math
import os
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from PIL import Image
from PyQt6.QtCore import (
    QAbstractNativeEventFilter,
    QEasingCurve,
    QEvent,
    QParallelAnimationGroup,
    QPoint,
    QPointF,
    QPropertyAnimation,
    QRect,
    QRectF,
    Qt,
    QTimer,
    QVariantAnimation,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QAction,
    QColor,
    QConicalGradient,
    QFont,
    QGuiApplication,
    QIcon,
    QImage,
    QPainter,
    QPen,
    QPixmap,
    QTextDocument,
)
from PyQt6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QScrollArea,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from config import IMAGE_EXTENSIONS
from context_capture import qimage_to_pil
from vault_store import KIND_META, SPACE_META


WM_HOTKEY = 0x0312
MOD_ALT = 0x0001
MOD_NOREPEAT = 0x4000

HOTKEY_ID_POPUP = 9201   # Alt + Q: 划词带入弹窗 / 未划词直接弹窗
HOTKEY_ID_WEB = 9202     # Alt + S: 打开 Web 近期笔记台 (http://127.0.0.1:8766)
HOTKEY_ID_CLEAR = 9203   # Alt + C: 清空屏幕上临时气泡
HOTKEY_ID_SNIP = 9204    # Alt + E: 直接拖拽框选截屏进弹窗


@dataclass
class PendingAttachment:
    kind: str  # "image" | "file"
    name: str
    pil_image: Optional[Image.Image] = None
    file_path: str = ""


@dataclass
class PopoverSubmitPayload:
    mode: str  # "llm" | "note"
    space: str  # "idea" | "intel" | "daily"
    quote: str
    user_text: str
    origin: str
    speaker: str
    url: str
    window_title: str
    attachments: List[PendingAttachment] = field(default_factory=list)
    pin_after_save: bool = False
    anchor_pos: QPoint = field(default_factory=lambda: QPoint(600, 300))
    ephemeral_crop_jpeg: Optional[bytes] = None
    needs_async_speaker: bool = False


class WinHotkeyFilter(QAbstractNativeEventFilter):
    def __init__(self, on_hotkey):
        super().__init__()
        self.on_hotkey = on_hotkey

    def nativeEventFilter(self, eventType, message):
        if eventType in (b"windows_generic_MSG", "windows_generic_MSG"):
            try:
                msg = ctypes.wintypes.MSG.from_address(int(message))
                if msg.message == WM_HOTKEY:
                    self.on_hotkey(int(msg.wParam))
                    return True, 0
            except Exception:
                pass
        return False, 0


def create_tray_dot_icon(hex_color: str = "#65A30D") -> QIcon:
    pix = QPixmap(32, 32)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setPen(QColor("#E6DEC8"))
    p.setBrush(QColor("#FDFBF6"))
    p.drawEllipse(2, 2, 28, 28)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(hex_color))
    p.drawEllipse(9, 9, 14, 14)
    p.end()
    return QIcon(pix)


def pil_to_qpixmap(img: Image.Image, max_w: int = 120, max_h: int = 72) -> QPixmap:
    rgb = img.convert("RGBA")
    data = rgb.tobytes("raw", "RGBA")
    qimg = QImage(data, rgb.width, rgb.height, rgb.width * 4, QImage.Format.Format_RGBA8888)
    pix = QPixmap.fromImage(qimg.copy())
    return pix.scaled(max_w, max_h, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)


def format_rich_bubble_html(txt: str) -> str:
    escaped = html.escape(txt or "")
    escaped = re.sub(r"\*\*(.+?)\*\*", r"<b style='color:#1A1917;'>\1</b>", escaped)
    escaped = re.sub(
        r"`([^`]+)`",
        r"<span style=\"background-color:#F3EDE2; color:#9A3412; "
        r"font-family:Consolas,'Microsoft YaHei',monospace; font-size:8.8pt;\">&nbsp;\1&nbsp;</span>",
        escaped,
    )
    paras = [p.strip() for p in escaped.splitlines() if p.strip()]
    body = (
        "<div style='font-size:4pt;'>&nbsp;</div>".join(
            f"<div style='margin:0; line-height:160%;'>{p}</div>" for p in paras
        )
        if paras
        else f"<div style='margin:0; line-height:160%;'>{escaped}</div>"
    )
    return (
        f"<div style=\"font-family:'Microsoft YaHei','Microsoft YaHei UI'; "
        f"font-size:9.5pt; line-height:160%; color:#2C2A27;\">{body}</div>"
    )


class BreathingDot(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(16, 16)
        self._color = QColor("#65A30D")
        self._phase = 0.0
        self._pulsing = False
        self._timer = QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._step)
        self._timer.start()

    def set_color(self, hex_color: str, pulsing: bool = False) -> None:
        self._color = QColor(hex_color)
        self._pulsing = pulsing
        self.update()

    def _step(self) -> None:
        if not self._pulsing:
            return
        self._phase = (self._phase + 0.12) % (2.0 * math.pi)
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        cx, cy = self.width() / 2.0, self.height() / 2.0
        wave = (math.sin(self._phase) + 1.0) * 0.5 if self._pulsing else 0.22
        halo_r = 4.2 + wave * 2.8
        halo = QColor(self._color)
        halo.setAlpha(int(28 + wave * 52))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(halo)
        p.drawEllipse(QRectF(cx - halo_r, cy - halo_r, halo_r * 2, halo_r * 2))
        p.setBrush(self._color)
        p.drawEllipse(QRectF(cx - 3.2, cy - 3.2, 6.4, 6.4))


class CopyToastBadge(QLabel):
    def __init__(self, parent: QWidget, text: str = "已复制"):
        super().__init__(text, parent)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setFixedSize(62, 22)
        self.setStyleSheet(
            """
            QLabel {
                background-color: rgba(44, 42, 39, 224);
                color: #FDFBF6;
                border-radius: 11px;
                font-family: "Microsoft YaHei", "Microsoft YaHei UI";
                font-size: 8.2pt;
            }
            """
        )
        self.hide()
        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self.hide)

    def flash(self, msg: str = "已复制") -> None:
        self.setText(msg)
        self.adjustSize()
        self.setFixedSize(max(56, self.width() + 14), 22)
        parent = self.parentWidget()
        if parent:
            self.move(parent.width() - self.width() - 18, 14)
        self.show()
        self.raise_()
        self._hide_timer.start(950)


class CompanionCapsule(QWidget):
    """
    全新轻透凝霜白右上角胶囊（低不透明度 ~78%，悬停柔升至 ~90%）：
    - 极简现代发丝描边 + 克莱因蓝流光思考动效
    - 按钮精简为：记/问 (Alt+Q) · 框选 (Alt+E) · 笔记台 (Alt+S) · 清屏 · 收起
    """

    popupClicked = pyqtSignal()
    snipClicked = pyqtSignal()
    webNotebookClicked = pyqtSignal()
    restoreLastAiClicked = pyqtSignal()
    clearBubblesClicked = pyqtSignal()
    quitClicked = pyqtSignal()

    def __init__(self):
        super().__init__(None)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        self._drag_offset: Optional[QPoint] = None
        self._anchor_right_x: Optional[int] = None
        self._is_expanded = False
        self._cur_pill_w = 122

        self._shimmer_active = False
        self._shimmer_angle = 0.0
        self._shimmer_timer = QTimer(self)
        self._shimmer_timer.setInterval(30)
        self._shimmer_timer.timeout.connect(self._step_shimmer)

        self._width_anim = QVariantAnimation(self)
        self._width_anim.valueChanged.connect(lambda v: self._apply_pill_width(int(v)))
        self._width_anim.finished.connect(self._on_width_anim_finished)

        self._collapse_timer = QTimer(self)
        self._collapse_timer.setSingleShot(True)
        self._collapse_timer.timeout.connect(self._collapse_tray)

        self._build_ui()

    def _build_ui(self) -> None:
        self._pad_l, self._pad_t, self._pad_r, self._pad_b = 8, 6, 8, 10
        self._pill_h = 36

        self.pill = QWidget(self)
        self.pill.setStyleSheet(
            """
            QLabel {
                color: #4A443C;
                font-size: 8.8pt;
                font-family: "Microsoft YaHei", "Microsoft YaHei UI";
                background: transparent;
            }
            QPushButton {
                background-color: rgba(244, 239, 228, 205);
                border: 1px solid #E4DCC8;
                border-radius: 11px;
                color: #4A443C;
                padding: 0px 10px;
                font-size: 8.3pt;
                font-family: "Microsoft YaHei", "Microsoft YaHei UI";
            }
            QPushButton:hover {
                background-color: #EAE1D0;
                color: #1F1D1A;
                border-color: #D2B48C;
            }
            """
        )

        self.dot = BreathingDot(self.pill)
        self.status_label = QLabel("待命", self.pill)

        self.tray = QWidget(self.pill)
        row = QHBoxLayout(self.tray)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(5)

        self.ask_btn = QPushButton("记/问")
        self.ask_btn.setToolTip("打开轻指令弹窗 (Alt+Q)")
        self.ask_btn.clicked.connect(self.popupClicked.emit)

        self.snip_btn = QPushButton("框选")
        self.snip_btn.setToolTip("拖拽框选截屏进弹窗 (Alt+E)")
        self.snip_btn.clicked.connect(self.snipClicked.emit)

        self.web_btn = QPushButton("笔记台 0")
        self.web_btn.setToolTip("打开 Web 近期笔记台 http://127.0.0.1:8766 (Alt+S)")
        self.web_btn.clicked.connect(self.webNotebookClicked.emit)

        self.clear_btn = QPushButton("清屏")
        self.clear_btn.setToolTip("清空屏幕上临时气泡 (Alt+C)")
        self.clear_btn.clicked.connect(self.clearBubblesClicked.emit)

        self.hide_btn = QPushButton("收起")
        self.hide_btn.setToolTip("隐藏到系统托盘")
        self.hide_btn.clicked.connect(self.hide)

        for b in (self.ask_btn, self.snip_btn, self.web_btn, self.clear_btn, self.hide_btn):
            b.setFixedHeight(22)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            row.addWidget(b, 0, Qt.AlignmentFlag.AlignVCenter)

        self.tray.adjustSize()
        self.tray.hide()
        self._layout_children()
        self._cur_pill_w = self._collapsed_w()
        self._apply_pill_width(self._cur_pill_w)

    def set_bubble_count(self, count: int) -> None:
        self.web_btn.setText(f"笔记台 {count}")
        self.tray.adjustSize()
        self._layout_children()
        if self._is_expanded:
            self._apply_pill_width(self._expanded_w())

    def _collapsed_w(self) -> int:
        self.status_label.adjustSize()
        return 12 + 16 + 6 + self.status_label.width() + 13

    def _expanded_w(self) -> int:
        self.tray.adjustSize()
        return self._collapsed_w() + 4 + self.tray.sizeHint().width()

    def _layout_children(self) -> None:
        self.status_label.adjustSize()
        self.dot.move(11, (self._pill_h - self.dot.height()) // 2)
        self.status_label.move(33, (self._pill_h - self.status_label.height()) // 2)
        sh = self.tray.sizeHint()
        self.tray.setGeometry(33 + self.status_label.width() + 9, (self._pill_h - sh.height()) // 2, sh.width(), sh.height())

    def _apply_pill_width(self, pill_w: int) -> None:
        self._cur_pill_w = int(pill_w)
        total_w = self._cur_pill_w + self._pad_l + self._pad_r
        total_h = self._pill_h + self._pad_t + self._pad_b
        self.pill.setGeometry(self._pad_l, self._pad_t, self._cur_pill_w, self._pill_h)
        self.setFixedSize(total_w, total_h)
        if self._anchor_right_x is not None:
            screen = QGuiApplication.screenAt(self.geometry().center()) or QGuiApplication.primaryScreen()
            avail = screen.availableGeometry()
            self.move(max(avail.left() + 10, self._anchor_right_x - total_w), self.y())
        self.update()

    def _animate_to(self, target_w: int, duration_ms: int, curve: QEasingCurve.Type) -> None:
        self._width_anim.stop()
        if self._cur_pill_w == target_w:
            self._apply_pill_width(target_w)
            return
        self._width_anim.setDuration(duration_ms)
        self._width_anim.setEasingCurve(curve)
        self._width_anim.setStartValue(self._cur_pill_w)
        self._width_anim.setEndValue(target_w)
        self._width_anim.start()

    def _on_width_anim_finished(self) -> None:
        if not self._is_expanded and self.tray.isVisible():
            self.tray.hide()
            self.update()

    def _step_shimmer(self) -> None:
        self._shimmer_angle = (self._shimmer_angle + 4.8) % 360.0
        self.update()

    def set_visual_state(self, dot_hex: str, text: str, pulsing: bool = False, shimmer: bool = False) -> None:
        self.dot.set_color(dot_hex, pulsing=pulsing)
        self.status_label.setText(text)
        self._layout_children()
        self._shimmer_active = shimmer
        if shimmer:
            if not self._shimmer_timer.isActive():
                self._shimmer_timer.start()
        else:
            self._shimmer_timer.stop()
        target_w = self._expanded_w() if self._is_expanded else self._collapsed_w()
        self._animate_to(target_w, 210, QEasingCurve.Type.OutExpo)
        self.update()

    def dock_top_right(self) -> None:
        screen = QGuiApplication.primaryScreen()
        avail = screen.availableGeometry()
        self._anchor_right_x = avail.right() - 20
        self._layout_children()
        self._apply_pill_width(self._collapsed_w())
        self.move(self._anchor_right_x - self.width(), avail.top() + 14)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = self.pill.geometry()
        r = rect.height() / 2.0

        # 轻薄暖棕弥散柔影 + 轻透奶油纸底色（~79% -> 90%）
        for spread, y_off, alpha in ((5, 4, 7), (3, 2, 11), (1, 1, 15)):
            sr = QRectF(rect.x() - spread, rect.y() - spread + y_off, rect.width() + spread * 2, rect.height() + spread * 2)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(68, 54, 40, alpha))
            p.drawRoundedRect(sr, r + spread * 0.5, r + spread * 0.5)

        pill_f = QRectF(rect).adjusted(0.5, 0.5, -0.5, -0.5)
        bg_alpha = 232 if self._is_expanded else 202
        p.setBrush(QColor(253, 251, 246, bg_alpha))

        if self._shimmer_active:
            grad = QConicalGradient(pill_f.center(), self._shimmer_angle)
            grad.setColorAt(0.0, QColor("#E6DEC8"))
            grad.setColorAt(0.35, QColor("#E6DEC8"))
            grad.setColorAt(0.50, QColor("#D98E38"))
            grad.setColorAt(0.58, QColor("#F3C57C"))
            grad.setColorAt(0.70, QColor("#E6DEC8"))
            grad.setColorAt(1.0, QColor("#E6DEC8"))
            p.setPen(QPen(grad, 1.5))
        else:
            p.setPen(QPen(QColor("#E6DEC8"), 1.0))

        p.drawRoundedRect(pill_f, r, r)
        p.setPen(QPen(QColor(255, 255, 255, 165), 1.0))
        p.drawLine(QPointF(rect.left() + r, rect.top() + 1.5), QPointF(rect.right() - r, rect.top() + 1.5))

    def showEvent(self, event):
        super().showEvent(event)
        self._enable_win32_click_through()

    def _enable_win32_click_through(self) -> None:
        try:
            hwnd = int(self.winId())
            GWL_EXSTYLE = -20
            WS_EX_LAYERED = 0x00080000
            WS_EX_TRANSPARENT = 0x00000020
            WS_EX_NOACTIVATE = 0x08000000
            u32 = ctypes.windll.user32
            get_long = getattr(u32, "GetWindowLongPtrW", u32.GetWindowLongW)
            set_long = getattr(u32, "SetWindowLongPtrW", u32.SetWindowLongW)
            ex = get_long(hwnd, GWL_EXSTYLE)
            set_long(hwnd, GWL_EXSTYLE, ex | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE)
        except Exception:
            pass

    def enterEvent(self, event):
        # 已设为纯鼠标穿透状态指示球，不再响应悬停展开
        event.ignore()

    def leaveEvent(self, event):
        self._collapse_timer.start(420)
        super().leaveEvent(event)

    def _collapse_tray(self) -> None:
        if self._is_expanded:
            self._is_expanded = False
            self._animate_to(self._collapsed_w(), 210, QEasingCurve.Type.InOutQuart)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.RightButton:
            menu = QMenu(self)
            menu.setStyleSheet(
                """
                QMenu { background-color: #FDFBF6; border: 1px solid #E5DEC9;
                        padding: 4px; font-family: "Microsoft YaHei"; font-size: 8.8pt; color: #2C2A27; }
                QMenu::item { padding: 5px 16px; border-radius: 5px; }
                QMenu::item:selected { background-color: #EFE9DD; }
                """
            )
            for label, sig in (
                ("轻指令弹窗 (Alt+Q)", self.popupClicked),
                ("拖拽框选截屏 (Alt+E)", self.snipClicked),
                ("打开 Web 近期笔记台 (Alt+S)", self.webNotebookClicked),
                ("找回上一条 AI 回复气泡", self.restoreLastAiClicked),
                ("清空屏幕气泡 (Alt+C)", self.clearBubblesClicked),
            ):
                act = QAction(label, menu)
                act.triggered.connect(sig.emit)
                menu.addAction(act)
            menu.addSeparator()
            act_hide = QAction("隐藏到系统托盘", menu)
            act_hide.triggered.connect(self.hide)
            act_quit = QAction("退出 BubbleNote", menu)
            act_quit.triggered.connect(self.quitClicked.emit)
            menu.addAction(act_hide)
            menu.addAction(act_quit)
            menu.exec(event.globalPosition().toPoint())
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            self._anchor_right_x = self.geometry().right()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._drag_offset = None
        super().mouseReleaseEvent(event)


class RegionSnipOverlay(QWidget):
    """
    120fps 丝滑无卡顿区域框选器：
    - 移除全屏 WA_TranslucentBackground（彻底告别 Windows 4K UpdateLayeredWindow 软件逐像素合成瓶颈）
    - 进入瞬间一次性预烘焙压暗底图 _dimmed_pixmap，拖动过程零 Alpha 混合 + 局部脏矩形重绘
    - 松手时仅对选区局部切片转 QImage，零全屏拷贝延迟
    """

    captured = pyqtSignal(object, object)  # (PIL.Image, QPoint anchor)
    cancelled = pyqtSignal()

    def __init__(self):
        super().__init__(None)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self._screen = None
        self._bg_pixmap: Optional[QPixmap] = None
        self._dimmed_pixmap: Optional[QPixmap] = None
        self._dpr: float = 1.0
        self._start_pt: Optional[QPoint] = None
        self._curr_pt: Optional[QPoint] = None
        self._prev_sel_rect: Optional[QRect] = None

    def start_snip(self, cursor_pos: QPoint) -> None:
        self._screen = QGuiApplication.screenAt(cursor_pos) or QGuiApplication.primaryScreen()
        geom = self._screen.geometry()
        raw_pix = self._screen.grabWindow(0)
        self._dpr = raw_pix.devicePixelRatio() or self._screen.devicePixelRatio() or 1.0
        self._bg_pixmap = raw_pix

        # 一次性预烘焙压暗遮罩底图（含顶部轻提示条），拖拽期间零 Alpha 混合
        dim = QPixmap(raw_pix)
        dp = QPainter(dim)
        dp.fillRect(QRect(0, 0, geom.width(), geom.height()), QColor(24, 20, 16, 76))
        banner = QRect((geom.width() - 320) // 2, 22, 320, 30)
        dp.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        dp.setPen(Qt.PenStyle.NoPen)
        dp.setBrush(QColor(44, 42, 39, 218))
        dp.drawRoundedRect(QRectF(banner), 15, 15)
        dp.setPen(QColor("#FDFBF6"))
        dp.setFont(QFont("Microsoft YaHei", 9))
        dp.drawText(banner, Qt.AlignmentFlag.AlignCenter, "按住左键框选区域 · Esc / 右键取消")
        dp.end()
        self._dimmed_pixmap = dim

        self._start_pt = None
        self._curr_pt = None
        self._prev_sel_rect = None
        self.setGeometry(geom)
        self.show()
        self.raise_()
        self.activateWindow()

    def paintEvent(self, event):
        p = QPainter(self)
        clip = event.rect()
        dpr = self._dpr

        if self._dimmed_pixmap:
            src_clip = QRect(
                int(clip.x() * dpr),
                int(clip.y() * dpr),
                max(1, int(math.ceil(clip.width() * dpr)) + 1),
                max(1, int(math.ceil(clip.height() * dpr)) + 1),
            )
            p.drawPixmap(clip, self._dimmed_pixmap, src_clip)

        if self._start_pt and self._curr_pt:
            sel = QRect(self._start_pt, self._curr_pt).normalized()
            if self._bg_pixmap and sel.width() > 2 and sel.height() > 2:
                src_rect = QRect(
                    int(sel.x() * dpr),
                    int(sel.y() * dpr),
                    int(sel.width() * dpr),
                    int(sel.height() * dpr),
                )
                p.drawPixmap(sel, self._bg_pixmap, src_rect)
            p.setPen(QPen(QColor("#D97706"), 2.0))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawRect(sel)

            badge_y = max(8, sel.top() - 26)
            badge_r = QRect(sel.left(), badge_y, 88, 22)
            p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(44, 42, 39, 222))
            p.drawRoundedRect(QRectF(badge_r), 6, 6)
            p.setPen(QColor("#FDFBF6"))
            p.setFont(QFont("Microsoft YaHei", 8))
            p.drawText(badge_r, Qt.AlignmentFlag.AlignCenter, f"{sel.width()} x {sel.height()}")

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.RightButton:
            self.hide()
            self.cancelled.emit()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self._start_pt = event.position().toPoint()
            self._curr_pt = self._start_pt
            self._prev_sel_rect = QRect(self._start_pt, self._start_pt)
            self.update()

    def mouseMoveEvent(self, event):
        if self._start_pt is not None:
            self._curr_pt = event.position().toPoint()
            new_sel = QRect(self._start_pt, self._curr_pt).normalized()
            dirty = new_sel.united(self._prev_sel_rect) if self._prev_sel_rect else new_sel
            # 覆盖边框 + 顶部尺寸胶囊区域，仅局部重绘实现 120fps 丝滑拖拽
            dirty = dirty.adjusted(-10, -34, 108, 12)
            self._prev_sel_rect = new_sel
            self.update(dirty)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._start_pt and self._curr_pt:
            sel = QRect(self._start_pt, self._curr_pt).normalized()
            self.hide()
            if sel.width() >= 18 and sel.height() >= 18 and self._bg_pixmap and self._screen:
                dpr = self._dpr
                crop_pix = self._bg_pixmap.copy(
                    int(sel.x() * dpr),
                    int(sel.y() * dpr),
                    int(sel.width() * dpr),
                    int(sel.height() * dpr),
                )
                anchor = self._screen.geometry().topLeft() + sel.bottomRight()
                self._bg_pixmap = None
                self._dimmed_pixmap = None
                self.captured.emit(qimage_to_pil(crop_pix.toImage()), anchor)
            else:
                self._bg_pixmap = None
                self._dimmed_pixmap = None
                self.cancelled.emit()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.hide()
            self._bg_pixmap = None
            self._dimmed_pixmap = None
            self.cancelled.emit()


class PasteAwareTextEdit(QTextEdit):
    submitLLM = pyqtSignal()
    submitNote = pyqtSignal()
    cancelPressed = pyqtSignal()
    imagePasted = pyqtSignal(object)
    filesDroppedOrPasted = pyqtSignal(list)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAcceptDrops(True)
        self.setAcceptRichText(False)
        self.setPlaceholderText(
            "写下想法或提问（支持 @人名 / #标签 / Ctrl+V 贴图或文件）\n"
            "Enter 问 AI · Ctrl+Enter 记一泡 · Esc 取消"
        )
        self.setFixedHeight(112)
        self.setStyleSheet(
            """
            QTextEdit {
                background-color: rgba(255, 254, 252, 210);
                border: 1px solid #E4DCC8;
                border-radius: 11px;
                padding: 10px 12px;
                font-family: "Microsoft YaHei", "Microsoft YaHei UI";
                font-size: 9.8pt;
                color: #2C2A27;
            }
            QTextEdit:focus {
                background-color: rgba(255, 254, 252, 240);
                border: 1px solid #D2B48C;
            }
            """
        )

    def insertFromMimeData(self, source):
        if source.hasUrls():
            paths = [u.toLocalFile() for u in source.urls() if u.isLocalFile() and os.path.isfile(u.toLocalFile())]
            if paths:
                self.filesDroppedOrPasted.emit(paths)
                return
        if source.hasImage():
            qimg = QImage(source.imageData())
            if not qimg.isNull():
                self.imagePasted.emit(qimage_to_pil(qimg))
                return
        super().insertFromMimeData(source)

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls() or event.mimeData().hasImage():
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dropEvent(self, event):
        md = event.mimeData()
        if md.hasUrls():
            paths = [u.toLocalFile() for u in md.urls() if u.isLocalFile() and os.path.isfile(u.toLocalFile())]
            if paths:
                self.filesDroppedOrPasted.emit(paths)
                event.acceptProposedAction()
                return
        if md.hasImage():
            qimg = QImage(md.imageData())
            if not qimg.isNull():
                self.imagePasted.emit(qimage_to_pil(qimg))
                event.acceptProposedAction()
                return
        super().dropEvent(event)

    def keyPressEvent(self, event):
        key = event.key()
        mods = event.modifiers()
        if key == Qt.Key.Key_Escape:
            self.cancelPressed.emit()
            return
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if mods & Qt.KeyboardModifier.ControlModifier:
                self.submitNote.emit()
                return
            if not (mods & Qt.KeyboardModifier.ShiftModifier):
                self.submitLLM.emit()
                return
        super().keyPressEvent(event)


class QuickActionPopover(QWidget):
    """
    重设计的半透明轻指令浮窗（~84% 轻透凝霜白 + 三轨道一键切换：灵感 / 情报 / 日常）：
    - 未划词直接按 Alt+Q 默认亮「灵感」；划词/框选默认亮「情报」；打 []/待办/日常 自动亮「日常」
    """

    submitted = pyqtSignal(object)  # PopoverSubmitPayload
    requestRegionSnip = pyqtSignal()

    def __init__(self):
        super().__init__(None)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAcceptDrops(True)

        self._quote = ""
        self._url = ""
        self._window_title = ""
        self._space = "idea"
        self._user_picked_space = False
        self._anchor_pos = QPoint(600, 300)
        self._ephemeral_crop_jpeg: Optional[bytes] = None
        self._needs_async_speaker = False
        self._attachments: List[PendingAttachment] = []
        self._drag_offset: Optional[QPoint] = None
        self._space_btns: Dict[str, QPushButton] = {}

        self._build_ui()

    def _build_ui(self) -> None:
        self.setFixedWidth(544)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 8, 10, 12)
        outer.setSpacing(0)

        self.card = QWidget(self)
        vbox = QVBoxLayout(self.card)
        vbox.setContentsMargins(18, 15, 18, 15)
        vbox.setSpacing(11)

        # Row 1: 3-Space Pills + editable source/speaker + close
        hdr = QHBoxLayout()
        hdr.setSpacing(7)
        for sp_key, label in (("idea", "灵感"), ("intel", "情报"), ("daily", "日常")):
            b = QPushButton(label)
            b.setFixedHeight(27)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _=False, k=sp_key: self._set_space(k, manual=True))
            self._space_btns[sp_key] = b
            hdr.addWidget(b)

        hdr.addSpacing(6)
        self.origin_edit = QLineEdit()
        self.origin_edit.setPlaceholderText("来源平台")
        self.origin_edit.setFixedHeight(27)
        self.origin_edit.setStyleSheet(
            """
            QLineEdit {
                background: rgba(244, 239, 228, 200); border: 1px solid #E4DCC8;
                border-radius: 7px; padding: 0 8px; font-family: "Microsoft YaHei"; font-size: 8.5pt; color: #5C5347;
            }
            QLineEdit:focus { background: rgba(255,254,252,240); border-color: #D2B48C; color: #2C2A27; }
            """
        )

        self.speaker_edit = QLineEdit()
        self.speaker_edit.setPlaceholderText("发言人(可留空)")
        self.speaker_edit.setFixedHeight(27)
        self.speaker_edit.setStyleSheet(self.origin_edit.styleSheet())

        close_btn = QPushButton("关闭")
        close_btn.setFixedHeight(27)
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setStyleSheet(
            "QPushButton { background: transparent; border: none; color: #9C9182; font-size: 8.5pt; padding: 0 6px; }"
            "QPushButton:hover { color: #2C2A27; }"
        )
        close_btn.clicked.connect(self.hide)

        hdr.addWidget(self.origin_edit, 2)
        hdr.addWidget(self.speaker_edit, 2)
        hdr.addWidget(close_btn)
        vbox.addLayout(hdr)

        # Selected quote preview
        self.quote_box = QFrame()
        self.quote_box.setStyleSheet("QFrame { background-color: rgba(242, 237, 227, 195); border-radius: 9px; }")
        q_lay = QHBoxLayout(self.quote_box)
        q_lay.setContentsMargins(11, 8, 11, 8)
        q_lay.setSpacing(8)
        self.quote_bar = QFrame()
        self.quote_bar.setFixedWidth(3)
        self.quote_bar.setStyleSheet("background-color: #D97706; border-radius: 1px;")
        self.quote_lbl = QLabel()
        self.quote_lbl.setWordWrap(True)
        self.quote_lbl.setMaximumHeight(72)
        self.quote_lbl.setStyleSheet("font-family: 'Microsoft YaHei'; font-size: 8.8pt; color: #6B6256; background: transparent;")
        q_lay.addWidget(self.quote_bar)
        q_lay.addWidget(self.quote_lbl, 1)
        self.quote_box.hide()
        vbox.addWidget(self.quote_box)

        # Attachment strip
        self.att_container = QWidget()
        self.att_layout = QHBoxLayout(self.att_container)
        self.att_layout.setContentsMargins(0, 0, 0, 0)
        self.att_layout.setSpacing(7)
        self.att_container.hide()
        vbox.addWidget(self.att_container)

        # Main input box
        self.input_edit = PasteAwareTextEdit()
        self.input_edit.textChanged.connect(self._auto_detect_daily_prefix)
        self.input_edit.submitLLM.connect(lambda: self._emit_submit("llm"))
        self.input_edit.submitNote.connect(lambda: self._emit_submit("note"))
        self.input_edit.cancelPressed.connect(self.hide)
        self.input_edit.imagePasted.connect(self.add_pil_image)
        self.input_edit.filesDroppedOrPasted.connect(self.add_file_paths)
        vbox.addWidget(self.input_edit)

        # Footer buttons (极简：仅保留左侧轻提示 + 记一泡 / 问 AI)
        ftr = QHBoxLayout()
        ftr.setSpacing(8)

        hint_lbl = QLabel("Ctrl+V 贴图/文件 · Alt+E 框选")
        hint_lbl.setStyleSheet("font-family: 'Microsoft YaHei'; font-size: 8.2pt; color: #9C9182; background: transparent;")

        self.note_btn = QPushButton("记一泡 Ctrl+Enter")
        self.note_btn.setFixedHeight(32)
        self.note_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.note_btn.setStyleSheet(
            """
            QPushButton { background: rgba(238, 245, 228, 230); border: 1px solid #C8DBAE;
                          border-radius: 8px; color: #365314; padding: 0 13px; font-size: 8.8pt; font-weight: 600; }
            QPushButton:hover { background: #E2EED2; border-color: #9CC06A; }
            """
        )
        self.note_btn.clicked.connect(lambda: self._emit_submit("note"))

        self.llm_btn = QPushButton("问 AI Enter")
        self.llm_btn.setFixedHeight(32)
        self.llm_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.llm_btn.setStyleSheet(
            """
            QPushButton { background: rgba(44, 42, 39, 238); border: none; border-radius: 8px;
                          color: #FDFBF6; padding: 0 16px; font-size: 8.8pt; font-weight: 600; }
            QPushButton:hover { background: #1A1917; }
            """
        )
        self.llm_btn.clicked.connect(lambda: self._emit_submit("llm"))

        ftr.addWidget(hint_lbl)
        ftr.addStretch(1)
        ftr.addWidget(self.note_btn)
        ftr.addWidget(self.llm_btn)
        vbox.addLayout(ftr)

        outer.addWidget(self.card)
        self._refresh_space_pills()

    def _set_space(self, sp: str, manual: bool = False) -> None:
        if sp not in SPACE_META:
            return
        self._space = sp
        if manual:
            self._user_picked_space = True
        self._refresh_space_pills()

    def _refresh_space_pills(self) -> None:
        for k, b in self._space_btns.items():
            col = SPACE_META[k]["color"]
            if k == self._space:
                b.setStyleSheet(
                    f"QPushButton {{ background: {col}; color: #FDFBF6; border: none; border-radius: 13px; "
                    f"padding: 0 12px; font-size: 8.4pt; font-weight: 600; }}"
                )
            else:
                b.setStyleSheet(
                    "QPushButton { background: rgba(244, 239, 228, 210); color: #5C5347; border: 1px solid #E4DCC8; border-radius: 13px; "
                    "padding: 0 11px; font-size: 8.4pt; }"
                    "QPushButton:hover { background: #EAE1D0; color: #2C2A27; }"
                )
        self.quote_bar.setStyleSheet(f"background-color: {SPACE_META[self._space]['color']}; border-radius: 1px;")

    def _auto_detect_daily_prefix(self) -> None:
        if self._user_picked_space:
            return
        txt = self.input_edit.toPlainText()
        if re.match(r"^\s*(\[\s*\]|todo\b|待办|日常|日记|备忘)", txt, flags=re.I):
            self._set_space("daily", manual=False)

    def open_for_context(
        self,
        quote: str,
        origin: str,
        speaker: str,
        url: str,
        window_title: str,
        anchor_pos: QPoint,
        ephemeral_crop_jpeg: Optional[bytes] = None,
        needs_async_speaker: bool = False,
        initial_image: Optional[Image.Image] = None,
    ) -> None:
        self._quote = quote.strip()
        self._url = url
        self._window_title = window_title
        self._anchor_pos = QPoint(anchor_pos)
        self._ephemeral_crop_jpeg = ephemeral_crop_jpeg
        self._needs_async_speaker = needs_async_speaker
        self._attachments = []
        self._user_picked_space = False

        # 智能默认轨道：有划词或框选图 -> 情报；直接手打 -> 灵感
        default_sp = "intel" if (self._quote or initial_image is not None) else "idea"
        self._set_space(default_sp, manual=False)

        self.origin_edit.setText(origin or ("我的灵感" if default_sp == "idea" else "手动笔记"))
        self.speaker_edit.setText(speaker or "")
        self.input_edit.clear()

        if self._quote:
            preview = self._quote.replace("\n", " ")
            if len(preview) > 130:
                preview = preview[:129] + "..."
            self.quote_lbl.setText(preview)
            self.quote_box.show()
        else:
            self.quote_box.hide()

        if initial_image is not None:
            self.add_pil_image(initial_image, label="框选截图")
        else:
            self._rebuild_attachment_strip()

        self.adjustSize()
        self._position_near(anchor_pos)
        self.show()
        self.raise_()
        self.activateWindow()
        self.input_edit.setFocus()

    def _position_near(self, anchor_pos: QPoint) -> None:
        screen = QGuiApplication.screenAt(anchor_pos) or QGuiApplication.primaryScreen()
        avail = screen.availableGeometry()
        w = self.width()
        h = self.sizeHint().height()
        x = max(avail.left() + 14, min(anchor_pos.x() - w // 3, avail.right() - w - 14))
        y = anchor_pos.y() + 18
        if y + h > avail.bottom() - 14:
            y = max(avail.top() + 56, anchor_pos.y() - h - 18)
        self.move(x, y)

    def add_pil_image(self, img: Image.Image, label: str = "粘贴图片") -> None:
        self._attachments.append(
            PendingAttachment(kind="image", name=f"{label} ({img.width}x{img.height})", pil_image=img)
        )
        self._rebuild_attachment_strip()

    def add_file_paths(self, paths: List[str]) -> None:
        for p in paths:
            if not os.path.isfile(p):
                continue
            ext = os.path.splitext(p)[1].lower()
            name = os.path.basename(p)
            if ext in IMAGE_EXTENSIONS:
                try:
                    with Image.open(p) as im:
                        loaded = im.convert("RGB")
                    self._attachments.append(PendingAttachment(kind="image", name=name, pil_image=loaded, file_path=p))
                    continue
                except Exception:
                    pass
            self._attachments.append(PendingAttachment(kind="file", name=name, file_path=p))
        self._rebuild_attachment_strip()

    def _remove_attachment(self, idx: int) -> None:
        if 0 <= idx < len(self._attachments):
            self._attachments.pop(idx)
            self._rebuild_attachment_strip()

    def _rebuild_attachment_strip(self) -> None:
        while self.att_layout.count():
            item = self.att_layout.takeAt(0)
            w = item.widget()
            if w:
                w.deleteLater()

        if not self._attachments:
            self.att_container.hide()
            self.adjustSize()
            return

        for idx, att in enumerate(self._attachments[:4]):
            chip = QFrame()
            chip.setStyleSheet(
                "QFrame { background: rgba(15, 23, 42, 0.045); border: 1px solid rgba(15, 23, 42, 0.08); border-radius: 7px; }"
            )
            cl = QHBoxLayout(chip)
            cl.setContentsMargins(6, 4, 6, 4)
            cl.setSpacing(5)
            if att.kind == "image" and att.pil_image is not None:
                thumb = QLabel()
                thumb.setPixmap(pil_to_qpixmap(att.pil_image, 54, 34))
                cl.addWidget(thumb)
            lbl = QLabel(att.name[:18] + ("..." if len(att.name) > 18 else ""))
            lbl.setStyleSheet("font-family: 'Microsoft YaHei'; font-size: 7.9pt; color: #3F3F46; border: none;")
            rm = QPushButton("删")
            rm.setFixedSize(20, 18)
            rm.setCursor(Qt.CursorShape.PointingHandCursor)
            rm.setStyleSheet(
                "QPushButton { background: transparent; border: none; color: #71717A; font-size: 7.7pt; }"
                "QPushButton:hover { color: #DC2626; }"
            )
            rm.clicked.connect(lambda _=False, i=idx: self._remove_attachment(i))
            cl.addWidget(lbl)
            cl.addWidget(rm)
            self.att_layout.addWidget(chip)

        self.att_layout.addStretch(1)
        self.att_container.show()
        self.adjustSize()

    def _on_snip_clicked(self) -> None:
        self.hide()
        self.requestRegionSnip.emit()

    def _emit_submit(self, mode: str) -> None:
        txt = self.input_edit.toPlainText().strip()
        if mode == "note" and not (txt or self._quote or self._attachments):
            self.hide()
            return
        if mode == "llm" and not (txt or self._quote or self._attachments):
            self.input_edit.setPlaceholderText("请先输入想问的内容，或粘贴一张图 / 按 Alt+E 框选")
            return

        payload = PopoverSubmitPayload(
            mode=mode,
            space=self._space,
            quote=self._quote,
            user_text=txt,
            origin=self.origin_edit.text().strip() or SPACE_META[self._space]["label"],
            speaker=self.speaker_edit.text().strip(),
            url=self._url,
            window_title=self._window_title,
            attachments=list(self._attachments),
            pin_after_save=False,
            anchor_pos=QPoint(self._anchor_pos),
            ephemeral_crop_jpeg=self._ephemeral_crop_jpeg,
            needs_async_speaker=self._needs_async_speaker,
        )
        self.hide()
        self.submitted.emit(payload)

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls() or event.mimeData().hasImage():
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dropEvent(self, event):
        self.input_edit.dropEvent(event)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = self.card.geometry()
        r = 14.0
        for spread, y_off, alpha in ((7, 6, 7), (4, 3, 12), (2, 1, 16)):
            sr = QRectF(rect.x() - spread, rect.y() - spread + y_off, rect.width() + spread * 2, rect.height() + spread * 2)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(68, 54, 40, alpha))
            p.drawRoundedRect(sr, r + spread * 0.4, r + spread * 0.4)
        card_f = QRectF(rect).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setPen(QPen(QColor("#DDD2BE"), 1.0))
        p.setBrush(QColor(253, 251, 246, 216))  # 经典奶油纸底色 + 轻透约 85%
        p.drawRoundedRect(card_f, r, r)
        p.setPen(QPen(QColor(255, 255, 255, 175), 1.0))
        p.drawLine(QPointF(rect.left() + r, rect.top() + 1.5), QPointF(rect.right() - r, rect.top() + 1.5))

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            self.move(event.globalPosition().toPoint() - self._drag_offset)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._drag_offset = None
        super().mouseReleaseEvent(event)


class FloatingBubble(QWidget):
    """
    全新轻透凝霜白悬浮气泡（静置 ~82% 透明透底，悬停柔和提亮至 ~93% 方便精读）：
    - 左键拖动钉屏 · 右键淡出关闭 · 底部支持「存为气泡」/「追问」/「复制」
    """

    closed = pyqtSignal(object)
    saveToVaultRequested = pyqtSignal(object)
    followupRequested = pyqtSignal(object, str)

    def __init__(
        self,
        body: str,
        kind: str = "ai",
        space: str = "intel",
        quote: str = "",
        origin: str = "",
        speaker: str = "",
        url: str = "",
        window_title: str = "",
        saved_bubble_id: str = "",
        attachments: Optional[List[PendingAttachment]] = None,
        ephemeral_crop_jpeg: Optional[bytes] = None,
        needs_async_speaker: bool = False,
    ):
        super().__init__(None)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

        self.body_text = body
        self.kind = kind
        self.space = space if space in SPACE_META else "intel"
        self.quote = quote.strip()
        self.origin = origin
        self.speaker = speaker
        self.url = url
        self.window_title = window_title
        self.saved_bubble_id = saved_bubble_id
        self.attachments: List[PendingAttachment] = attachments or []
        self.ephemeral_crop_jpeg = ephemeral_crop_jpeg
        self.needs_async_speaker = needs_async_speaker

        self._closing = False
        self._hover_progress = 0.0
        self._press_global: Optional[QPoint] = None
        self._drag_offset: Optional[QPoint] = None
        self._moved_during_press = False
        self._enter_group: Optional[QParallelAnimationGroup] = None
        self._exit_group: Optional[QParallelAnimationGroup] = None

        self._hover_anim = QVariantAnimation(self)
        self._hover_anim.setDuration(150)
        self._hover_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._hover_anim.valueChanged.connect(self._on_hover_val)

        self._build_ui()
        self._toast = CopyToastBadge(self)
        self._toast.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

    def _source_display(self) -> str:
        sp_lbl = SPACE_META.get(self.space, SPACE_META["intel"])["label"]
        if self.origin and self.speaker:
            return f"{sp_lbl} · {self.origin} · {self.speaker}"
        if self.speaker or self.origin:
            return f"{sp_lbl} · {self.speaker or self.origin}"
        return sp_lbl

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 8, 10, 12)
        outer.setSpacing(0)

        self.card = QWidget(self)
        accent_color = (
            KIND_META["ai"]["color"]
            if self.kind == "ai"
            else SPACE_META.get(self.space, SPACE_META["intel"])["color"]
        )

        char_len = max(len(self.body_text), len(self.quote))
        if char_len <= 60:
            target_w = 344
        elif char_len <= 160:
            target_w = 412
        elif char_len <= 320:
            target_w = 472
        else:
            target_w = 516
        self._target_w = target_w
        self.setFixedWidth(target_w)

        vbox = QVBoxLayout(self.card)
        vbox.setContentsMargins(14, 11, 14, 10)
        vbox.setSpacing(8)

        if self.quote:
            qbox = QFrame()
            qbox.setStyleSheet("QFrame { background-color: rgba(242, 237, 227, 195); border-radius: 7px; }")
            ql = QHBoxLayout(qbox)
            ql.setContentsMargins(8, 5, 9, 5)
            ql.setSpacing(6)
            qbar = QFrame()
            qbar.setFixedWidth(2)
            qbar.setStyleSheet(f"background-color: {accent_color}; border-radius: 1px;")
            qshort = self.quote if len(self.quote) <= 120 else self.quote[:119] + "..."
            qlbl = QLabel(qshort)
            qlbl.setWordWrap(True)
            qlbl.setStyleSheet("font-family: 'Microsoft YaHei'; font-size: 8.3pt; color: #7D7366; background: transparent;")
            ql.addWidget(qbar)
            ql.addWidget(qlbl, 1)
            vbox.addWidget(qbox)

        img_atts = [a for a in self.attachments if a.kind == "image" and a.pil_image is not None]
        if img_atts:
            img_row = QHBoxLayout()
            img_row.setSpacing(6)
            for a in img_atts[:3]:
                lbl_im = QLabel()
                lbl_im.setPixmap(pil_to_qpixmap(a.pil_image, 110, 68))
                lbl_im.setStyleSheet("border: 1px solid rgba(15,23,42,0.10); border-radius: 6px; padding: 2px; background: rgba(255,255,255,210);")
                img_row.addWidget(lbl_im)
            img_row.addStretch(1)
            vbox.addLayout(img_row)

        self.body_lbl = QLabel()
        self.body_lbl.setWordWrap(True)
        self.body_lbl.setTextFormat(Qt.TextFormat.RichText)
        self.body_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
        self.body_lbl.setStyleSheet("background: transparent; border: none;")

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setStyleSheet(
            """
            QScrollArea { background: transparent; border: none; }
            QScrollArea > QWidget > QWidget { background: transparent; }
            QScrollBar:vertical { background: transparent; width: 5px; margin: 2px 0; }
            QScrollBar::handle:vertical { background: rgba(15, 23, 42, 0.22); border-radius: 2px; min-height: 24px; }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; }
            """
        )
        self.scroll.setWidget(self.body_lbl)
        self.scroll.viewport().installEventFilter(self)
        vbox.addWidget(self.scroll)

        div = QFrame()
        div.setFixedHeight(1)
        div.setStyleSheet("background-color: #EFE9DD;")
        vbox.addWidget(div)

        ftr = QHBoxLayout()
        ftr.setSpacing(5)
        dot = QFrame()
        dot.setFixedSize(6, 6)
        dot.setStyleSheet(f"background-color: {accent_color}; border-radius: 3px;")
        self.src_lbl = QLabel(self._source_display())
        self.src_lbl.setStyleSheet("font-family: 'Microsoft YaHei'; font-size: 8pt; color: #8A7F72;")

        btn_css = """
            QPushButton { background: transparent; border: none; border-radius: 6px;
                          padding: 2px 7px; font-family: "Microsoft YaHei"; font-size: 8.1pt; color: #5C5347; }
            QPushButton:hover { background-color: #EFE9DD; color: #1F1D1A; }
        """
        save_css = """
            QPushButton { background-color: #EEF5E4; border: 1px solid #C8DBAE;
                          border-radius: 6px; padding: 2px 8px; font-family: "Microsoft YaHei"; font-size: 8.1pt; color: #365314; font-weight: 600; }
            QPushButton:hover { background-color: #E2EED2; }
        """

        self.save_btn = QPushButton("已入库" if self.saved_bubble_id else "存为气泡")
        self.save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.save_btn.setStyleSheet(btn_css if self.saved_bubble_id else save_css)
        self.save_btn.setEnabled(not bool(self.saved_bubble_id))
        self.save_btn.clicked.connect(lambda: self.saveToVaultRequested.emit(self))

        self.fup_btn = QPushButton("追问")
        self.fup_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.fup_btn.setStyleSheet(btn_css)
        self.fup_btn.clicked.connect(self._toggle_followup_row)

        self.copy_btn = QPushButton("复制")
        self.copy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.copy_btn.setStyleSheet(btn_css)
        self.copy_btn.clicked.connect(self._copy_text)

        self.close_btn = QPushButton("关")
        self.close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_btn.setStyleSheet(btn_css)
        self.close_btn.clicked.connect(self.fade_out_and_close)

        ftr.addWidget(dot)
        ftr.addWidget(self.src_lbl, 1)
        ftr.addWidget(self.save_btn)
        ftr.addWidget(self.fup_btn)
        ftr.addWidget(self.copy_btn)
        ftr.addWidget(self.close_btn)
        vbox.addLayout(ftr)

        self.fup_row_widget = QWidget()
        fup_row = QHBoxLayout(self.fup_row_widget)
        fup_row.setContentsMargins(0, 2, 0, 0)
        fup_row.setSpacing(6)
        self.fup_input = QLineEdit()
        self.fup_input.setPlaceholderText("顺着这颗气泡追问一句，按 Enter 发送...")
        self.fup_input.setFixedHeight(26)
        self.fup_input.setStyleSheet(
            """
            QLineEdit { background-color: rgba(255,255,255,220); border: 1px solid rgba(15,23,42,0.14);
                        border-radius: 7px; padding: 0 8px; font-family: "Microsoft YaHei"; font-size: 8.4pt; color: #111827; }
            QLineEdit:focus { border-color: rgba(37,99,235,0.5); }
            """
        )
        self.fup_input.returnPressed.connect(self._send_followup)
        send_fup = QPushButton("发送")
        send_fup.setFixedHeight(26)
        send_fup.setCursor(Qt.CursorShape.PointingHandCursor)
        send_fup.setStyleSheet(
            "QPushButton { background-color: #0F172A; color: #FFFFFF; border: none; border-radius: 7px; padding: 0 10px; font-size: 8.1pt; }"
        )
        send_fup.clicked.connect(self._send_followup)
        fup_row.addWidget(self.fup_input, 1)
        fup_row.addWidget(send_fup)
        self.fup_row_widget.hide()
        vbox.addWidget(self.fup_row_widget)

        outer.addWidget(self.card)
        self._refresh_body_layout()

    def _refresh_body_layout(self) -> None:
        html_str = format_rich_bubble_html(self.body_text)
        self.body_lbl.setText(html_str)
        inner_w = self._target_w - 58
        doc = QTextDocument()
        doc.setDocumentMargin(1)
        doc.setDefaultFont(QFont("Microsoft YaHei", 10))
        doc.setHtml(html_str)
        doc.setTextWidth(inner_w)
        exact_h = max(32, math.ceil(doc.size().height()) + 12)
        self.body_lbl.setMinimumHeight(exact_h)
        self.scroll.setFixedHeight(min(400, exact_h))
        self.adjustSize()

    def mark_saved(self, bubble_id: str) -> None:
        self.saved_bubble_id = bubble_id
        self.save_btn.setText("已入库")
        self.save_btn.setEnabled(False)
        self.save_btn.setStyleSheet(
            "QPushButton { background: transparent; border: none; color: #15803D; font-size: 8pt; padding: 2px 7px; }"
        )
        self._toast.flash("已入库")

    def append_followup_reply(self, question: str, reply: str) -> None:
        self.body_text = f"{self.body_text}\n\n**追问：{question}**\n{reply}"
        self._refresh_body_layout()
        if self.saved_bubble_id:
            self._toast.flash("已同步续记")
        else:
            self.save_btn.setEnabled(True)
            self.save_btn.setText("存为气泡")

    def _toggle_followup_row(self) -> None:
        vis = not self.fup_row_widget.isVisible()
        self.fup_row_widget.setVisible(vis)
        self.adjustSize()
        if vis:
            self.activateWindow()
            self.fup_input.setFocus()

    def _send_followup(self) -> None:
        q = self.fup_input.text().strip()
        if not q:
            return
        self.fup_input.clear()
        self.fup_row_widget.hide()
        self.adjustSize()
        self.followupRequested.emit(self, q)

    def _copy_text(self) -> None:
        txt = f"「{self.quote}」\n{self.body_text}" if self.quote else self.body_text
        QGuiApplication.clipboard().setText(txt)
        self._toast.flash("已复制")

    def show_at(self, pos: QPoint) -> None:
        self.adjustSize()
        sz = self.sizeHint()
        bw = max(self.width(), sz.width(), self._target_w)
        bh = max(self.height(), sz.height(), 120)
        screen = QGuiApplication.screenAt(pos) or QGuiApplication.primaryScreen()
        avail = screen.availableGeometry()
        cx = max(avail.left() + 14, min(pos.x(), avail.right() - bw - 14))
        cy = max(avail.top() + 56, min(pos.y(), avail.bottom() - bh - 16))
        end_pos = QPoint(cx, cy)
        start_pos = QPoint(cx, cy + 10)

        self.move(start_pos)
        self.setWindowOpacity(0.0)
        self.show()
        self.raise_()

        group = QParallelAnimationGroup(self)
        op = QPropertyAnimation(self, b"windowOpacity", group)
        op.setDuration(260)
        op.setStartValue(0.0)
        op.setEndValue(1.0)
        op.setEasingCurve(QEasingCurve.Type.OutCubic)
        mv = QPropertyAnimation(self, b"pos", group)
        mv.setDuration(300)
        mv.setStartValue(start_pos)
        mv.setEndValue(end_pos)
        mv.setEasingCurve(QEasingCurve.Type.OutExpo)
        group.addAnimation(op)
        group.addAnimation(mv)
        self._enter_group = group
        group.start()

    def fade_out_and_close(self) -> None:
        if self._closing:
            return
        self._closing = True
        curr = self.pos()
        group = QParallelAnimationGroup(self)
        op = QPropertyAnimation(self, b"windowOpacity", group)
        op.setDuration(170)
        op.setStartValue(self.windowOpacity())
        op.setEndValue(0.0)
        op.setEasingCurve(QEasingCurve.Type.InCubic)
        mv = QPropertyAnimation(self, b"pos", group)
        mv.setDuration(170)
        mv.setStartValue(curr)
        mv.setEndValue(QPoint(curr.x(), curr.y() - 7))
        mv.setEasingCurve(QEasingCurve.Type.InCubic)
        group.addAnimation(op)
        group.addAnimation(mv)
        group.finished.connect(self._finalize_close)
        self._exit_group = group
        group.start()

    def _finalize_close(self) -> None:
        self.hide()
        self.closed.emit(self)
        self.deleteLater()

    def _on_hover_val(self, val) -> None:
        self._hover_progress = float(val)
        self.update()

    def enterEvent(self, event):
        self._hover_anim.stop()
        self._hover_anim.setStartValue(self._hover_progress)
        self._hover_anim.setEndValue(1.0)
        self._hover_anim.start()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hover_anim.stop()
        self._hover_anim.setStartValue(self._hover_progress)
        self._hover_anim.setEndValue(0.0)
        self._hover_anim.start()
        super().leaveEvent(event)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = self.card.geometry()
        r = 14.0
        hp = self._hover_progress
        boost = 1.0 + hp * 0.45
        for spread, y_off, base_a in ((7, 6, 7), (4, 3, 11), (2, 1, 15)):
            sr = QRectF(rect.x() - spread, rect.y() - spread + y_off, rect.width() + spread * 2, rect.height() + spread * 2)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(68, 54, 40, min(52, int(base_a * boost))))
            p.drawRoundedRect(sr, r + spread * 0.4, r + spread * 0.4)

        # 经典暖纸奶油色 + 轻透度（静置 ~82% 透底，悬停 ~93% 方便精读）
        bg_alpha = int(208 + 30 * hp)
        br = int(231 + (210 - 231) * hp)
        bg = int(223 + (180 - 223) * hp)
        bb = int(207 + (140 - 207) * hp)
        card_f = QRectF(rect).adjusted(0.5, 0.5, -0.5, -0.5)
        p.setPen(QPen(QColor(br, bg, bb), 1.0))
        p.setBrush(QColor(253, 251, 246, bg_alpha))
        p.drawRoundedRect(card_f, r, r)
        p.setPen(QPen(QColor(255, 255, 255, 165), 1.0))
        p.drawLine(QPointF(rect.left() + r, rect.top() + 1.5), QPointF(rect.right() - r, rect.top() + 1.5))

    def eventFilter(self, watched, event):
        if watched is self.scroll.viewport():
            et = event.type()
            if et == QEvent.Type.MouseButtonPress:
                self.mousePressEvent(event)
                return True
            if et == QEvent.Type.MouseMove:
                self.mouseMoveEvent(event)
                return True
            if et == QEvent.Type.MouseButtonRelease:
                self.mouseReleaseEvent(event)
                return True
        return super().eventFilter(watched, event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.RightButton:
            self.fade_out_and_close()
            event.accept()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_global = event.globalPosition().toPoint()
            self._drag_offset = self._press_global - self.frameGeometry().topLeft()
            self._moved_during_press = False
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            curr = event.globalPosition().toPoint()
            if self._press_global and (curr - self._press_global).manhattanLength() > 4:
                self._moved_during_press = True
            if self._moved_during_press:
                self.move(curr - self._drag_offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = None
            self._press_global = None
            self._moved_during_press = False
            event.accept()
            return
        super().mouseReleaseEvent(event)
