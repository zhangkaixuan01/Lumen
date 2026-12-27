"""Stable, per-turn retrieval from uncompressed thread history."""

from __future__ import annotations

import json
from collections.abc import Callable

from sqlalchemy import String, and_, cast, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.thread import Message

# Keep only IDs and snippet positions across pages. Never cache user text across runs.
HistoryRankings = dict[tuple[str, str], list[tuple[str, int]]]


def _escape_sql_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def _rank_messages(
    db: AsyncSession,
    thread_id: str,
    words: list[str],
    bigrams: list[str],
    render: Callable[[Message], str],
) -> list[tuple[str, int]]:
    is_sqlite = bool(db.bind is not None and getattr(db.bind.dialect, "name", "") == "sqlite")
    sql_terms = list(dict.fromkeys([*words[:20], *bigrams[:28]]))
    content_clauses = []
    meta_clauses = []
    att_clauses = []
    for term in sql_terms:
        if not term:
            continue
        esc_term = _escape_sql_like(term)
        pat = f"%{esc_term}%"
        content_clauses.append(Message.content.ilike(pat, escape="\\"))
        meta_clauses.append(cast(Message.metadata_json, String).ilike(pat, escape="\\"))
        att_clauses.append(cast(Message.attachments, String).ilike(pat, escape="\\"))
        if is_sqlite:
            ascii_json_term = json.dumps(term, ensure_ascii=True)[1:-1]
            if ascii_json_term and ascii_json_term != term:
                esc_ascii_pat = f"%{_escape_sql_like(ascii_json_term)}%"
                meta_clauses.append(cast(Message.metadata_json, String).ilike(esc_ascii_pat, escape="\\"))
                att_clauses.append(cast(Message.attachments, String).ilike(esc_ascii_pat, escape="\\"))
    like_clauses = [
        *content_clauses,
        *(
            [
                and_(
                    Message.sender_role == "user",
                    or_(*meta_clauses, *att_clauses),
                )
            ]
            if (meta_clauses or att_clauses)
            else []
        ),
        *(
            [
                and_(
                    Message.sender_role == "assistant",
                    (Message.content == "") | Message.content.is_(None),
                    or_(*meta_clauses),
                )
            ]
            if meta_clauses
            else []
        ),
    ]
    base_stmt = select(Message).where(
        Message.thread_id == thread_id,
        Message.sender_role.in_(("user", "assistant")),
    )
    if like_clauses:
        base_stmt = base_stmt.where(or_(*like_clauses))
    # Fetch matching records in bounded batches. A LIMIT before ranking makes
    # earlier pages change when an older, stronger match enters the candidate pool.
    stream = await db.stream_scalars(
        base_stmt.order_by(Message.created_at.desc(), Message.id.desc()).execution_options(yield_per=128)
    )
    scored: list[tuple[int, str, int]] = []
    try:
        async for msg in stream:
            low = render(msg).lower()
            score = 0
            first = len(low)
            for terms, weight in ((words, 4), (bigrams, 1)):
                for term in terms:
                    position = low.find(term)
                    if position >= 0:
                        score += weight
                        first = min(first, position)
            if score:
                scored.append((score, msg.id, first))
    finally:
        await stream.close()
    scored.sort(key=lambda item: item[0], reverse=True)
    return [(mid, pos) for _, mid, pos in scored]


async def search_history_page(
    db: AsyncSession,
    thread_id: str,
    query: str,
    *,
    words: list[str],
    bigrams: list[str],
    render: Callable[[Message], str],
    limit: int,
    offset: int,
    rankings: HistoryRankings | None,
) -> list[dict[str, str]]:
    key = (thread_id, query)
    ranked = rankings.get(key) if rankings is not None and offset > 0 else None
    if ranked is None:
        ranked = await _rank_messages(db, thread_id, words, bigrams, render)
        if rankings is not None:
            # A new first page starts a fresh search. Keep only recent queries.
            rankings.pop(key, None)
            if len(rankings) >= 8:
                rankings.pop(next(iter(rankings)))
            rankings[key] = ranked

    page = ranked[offset : offset + limit]
    if not page:
        return []
    # The cached ordering is not a substitute for rechecking the thread scope.
    messages = await db.scalars(
        select(Message).where(Message.thread_id == thread_id, Message.id.in_([mid for mid, _ in page]))
    )
    by_id = {m.id: m for m in messages}
    out: list[dict[str, str]] = []
    for mid, pos in page:
        m = by_id.get(mid)
        if m is None:
            continue
        full = render(m)
        role = "用户" if m.sender_role == "user" else "Agent"
        ts = m.created_at.strftime("%m-%d %H:%M") if m.created_at else ""
        if len(full) <= 600:
            snippet = full
        else:
            start = max(0, min(pos - 160, len(full) - 600))
            end = start + 600
            prefix = "…" if start > 0 else ""
            suffix = "…" if end < len(full) else ""
            snippet = f"{prefix}{full[start:end]}{suffix}"
        out.append({"role": role, "time": ts, "content": snippet})
    return out
