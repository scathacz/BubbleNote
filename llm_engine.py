import base64
import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
import winreg
from typing import Callable, Dict, List, Optional, Tuple

from PIL import Image

from config import APP_DIR, LOCAL_INDEX_DIR, load_settings
from context_capture import encode_pil_to_jpeg
from vault_store import BubbleRecord


def _log_runtime(msg: str) -> None:
    try:
        LOCAL_INDEX_DIR.mkdir(parents=True, exist_ok=True)
        log_path = LOCAL_INDEX_DIR / "runtime.log"
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] {msg}\n")
    except Exception:
        pass


def detect_windows_system_proxy() -> Optional[str]:
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        ) as key:
            enable, _ = winreg.QueryValueEx(key, "ProxyEnable")
            if int(enable) == 1:
                server, _ = winreg.QueryValueEx(key, "ProxyServer")
                server = str(server).strip()
                if server:
                    if "=" in server:
                        for part in server.split(";"):
                            if part.startswith("https=") or part.startswith("http="):
                                addr = part.split("=", 1)[1]
                                return addr if "://" in addr else f"http://{addr}"
                    return server if "://" in server else f"http://{server}"
    except Exception:
        pass
    return None


def sanitize_no_emoji(text: str) -> str:
    if not text:
        return ""
    return re.sub(
        r"[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF]",
        "",
        text,
    ).strip()


def extract_json_object(text: str) -> Optional[dict]:
    if not text:
        return None
    cleaned = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, flags=re.DOTALL)
    if fence:
        cleaned = fence.group(1)
    else:
        s = cleaned.find("{")
        e = cleaned.rfind("}")
        if s != -1 and e != -1 and e > s:
            cleaned = cleaned[s : e + 1]
    try:
        return json.loads(cleaned)
    except Exception:
        return None


class BubbleLlmEngine:
    """
    Pluggable BYOK LLM Engine (zero hardcoded secrets):
    - Provider 1 (default): `openai_compatible` — works with OpenAI, Gemini OpenAI endpoint,
      DeepSeek, OpenRouter, Ollama, vLLM, or any standard `/v1/chat/completions` API.
    - Provider 2 (optional): `acp_cli` — generic JSON-RPC stdio ACP CLI bridge configured via
      `settings.json` / `.env`.
    - Graceful offline fallback: if no API key is configured, capture/search/Web UI keep working
      100% locally and AI calls return a clear configuration hint.
    """

    def __init__(self, on_status: Optional[Callable[[str], None]] = None):
        self.on_status = on_status
        self.cfg = load_settings()

        # Optional ACP CLI state
        self._proc: Optional[subprocess.Popen] = None
        self._req_id = 0
        self._io_lock = threading.Lock()
        self._main_lock = threading.Lock()
        self._fast_lock = threading.Lock()
        self._start_lock = threading.Lock()
        self._pending: Dict[int, queue.Queue] = {}
        self._chunk_callbacks: Dict[str, Callable[[str], None]] = {}
        self._main_sid: Optional[str] = None
        self._main_turns = 0
        self._fast_sid: Optional[str] = None
        self._fast_turns = 0
        self._started = False

    def _emit_status(self, msg: str) -> None:
        if self.on_status:
            self.on_status(msg)

    def reload_config(self) -> None:
        self.cfg = load_settings()

    def is_configured(self) -> bool:
        self.reload_config()
        provider = str(self.cfg.get("llm_provider") or "openai_compatible").lower()
        if provider == "acp_cli":
            exe = str(self.cfg.get("acp_executable") or "").strip()
            return bool(exe and (os.path.exists(exe) or shutil.which(exe)))
        return bool(str(self.cfg.get("api_key") or "").strip())

    def start(self) -> None:
        self.reload_config()
        provider = str(self.cfg.get("llm_provider") or "openai_compatible").lower()
        if provider == "acp_cli":
            self._start_acp()
        else:
            if self.is_configured():
                self._emit_status("待命")
            else:
                self._emit_status("离线笔记模式")

    def stop(self) -> None:
        self._started = False
        proc = self._proc
        self._proc = None
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    # ==================== Provider 1: OpenAI-Compatible HTTP ====================

    def _call_openai_compatible(
        self,
        model: str,
        prompt_text: str,
        jpeg_list: List[bytes],
        timeout: float = 120.0,
    ) -> str:
        api_key = str(self.cfg.get("api_key") or "").strip()
        if not api_key:
            return (
                "尚未配置 LLM API Key（当前为纯离线笔记模式，记笔记与本地向量搜索完全可用）。\n"
                "如需启用 AI 解读与问记忆，请复制 `.env.example` 为 `.env` 并填入 `BUBBLENOTE_API_KEY` 与 `BUBBLENOTE_BASE_URL`。"
            )
        base_url = str(self.cfg.get("base_url") or "https://api.openai.com/v1").rstrip("/")
        endpoint = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"

        content: List[dict] = []
        for jpg in jpeg_list:
            b64 = base64.b64encode(jpg).decode("ascii")
            content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
        content.append({"type": "text", "text": prompt_text})

        payload = {
            "model": model,
            "messages": [{"role": "user", "content": content if jpeg_list else prompt_text}],
            "temperature": 0.35,
        }
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            endpoint,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )

        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = json.loads(resp.read().decode("utf-8"))
            choices = raw.get("choices") or []
            if not choices:
                return "模型返回了空候选列表，请检查模型名称配置。"
            msg = choices[0].get("message") or {}
            txt = msg.get("content") or ""
            if isinstance(txt, list):
                txt = "".join(str(p.get("text") or "") for p in txt if isinstance(p, dict))
            out = sanitize_no_emoji(str(txt)).strip()
            _log_runtime(f"openai_compatible model={model} elapsed={time.time()-t0:.1f}s len={len(out)}")
            return out
        except urllib.error.HTTPError as e:
            err_body = ""
            try:
                err_body = e.read().decode("utf-8", errors="ignore")[:240]
            except Exception:
                pass
            _log_runtime(f"HTTP error {e.code}: {err_body}")
            return f"API 请求失败 (HTTP {e.code})：{err_body or e.reason}"
        except Exception as e:
            _log_runtime(f"Request error: {e}")
            return f"API 请求异常：{e}"

    # ==================== Provider 2: Optional Generic ACP CLI ====================

    def _start_acp(self) -> None:
        with self._start_lock:
            if self._started and self._proc and self._proc.poll() is None:
                return
            exe_cfg = str(self.cfg.get("acp_executable") or "").strip()
            exe = shutil.which(exe_cfg) or exe_cfg
            if not exe:
                raise RuntimeError("未在 settings.json 或 .env 中配置 acp_executable")

            env = os.environ.copy()
            if not env.get("HTTPS_PROXY") and not env.get("https_proxy"):
                proxy = detect_windows_system_proxy()
                if proxy:
                    env["HTTPS_PROXY"] = proxy
                    env["HTTP_PROXY"] = proxy

            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            self._emit_status("引擎预热中...")
            self._proc = subprocess.Popen(
                [exe, "acp", "--include-default-customizations=false"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                bufsize=1,
                env=env,
                creationflags=creationflags,
            )
            threading.Thread(target=self._stdout_loop, daemon=True).start()
            init_res = self._rpc("initialize", {"protocolVersion": 1, "clientCapabilities": {}}, timeout=25.0)
            if not init_res or "result" not in init_res:
                raise RuntimeError(f"ACP 初始化失败: {init_res}")
            self._main_sid = self._create_acp_session(
                str(self.cfg.get("main_model") or ""),
                str(self.cfg.get("acp_main_thought") or "high"),
            )
            self._main_turns = 0
            self._fast_sid = None
            self._fast_turns = 0
            self._started = True
            self._emit_status("待命")

    def _stdout_loop(self) -> None:
        proc = self._proc
        if not proc or not proc.stdout:
            return
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception:
                continue
            if "id" in msg and "method" in msg and msg["id"] not in self._pending:
                self._reply_server_request(msg)
            elif "id" in msg and msg["id"] in self._pending:
                self._pending[msg["id"]].put(msg)
            elif msg.get("method") == "session/update":
                params = msg.get("params", {})
                sid = params.get("sessionId", "")
                update = params.get("update", {})
                if update.get("sessionUpdate") == "agent_message_chunk":
                    content = update.get("content", {})
                    if content.get("type") == "text" and content.get("text"):
                        cb = self._chunk_callbacks.get(sid)
                        if cb:
                            cb(sanitize_no_emoji(content["text"]))

    def _reply_server_request(self, req: dict) -> None:
        req_id = req.get("id")
        method = str(req.get("method") or "")
        try:
            if method == "session/request_permission":
                resp = {"jsonrpc": "2.0", "id": req_id, "result": {"outcome": {"outcome": "cancelled"}}}
            else:
                resp = {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "Unsupported"}}
            with self._io_lock:
                if self._proc and self._proc.stdin:
                    self._proc.stdin.write(json.dumps(resp) + "\n")
                    self._proc.stdin.flush()
        except Exception:
            pass

    def _rpc(self, method: str, params: dict, timeout: float = 120.0) -> Optional[dict]:
        if not self._proc or self._proc.poll() is not None:
            raise RuntimeError("ACP 进程未运行")
        q: queue.Queue = queue.Queue()
        with self._io_lock:
            self._req_id += 1
            req_id = self._req_id
            self._pending[req_id] = q
            payload = json.dumps({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
            assert self._proc.stdin is not None
            self._proc.stdin.write(payload + "\n")
            self._proc.stdin.flush()
        try:
            return q.get(timeout=timeout)
        except queue.Empty:
            return None
        finally:
            self._pending.pop(req_id, None)

    def _create_acp_session(self, model: str, thought_level: str) -> str:
        res = self._rpc("session/new", {"cwd": str(APP_DIR), "mcpServers": []}, timeout=25.0)
        if not res or "result" not in res:
            raise RuntimeError(f"创建 ACP 会话失败: {res}")
        sid = res["result"]["sessionId"]
        if model:
            self._rpc("session/set_config_option", {"sessionId": sid, "configId": "model", "value": model}, timeout=10.0)
        if thought_level:
            self._rpc(
                "session/set_config_option",
                {"sessionId": sid, "configId": "thought_level", "value": thought_level},
                timeout=10.0,
            )
        return sid

    def _call_acp(self, session_kind: str, prompt_text: str, jpeg_list: List[bytes], timeout: float = 180.0) -> str:
        self._start_acp()
        lock = self._main_lock if session_kind == "main" else self._fast_lock
        with lock:
            if session_kind == "main":
                if not self._main_sid or self._main_turns >= 8:
                    self._main_sid = self._create_acp_session(
                        str(self.cfg.get("main_model") or ""),
                        str(self.cfg.get("acp_main_thought") or "high"),
                    )
                    self._main_turns = 0
                sid = self._main_sid
            else:
                if not self._fast_sid or self._fast_turns >= 12:
                    self._fast_sid = self._create_acp_session(
                        str(self.cfg.get("fast_model") or ""),
                        str(self.cfg.get("acp_fast_thought") or "low"),
                    )
                    self._fast_turns = 0
                sid = self._fast_sid

            blocks: List[dict] = [
                {"type": "image", "data": base64.b64encode(j).decode("ascii"), "mimeType": "image/jpeg"}
                for j in jpeg_list
            ]
            blocks.append({"type": "text", "text": prompt_text})

            chunks: List[str] = []
            self._chunk_callbacks[sid] = lambda d: chunks.append(d)
            try:
                rpc_res = self._rpc("session/prompt", {"sessionId": sid, "prompt": blocks}, timeout=timeout)
                if session_kind == "main":
                    self._main_turns += 1
                else:
                    self._fast_turns += 1
            finally:
                self._chunk_callbacks.pop(sid, None)
            out = sanitize_no_emoji("".join(chunks)).strip()
            if not out and rpc_res is None:
                return f"请求超时（{int(timeout)}s 未返回完整文本），请重试。"
            return out

    def _dispatch(self, tier: str, prompt_text: str, jpeg_list: Optional[List[bytes]] = None, timeout: float = 150.0) -> str:
        self.reload_config()
        provider = str(self.cfg.get("llm_provider") or "openai_compatible").lower()
        imgs = jpeg_list or []
        if provider == "acp_cli":
            return self._call_acp(tier, prompt_text, imgs, timeout=timeout)
        model = str(self.cfg.get("main_model" if tier == "main" else "fast_model") or "gpt-4o-mini")
        return self._call_openai_compatible(model, prompt_text, imgs, timeout=timeout)

    # ==================== High-Level Capabilities ====================

    def ask_selection(
        self,
        quote: str,
        user_prompt: str,
        images: List[Image.Image],
        origin: str = "",
        speaker: str = "",
        window_title: str = "",
        url: str = "",
    ) -> str:
        jpegs = [encode_pil_to_jpeg(im, max_edge=1280, quality=86) for im in images[:4]]
        src_line = f"{origin} · {speaker}" if (origin and speaker) else (origin or speaker or window_title or "桌面")
        parts = [
            "你是用户的桌面研究与阅读搭档。规则：直接说人话、讲透本质机制或关键判断，严禁复述原句充字数，严禁使用任何 Emoji 或图形表情符号，严禁调用外部工具，直接纯文本回答；篇幅克制紧凑（一般 80~260 字，有复杂推导时可适当展开，善用 **加粗** 和 `行内代码` 突出关键项）。",
            f"上下文来源：{src_line}" + (f"（{url}）" if url else ""),
        ]
        if quote.strip():
            parts.append(f"用户选中的内容：\n\"\"\"\n{quote.strip()}\n\"\"\"")
        if jpegs:
            parts.append(f"用户附带了 {len(jpegs)} 张局部截图/图片，请结合图片内容分析。")
        if user_prompt.strip():
            parts.append(f"用户想说 / 提问：{user_prompt.strip()}")
        else:
            parts.append("用户未输入额外问题：请直接对选中的文字或图片给出精准、有信息增量的解释、底层机制拆解或可操作观察点。")
        return self._dispatch("main", "\n\n".join(parts), jpegs, timeout=180.0)

    def followup_bubble(
        self,
        quote: str,
        prior_reply: str,
        followup_question: str,
        images: Optional[List[Image.Image]] = None,
    ) -> str:
        jpegs = [encode_pil_to_jpeg(im, max_edge=1200, quality=84) for im in (images or [])[:2]]
        txt = (
            "以下是用户桌面上已有的一颗气泡记录，现在用户顺着它追问了一句。请直击追问回答，简洁清晰，严禁使用 Emoji。\n\n"
            f"原摘录：{quote or '（无）'}\n\n"
            f"此前气泡内容：\n{prior_reply}\n\n"
            f"用户追问：{followup_question.strip()}"
        )
        return self._dispatch("main", txt, jpegs, timeout=120.0)

    def synthesize_bubbles(self, bubbles: List[BubbleRecord], instruction: str = "") -> Tuple[str, str]:
        items_txt: List[str] = []
        for b in bubbles[:30]:
            ap_str = ("\n  续记：" + " | ".join(a.get("text", "") for a in b.appends)) if b.appends else ""
            items_txt.append(
                f"[{b.id}] ({b.short_time()} · {b.display_source()} · 标签:{','.join(b.tags) or '无'})\n"
                f"  摘录：{b.quote or '无'}\n"
                f"  内容：{b.body or b.auto_summary()}{ap_str}"
            )
        extra = f"\n用户的额外整合要求：{instruction.strip()}" if instruction.strip() else ""
        prompt = (
            "请将下面这些零散的个人笔记气泡，串烧整合成一份高密度、结构清晰的专题总结（严禁使用 Emoji）。\n"
            "要求：\n"
            "1. 第一行单独输出简短标题，格式：`标题：xxx`；\n"
            "2. 按逻辑脉络提炼核心共识、分歧/风险点与后续观察锚；\n"
            "3. 关键论点末尾用 `[#气泡ID]` 标注出处，只基于给定笔记整合。\n"
            f"{extra}\n\n【待整合的气泡列表】\n" + "\n\n".join(items_txt)
        )
        raw = self._dispatch("main", prompt, [], timeout=150.0)
        title = "专题串烧"
        body = raw
        lines = raw.splitlines()
        if lines and lines[0].startswith(("标题：", "标题:")):
            title = lines[0].split("：", 1)[-1].split(":", 1)[-1].strip() or title
            body = "\n".join(lines[1:]).strip()
        return title, body

    def answer_vault_question(
        self,
        question: str,
        candidates: List[BubbleRecord],
        sweep_mode: bool = False,
    ) -> Tuple[str, List[str]]:
        if not candidates:
            return "在当前 BubbleVault 笔记库里没有检索到与该问题相关的记录。", []
        if not self.is_configured():
            # 无 API Key 时仍用本地向量 + FTS5 召回原卡片列表，直接友好展示！
            return (
                f"当前处于离线模式（未配置 API Key），已通过本地语义向量与全文索引为你召回最相关的 {len(candidates)} 条记录；配置 API Key 后可自动生成归纳总结。",
                [b.id for b in candidates[:12]],
            )

        ctx_lines: List[str] = []
        max_ctx = 65 if sweep_mode else 18
        for b in candidates[:max_ctx]:
            ap = (" | 续记：" + "; ".join(a.get("text", "") for a in b.appends)) if b.appends else ""
            att = (
                " | 附件：" + ", ".join(f"{a.get('name', '')}({a.get('caption', '')})" for a in b.attachments)
                if b.attachments
                else ""
            )
            body_cap = 360 if sweep_mode else 900
            ctx_lines.append(
                f"ID: {b.id}\n"
                f"时间与来源: {b.created_at[:16]} · {b.display_source()} · 标签: {', '.join(b.tags) or '无'}\n"
                f"原文摘录: {(b.quote or '无')[:260]}\n"
                f"正文/解读: {(b.body or '无')[:body_cap]}{ap}{att}"
            )

        mode_clause = (
            "本次属于【广域拉全/汇总查询】：严格甄别剔除无关噪音，绝不漏掉未打标签但内容明显相关的笔记；按时间倒序或子主题列出全部命中观点，每条末尾标 `[#气泡ID]`，并将全部命中 ID 放入 `matched_ids`。"
            if sweep_mode
            else "本次属于【精准回忆】：清晰还原用户当年存的方案/观点核心内容，句末标 `[#气泡ID]`，并将命中 ID 放入 `matched_ids`。"
        )
        prompt = (
            "你是用户的个人知识库（BubbleVault）检索助手。\n"
            "严格规则：\n"
            "1. 只能依据下方【候选历史气泡】作答，绝不能拿通用常识冒充用户存过的笔记！\n"
            f"2. {mode_clause}\n"
            "3. 若都无关，明确说明“笔记库中未找到相关记录”，matched_ids 返回空数组。\n"
            "4. 严禁使用任何 Emoji。\n"
            '5. 只输出合法 JSON：{"answer": "...", "matched_ids": ["b_xxx"]}\n\n'
            f"【用户提问】：{question.strip()}\n\n"
            "【候选历史气泡】：\n" + "\n---\n".join(ctx_lines)
        )
        raw = self._dispatch("main", prompt, [], timeout=150.0)
        parsed = extract_json_object(raw)
        valid_ids = {b.id for b in candidates}
        if parsed and isinstance(parsed.get("answer"), str):
            ans = sanitize_no_emoji(parsed["answer"])
            mids = [str(x) for x in (parsed.get("matched_ids") or []) if str(x) in valid_ids]
            return ans, mids
        found_ids = [m for m in re.findall(r"#?(b_[A-Za-z0-9_]+)", raw) if m in valid_ids]
        return raw, list(dict.fromkeys(found_ids))

    def identify_speaker_and_caption(
        self,
        jpeg_bytes: Optional[bytes],
        quote: str = "",
        origin: str = "",
        window_title: str = "",
        need_speaker: bool = True,
        need_caption: bool = False,
    ) -> dict:
        if not jpeg_bytes or not self.is_configured():
            return {"platform": "", "speaker": "", "caption": ""}
        tasks: List[str] = []
        if need_speaker:
            tasks.append(
                "- platform: 画面所属平台简名（如 X / Reddit / 雪球 / 知乎 / 微信 / 飞书 / 公众号，无法判断留空）\n"
                "- speaker: 图中对应发言人昵称或账号 ID（头像旁名字、楼层作者、@handle；看不清必须返回空字符串 \"\"，严禁猜测！）"
            )
        if need_caption:
            tasks.append("- caption: 用 15~35 字概括这张图片的核心主题/图表内容/关键词（用于日后检索，严禁 Emoji）")
        prompt = (
            "请快速查看这张局部截图，只输出极简 JSON：\n"
            + "\n".join(tasks)
            + f"\n当前线索：窗口=`{window_title}`，来源=`{origin}`，摘录=`{quote[:120]}`\n"
            '输出格式：{"platform": "", "speaker": "", "caption": ""}'
        )
        raw = self._dispatch("fast", prompt, [jpeg_bytes], timeout=35.0)
        parsed = extract_json_object(raw) or {}
        return {
            "platform": sanitize_no_emoji(str(parsed.get("platform") or "")).strip()[:24],
            "speaker": sanitize_no_emoji(str(parsed.get("speaker") or "")).strip()[:32],
            "caption": sanitize_no_emoji(str(parsed.get("caption") or "")).strip()[:80],
        }

    def plan_vault_search(self, question: str, catalog_lines: List[str], today_str: str = "") -> dict:
        if not self.is_configured():
            return {
                "intent": "lookup",
                "keywords": [question.strip()],
                "semantic_query": question.strip(),
                "filters": {"speaker": "", "origin": "", "date_from": "", "date_to": "", "tag": ""},
                "candidate_ids": [],
            }
        catalog_block = "\n".join(catalog_lines[:300]) if catalog_lines else "（当前目录为空）"
        date_hint = f"今天日期：{today_str}\n" if today_str else ""
        prompt = (
            "用户正在搜索自己的个人笔记库。请完成查询规划并只输出一个合法 JSON 对象：\n"
            "1. intent: 找某一条具体方案填 \"lookup\"；拉出/汇总“所有/全部/最近某主题或某人观点”填 \"sweep\"。\n"
            "2. keywords: 扩展 8~14 个中英文同义/子概念检索词。\n"
            "3. semantic_query: 浓缩为一句高密度语义检索句（供本地向量模型匹配）。\n"
            "4. filters: {\"speaker\":\"\",\"origin\":\"\",\"date_from\":\"\",\"date_to\":\"\",\"tag\":\"\"}。"
            "提到“最近/近期”默认往前 30 天（YYYY-MM-DD）；严禁把宽泛主题词写死进 filters.tag（仅用户明确写 `#xxx` 时才填 tag）。\n"
            "5. candidate_ids: 若下方近期精简目录里有明显相关气泡 ID，顺手列出。\n"
            '输出格式：{"intent": "lookup", "keywords": [], "semantic_query": "", "filters": {"speaker":"","origin":"","date_from":"","date_to":"","tag":""}, "candidate_ids": []}\n\n'
            f"{date_hint}【用户提问】：{question.strip()}\n\n【近期精简目录】：\n{catalog_block}"
        )
        raw = self._dispatch("fast", prompt, [], timeout=40.0)
        parsed = extract_json_object(raw) or {}
        intent = "sweep" if str(parsed.get("intent") or "").strip().lower() == "sweep" else "lookup"
        kws = [sanitize_no_emoji(str(x)).strip() for x in (parsed.get("keywords") or []) if str(x).strip()]
        sem_q = sanitize_no_emoji(str(parsed.get("semantic_query") or question)).strip() or question.strip()
        raw_f = parsed.get("filters") if isinstance(parsed.get("filters"), dict) else {}
        filters = {
            k: sanitize_no_emoji(str(raw_f.get(k) or "")).strip()
            for k in ("speaker", "origin", "date_from", "date_to", "tag")
        }
        cids = [str(x).strip() for x in (parsed.get("candidate_ids") or []) if str(x).strip()]
        return {
            "intent": intent,
            "keywords": kws[:16],
            "semantic_query": sem_q,
            "filters": filters,
            "candidate_ids": cids[:25],
        }
