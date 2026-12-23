import datetime
import re
import threading
from typing import List, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from config import APP_DIR, get_vault_dir
from embedder import AsyncVectorWorker, LocalEmbedder
from llm_engine import BubbleLlmEngine
from vault_store import (
    BubbleRecord,
    BubbleVaultStore,
    new_bubble_id,
    now_iso,
    parse_inline_tags_and_speaker,
)


app = FastAPI(title="BubbleNote Web", version="1.0.0")

STATIC_DIR = APP_DIR / "static"
STATIC_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

store = BubbleVaultStore(get_vault_dir())
embedder = LocalEmbedder()
vec_worker = AsyncVectorWorker(store, embedder)
_engine: Optional[BubbleLlmEngine] = None
_engine_lock = threading.Lock()


def get_engine() -> BubbleLlmEngine:
    global _engine
    with _engine_lock:
        if _engine is None:
            _engine = BubbleLlmEngine()
        return _engine


@app.on_event("startup")
def _on_startup() -> None:
    vec_worker.start()


@app.on_event("shutdown")
def _on_shutdown() -> None:
    vec_worker.stop()
    if _engine is not None:
        _engine.stop()


class CreateBubbleReq(BaseModel):
    space: str = "idea"  # idea | intel | daily
    body: str = ""
    quote: str = ""
    origin: str = ""
    speaker: str = ""
    url: str = ""
    starred: bool = False


class PatchBubbleReq(BaseModel):
    space: Optional[str] = None
    done: Optional[bool] = None
    starred: Optional[bool] = None
    body: Optional[str] = None
    quote: Optional[str] = None
    origin: Optional[str] = None
    speaker: Optional[str] = None
    tags: Optional[List[str]] = None
    append_text: Optional[str] = None


class AskMemoryReq(BaseModel):
    question: str
    space: str = "all"


class SynthesizeReq(BaseModel):
    bubble_ids: List[str]
    instruction: str = ""


def _serialize_bubble(rec: BubbleRecord) -> dict:
    d = rec.to_dict()
    d["display_source"] = rec.display_source()
    d["short_time"] = rec.short_time()
    d["date_ymd"] = rec.created_at[:10]
    d["time_hm"] = rec.created_at[11:16] if len(rec.created_at) >= 16 else ""
    d["auto_summary"] = rec.auto_summary()
    return d


def _sync_from_disk() -> None:
    added = store.sync_incremental_from_jsonl()
    if added > 0:
        vec_worker.enqueue_backfill_all()


@app.get("/", response_class=HTMLResponse)
def index_page():
    idx = STATIC_DIR / "index.html"
    if not idx.exists():
        raise HTTPException(status_code=404, detail="index.html not found")
    return HTMLResponse(idx.read_text(encoding="utf-8"))


@app.get("/api/overview")
def get_overview(
    days: int = Query(14, ge=0, le=3650),
    space: str = Query("all"),
    kind: str = Query("all"),
    speaker: str = Query(""),
    tag: str = Query(""),
    q: str = Query(""),
    date_exact: str = Query(""),
    trash: bool = Query(False),
    limit: int = Query(300, ge=1, le=1000),
):
    _sync_from_disk()

    date_from = ""
    if not trash and not q.strip() and not speaker and not tag and not date_exact and days > 0 and space in ("all", "intel"):
        cand_from = (datetime.date.today() - datetime.timedelta(days=days)).isoformat()
        recent_check = store.list_bubbles(space=space, kind=kind, date_from=cand_from, limit=10)
        if len(recent_check) >= 5:
            date_from = cand_from

    items = store.list_bubbles(
        kind=kind,
        space="all" if trash else space,
        speaker=speaker,
        tag=tag,
        query=q,
        date_from=date_from,
        only_deleted=trash,
        limit=limit,
    )
    if date_exact:
        items = [r for r in items if r.created_at.startswith(date_exact)]

    all_daily = store.list_bubbles(space="daily", limit=120)
    daily_open = [r for r in all_daily if not r.done]
    daily_pinned = [r for r in all_daily if r.starred and r.done]

    all_active = store.list_bubbles(limit=1200)
    space_counts = {"all": len(all_active), "idea": 0, "intel": 0, "daily": 0, "daily_open": len(daily_open), "synth": 0}
    date_counts: dict = {}
    for r in all_active:
        if r.space in space_counts:
            space_counts[r.space] += 1
        if r.kind == "synth":
            space_counts["synth"] += 1
        ymd = r.created_at[:10]
        date_counts[ymd] = date_counts.get(ymd, 0) + 1

    recent_dates = sorted(date_counts.items(), key=lambda x: x[0], reverse=True)[:35]
    vec_cnt, total_cnt = store.vector_coverage()

    return {
        "bubbles": [_serialize_bubble(r) for r in items],
        "daily_open": [_serialize_bubble(r) for r in daily_open[:25]],
        "daily_pinned": [_serialize_bubble(r) for r in daily_pinned[:10]],
        "facets": store.get_facets(),
        "space_counts": space_counts,
        "recent_dates": recent_dates,
        "vector_status": {"vectorized": vec_cnt, "total": total_cnt, "model": embedder.model_name},
        "vault_dir": str(store.vault_dir),
    }


@app.post("/api/bubbles")
def create_bubble(req: CreateBubbleReq):
    _sync_from_disk()
    sp = req.space if req.space in ("idea", "intel", "daily") else "idea"
    raw_txt = re.sub(r"^\s*(\[\s*\]|todo\b|待办[:：]?|日常[:：]?|日记[:：]?|备忘[:：]?)\s*", "", req.body, flags=re.I)
    cleaned_body, tags, inline_speaker = parse_inline_tags_and_speaker(raw_txt)
    if not cleaned_body and not req.quote.strip():
        raise HTTPException(status_code=400, detail="内容不能为空")

    ts = now_iso()
    default_origin = {"idea": "我的灵感", "intel": "外部情报", "daily": "日常"}[sp]
    rec = BubbleRecord(
        id=new_bubble_id(),
        created_at=ts,
        updated_at=ts,
        kind="thought",
        space=sp,
        done=False,
        starred=req.starred,
        quote=req.quote.strip(),
        body=cleaned_body,
        origin=req.origin.strip() or default_origin,
        speaker=inline_speaker or req.speaker.strip(),
        url=req.url.strip(),
        tags=tags,
    )
    store.add_bubble(rec)
    vec_worker.enqueue(rec.id)
    return _serialize_bubble(rec)


@app.patch("/api/bubbles/{bubble_id}")
def patch_bubble(bubble_id: str, req: PatchBubbleReq):
    _sync_from_disk()
    rec = store.get_bubble(bubble_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Bubble not found")

    if req.append_text and req.append_text.strip():
        rec = store.append_note(bubble_id, req.append_text.strip(), kind="note")
        vec_worker.enqueue(bubble_id)
        return _serialize_bubble(rec)

    if req.space in ("idea", "intel", "daily"):
        rec.space = req.space
    if req.done is not None:
        rec.done = bool(req.done)
    if req.starred is not None:
        rec.starred = bool(req.starred)
    if req.body is not None:
        rec.body = req.body.strip()
        rec.summary = ""
    if req.quote is not None:
        rec.quote = req.quote.strip()
    if req.origin is not None:
        rec.origin = req.origin.strip() or rec.origin
    if req.speaker is not None:
        rec.speaker = req.speaker.strip()
    if req.tags is not None:
        rec.tags = [t.lstrip("#").strip() for t in req.tags if t.strip()]

    store.update_bubble(rec)
    vec_worker.enqueue(rec.id)
    return _serialize_bubble(rec)


@app.delete("/api/bubbles/{bubble_id}")
def delete_bubble(bubble_id: str):
    _sync_from_disk()
    rec = store.soft_delete_bubble(bubble_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Bubble not found")
    return {"ok": True, "id": bubble_id}


@app.post("/api/bubbles/{bubble_id}/restore")
def restore_bubble(bubble_id: str):
    _sync_from_disk()
    rec = store.restore_bubble(bubble_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Bubble not found")
    vec_worker.enqueue(bubble_id)
    return _serialize_bubble(rec)


@app.post("/api/ask_memory")
def ask_memory(req: AskMemoryReq):
    _sync_from_disk()
    q = req.question.strip()
    if not q:
        raise HTTPException(status_code=400, detail="问题不能为空")

    eng = get_engine()
    catalog = store.get_compact_catalog(limit=300)
    today_str = datetime.date.today().isoformat()
    plan = eng.plan_vault_search(q, catalog, today_str=today_str)

    filters = dict(plan.get("filters") or {})
    if req.space in ("idea", "intel", "daily"):
        filters["space"] = req.space

    q_vecs = []
    v1 = embedder.encode_query(plan.get("semantic_query") or q)
    if v1 is not None:
        q_vecs.append(v1)
    if plan.get("semantic_query") and plan["semantic_query"] != q:
        v2 = embedder.encode_query(q)
        if v2 is not None:
            q_vecs.append(v2)

    is_sweep = plan.get("intent") == "sweep"
    candidates = store.hybrid_rrf_recall(
        query=q,
        expanded_terms=plan.get("keywords") or [],
        query_vecs=q_vecs,
        sem_ids=plan.get("candidate_ids") or [],
        filters=filters,
        limit=65 if is_sweep else 18,
        sweep_mode=is_sweep,
    )
    answer, matched_ids = eng.answer_vault_question(q, candidates, sweep_mode=is_sweep)
    matched_bubbles = []
    for bid in matched_ids:
        r = store.get_bubble(bid)
        if r and not r.deleted_at:
            matched_bubbles.append(_serialize_bubble(r))

    return {
        "intent": plan.get("intent", "lookup"),
        "filters": filters,
        "keywords": plan.get("keywords", []),
        "answer": answer,
        "matched_ids": matched_ids,
        "bubbles": matched_bubbles,
    }


@app.post("/api/synthesize")
def synthesize_bubbles(req: SynthesizeReq):
    _sync_from_disk()
    valid = []
    for bid in req.bubble_ids:
        r = store.get_bubble(bid)
        if r and not r.deleted_at:
            valid.append(r)
    if not valid:
        raise HTTPException(status_code=400, detail="未找到可串烧的气泡")

    eng = get_engine()
    title, body = eng.synthesize_bubbles(valid, instruction=req.instruction)
    md_rel = store.save_synthesis_markdown(title, body, valid)
    ts = now_iso()
    rec = BubbleRecord(
        id=new_bubble_id(),
        created_at=ts,
        updated_at=ts,
        kind="synth",
        space="idea",
        starred=True,
        quote=f"{title}（聚合自 {len(valid)} 颗原始气泡）",
        body=body,
        summary=title,
        origin="专题串烧",
        tags=["专题串烧"],
        source_bubble_ids=[b.id for b in valid],
        synthesis_md_rel=md_rel,
    )
    store.add_bubble(rec)
    vec_worker.enqueue(rec.id)
    return _serialize_bubble(rec)


@app.get("/api/assets/{rel_path:path}")
def get_asset(rel_path: str):
    base = (store.vault_dir / "assets").resolve()
    target = (store.vault_dir / rel_path).resolve()
    if not str(target).startswith(str(base)) or not target.exists() or not target.is_file():
        raise HTTPException(status_code=404, detail="Asset not found")
    return FileResponse(str(target))
