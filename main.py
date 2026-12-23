import argparse
import ctypes
import datetime
import os
import re
import sys
import threading
import traceback
import webbrowser
from typing import List, Optional, Tuple

from PyQt6.QtCore import QObject, QPoint, QTimer, pyqtSignal
from PyQt6.QtGui import QAction, QCursor
from PyQt6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from config import LOCAL_INDEX_DIR, get_vault_dir, get_web_url, load_settings
from context_capture import (
    ActiveContext,
    capture_ephemeral_context_crop,
    encode_pil_to_jpeg,
    grab_selected_text_safely,
    resolve_active_context,
)
from llm_engine import BubbleLlmEngine
from ui_widgets import (
    HOTKEY_ID_CLEAR,
    HOTKEY_ID_POPUP,
    HOTKEY_ID_SNIP,
    HOTKEY_ID_WEB,
    MOD_ALT,
    MOD_NOREPEAT,
    CompanionCapsule,
    FloatingBubble,
    PendingAttachment,
    PopoverSubmitPayload,
    QuickActionPopover,
    RegionSnipOverlay,
    WinHotkeyFilter,
    create_tray_dot_icon,
)
from vault_store import (
    BubbleRecord,
    BubbleVaultStore,
    new_bubble_id,
    now_iso,
    parse_inline_tags_and_speaker,
)


MAX_FLOATING_BUBBLES = 8


class BubbleNoteController(QObject):
    """
    BubbleNote desktop capture & floating AI bubble controller:
    - Zero background polling screenshots (100% on-demand event driven)
    - Alt+Q: Smart capture popover (text selection -> quote attached; no selection -> quick note)
    - Alt+E: 120fps region snipping -> attach crop to popover
    - Alt+S: Open warm Threads-style local Web UI
    - Alt+C: Clear floating bubbles
    """

    engineStatusChanged = pyqtSignal(str)
    llmReplyReady = pyqtSignal(object, str)
    followupReplyReady = pyqtSignal(object, str, str)
    vaultChanged = pyqtSignal()

    def __init__(self, app: QApplication):
        super().__init__()
        self.app = app
        self.settings = load_settings()
        self.vault_dir = get_vault_dir()
        self.web_url = get_web_url()
        self.store = BubbleVaultStore(self.vault_dir)
        self.engine = BubbleLlmEngine(on_status=lambda m: self.engineStatusChanged.emit(m))

        self.capsule = CompanionCapsule()
        self.popover = QuickActionPopover()
        self.snip_overlay = RegionSnipOverlay()

        self.active_bubbles: List[FloatingBubble] = []
        self._pending_snip_ctx: Optional[ActiveContext] = None
        self._last_ai_result: Optional[Tuple[PopoverSubmitPayload, str]] = None
        self._busy_count = 0

        self._wire_signals()
        self._setup_tray()
        self._register_hotkeys()

        self.capsule.set_bubble_count(self.store.count_active())
        self.capsule.dock_top_right()
        self.capsule.show()

        threading.Thread(target=self._warmup_engine, daemon=True).start()

    def _wire_signals(self) -> None:
        self.engineStatusChanged.connect(self._on_engine_status)
        self.llmReplyReady.connect(self._on_llm_reply_ready)
        self.followupReplyReady.connect(self._on_followup_reply_ready)
        self.vaultChanged.connect(self._refresh_capsule_count)

        self.capsule.popupClicked.connect(self.trigger_smart_popup)
        self.capsule.snipClicked.connect(self.trigger_region_snip)
        self.capsule.webNotebookClicked.connect(self.open_web_notebook)
        self.capsule.restoreLastAiClicked.connect(self.restore_last_ai_bubble)
        self.capsule.clearBubblesClicked.connect(self.clear_all_bubbles)
        self.capsule.quitClicked.connect(self.shutdown)

        self.popover.submitted.connect(self._on_popover_submitted)
        self.popover.requestRegionSnip.connect(self._snip_from_popover)
        self.snip_overlay.captured.connect(self._on_region_snipped)

    def _setup_tray(self) -> None:
        self.tray = QSystemTrayIcon(create_tray_dot_icon("#65A30D"), self.app)
        self.tray.setToolTip("BubbleNote (Alt+Q 记/问 · Alt+E 框选 · Alt+S 打开 Web 笔记台)")
        menu = QMenu()
        for lbl, fn in (
            ("显示右上角胶囊", self._restore_capsule),
            ("轻指令弹窗 (Alt+Q)", self.trigger_smart_popup),
            ("拖拽框选截屏 (Alt+E)", self.trigger_region_snip),
            ("打开 Web 笔记台 (Alt+S)", self.open_web_notebook),
            ("找回上一条 AI 回复气泡", self.restore_last_ai_bubble),
            ("清空屏幕气泡 (Alt+C)", self.clear_all_bubbles),
        ):
            a = QAction(lbl, menu)
            a.triggered.connect(fn)
            menu.addAction(a)
        menu.addSeparator()
        a_quit = QAction("退出 BubbleNote", menu)
        a_quit.triggered.connect(self.shutdown)
        menu.addAction(a_quit)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()

    def _on_tray_activated(self, reason) -> None:
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self._restore_capsule()

    def _restore_capsule(self) -> None:
        self.capsule.show()
        self.capsule.raise_()

    def open_web_notebook(self) -> None:
        webbrowser.open(self.web_url)

    def _register_hotkeys(self) -> None:
        self._hotkey_filter = WinHotkeyFilter(self._on_hotkey)
        self.app.installNativeEventFilter(self._hotkey_filter)
        u32 = ctypes.windll.user32
        mods = MOD_ALT | MOD_NOREPEAT
        u32.RegisterHotKey(0, HOTKEY_ID_POPUP, mods, ord("Q"))
        u32.RegisterHotKey(0, HOTKEY_ID_WEB, mods, ord("S"))
        u32.RegisterHotKey(0, HOTKEY_ID_CLEAR, mods, ord("C"))
        u32.RegisterHotKey(0, HOTKEY_ID_SNIP, mods, ord("E"))

    def _unregister_hotkeys(self) -> None:
        u32 = ctypes.windll.user32
        for hk in (HOTKEY_ID_POPUP, HOTKEY_ID_WEB, HOTKEY_ID_CLEAR, HOTKEY_ID_SNIP):
            try:
                u32.UnregisterHotKey(0, hk)
            except Exception:
                pass

    def _on_hotkey(self, hk_id: int) -> None:
        if hk_id == HOTKEY_ID_POPUP:
            self.trigger_smart_popup()
        elif hk_id == HOTKEY_ID_WEB:
            self.open_web_notebook()
        elif hk_id == HOTKEY_ID_CLEAR:
            self.clear_all_bubbles()
        elif hk_id == HOTKEY_ID_SNIP:
            self.trigger_region_snip()

    def _warmup_engine(self) -> None:
        try:
            self.engine.start()
        except Exception as e:
            self.engineStatusChanged.emit(f"引擎异常: {str(e)[:14]}")

    def _on_engine_status(self, msg: str) -> None:
        if "异常" in msg or "失败" in msg:
            self.capsule.set_visual_state("#DC2626", msg, pulsing=False, shimmer=False)
        elif "预热" in msg:
            self.capsule.set_visual_state("#D97706", msg, pulsing=True, shimmer=False)
        else:
            if self._busy_count <= 0:
                self.capsule.set_visual_state("#65A30D", msg or "待命", pulsing=False, shimmer=False)

    def _set_busy(self, delta: int, label: str = "AI 思考中...") -> None:
        self._busy_count = max(0, self._busy_count + delta)
        if self._busy_count > 0:
            self.capsule.set_visual_state("#D97706", label, pulsing=True, shimmer=True)
        else:
            self.capsule.set_visual_state("#65A30D", "待命", pulsing=False, shimmer=False)

    def _flash_capsule_notice(self, text: str, ms: int = 1600) -> None:
        self.capsule.set_visual_state("#65A30D", text, pulsing=False, shimmer=False)
        QTimer.singleShot(ms, lambda: self._set_busy(0))

    def _refresh_capsule_count(self) -> None:
        self.store.sync_incremental_from_jsonl()
        self.capsule.set_bubble_count(self.store.count_active())

    def trigger_smart_popup(self) -> None:
        selected_text = grab_selected_text_safely()
        ctx = resolve_active_context(own_pid=os.getpid(), selected_text=selected_text)

        ephemeral_crop: Optional[bytes] = None
        if selected_text and ctx.needs_async_speaker and self.settings.get("async_speaker_lookup", True):
            ephemeral_crop = capture_ephemeral_context_crop(ctx.cursor_pos)

        self._pending_snip_ctx = ctx
        self.popover.open_for_context(
            quote=selected_text,
            origin=ctx.origin,
            speaker=ctx.speaker,
            url=ctx.url,
            window_title=ctx.window_title,
            anchor_pos=ctx.cursor_pos,
            ephemeral_crop_jpeg=ephemeral_crop,
            needs_async_speaker=ctx.needs_async_speaker,
        )

    def trigger_region_snip(self) -> None:
        ctx = resolve_active_context(own_pid=os.getpid(), selected_text="")
        self._pending_snip_ctx = ctx
        self.snip_overlay.start_snip(ctx.cursor_pos)

    def _snip_from_popover(self) -> None:
        QTimer.singleShot(80, lambda: self.snip_overlay.start_snip(QCursor.pos()))

    def _on_region_snipped(self, pil_img, anchor_pos: QPoint) -> None:
        ctx = self._pending_snip_ctx or resolve_active_context(own_pid=os.getpid(), selected_text="")
        if self.popover.isVisible():
            self.popover.add_pil_image(pil_img, label="框选截图")
            self.popover.raise_()
            self.popover.activateWindow()
            return
        self.popover.open_for_context(
            quote=self.popover._quote if self.popover._quote else "",
            origin=ctx.origin,
            speaker=ctx.speaker,
            url=ctx.url,
            window_title=ctx.window_title,
            anchor_pos=anchor_pos,
            ephemeral_crop_jpeg=None,
            needs_async_speaker=bool(not ctx.speaker),
            initial_image=pil_img,
        )

    def _on_popover_submitted(self, payload: PopoverSubmitPayload) -> None:
        if payload.mode == "note":
            self._save_payload_as_note(payload)
        else:
            self._ask_llm_for_payload(payload)

    def _persist_attachments(self, pending: List[PendingAttachment]) -> List[dict]:
        saved: List[dict] = []
        for att in pending:
            if att.file_path and os.path.isfile(att.file_path):
                meta = self.store.save_file_attachment(att.file_path)
                if meta:
                    saved.append(meta)
            elif att.kind == "image" and att.pil_image is not None:
                meta = self.store.save_pil_image_attachment(att.pil_image, prefix="clip")
                saved.append(meta)
        return saved

    def _save_payload_as_note(self, payload: PopoverSubmitPayload) -> BubbleRecord:
        raw_txt = re.sub(r"^\s*(\[\s*\]|todo\b|待办[:：]?|日常[:：]?|日记[:：]?|备忘[:：]?)\s*", "", payload.user_text, flags=re.I)
        cleaned_body, tags, inline_speaker = parse_inline_tags_and_speaker(raw_txt)
        final_speaker = inline_speaker or payload.speaker.strip()
        saved_atts = self._persist_attachments(payload.attachments)

        kind = "thought" if cleaned_body else "clip"
        ts = now_iso()
        rec = BubbleRecord(
            id=new_bubble_id(),
            created_at=ts,
            updated_at=ts,
            kind=kind,
            space=payload.space,
            done=False,
            starred=False,
            quote=payload.quote,
            body=cleaned_body,
            origin=payload.origin or "我的灵感",
            speaker=final_speaker,
            url=payload.url,
            window_title=payload.window_title,
            tags=tags,
            attachments=saved_atts,
        )
        self.store.add_bubble(rec)
        self._notify_web_reindex()
        self.vaultChanged.emit()
        self._flash_capsule_notice("已落泡 +1")

        need_speaker = bool(
            payload.space == "intel"
            and not final_speaker
            and payload.needs_async_speaker
            and self.settings.get("async_speaker_lookup", True)
        )
        first_img_att = next((a for a in payload.attachments if a.kind == "image" and a.pil_image is not None), None)
        need_caption = bool(first_img_att is not None and not cleaned_body and not payload.quote)

        if need_speaker or need_caption:
            jpeg_for_fast = payload.ephemeral_crop_jpeg
            if jpeg_for_fast is None and first_img_att is not None and first_img_att.pil_image is not None:
                jpeg_for_fast = encode_pil_to_jpeg(first_img_att.pil_image, max_edge=920, quality=72)
            if jpeg_for_fast:
                self._launch_async_fast_enrichment(
                    bubble_id=rec.id,
                    jpeg_bytes=jpeg_for_fast,
                    quote=rec.quote,
                    origin=rec.origin,
                    window_title=rec.window_title,
                    need_speaker=need_speaker,
                    need_caption=need_caption,
                )
        return rec

    def _launch_async_fast_enrichment(
        self,
        bubble_id: str,
        jpeg_bytes: bytes,
        quote: str,
        origin: str,
        window_title: str,
        need_speaker: bool,
        need_caption: bool,
    ) -> None:
        def _worker():
            try:
                res = self.engine.identify_speaker_and_caption(
                    jpeg_bytes=jpeg_bytes,
                    quote=quote,
                    origin=origin,
                    window_title=window_title,
                    need_speaker=need_speaker,
                    need_caption=need_caption,
                )
                rec = self.store.get_bubble(bubble_id)
                if not rec:
                    return
                changed = False
                sp = res.get("speaker", "").strip()
                plat = res.get("platform", "").strip()
                cap = res.get("caption", "").strip()
                if need_speaker and sp and not rec.speaker:
                    rec.speaker = sp
                    changed = True
                if need_speaker and plat and rec.origin in ("桌面", "Edge", "Chrome", "手动笔记", "情报", ""):
                    rec.origin = plat
                    changed = True
                if need_caption and cap:
                    rec.summary = cap
                    for att in rec.attachments:
                        if att.get("type") == "image" and not att.get("caption"):
                            att["caption"] = cap
                            break
                    changed = True
                if changed:
                    self.store.update_bubble(rec)
                    self._notify_web_reindex()
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True).start()

    def _ask_llm_for_payload(self, payload: PopoverSubmitPayload) -> None:
        self._set_busy(+1, "AI 思考中...")
        images = [a.pil_image for a in payload.attachments if a.kind == "image" and a.pil_image is not None]

        def _worker():
            try:
                reply = self.engine.ask_selection(
                    quote=payload.quote,
                    user_prompt=payload.user_text,
                    images=images,
                    origin=payload.origin,
                    speaker=payload.speaker,
                    window_title=payload.window_title,
                    url=payload.url,
                )
            except Exception as e:
                reply = f"调用 LLM 异常：{e}"
            if not reply or not reply.strip():
                reply = "本次未返回正文内容，请检查 API 配置或重试。"
            self.llmReplyReady.emit(payload, reply)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_llm_reply_ready(self, payload: PopoverSubmitPayload, reply: str) -> None:
        self._set_busy(-1)
        self._last_ai_result = (payload, reply)
        self._spawn_ai_bubble(payload, reply)

    def _spawn_ai_bubble(self, payload: PopoverSubmitPayload, reply: str) -> None:
        display_quote = payload.quote
        if payload.user_text:
            prefix = f"问：{payload.user_text}"
            display_quote = f"{prefix} | 原文：{payload.quote[:70]}" if payload.quote else prefix

        bubble = FloatingBubble(
            body=reply,
            kind="ai",
            space=payload.space,
            quote=display_quote,
            origin=payload.origin,
            speaker=payload.speaker,
            url=payload.url,
            window_title=payload.window_title,
            attachments=payload.attachments,
            ephemeral_crop_jpeg=payload.ephemeral_crop_jpeg,
            needs_async_speaker=payload.needs_async_speaker,
        )
        self._show_floating_bubble(bubble, payload.anchor_pos)

    def restore_last_ai_bubble(self) -> None:
        if not self._last_ai_result:
            self._flash_capsule_notice("暂无历史回复")
            return
        payload, reply = self._last_ai_result
        self._spawn_ai_bubble(payload, reply)

    def _show_floating_bubble(self, bubble: FloatingBubble, anchor_pos: QPoint) -> None:
        while len(self.active_bubbles) >= MAX_FLOATING_BUBBLES:
            oldest = self.active_bubbles.pop(0)
            oldest.fade_out_and_close()

        bubble.closed.connect(self._on_bubble_closed)
        bubble.saveToVaultRequested.connect(self._save_floating_bubble_to_vault)
        bubble.followupRequested.connect(self._run_bubble_followup)

        offset = (len(self.active_bubbles) % 4) * 24
        pos = QPoint(anchor_pos.x() + 18 + offset, anchor_pos.y() - 10 + offset)
        self.active_bubbles.append(bubble)
        bubble.show_at(pos)

    def _on_bubble_closed(self, widget: object) -> None:
        self.active_bubbles = [b for b in self.active_bubbles if b is not widget]

    def clear_all_bubbles(self) -> None:
        for b in list(self.active_bubbles):
            b.fade_out_and_close()

    def _save_floating_bubble_to_vault(self, bubble: FloatingBubble) -> None:
        if bubble.saved_bubble_id:
            return
        saved_atts = self._persist_attachments(bubble.attachments)
        ts = now_iso()
        rec = BubbleRecord(
            id=new_bubble_id(),
            created_at=ts,
            updated_at=ts,
            kind="ai",
            space=bubble.space,
            quote=bubble.quote,
            body=bubble.body_text,
            origin=bubble.origin or "AI解读",
            speaker=bubble.speaker,
            url=bubble.url,
            window_title=bubble.window_title,
            tags=["AI解读"],
            attachments=saved_atts,
        )
        self.store.add_bubble(rec)
        self._notify_web_reindex()
        bubble.mark_saved(rec.id)
        self.vaultChanged.emit()

        if (
            rec.space == "intel"
            and not rec.speaker
            and bubble.needs_async_speaker
            and bubble.ephemeral_crop_jpeg
            and self.settings.get("async_speaker_lookup", True)
        ):
            self._launch_async_fast_enrichment(
                bubble_id=rec.id,
                jpeg_bytes=bubble.ephemeral_crop_jpeg,
                quote=rec.quote,
                origin=rec.origin,
                window_title=rec.window_title,
                need_speaker=True,
                need_caption=False,
            )

    def _run_bubble_followup(self, bubble: FloatingBubble, question: str) -> None:
        self._set_busy(+1, "追问思考中...")
        images = [a.pil_image for a in bubble.attachments if a.kind == "image" and a.pil_image is not None]

        def _worker():
            try:
                ans = self.engine.followup_bubble(
                    quote=bubble.quote,
                    prior_reply=bubble.body_text,
                    followup_question=question,
                    images=images,
                )
            except Exception as e:
                ans = f"追问失败：{e}"
            if not ans or not ans.strip():
                ans = "追问未返回内容，请重试一次。"
            self.followupReplyReady.emit(bubble, question, ans)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_followup_reply_ready(self, bubble: FloatingBubble, question: str, reply: str) -> None:
        self._set_busy(-1)
        if bubble not in self.active_bubbles:
            return
        bubble.append_followup_reply(question, reply)
        if bubble.saved_bubble_id:
            self.store.append_note(bubble.saved_bubble_id, f"问：{question}\n答：{reply}", kind="ai_followup")
            self._notify_web_reindex()
            self.vaultChanged.emit()

    def _notify_web_reindex(self) -> None:
        url = f"{self.web_url}/api/overview?days=1&limit=1"

        def _ping():
            try:
                import urllib.request

                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                opener.open(url, timeout=2).read()
            except Exception:
                pass

        threading.Thread(target=_ping, daemon=True).start()

    def shutdown(self) -> None:
        self._unregister_hotkeys()
        for b in list(self.active_bubbles):
            b.hide()
            b.deleteLater()
        self.active_bubbles.clear()
        self.popover.hide()
        self.tray.hide()
        self.capsule.hide()
        self.engine.stop()
        self.app.quit()


def _install_crash_guard() -> None:
    def _hook(exc_type, exc_value, exc_tb):
        try:
            LOCAL_INDEX_DIR.mkdir(parents=True, exist_ok=True)
            log_p = LOCAL_INDEX_DIR / "crash.log"
            ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            tb_txt = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
            with open(log_p, "a", encoding="utf-8") as f:
                f.write(f"\n[{ts}] UNHANDLED EXCEPTION:\n{tb_txt}\n")
        except Exception:
            pass

    sys.excepthook = _hook


def _start_embedded_web_server() -> None:
    cfg = load_settings()
    host = str(cfg.get("web_host") or "127.0.0.1")
    port = int(cfg.get("web_port") or 8766)

    def _serve():
        import uvicorn

        uvicorn.run("web_app:app", host=host, port=port, log_level="warning")

    threading.Thread(target=_serve, daemon=True, name="EmbeddedWebServer").start()


def main() -> int:
    parser = argparse.ArgumentParser(description="BubbleNote — Bubble-Native Personal Notebook")
    parser.add_argument("--with-web", action="store_true", help="Also start local Web UI in-process")
    args = parser.parse_args()

    _install_crash_guard()
    if args.with_web:
        _start_embedded_web_server()

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    _ctrl = BubbleNoteController(app)
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
