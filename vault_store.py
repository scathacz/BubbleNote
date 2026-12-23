import datetime
import hashlib
import json
import os
import re
import shutil
import sqlite3
import threading
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from PIL import Image

from config import EMBED_DIM, IMAGE_EXTENSIONS, LOCAL_INDEX_DIR, MAX_COPY_FILE_BYTES


KIND_META = {
    "thought": {"label": "想法批注", "color": "#2563EB"},
    "ai": {"label": "AI 解读", "color": "#D97706"},
    "clip": {"label": "摘录与图", "color": "#0D9488"},
    "synth": {"label": "串烧专题", "color": "#7C3AED"},
}

SPACE_META = {
    "idea": {"label": "灵感", "color": "#65A30D"},
    "intel": {"label": "情报", "color": "#D97706"},
    "daily": {"label": "日常", "color": "#0D9488"},
}


@dataclass
class BubbleRecord:
    id: str
    created_at: str
    updated_at: str
    kind: str = "thought"  # thought | ai | clip | synth
    space: str = "intel"  # idea (灵感) | intel (情报) | daily (日常: 待办/日记/备忘合一)
    done: bool = False    # 日常待办勾选完成状态
    starred: bool = False
    quote: str = ""
    body: str = ""
    summary: str = ""
    origin: str = "手动笔记"
    speaker: str = ""
    url: str = ""
    window_title: str = ""
    tags: List[str] = field(default_factory=list)
    attachments: List[Dict[str, Any]] = field(default_factory=list)
    appends: List[Dict[str, str]] = field(default_factory=list)
    source_bubble_ids: List[str] = field(default_factory=list)
    synthesis_md_rel: str = ""
    deleted_at: Optional[str] = None

    @classmethod
    def from_dict(cls, data: dict) -> "BubbleRecord":
        valid = {k: data.get(k) for k in cls.__dataclass_fields__.keys() if k in data}
        rec = cls(**valid)
        if rec.space not in SPACE_META:
            rec.space = infer_space_for_legacy(rec)
        return rec

    def to_dict(self) -> dict:
        return asdict(self)

    def display_source(self) -> str:
        origin = (self.origin or "").strip()
        speaker = (self.speaker or "").strip()
        if origin and speaker:
            if speaker.lower() in origin.lower():
                return origin
            return f"{origin} · {speaker}"
        return speaker or origin or "手动笔记"

    def short_time(self) -> str:
        try:
            dt = datetime.datetime.fromisoformat(self.created_at)
            today = datetime.date.today()
            if dt.date() == today:
                return dt.strftime("%H:%M")
            if dt.date() == today - datetime.timedelta(days=1):
                return "昨天 " + dt.strftime("%H:%M")
            if dt.year == today.year:
                return dt.strftime("%m-%d %H:%M")
            return dt.strftime("%Y-%m-%d")
        except Exception:
            return self.created_at[:16]

    def month_key(self) -> Tuple[str, str]:
        try:
            dt = datetime.datetime.fromisoformat(self.created_at)
            return dt.strftime("%Y"), dt.strftime("%Y-%m")
        except Exception:
            now = datetime.datetime.now()
            return now.strftime("%Y"), now.strftime("%Y-%m")

    def date_key(self) -> Tuple[str, str]:
        try:
            dt = datetime.datetime.fromisoformat(self.created_at)
            return dt.strftime("%Y"), dt.strftime("%Y-%m-%d")
        except Exception:
            now = datetime.datetime.now()
            return now.strftime("%Y"), now.strftime("%Y-%m-%d")

    def full_searchable_text(self) -> str:
        parts = [
            self.origin,
            self.speaker,
            self.window_title,
            self.url,
            " ".join(self.tags),
            self.summary,
            self.quote,
            self.body,
        ]
        for att in self.attachments:
            parts.append(str(att.get("name") or ""))
            parts.append(str(att.get("caption") or ""))
        for ap in self.appends:
            parts.append(str(ap.get("text") or ""))
        return "\n".join(p for p in parts if p)

    def embedding_text(self) -> str:
        """构造高信噪比的语义向量输入文本（去掉无关 URL 噪点，突出核心语义、人名、标签与续记）。"""
        parts: List[str] = []
        src = self.display_source()
        if src:
            parts.append(f"来源:{src}")
        if self.tags:
            parts.append("标签:" + " ".join(self.tags))
        if self.summary:
            parts.append(self.summary)
        if self.quote:
            parts.append(self.quote)
        if self.body:
            parts.append(self.body)
        for att in self.attachments:
            cap = str(att.get("caption") or "").strip()
            name = str(att.get("name") or "").strip()
            if cap:
                parts.append(f"图片内容:{cap}")
            elif name and att.get("type") == "file":
                parts.append(f"文件:{name}")
        for ap in self.appends:
            t = str(ap.get("text") or "").strip()
            if t:
                parts.append(f"续记:{t}")
        return "\n".join(parts).strip()[:1200]

    def embedding_text_hash(self) -> str:
        return hashlib.sha1(self.embedding_text().encode("utf-8")).hexdigest()[:16]

    def auto_summary(self) -> str:
        if self.summary and self.summary.strip():
            return self.summary.strip()[:80]
        base = (self.body or self.quote or "").replace("\n", " ").strip()
        if not base and self.attachments:
            names = [str(a.get("caption") or a.get("name") or "附件") for a in self.attachments[:2]]
            base = "附件：" + ", ".join(names)
        base = re.sub(r"\s+", " ", base)
        return base[:56] + ("..." if len(base) > 56 else "")


def infer_space_for_legacy(rec: "BubbleRecord") -> str:
    og = (rec.origin or "").strip()
    tags = set(rec.tags or [])
    if "随想" in og or "Thought" in tags or og == "我的灵感":
        return "idea"
    if "交易跟踪" in og or "交易计划" in og or "日常" in og or "待办" in og or "日记" in og or "备忘" in og:
        return "daily"
    if not rec.speaker and not rec.quote and og in ("手动笔记", "桌面"):
        return "idea"
    return "intel"


def now_iso() -> str:
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def new_bubble_id() -> str:
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"b_{ts}_{uuid.uuid4().hex[:4]}"


def parse_inline_tags_and_speaker(text: str) -> Tuple[str, List[str], str]:
    if not text:
        return "", [], ""

    tags: List[str] = []
    for m in re.finditer(r"(?:^|\s)#([^\s#@]{1,20})", text):
        t = m.group(1).strip()
        if t and t not in tags:
            tags.append(t)

    speaker = ""
    m_sp = re.match(r"^\s*@([^\s@#]{1,24})(?:\s+|$)", text)
    if m_sp:
        speaker = m_sp.group(1).strip()
        text = text[m_sp.end() :]

    cleaned = re.sub(r"(?:^|\s)#([^\s#@]{1,20})", " ", text)
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = "\n".join(line.strip() for line in cleaned.splitlines()).strip()
    return cleaned, tags, speaker


def build_fts_tokens(text: str) -> str:
    if not text:
        return ""
    tokens: List[str] = []
    for m in re.finditer(r"[A-Za-z0-9_.-]+|[\u4e00-\u9fff]+", text):
        seg = m.group(0)
        if re.match(r"^[A-Za-z0-9_.-]+$", seg):
            low = seg.lower()
            tokens.append(low)
            if "_" in low or "-" in low or "." in low:
                for sub in re.split(r"[_.-]+", low):
                    if sub:
                        tokens.append(sub)
        else:
            n = len(seg)
            if n == 1:
                tokens.append(seg)
            else:
                for i in range(n - 1):
                    tokens.append(seg[i : i + 2])
                if n >= 3:
                    for i in range(n - 2):
                        tokens.append(seg[i : i + 3])
    return " ".join(tokens)


class BubbleVaultStore:
    """
    专业版双轨永久知识库（面向 1 万 ~ 20 万条长期日用）：
    - 云同步真源层（~/BubbleVault）：仅存冲突友好的开放明文 jsonl + assets + syntheses + mirror_md
    - 本机高速索引层（.cache/vault_<hash>.db）：完全脱离同步盘，零 WAL 锁冲突！
      内含 SQLite FTS5 中文全文索引 + 512 维 float16 语义向量矩阵（5 万条全库精确余弦检索 < 8ms）
    """

    def __init__(self, vault_dir: Path, index_db_path: Optional[Path] = None):
        self.vault_dir = Path(vault_dir).resolve()
        self.bubbles_dir = self.vault_dir / "bubbles"
        self.assets_dir = self.vault_dir / "assets"
        self.syntheses_dir = self.vault_dir / "syntheses"
        self.mirror_md_dir = self.vault_dir / "mirror_md"

        if index_db_path is not None:
            self.db_path = Path(index_db_path)
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        else:
            LOCAL_INDEX_DIR.mkdir(parents=True, exist_ok=True)
            vhash = hashlib.sha1(str(self.vault_dir).lower().encode("utf-8")).hexdigest()[:12]
            self.db_path = LOCAL_INDEX_DIR / f"vault_{vhash}.db"

        self._lock = threading.RLock()

        # 内存归一化向量矩阵缓存（惰性加载 + 单条增量更新，5 万条仅占 ~50-100MB，查询 < 8ms）
        self._vec_loaded = False
        self._vec_ids: List[str] = []
        self._vec_id_to_row: Dict[str, int] = {}
        self._vec_mat: Optional[np.ndarray] = None  # shape (N, EMBED_DIM), float32 normalized

        for d in (self.bubbles_dir, self.assets_dir, self.syntheses_dir, self.mirror_md_dir):
            d.mkdir(parents=True, exist_ok=True)

        self._init_db()
        self.sync_incremental_from_jsonl()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 15000")
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS bubbles_meta (
                    id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    space TEXT NOT NULL DEFAULT 'intel',
                    done INTEGER NOT NULL DEFAULT 0,
                    starred INTEGER NOT NULL DEFAULT 0,
                    origin TEXT NOT NULL DEFAULT '',
                    speaker TEXT NOT NULL DEFAULT '',
                    url TEXT NOT NULL DEFAULT '',
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    summary TEXT NOT NULL DEFAULT '',
                    deleted_at TEXT,
                    month_file TEXT NOT NULL,
                    raw_json TEXT NOT NULL
                )
                """
            )
            # 兼容已有旧表平滑加列
            existing_cols = {r[1] for r in conn.execute("PRAGMA table_info(bubbles_meta)").fetchall()}
            if "space" not in existing_cols:
                conn.execute("ALTER TABLE bubbles_meta ADD COLUMN space TEXT NOT NULL DEFAULT 'intel'")
            if "done" not in existing_cols:
                conn.execute("ALTER TABLE bubbles_meta ADD COLUMN done INTEGER NOT NULL DEFAULT 0")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_meta_created ON bubbles_meta(created_at DESC)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_meta_deleted ON bubbles_meta(deleted_at)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_meta_speaker ON bubbles_meta(speaker)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_meta_origin ON bubbles_meta(origin)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_meta_space ON bubbles_meta(space)")
            conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS bubbles_fts USING fts5(
                    id UNINDEXED,
                    tokens
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS bubbles_vec (
                    id TEXT PRIMARY KEY,
                    text_hash TEXT NOT NULL,
                    dim INTEGER NOT NULL,
                    vec BLOB NOT NULL
                )
                """
            )

    def _month_jsonl_path(self, year: str, ym: str) -> Path:
        p = self.bubbles_dir / year / f"{ym}.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def sync_incremental_from_jsonl(self) -> int:
        """
        增量同步Vault jsonl 真源 -> 本机索引库：
        其他设备经云盘同步进来的新气泡/更新气泡会在启动时自动纳入本地索引，且不丢弃已有未变更向量。
        """
        with self._lock:
            with self._connect() as conn:
                existing = {
                    r["id"]: r["updated_at"]
                    for r in conn.execute("SELECT id, updated_at FROM bubbles_meta").fetchall()
                }
                updated_cnt = 0
                for jf in sorted(self.bubbles_dir.rglob("*.jsonl")):
                    rel = str(jf.relative_to(self.vault_dir)).replace("\\", "/")
                    try:
                        lines = jf.read_text(encoding="utf-8").splitlines()
                    except Exception:
                        continue
                    for line in lines:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            rec = BubbleRecord.from_dict(json.loads(line))
                        except Exception:
                            continue
                        if existing.get(rec.id) != rec.updated_at:
                            self._upsert_db_row(conn, rec, rel)
                            updated_cnt += 1
                return updated_cnt

    def rebuild_index(self, clear_vectors: bool = False) -> int:
        """从全部永久 jsonl 真源全量重建本地 FTS5 索引（可选清空重算向量）。"""
        with self._lock:
            records: List[Tuple[str, BubbleRecord]] = []
            for jf in sorted(self.bubbles_dir.rglob("*.jsonl")):
                rel = str(jf.relative_to(self.vault_dir)).replace("\\", "/")
                try:
                    for line in jf.read_text(encoding="utf-8").splitlines():
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            rec = BubbleRecord.from_dict(json.loads(line))
                            records.append((rel, rec))
                        except Exception:
                            continue
                except Exception:
                    continue

            with self._connect() as conn:
                conn.execute("DELETE FROM bubbles_meta")
                conn.execute("DELETE FROM bubbles_fts")
                if clear_vectors:
                    conn.execute("DELETE FROM bubbles_vec")
                    self._invalidate_vec_cache()
                for rel, rec in records:
                    self._upsert_db_row(conn, rec, rel)
            return len(records)

    def _upsert_db_row(self, conn: sqlite3.Connection, rec: BubbleRecord, month_rel: str) -> None:
        if rec.space not in SPACE_META:
            rec.space = infer_space_for_legacy(rec)
        raw = json.dumps(rec.to_dict(), ensure_ascii=False)
        conn.execute(
            """
            INSERT OR REPLACE INTO bubbles_meta
            (id, created_at, updated_at, kind, space, done, starred, origin, speaker, url, tags_json, summary, deleted_at, month_file, raw_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                rec.id,
                rec.created_at,
                rec.updated_at,
                rec.kind,
                rec.space,
                1 if rec.done else 0,
                1 if rec.starred else 0,
                rec.origin,
                rec.speaker,
                rec.url,
                json.dumps(rec.tags, ensure_ascii=False),
                rec.auto_summary(),
                rec.deleted_at,
                month_rel,
                raw,
            ),
        )
        conn.execute("DELETE FROM bubbles_fts WHERE id = ?", (rec.id,))
        if not rec.deleted_at:
            tokens = build_fts_tokens(rec.full_searchable_text())
            conn.execute("INSERT INTO bubbles_fts(id, tokens) VALUES (?, ?)", (rec.id, tokens))
        else:
            conn.execute("DELETE FROM bubbles_vec WHERE id = ?", (rec.id,))
            self._invalidate_vec_cache()

    def _write_month_records(self, jsonl_path: Path, records: List[BubbleRecord]) -> None:
        jsonl_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = jsonl_path.with_suffix(".jsonl.tmp")
        lines = [json.dumps(r.to_dict(), ensure_ascii=False) for r in records]
        tmp.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        os.replace(tmp, jsonl_path)

    def _load_month_records(self, jsonl_path: Path) -> List[BubbleRecord]:
        if not jsonl_path.exists():
            return []
        out: List[BubbleRecord] = []
        for line in jsonl_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(BubbleRecord.from_dict(json.loads(line)))
            except Exception:
                continue
        return out

    def _sync_daily_markdown_mirror(self, year: str, ymd: str) -> None:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT raw_json FROM bubbles_meta
                WHERE deleted_at IS NULL AND created_at LIKE ?
                ORDER BY created_at ASC
                """,
                (f"{ymd}%",),
            ).fetchall()

        md_path = self.mirror_md_dir / year / f"{ymd}.md"
        md_path.parent.mkdir(parents=True, exist_ok=True)

        lines: List[str] = [f"# BubbleVault 日记镜像 ({ymd})", ""]
        for r in rows:
            rec = BubbleRecord.from_dict(json.loads(r["raw_json"]))
            meta = KIND_META.get(rec.kind, KIND_META["thought"])["label"]
            star = " [重点]" if rec.starred else ""
            tags_str = (" " + " ".join(f"#{t}" for t in rec.tags)) if rec.tags else ""
            lines.append(f"## [{rec.short_time()}] {meta}{star} · {rec.display_source()}{tags_str}")
            lines.append(f"- ID: `{rec.id}`")
            if rec.url:
                lines.append(f"- 链接: {rec.url}")
            if rec.quote:
                q_lines = "\n".join(f"> {ln}" for ln in rec.quote.splitlines())
                lines.append("")
                lines.append(q_lines)
            if rec.body:
                lines.append("")
                lines.append(rec.body)
            for att in rec.attachments:
                rel = att.get("rel_path") or att.get("orig_path") or ""
                name = att.get("name") or "附件"
                if att.get("type") == "image" and att.get("rel_path"):
                    lines.append(f"\n![{name}](../../{att['rel_path']})")
                elif rel:
                    lines.append(f"- 附件: `{name}` ({rel})")
            for ap in rec.appends:
                kind_lbl = "AI 追问" if ap.get("kind") == "ai_followup" else "续记"
                lines.append(f"- [{ap.get('ts', '')}] {kind_lbl}: {ap.get('text', '')}")
            lines.append("")
            lines.append("---")
            lines.append("")

        tmp = md_path.with_suffix(".md.tmp")
        tmp.write_text("\n".join(lines), encoding="utf-8")
        os.replace(tmp, md_path)

    # ==================== 语义向量表与内存矩阵引擎 ====================

    def _invalidate_vec_cache(self) -> None:
        self._vec_loaded = False
        self._vec_ids = []
        self._vec_id_to_row = {}
        self._vec_mat = None

    def _ensure_vec_cache_loaded(self) -> None:
        if self._vec_loaded:
            return
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT v.id, v.dim, v.vec
                FROM bubbles_vec v
                INNER JOIN bubbles_meta m ON m.id = v.id
                WHERE m.deleted_at IS NULL
                """
            ).fetchall()
            ids: List[str] = []
            arrs: List[np.ndarray] = []
            for r in rows:
                if int(r["dim"]) != EMBED_DIM:
                    continue
                vec = np.frombuffer(r["vec"], dtype=np.float16).astype(np.float32)
                if vec.shape[0] == EMBED_DIM:
                    ids.append(r["id"])
                    arrs.append(vec)
            self._vec_ids = ids
            self._vec_id_to_row = {bid: i for i, bid in enumerate(ids)}
            self._vec_mat = np.vstack(arrs) if arrs else np.zeros((0, EMBED_DIM), dtype=np.float32)
            self._vec_loaded = True

    def save_vector(self, bubble_id: str, text_hash: str, vec_f16: np.ndarray) -> None:
        arr = np.asarray(vec_f16, dtype=np.float16).reshape(-1)
        if arr.shape[0] != EMBED_DIM:
            return
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO bubbles_vec (id, text_hash, dim, vec) VALUES (?, ?, ?, ?)",
                    (bubble_id, text_hash, EMBED_DIM, arr.tobytes()),
                )
            if self._vec_loaded:
                vec32 = arr.astype(np.float32)
                if bubble_id in self._vec_id_to_row and self._vec_mat is not None:
                    self._vec_mat[self._vec_id_to_row[bubble_id]] = vec32
                else:
                    idx = len(self._vec_ids)
                    self._vec_ids.append(bubble_id)
                    self._vec_id_to_row[bubble_id] = idx
                    if self._vec_mat is None or self._vec_mat.shape[0] == 0:
                        self._vec_mat = vec32.reshape(1, EMBED_DIM)
                    else:
                        self._vec_mat = np.vstack([self._vec_mat, vec32.reshape(1, EMBED_DIM)])

    def has_current_vector(self, bubble_id: str, text_hash: str) -> bool:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT text_hash FROM bubbles_vec WHERE id = ?", (bubble_id,)).fetchone()
            return bool(row and row["text_hash"] == text_hash)

    def vector_coverage(self) -> Tuple[int, int]:
        with self._lock, self._connect() as conn:
            total = int(conn.execute("SELECT COUNT(*) FROM bubbles_meta WHERE deleted_at IS NULL").fetchone()[0])
            vec = int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM bubbles_vec v
                    INNER JOIN bubbles_meta m ON m.id = v.id
                    WHERE m.deleted_at IS NULL
                    """
                ).fetchone()[0]
            )
            return vec, total

    def list_bubbles_needing_vectors(self, limit: int = 2000) -> List[BubbleRecord]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT m.raw_json, v.text_hash AS vec_hash
                FROM bubbles_meta m
                LEFT JOIN bubbles_vec v ON m.id = v.id
                WHERE m.deleted_at IS NULL
                ORDER BY m.created_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        need: List[BubbleRecord] = []
        for r in rows:
            rec = BubbleRecord.from_dict(json.loads(r["raw_json"]))
            if r["vec_hash"] != rec.embedding_text_hash():
                need.append(rec)
        return need

    def _allowed_ids_for_filters(self, filters: Optional[Dict[str, str]]) -> Optional[set]:
        if not filters:
            return None
        clauses = ["deleted_at IS NULL"]
        params: List[Any] = []
        sp = (filters.get("speaker") or "").strip()
        og = (filters.get("origin") or "").strip()
        d_from = (filters.get("date_from") or "").strip()
        d_to = (filters.get("date_to") or "").strip()
        tag = (filters.get("tag") or "").strip()
        space = (filters.get("space") or "").strip()

        if space and space in SPACE_META:
            clauses.append("space = ?")
            params.append(space)

        if sp:
            clauses.append("(speaker LIKE ? OR raw_json LIKE ?)")
            params.extend([f"%{sp}%", f"%{sp}%"])
        if og:
            clauses.append("origin LIKE ?")
            params.append(f"%{og}%")
        if d_from:
            clauses.append("created_at >= ?")
            params.append(d_from)
        if d_to:
            clauses.append("created_at <= ?")
            params.append(d_to + "T23:59:59")
        if tag:
            clauses.append("tags_json LIKE ?")
            params.append(f'%"{tag}"%')

        if len(clauses) == 1:
            return None
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"SELECT id FROM bubbles_meta WHERE {' AND '.join(clauses)}",
                params,
            ).fetchall()
            return {r["id"] for r in rows}

    def vector_search(
        self,
        query_vec: np.ndarray,
        limit: int = 40,
        allowed_ids: Optional[set] = None,
    ) -> List[Tuple[str, float]]:
        """
        全库精确余弦相似度检索（50,000 x 512 点积 < 8ms）：
        支持可选结构化预筛集合 allowed_ids（时间段 / 发言人 / 渠道）。
        """
        with self._lock:
            self._ensure_vec_cache_loaded()
            if self._vec_mat is None or self._vec_mat.shape[0] == 0:
                return []
            q = np.asarray(query_vec, dtype=np.float32).reshape(-1)
            if q.shape[0] != EMBED_DIM:
                return []
            sims = self._vec_mat @ q  # exact cosine since both L2-normalized

            if allowed_ids is not None:
                valid_rows = [i for i, bid in enumerate(self._vec_ids) if bid in allowed_ids]
                if not valid_rows:
                    return []
                sub_sims = sims[valid_rows]
                k = min(limit, len(valid_rows))
                top_local = np.argpartition(sub_sims, -k)[-k:]
                top_local = top_local[np.argsort(sub_sims[top_local])[::-1]]
                return [(self._vec_ids[valid_rows[idx]], float(sub_sims[idx])) for idx in top_local]

            n = sims.shape[0]
            k = min(limit, n)
            top_idx = np.argpartition(sims, -k)[-k:]
            top_idx = top_idx[np.argsort(sims[top_idx])[::-1]]
            return [(self._vec_ids[int(i)], float(sims[int(i)])) for i in top_idx]

    def hybrid_rrf_recall(
        self,
        query: str,
        expanded_terms: List[str],
        query_vecs: List[np.ndarray],
        sem_ids: Optional[List[str]] = None,
        filters: Optional[Dict[str, str]] = None,
        limit: int = 20,
        sweep_mode: bool = False,
    ) -> List[BubbleRecord]:
        """
        专业版三路 RRF（倒数排名融合）混合召回，面向 1 万 ~ 20 万条笔记规模：
        - lookup 模式：精准召回 Top-18~20
        - sweep 模式（如“把最近所有宏观的观点都拉出来”）：在时间窗内大幅放宽向量/词面拉取上限（最多 65~80 条），
          不因硬截断漏掉同类笔记，返回时按时间倒序供 LLM 全面甄别与汇总。
        """
        allowed = self._allowed_ids_for_filters(filters)
        if allowed is not None and len(allowed) == 0:
            allowed = None

        rrf_scores: Dict[str, float] = {}
        K = 35.0
        vec_cap = 90 if sweep_mode else 45
        lex_cap = 90 if sweep_mode else 45
        sim_floor = 0.24 if sweep_mode else 0.16

        # 腿 1：语义向量召回
        for v_idx, qv in enumerate(query_vecs):
            if qv is None:
                continue
            w = 1.6 if v_idx == 0 else 1.35
            vec_hits = self.vector_search(qv, limit=vec_cap, allowed_ids=allowed)
            for rank, (bid, sim) in enumerate(vec_hits):
                if sim < sim_floor:
                    continue
                rrf_scores[bid] = rrf_scores.get(bid, 0.0) + w / (K + rank + 1.0) + max(0.0, sim - 0.35) * 0.08

        # 腿 2：多词 FTS5 + 子串词面召回
        lex_recs = self.multi_term_recall([query] + list(expanded_terms), limit=lex_cap, allowed_ids=allowed)
        for rank, rec in enumerate(lex_recs):
            rrf_scores[rec.id] = rrf_scores.get(rec.id, 0.0) + 1.25 / (K + rank + 1.0)

        # 腿 3：目录粗排命中
        for rank, bid in enumerate(sem_ids or []):
            if allowed is not None and bid not in allowed:
                continue
            rrf_scores[bid] = rrf_scores.get(bid, 0.0) + 1.05 / (K + rank + 1.0)

        # 如果带了结构化过滤但总候选太少，放宽过滤再补一次全库向量召回
        if allowed is not None and len(rrf_scores) < 3 and query_vecs:
            for bid, sim in self.vector_search(query_vecs[0], limit=25, allowed_ids=None):
                if sim >= 0.22:
                    rrf_scores[bid] = rrf_scores.get(bid, 0.0) + 0.8 / (K + 10.0)

        if not rrf_scores:
            return []

        top_ids = [bid for bid, _ in sorted(rrf_scores.items(), key=lambda kv: kv[1], reverse=True)[:limit]]
        with self._lock, self._connect() as conn:
            placeholders = ",".join("?" for _ in top_ids)
            rows = conn.execute(
                f"SELECT id, raw_json FROM bubbles_meta WHERE deleted_at IS NULL AND id IN ({placeholders})",
                top_ids,
            ).fetchall()
        by_id = {r["id"]: BubbleRecord.from_dict(json.loads(r["raw_json"])) for r in rows}
        recs = [by_id[bid] for bid in top_ids if bid in by_id]
        if sweep_mode:
            recs.sort(key=lambda r: r.created_at, reverse=True)
        return recs

    # ==================== 永久附件存储（SHA256 去重） ====================

    def save_pil_image_attachment(self, img: Image.Image, prefix: str = "img") -> Dict[str, Any]:
        import io

        buf = io.BytesIO()
        rgb = img.convert("RGB") if img.mode not in ("RGB", "RGBA") else img
        rgb.save(buf, format="PNG", optimize=True)
        raw = buf.getvalue()
        sha = hashlib.sha256(raw).hexdigest()

        ym = datetime.datetime.now().strftime("%Y-%m")
        folder = self.assets_dir / ym
        folder.mkdir(parents=True, exist_ok=True)
        fname = f"{prefix}_{sha[:14]}.png"
        fpath = folder / fname
        if not fpath.exists():
            fpath.write_bytes(raw)

        rel = f"assets/{ym}/{fname}"
        return {
            "type": "image",
            "name": fname,
            "rel_path": rel,
            "orig_path": "",
            "sha256": sha[:16],
            "width": img.width,
            "height": img.height,
            "caption": "",
        }

    def save_file_attachment(self, src_path: str) -> Optional[Dict[str, Any]]:
        src = Path(src_path)
        if not src.exists() or not src.is_file():
            return None

        ext = src.suffix.lower()
        is_img = ext in IMAGE_EXTENSIONS
        size = src.stat().st_size

        if size <= MAX_COPY_FILE_BYTES:
            data = src.read_bytes()
            sha = hashlib.sha256(data).hexdigest()
            ym = datetime.datetime.now().strftime("%Y-%m")
            folder = self.assets_dir / ym
            folder.mkdir(parents=True, exist_ok=True)
            safe_stem = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", src.stem)[:32] or "file"
            fname = f"{safe_stem}_{sha[:10]}{ext}"
            dst = folder / fname
            if not dst.exists():
                shutil.copy2(src, dst)
            rel = f"assets/{ym}/{fname}"
            info: Dict[str, Any] = {
                "type": "image" if is_img else "file",
                "name": src.name,
                "rel_path": rel,
                "orig_path": str(src),
                "sha256": sha[:16],
                "size": size,
                "caption": "",
            }
            if is_img:
                try:
                    with Image.open(dst) as im:
                        info["width"], info["height"] = im.size
                except Exception:
                    pass
            return info

        return {
            "type": "image" if is_img else "file",
            "name": src.name,
            "rel_path": "",
            "orig_path": str(src),
            "sha256": "",
            "size": size,
            "caption": "",
        }

    def resolve_attachment_path(self, att: Dict[str, Any]) -> Optional[Path]:
        rel = att.get("rel_path") or ""
        if rel:
            p = self.vault_dir / rel
            if p.exists():
                return p
        orig = att.get("orig_path") or ""
        if orig:
            p = Path(orig)
            if p.exists():
                return p
        return None

    # ==================== CRUD & 续记 & 专题保存 ====================

    def add_bubble(self, rec: BubbleRecord) -> BubbleRecord:
        with self._lock:
            if not rec.summary:
                rec.summary = rec.auto_summary()
            year, ym = rec.month_key()
            jf = self._month_jsonl_path(year, ym)
            month_rel = str(jf.relative_to(self.vault_dir)).replace("\\", "/")

            with open(jf, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec.to_dict(), ensure_ascii=False) + "\n")

            with self._connect() as conn:
                self._upsert_db_row(conn, rec, month_rel)

            dy, ymd = rec.date_key()
            self._sync_daily_markdown_mirror(dy, ymd)
            return rec

    def get_bubble(self, bubble_id: str) -> Optional[BubbleRecord]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT raw_json FROM bubbles_meta WHERE id = ?", (bubble_id,)).fetchone()
            if not row:
                return None
            return BubbleRecord.from_dict(json.loads(row["raw_json"]))

    def update_bubble(self, rec: BubbleRecord) -> BubbleRecord:
        with self._lock:
            rec.updated_at = now_iso()
            if not rec.summary:
                rec.summary = rec.auto_summary()
            year, ym = rec.month_key()
            jf = self._month_jsonl_path(year, ym)
            month_rel = str(jf.relative_to(self.vault_dir)).replace("\\", "/")

            records = self._load_month_records(jf)
            replaced = False
            for idx, existing in enumerate(records):
                if existing.id == rec.id:
                    records[idx] = rec
                    replaced = True
                    break
            if not replaced:
                records.append(rec)
            self._write_month_records(jf, records)

            with self._connect() as conn:
                self._upsert_db_row(conn, rec, month_rel)

            dy, ymd = rec.date_key()
            self._sync_daily_markdown_mirror(dy, ymd)
            return rec

    def soft_delete_bubble(self, bubble_id: str) -> Optional[BubbleRecord]:
        rec = self.get_bubble(bubble_id)
        if not rec:
            return None
        rec.deleted_at = now_iso()
        return self.update_bubble(rec)

    def restore_bubble(self, bubble_id: str) -> Optional[BubbleRecord]:
        rec = self.get_bubble(bubble_id)
        if not rec:
            return None
        rec.deleted_at = None
        return self.update_bubble(rec)

    def append_note(self, bubble_id: str, text: str, kind: str = "note") -> Optional[BubbleRecord]:
        rec = self.get_bubble(bubble_id)
        if not rec or not text.strip():
            return None
        rec.appends.append(
            {
                "ts": datetime.datetime.now().strftime("%Y-%m-%d %H:%M"),
                "kind": kind,
                "text": text.strip(),
            }
        )
        return self.update_bubble(rec)

    def save_synthesis_markdown(self, title: str, content: str, source_bubbles: List[BubbleRecord]) -> str:
        with self._lock:
            ymd = datetime.datetime.now().strftime("%Y-%m-%d")
            slug = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", title.strip())[:36] or "专题串烧"
            fname = f"{ymd}_{slug}_{uuid.uuid4().hex[:4]}.md"
            fpath = self.syntheses_dir / fname
            lines = [
                f"# {title}",
                "",
                f"- 生成时间：{datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}",
                f"- 聚合来源：{len(source_bubbles)} 颗原始气泡",
                "",
                content.strip(),
                "",
                "---",
                "",
                "## 溯源原始气泡",
                "",
            ]
            for b in source_bubbles:
                lines.append(f"- `{b.id}` [{b.short_time()} · {b.display_source()}] {b.auto_summary()}")
                if b.url:
                    lines.append(f"  - 原链接：{b.url}")
            fpath.write_text("\n".join(lines) + "\n", encoding="utf-8")
            return f"syntheses/{fname}"

    # ==================== 常规查询与词面召回 ====================

    def count_active(self) -> int:
        with self._lock, self._connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM bubbles_meta WHERE deleted_at IS NULL").fetchone()[0])

    def list_bubbles(
        self,
        kind: str = "all",
        space: str = "all",
        starred_only: bool = False,
        speaker: str = "",
        origin: str = "",
        tag: str = "",
        query: str = "",
        date_from: str = "",
        include_deleted: bool = False,
        only_deleted: bool = False,
        limit: int = 300,
    ) -> List[BubbleRecord]:
        with self._lock, self._connect() as conn:
            if query.strip() and not only_deleted:
                res = self.search_lexical(
                    query=query.strip(),
                    kind=kind,
                    starred_only=starred_only,
                    speaker=speaker,
                    origin=origin,
                    tag=tag,
                    limit=limit,
                )
                if space and space != "all":
                    res = [r for r in res if r.space == space]
                if date_from:
                    res = [r for r in res if r.created_at >= date_from]
                return res

            clauses: List[str] = []
            params: List[Any] = []
            if only_deleted:
                clauses.append("deleted_at IS NOT NULL")
            elif not include_deleted:
                clauses.append("deleted_at IS NULL")

            if kind and kind != "all":
                clauses.append("kind = ?")
                params.append(kind)
            if space and space != "all":
                clauses.append("space = ?")
                params.append(space)
            if starred_only:
                clauses.append("starred = 1")
            if speaker:
                clauses.append("speaker = ?")
                params.append(speaker)
            if origin:
                clauses.append("origin = ?")
                params.append(origin)
            if tag:
                clauses.append("tags_json LIKE ?")
                params.append(f'%"{tag}"%')
            if date_from:
                clauses.append("created_at >= ?")
                params.append(date_from)

            where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            rows = conn.execute(
                f"SELECT raw_json FROM bubbles_meta {where_sql} ORDER BY created_at DESC LIMIT ?",
                (*params, limit),
            ).fetchall()
            return [BubbleRecord.from_dict(json.loads(r["raw_json"])) for r in rows]

    def search_lexical(
        self,
        query: str,
        kind: str = "all",
        starred_only: bool = False,
        speaker: str = "",
        origin: str = "",
        tag: str = "",
        limit: int = 120,
    ) -> List[BubbleRecord]:
        with self._lock, self._connect() as conn:
            q_tokens = [t for t in build_fts_tokens(query).split() if t]
            matched_ids: List[str] = []
            if q_tokens:
                fts_expr = " OR ".join(f'"{t.replace(chr(34), "")}"' for t in q_tokens[:18])
                try:
                    rows = conn.execute(
                        """
                        SELECT id FROM bubbles_fts
                        WHERE bubbles_fts MATCH ?
                        ORDER BY bm25(bubbles_fts)
                        LIMIT ?
                        """,
                        (fts_expr, limit * 2),
                    ).fetchall()
                    matched_ids = [r["id"] for r in rows]
                except Exception:
                    matched_ids = []

            sub_rows = conn.execute(
                """
                SELECT id FROM bubbles_meta
                WHERE deleted_at IS NULL AND raw_json LIKE ?
                ORDER BY created_at DESC LIMIT ?
                """,
                (f"%{query}%", limit),
            ).fetchall()
            for r in sub_rows:
                if r["id"] not in matched_ids:
                    matched_ids.insert(0, r["id"])

            if not matched_ids:
                return []

            placeholders = ",".join("?" for _ in matched_ids)
            rows = conn.execute(
                f"SELECT id, raw_json FROM bubbles_meta WHERE deleted_at IS NULL AND id IN ({placeholders})",
                matched_ids,
            ).fetchall()
            by_id = {r["id"]: BubbleRecord.from_dict(json.loads(r["raw_json"])) for r in rows}

            out: List[BubbleRecord] = []
            for bid in matched_ids:
                rec = by_id.get(bid)
                if not rec:
                    continue
                if kind and kind != "all" and rec.kind != kind:
                    continue
                if starred_only and not rec.starred:
                    continue
                if speaker and rec.speaker != speaker:
                    continue
                if origin and rec.origin != origin:
                    continue
                if tag and tag not in rec.tags:
                    continue
                out.append(rec)
                if len(out) >= limit:
                    break
            return out

    def multi_term_recall(
        self,
        terms: List[str],
        limit: int = 35,
        allowed_ids: Optional[set] = None,
    ) -> List[BubbleRecord]:
        scores: Dict[str, float] = {}
        with self._lock, self._connect() as conn:
            for idx, term in enumerate(terms[:16]):
                term = term.strip()
                if not term:
                    continue
                weight = 1.4 if idx < 4 else 1.0
                q_toks = [t for t in build_fts_tokens(term).split() if t]
                if q_toks:
                    fts_expr = " AND ".join(f'"{t.replace(chr(34), "")}"' for t in q_toks[:6])
                    try:
                        rows = conn.execute(
                            "SELECT id FROM bubbles_fts WHERE bubbles_fts MATCH ? LIMIT 45",
                            (fts_expr,),
                        ).fetchall()
                        for rank, r in enumerate(rows):
                            bid = r["id"]
                            if allowed_ids is not None and bid not in allowed_ids:
                                continue
                            scores[bid] = scores.get(bid, 0.0) + weight * (1.5 / (1.0 + rank * 0.12))
                    except Exception:
                        pass
                sub = conn.execute(
                    "SELECT id FROM bubbles_meta WHERE deleted_at IS NULL AND raw_json LIKE ? LIMIT 25",
                    (f"%{term}%",),
                ).fetchall()
                for r in sub:
                    bid = r["id"]
                    if allowed_ids is not None and bid not in allowed_ids:
                        continue
                    scores[bid] = scores.get(bid, 0.0) + weight * 1.2

            if not scores:
                return []
            top_ids = [bid for bid, _ in sorted(scores.items(), key=lambda kv: kv[1], reverse=True)[:limit]]
            placeholders = ",".join("?" for _ in top_ids)
            rows = conn.execute(
                f"SELECT id, raw_json FROM bubbles_meta WHERE deleted_at IS NULL AND id IN ({placeholders})",
                top_ids,
            ).fetchall()
            by_id = {r["id"]: BubbleRecord.from_dict(json.loads(r["raw_json"])) for r in rows}
            return [by_id[bid] for bid in top_ids if bid in by_id]

    def get_compact_catalog(self, limit: int = 400) -> List[str]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT id, created_at, kind, origin, speaker, tags_json, summary
                FROM bubbles_meta
                WHERE deleted_at IS NULL
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()

        lines: List[str] = []
        for r in rows:
            dt = str(r["created_at"])[:10]
            src = f"{r['origin']}·{r['speaker']}" if r["speaker"] else (r["origin"] or "")
            tags = json.loads(r["tags_json"] or "[]")
            t_str = (" " + " ".join(f"#{t}" for t in tags[:3])) if tags else ""
            summ = str(r["summary"] or "").replace("\n", " ")[:70]
            lines.append(f"[{r['id']}] {dt} | {src}{t_str} | {summ}")
        return lines

    def get_facets(self) -> Dict[str, List[Tuple[str, int]]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT origin, speaker, tags_json FROM bubbles_meta WHERE deleted_at IS NULL"
            ).fetchall()

        speakers: Dict[str, int] = {}
        origins: Dict[str, int] = {}
        tags: Dict[str, int] = {}
        for r in rows:
            sp = (r["speaker"] or "").strip()
            og = (r["origin"] or "").strip()
            if sp:
                speakers[sp] = speakers.get(sp, 0) + 1
            if og:
                origins[og] = origins.get(og, 0) + 1
            for t in json.loads(r["tags_json"] or "[]"):
                t = str(t).strip()
                if t:
                    tags[t] = tags.get(t, 0) + 1

        return {
            "speakers": sorted(speakers.items(), key=lambda x: (-x[1], x[0]))[:40],
            "origins": sorted(origins.items(), key=lambda x: (-x[1], x[0]))[:25],
            "tags": sorted(tags.items(), key=lambda x: (-x[1], x[0]))[:60],
        }

    def export_bubbles_markdown(self, bubbles: List[BubbleRecord], title: str = "BubbleVault 导出") -> str:
        lines = [f"# {title}", ""]
        for b in bubbles:
            meta = KIND_META.get(b.kind, KIND_META["thought"])["label"]
            t_str = (" " + " ".join(f"#{t}" for t in b.tags)) if b.tags else ""
            lines.append(f"### [{b.short_time()} · {meta}] {b.display_source()}{t_str}")
            if b.url:
                lines.append(f"- 来源链接：{b.url}")
            if b.quote:
                lines.append("> " + b.quote.replace("\n", "\n> "))
            if b.body:
                lines.append("")
                lines.append(b.body)
            for ap in b.appends:
                lines.append(f"- [{ap.get('ts', '')}] {ap.get('text', '')}")
            lines.append("")
        return "\n".join(lines).strip() + "\n"
