import os
import queue
import threading
from pathlib import Path
from typing import Callable, List, Optional

import numpy as np

from config import DEFAULT_EMBED_MODEL, EMBED_DIM, MODELS_DIR, load_settings

os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

BGE_ZH_QUERY_PREFIX = "为这个句子生成表示以用于检索相关文章："


class LocalEmbedder:
    """
    Offline ONNX semantic vector embedder (default: BAAI/bge-small-zh-v1.5, 512-dim, ~90MB):
    - Lazy-loaded and cached under `.models/` for fast offline startup
    - Encodes ~4ms per note on CPU and returns L2-normalized vectors for exact cosine dot product
    """

    def __init__(self, model_name: Optional[str] = None, cache_dir: Path = MODELS_DIR):
        cfg = load_settings()
        self.model_name = model_name or str(cfg.get("embed_model") or DEFAULT_EMBED_MODEL)
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._model = None
        self._lock = threading.Lock()
        self._load_error: Optional[str] = None

    @property
    def is_ready(self) -> bool:
        return self._model is not None

    @property
    def load_error(self) -> Optional[str]:
        return self._load_error

    def ensure_loaded(self):
        if self._model is not None:
            return self._model
        with self._lock:
            if self._model is not None:
                return self._model
            try:
                from fastembed import TextEmbedding

                local_has_files = any(self.cache_dir.glob("models--*"))
                try:
                    self._model = TextEmbedding(
                        self.model_name,
                        cache_dir=str(self.cache_dir),
                        local_files_only=local_has_files,
                    )
                except Exception:
                    self._model = TextEmbedding(
                        self.model_name,
                        cache_dir=str(self.cache_dir),
                        local_files_only=False,
                    )
                self._load_error = None
                return self._model
            except Exception as e:
                self._load_error = str(e)
                return None

    @staticmethod
    def _normalize(mat: np.ndarray) -> np.ndarray:
        norms = np.linalg.norm(mat, axis=-1, keepdims=True)
        norms = np.where(norms < 1e-12, 1.0, norms)
        return mat / norms

    def encode_doc(self, text: str) -> Optional[np.ndarray]:
        clean = (text or "").strip()
        if not clean:
            return None
        model = self.ensure_loaded()
        if model is None:
            return None
        with self._lock:
            vec = next(model.embed([clean[:1200]])).astype(np.float32)
        return self._normalize(vec).astype(np.float16)

    def encode_docs_batch(self, texts: List[str], batch_size: int = 32) -> Optional[np.ndarray]:
        if not texts:
            return np.zeros((0, EMBED_DIM), dtype=np.float16)
        model = self.ensure_loaded()
        if model is None:
            return None
        cleaned = [(t or "").strip()[:1200] or "空" for t in texts]
        with self._lock:
            arr = np.array(list(model.embed(cleaned, batch_size=batch_size)), dtype=np.float32)
        return self._normalize(arr).astype(np.float16)

    def encode_query(self, query: str) -> Optional[np.ndarray]:
        clean = (query or "").strip()
        if not clean:
            return None
        model = self.ensure_loaded()
        if model is None:
            return None
        prefixed = f"{BGE_ZH_QUERY_PREFIX}{clean[:600]}" if "zh" in self.model_name.lower() else clean[:600]
        with self._lock:
            vec = next(model.embed([prefixed])).astype(np.float32)
        return self._normalize(vec)


class AsyncVectorWorker:
    """Non-blocking background daemon that embeds newly added/updated/synced bubbles."""

    def __init__(
        self,
        store,
        embedder: LocalEmbedder,
        on_indexed: Optional[Callable[[int, int], None]] = None,
    ):
        self.store = store
        self.embedder = embedder
        self.on_indexed = on_indexed
        self._q: "queue.Queue[Optional[str]]" = queue.Queue()
        self._stop_evt = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="BubbleVectorWorker")
        self._thread.start()

    def stop(self) -> None:
        self._stop_evt.set()
        self._q.put(None)

    def enqueue(self, bubble_id: str) -> None:
        if bubble_id:
            self._q.put(bubble_id)

    def enqueue_backfill_all(self) -> None:
        self._q.put("__BACKFILL__")

    def _emit_counts(self) -> None:
        if self.on_indexed:
            try:
                vec_cnt, total_cnt = self.store.vector_coverage()
                self.on_indexed(vec_cnt, total_cnt)
            except Exception:
                pass

    def _run_backfill(self) -> None:
        missing = self.store.list_bubbles_needing_vectors(limit=2000)
        if not missing:
            self._emit_counts()
            return
        batch_size = 32
        for i in range(0, len(missing), batch_size):
            if self._stop_evt.is_set():
                return
            chunk = missing[i : i + batch_size]
            vecs = self.embedder.encode_docs_batch([rec.embedding_text() for rec in chunk], batch_size=batch_size)
            if vecs is None:
                return
            for rec, vec in zip(chunk, vecs):
                self.store.save_vector(rec.id, rec.embedding_text_hash(), vec)
        self._emit_counts()

    def _run_loop(self) -> None:
        self.embedder.ensure_loaded()
        self._run_backfill()

        while not self._stop_evt.is_set():
            try:
                item = self._q.get(timeout=1.5)
            except queue.Empty:
                continue
            if item is None:
                break
            if item == "__BACKFILL__":
                self._run_backfill()
                continue
            try:
                rec = self.store.get_bubble(item)
                if not rec or rec.deleted_at:
                    continue
                th = rec.embedding_text_hash()
                if self.store.has_current_vector(rec.id, th):
                    continue
                vec = self.embedder.encode_doc(rec.embedding_text())
                if vec is not None:
                    self.store.save_vector(rec.id, th, vec)
                    self._emit_counts()
            except Exception:
                pass
