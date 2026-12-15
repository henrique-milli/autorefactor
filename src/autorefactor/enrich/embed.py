from __future__ import annotations

import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import TYPE_CHECKING

from autorefactor.domain import CodeUnit, UnitKind, content_hash
from autorefactor.providers.base import LLMProvider

if TYPE_CHECKING:
    from autorefactor.index.store import IndexStore

logger = logging.getLogger(__name__)

EMBED_KINDS = {
    UnitKind.FUNCTION,
    UnitKind.TYPE,
    UnitKind.FILE,
    UnitKind.MODULE,
    UnitKind.PROTO_MESSAGE,
    UnitKind.PROTO_RPC,
    UnitKind.PROTO_SERVICE,
    UnitKind.SQL_TABLE,
    UnitKind.SQL_POLICY,
    UnitKind.SQL_FUNCTION,
    UnitKind.SQL_TRIGGER,
    UnitKind.SQL_INDEX,
    UnitKind.REPO,
}

PRIMARY_VIEW = "full"
SECONDARY_VIEWS = ("code", "doc")
ALL_VIEWS = (PRIMARY_VIEW, *SECONDARY_VIEWS)


def _doc_channel(unit: CodeUnit) -> str:
    """LLM description preferred; else extracted source documentation."""
    desc = (unit.description or "").strip()
    if desc:
        return desc
    return (unit.documentation or "").strip()


def _code_channel(unit: CodeUnit) -> str:
    sig = (unit.signature or "").strip()
    body = (unit.body or "").strip()
    if sig or body:
        if sig and body:
            if body.startswith(sig):
                return body
            return f"{sig}\n{body}"
        return sig or body
    return (unit.source_snippet or "").strip()


def compose_embed_text(unit: CodeUnit, view: str, *, max_chars: int = 2000) -> str:
    """Compose text for an embed view: code | doc | full."""
    view_l = (view or PRIMARY_VIEW).strip().lower()
    if view_l == "code":
        text = _code_channel(unit)
    elif view_l == "doc":
        text = _doc_channel(unit)
    else:
        # full = doc + code (raw mode includes existing docs)
        doc = _doc_channel(unit)
        code = _code_channel(unit)
        if doc and code:
            text = f"{doc}\n\n{code}"
        else:
            text = doc or code
    return text[:max_chars]


def embedding_cache_key(
    unit: CodeUnit,
    *,
    embed_model: str,
    view: str = PRIMARY_VIEW,
    describe_mode: str | None = None,
) -> str:
    """Cache the exact provider input across units and views."""
    text = compose_embed_text(unit, view)
    return _input_key(text, embed_model)


def _input_key(text: str, embed_model: str) -> str:
    text_hash = content_hash(text)
    return f"input:{text_hash}:{embed_model}"


# Back-compat alias used by older tests
def _embed_text(unit: CodeUnit, *, describe_mode: str) -> str:
    """Primary embed text (full view). describe_mode only affects doc channel via description."""
    _ = describe_mode
    return compose_embed_text(unit, PRIMARY_VIEW)


def embed_units(
    units: list[CodeUnit],
    provider: LLMProvider,
    store: IndexStore | None = None,
    *,
    embed_model: str | None = None,
    describe_mode: str = "raw",
    batch_size: int | None = None,
    concurrency: int = 1,
    stats: dict[str, int] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> list[CodeUnit]:
    """Embed code/doc/full views; primary ``unit.embedding`` is full."""
    targets = [u for u in units if u.kind in EMBED_KINDS]
    if not targets:
        return units

    model = embed_model or getattr(provider, "embed_model", None) or "default"
    chunk_size = batch_size
    if chunk_size is None:
        chunk_size = getattr(provider, "embed_batch_size", None)
    if chunk_size is None:
        inner = getattr(provider, "_embed", None)
        if inner is not None:
            chunk_size = getattr(inner, "embed_batch_size", None)
    if chunk_size is None:
        embed_url = (
            getattr(provider, "embed_base_url", None)
            or getattr(getattr(provider, "_embed", None), "embed_base_url", None)
            or getattr(provider, "base_url", None)
        )
        from autorefactor.providers.openai_compatible import resolve_embed_batch_size

        chunk_size = resolve_embed_batch_size(embed_url)
    chunk_size = max(1, int(chunk_size))
    concurrency = max(1, int(concurrency or 1))
    stats_out = stats if stats is not None else {}
    stats_out.setdefault("embed_cache_hits", 0)
    stats_out.setdefault("embed_cache_misses", 0)
    stats_out.setdefault("embed_jobs_total", 0)
    stats_out.setdefault("embed_batches_sent", 0)
    stats_out.setdefault("embed_concurrency", concurrency)
    stats_out.setdefault("embed_batch_size", chunk_size)

    by_id = {u.id: u for u in units}
    # A raw unit without documentation has identical full and code views.
    consumers: dict[str, list[tuple[str, str]]] = {}
    for unit in targets:
        by_id[unit.id] = unit.model_copy(update={"embedding": None, "embeddings": {}})
        for view in ALL_VIEWS:
            text = compose_embed_text(unit, view)
            if text.strip():
                consumers.setdefault(text, []).append((unit.id, view))

    def assign(text: str, vector: list[float]) -> None:
        for uid, view in consumers[text]:
            if view == PRIMARY_VIEW:
                by_id[uid].embedding = vector
            else:
                by_id[uid].embeddings[view] = vector

    jobs: list[str] = []
    for text, destinations in consumers.items():
        key = _input_key(text, model)
        cached = store.get_embedding(key, model) if store is not None else None
        if cached is None:
            stats_out["embed_cache_misses"] += len(destinations)
            jobs.append(text)
        else:
            stats_out["embed_cache_hits"] += len(destinations)
            assign(text, cached)

    if jobs:
        stats_out["embed_jobs_total"] = len(jobs)
        logger.info(
            "Embedding %s view-texts across %s units (batch_size=%s concurrency=%s)",
            len(jobs),
            len(targets),
            chunk_size,
            concurrency,
        )
        chunks = [jobs[start : start + chunk_size] for start in range(0, len(jobs), chunk_size)]
        stats_out["embed_batches_sent"] = len(chunks)

        def _embed_chunk(chunk: list[str]) -> list[list[float]]:
            vectors = provider.embed_texts(chunk)
            if len(vectors) != len(chunk):
                raise RuntimeError(
                    f"Embedding count mismatch: got {len(vectors)} for {len(chunk)} texts"
                )
            return vectors

        def _apply_chunk(
            chunk: list[str],
            vectors: list[list[float]],
            *,
            done_before: int,
        ) -> int:
            for text, vector in zip(chunk, vectors, strict=True):
                assign(text, vector)
                if store is not None:
                    store.put_embedding(_input_key(text, model), model, vector)
            done = done_before + len(chunk)
            if on_progress is not None:
                on_progress(done, len(jobs))
            return done

        done = 0
        if concurrency > 1 and len(chunks) > 1:
            with ThreadPoolExecutor(max_workers=min(concurrency, len(chunks))) as pool:
                futures = {pool.submit(_embed_chunk, chunk): chunk for chunk in chunks}
                for fut in as_completed(futures):
                    chunk = futures[fut]
                    vectors = fut.result()
                    done = _apply_chunk(chunk, vectors, done_before=done)
        else:
            for chunk in chunks:
                vectors = _embed_chunk(chunk)
                done = _apply_chunk(chunk, vectors, done_before=done)
    else:
        logger.info("Embedding fully cached for %s units", len(targets))

    return list(by_id.values())
