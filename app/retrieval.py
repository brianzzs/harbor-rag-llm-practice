"""Pre-filtered hybrid (BM25 + dense) retrieval, RRF, cross-encoder reranking, and grounded answering."""

from __future__ import annotations

import math
import os
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import numpy as np

from app.db import connect, get_current_publication_id, init_db
from app.embeddings import bytes_to_vector, embed_query
from app.reranker import rerank_passages

ABSTAIN_MESSAGE = "I couldn't find an approved source that answers that question."
DEFAULT_RETRIEVAL_MODE = "reranked"
DEFAULT_RRF_K = 60
DEFAULT_RERANK_TOP_N = 12

RetrievalMode = Literal["lexical", "hybrid", "reranked"]

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_DOC_ID_RE = re.compile(r"\b([A-Z]{2,6}-\d{2,6})\b")
_ENTITY_RE = re.compile(r"(?<!^)(?<![.!?]\s)\b([A-Z][a-zA-Z0-9-]{2,}|[A-Z]+\d+[A-Z0-9-]*)\b")

_STOPWORDS = frozenset(
    {
        "a",
        "about",
        "am",
        "an",
        "and",
        "any",
        "are",
        "as",
        "at",
        "be",
        "been",
        "being",
        "but",
        "by",
        "can",
        "could",
        "did",
        "do",
        "does",
        "for",
        "from",
        "had",
        "has",
        "have",
        "how",
        "i",
        "if",
        "in",
        "into",
        "is",
        "it",
        "its",
        "me",
        "my",
        "of",
        "on",
        "or",
        "our",
        "s",
        "should",
        "t",
        "that",
        "the",
        "their",
        "them",
        "there",
        "these",
        "they",
        "this",
        "to",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "will",
        "with",
        "would",
        "you",
        "your",
    }
)

_WEEKDAY_TERMS = frozenset({"weekday", "weekdays", "monday", "tuesday", "wednesday", "thursday", "friday"})
_WEEKEND_TERMS = frozenset({"weekend", "weekends", "saturday", "sunday"})
_DIRECTION_TERMS = frozenset({"north", "south", "east", "west"})
_GEO_SCOPE_GROUPS = (
    (frozenset({"domestic"}), frozenset({"international"})),
    (_WEEKDAY_TERMS, _WEEKEND_TERMS),
    (frozenset({"daytime"}), frozenset({"overnight", "graveyard"})),
)


@dataclass(frozen=True)
class Citation:
    doc_id: str
    version: str
    locator: str

    def as_dict(self) -> dict[str, str]:
        return {
            "doc_id": self.doc_id,
            "version": self.version,
            "locator": self.locator,
        }


@dataclass(frozen=True)
class AnswerResult:
    answer: str
    abstained: bool
    citations: list[Citation]

    def as_dict(self) -> dict[str, Any]:
        return {
            "answer": self.answer,
            "abstained": self.abstained,
            "citations": [c.as_dict() for c in self.citations],
        }


@dataclass(frozen=True)
class CandidateHit:
    chunk_id: int
    parent_id: int
    doc_row_id: int
    doc_id: str
    version: str
    text: str
    bm25_rank: int | None = None
    bm25_score: float = 0.0
    dense_rank: int | None = None
    dense_score: float = 0.0
    rrf_score: float = 0.0
    rerank_score: float | None = None
    lexical_score: float = 0.0
    chunk_overlap: int = 0


@dataclass(frozen=True)
class _AuthorizedParent:
    parent_id: int
    doc_row_id: int
    doc_id: str
    version: str
    locator: str
    heading: str
    content: str


def get_retrieval_mode(override: RetrievalMode | None = None) -> RetrievalMode:
    raw = (override or os.environ.get("HARBORLINE_RETRIEVAL_MODE", DEFAULT_RETRIEVAL_MODE)).strip().lower()
    if raw not in ("lexical", "hybrid", "reranked"):
        return DEFAULT_RETRIEVAL_MODE
    return raw  # type: ignore[return-value]


def _abstain() -> AnswerResult:
    return AnswerResult(answer=ABSTAIN_MESSAGE, abstained=True, citations=[])


def _stem_token(token: str) -> str:
    if len(token) <= 3:
        return token
    for suffix in ("ances", "ance", "ences", "ence", "ings", "ing", "ies", "ied", "ed", "es", "s"):
        if token.endswith(suffix) and len(token) - len(suffix) >= 3:
            if suffix in ("ies", "ied"):
                return token[: -len(suffix)] + "y"
            return token[: -len(suffix)]
    return token


def _tokenize_content(text: str) -> list[str]:
    raw = _TOKEN_RE.findall(text.lower())
    return [tok for tok in raw if tok not in _STOPWORDS and (len(tok) > 1 or tok.isdigit())]


def _stemmed_set(text: str) -> set[str]:
    return {_stem_token(t) for t in _tokenize_content(text)}


def _build_fts_query(tokens: list[str]) -> str:
    seen: list[str] = []
    for tok in tokens:
        if tok not in seen:
            seen.append(tok)
    if not seen:
        return ""
    return " OR ".join(f'"{tok}"' for tok in seen)


def reciprocal_rank_fusion(
    ranked_lists: list[list[int]],
    k: int = DEFAULT_RRF_K,
) -> dict[int, float]:
    scores: dict[int, float] = {}
    for ranking in ranked_lists:
        for rank, item_id in enumerate(ranking, start=1):
            scores[item_id] = scores.get(item_id, 0.0) + (1.0 / (k + rank))
    return scores


def _retrieve_bm25_candidates(
    conn: sqlite3.Connection,
    pub_id: int,
    roles: tuple[str, ...],
    fts_query: str,
    limit: int = 25,
) -> list[CandidateHit]:
    if not roles or not fts_query:
        return []

    placeholders = ", ".join("?" for _ in roles)
    sql = f"""
        SELECT
            c.id AS chunk_id,
            c.parent_id AS parent_id,
            c.doc_row_id AS doc_row_id,
            d.doc_id AS doc_id,
            d.version AS version,
            c.text AS text,
            bm25(chunks_fts) AS bm25_rank
        FROM chunks_fts
        JOIN chunks c ON c.id = chunks_fts.rowid
        JOIN published_docs d ON d.id = c.doc_row_id
        WHERE chunks_fts MATCH ?
          AND c.publication_id = ?
          AND d.lifecycle = 'active'
          AND EXISTS (
              SELECT 1
              FROM doc_roles r
              WHERE r.doc_row_id = d.id
                AND r.role IN ({placeholders})
          )
        ORDER BY bm25_rank ASC
        LIMIT ?
    """
    rows = conn.execute(sql, [fts_query, pub_id, *roles, limit]).fetchall()
    return [
        CandidateHit(
            chunk_id=int(row["chunk_id"]),
            parent_id=int(row["parent_id"]),
            doc_row_id=int(row["doc_row_id"]),
            doc_id=str(row["doc_id"]),
            version=str(row["version"]),
            text=str(row["text"]),
            bm25_rank=idx,
            bm25_score=-float(row["bm25_rank"]),
        )
        for idx, row in enumerate(rows, start=1)
    ]


def _retrieve_dense_candidates(
    conn: sqlite3.Connection,
    pub_id: int,
    roles: tuple[str, ...],
    question: str,
    limit: int = 25,
) -> list[CandidateHit]:
    if not roles:
        return []

    placeholders = ", ".join("?" for _ in roles)
    sql = f"""
        SELECT
            c.id AS chunk_id,
            c.parent_id AS parent_id,
            c.doc_row_id AS doc_row_id,
            d.doc_id AS doc_id,
            d.version AS version,
            c.text AS text,
            c.embedding AS embedding
        FROM chunks c
        JOIN published_docs d ON d.id = c.doc_row_id
        WHERE c.publication_id = ?
          AND d.lifecycle = 'active'
          AND c.embedding IS NOT NULL
          AND EXISTS (
              SELECT 1
              FROM doc_roles r
              WHERE r.doc_row_id = d.id
                AND r.role IN ({placeholders})
          )
    """
    rows = conn.execute(sql, [pub_id, *roles]).fetchall()
    if not rows:
        return []

    q_vec = embed_query(question)
    scored: list[tuple[float, sqlite3.Row]] = []
    for row in rows:
        c_vec = bytes_to_vector(bytes(row["embedding"]))
        if c_vec.shape != q_vec.shape:
            continue
        sim = float(np.dot(q_vec, c_vec))
        scored.append((sim, row))

    scored.sort(key=lambda item: item[0], reverse=True)
    return [
        CandidateHit(
            chunk_id=int(row["chunk_id"]),
            parent_id=int(row["parent_id"]),
            doc_row_id=int(row["doc_row_id"]),
            doc_id=str(row["doc_id"]),
            version=str(row["version"]),
            text=str(row["text"]),
            dense_rank=idx,
            dense_score=sim,
        )
        for idx, (sim, row) in enumerate(scored[:limit], start=1)
    ]


def _load_authorized_parent(
    conn: sqlite3.Connection,
    parent_id: int,
    pub_id: int,
    roles: tuple[str, ...],
) -> _AuthorizedParent | None:
    if not roles:
        return None
    placeholders = ", ".join("?" for _ in roles)
    row = conn.execute(
        f"""
        SELECT
            p.id AS parent_id,
            p.doc_row_id AS doc_row_id,
            d.doc_id AS doc_id,
            d.version AS version,
            p.locator AS locator,
            p.heading AS heading,
            p.content AS content
        FROM parents p
        JOIN published_docs d ON d.id = p.doc_row_id
        WHERE p.id = ?
          AND p.publication_id = ?
          AND d.lifecycle = 'active'
          AND EXISTS (
              SELECT 1
              FROM doc_roles r
              WHERE r.doc_row_id = d.id
                AND r.role IN ({placeholders})
          )
        """,
        [parent_id, pub_id, *roles],
    ).fetchone()
    if row is None:
        return None
    return _AuthorizedParent(
        parent_id=int(row["parent_id"]),
        doc_row_id=int(row["doc_row_id"]),
        doc_id=str(row["doc_id"]),
        version=str(row["version"]),
        locator=str(row["locator"]),
        heading=str(row["heading"]),
        content=str(row["content"]),
    )


def _load_authorized_doc_text(
    conn: sqlite3.Connection,
    doc_row_id: int,
    pub_id: int,
    roles: tuple[str, ...],
) -> str:
    if not roles:
        return ""
    placeholders = ", ".join("?" for _ in roles)
    rows = conn.execute(
        f"""
        SELECT p.content
        FROM parents p
        JOIN published_docs d ON d.id = p.doc_row_id
        WHERE p.doc_row_id = ?
          AND p.publication_id = ?
          AND d.lifecycle = 'active'
          AND EXISTS (
              SELECT 1
              FROM doc_roles r
              WHERE r.doc_row_id = d.id
                AND r.role IN ({placeholders})
          )
        ORDER BY p.id ASC
        """,
        [doc_row_id, pub_id, *roles],
    ).fetchall()
    return "\n".join(str(r["content"]) for r in rows)


def _has_scope_contradiction(
    question: str,
    candidate_doc_id: str,
    full_doc_text: str,
) -> bool:
    doc_lower = full_doc_text.lower()
    doc_words = set(_TOKEN_RE.findall(doc_lower))
    q_lower = question.lower()
    q_words = set(_TOKEN_RE.findall(q_lower))

    explicit_ids = _DOC_ID_RE.findall(question)
    if explicit_ids:
        if candidate_doc_id.upper() not in {eid.upper() for eid in explicit_ids}:
            if not any(eid.lower() in doc_lower for eid in explicit_ids):
                return True

    for group_a, group_b in _GEO_SCOPE_GROUPS:
        q_a = bool(q_words & group_a)
        q_b = bool(q_words & group_b)
        d_a = bool(doc_words & group_a)
        d_b = bool(doc_words & group_b)
        if q_a and not q_b and d_b and not d_a:
            return True
        if q_b and not q_a and d_a and not d_b:
            return True

    q_dirs = q_words & _DIRECTION_TERMS
    if q_dirs:
        missing_dirs = q_dirs - doc_words
        if missing_dirs and (doc_words & _DIRECTION_TERMS):
            return True

    return False


def _compute_idf(
    query_stems: set[str],
    candidates: list[CandidateHit],
) -> dict[str, float]:
    n = max(len(candidates), 1)
    doc_freq: dict[str, int] = {stem: 0 for stem in query_stems}
    for cand in candidates:
        c_stems = _stemmed_set(cand.text)
        for stem in query_stems:
            if stem in c_stems:
                doc_freq[stem] += 1
    return {
        stem: math.log((n + 1.0) / (df + 1.0)) + 1.0
        for stem, df in doc_freq.items()
    }


def _extract_entity_stems(question: str) -> set[str]:
    entities: set[str] = set()
    for match in _ENTITY_RE.findall(question):
        for tok in _tokenize_content(match):
            entities.add(_stem_token(tok))
    return entities


def _score_lexical(
    candidate: CandidateHit,
    query_stems: set[str],
    entity_stems: set[str],
    doc_stems: set[str],
    idf_weights: dict[str, float],
) -> tuple[float, int]:
    chunk_stems = _stemmed_set(candidate.text)
    matched_chunk = query_stems & chunk_stems
    matched_doc_only = (query_stems & doc_stems) - chunk_stems

    chunk_idf = sum(idf_weights.get(s, 1.0) for s in matched_chunk)
    entity_idf = sum(idf_weights.get(s, 1.0) for s in (entity_stems & chunk_stems))
    doc_only_idf = sum(idf_weights.get(s, 1.0) for s in matched_doc_only)
    is_table_row = " | " in candidate.text and ":" in candidate.text
    row_bonus = 0.5 if is_table_row and len(matched_chunk) >= 2 else 0.0

    score = (chunk_idf * 2.5) + (entity_idf * 3.5) + (doc_only_idf * 0.4) + (candidate.bm25_score * 0.6) + row_bonus
    return score, len(matched_chunk)


def _rank_candidates(
    conn: sqlite3.Connection,
    pub_id: int,
    roles: tuple[str, ...],
    question: str,
    mode: RetrievalMode,
    rrf_k: int = DEFAULT_RRF_K,
    rerank_top_n: int = DEFAULT_RERANK_TOP_N,
) -> list[CandidateHit]:
    query_tokens = _tokenize_content(question)
    fts_query = _build_fts_query(query_tokens)
    query_stems = {_stem_token(t) for t in query_tokens}
    entity_stems = _extract_entity_stems(question)

    bm25_hits = _retrieve_bm25_candidates(conn, pub_id, roles, fts_query) if fts_query else []
    dense_hits = (
        _retrieve_dense_candidates(conn, pub_id, roles, question)
        if mode in ("hybrid", "reranked")
        else []
    )

    by_id: dict[int, CandidateHit] = {}
    for hit in bm25_hits:
        by_id[hit.chunk_id] = hit
    for hit in dense_hits:
        existing = by_id.get(hit.chunk_id)
        if existing is None:
            by_id[hit.chunk_id] = hit
        else:
            by_id[hit.chunk_id] = CandidateHit(
                chunk_id=existing.chunk_id,
                parent_id=existing.parent_id,
                doc_row_id=existing.doc_row_id,
                doc_id=existing.doc_id,
                version=existing.version,
                text=existing.text,
                bm25_rank=existing.bm25_rank,
                bm25_score=existing.bm25_score,
                dense_rank=hit.dense_rank,
                dense_score=hit.dense_score,
            )

    if not by_id:
        return []

    all_hits = list(by_id.values())
    doc_text_cache: dict[int, str] = {}
    doc_stems_cache: dict[int, set[str]] = {}
    valid_hits: list[CandidateHit] = []

    for hit in all_hits:
        if hit.doc_row_id not in doc_text_cache:
            full_text = _load_authorized_doc_text(conn, hit.doc_row_id, pub_id, roles)
            doc_text_cache[hit.doc_row_id] = full_text
            doc_stems_cache[hit.doc_row_id] = _stemmed_set(full_text)
        full_text = doc_text_cache[hit.doc_row_id]
        if not full_text:
            continue
        if _has_scope_contradiction(question, hit.doc_id, full_text):
            continue
        valid_hits.append(hit)

    if not valid_hits:
        return []

    valid_ids = {h.chunk_id for h in valid_hits}
    idf_weights = _compute_idf(query_stems, valid_hits)

    enriched: dict[int, CandidateHit] = {}
    for hit in valid_hits:
        lex_score, overlap = _score_lexical(
            hit,
            query_stems,
            entity_stems,
            doc_stems_cache[hit.doc_row_id],
            idf_weights,
        )
        enriched[hit.chunk_id] = CandidateHit(
            chunk_id=hit.chunk_id,
            parent_id=hit.parent_id,
            doc_row_id=hit.doc_row_id,
            doc_id=hit.doc_id,
            version=hit.version,
            text=hit.text,
            bm25_rank=hit.bm25_rank,
            bm25_score=hit.bm25_score,
            dense_rank=hit.dense_rank,
            dense_score=hit.dense_score,
            lexical_score=lex_score,
            chunk_overlap=overlap,
        )

    if mode == "lexical":
        ranked = sorted(enriched.values(), key=lambda h: h.lexical_score, reverse=True)
        return ranked

    bm25_order = [
        h.chunk_id
        for h in sorted(
            (h for h in enriched.values() if h.bm25_rank is not None),
            key=lambda h: h.lexical_score,
            reverse=True,
        )
    ]
    dense_order = [
        h.chunk_id
        for h in sorted(
            (h for h in enriched.values() if h.dense_rank is not None),
            key=lambda h: h.dense_score,
            reverse=True,
        )
    ]

    rrf_scores = reciprocal_rank_fusion([bm25_order, dense_order], k=rrf_k)
    fused: list[CandidateHit] = []
    for cid in valid_ids:
        if cid not in rrf_scores:
            continue
        hit = enriched[cid]
        fused.append(
            CandidateHit(
                chunk_id=hit.chunk_id,
                parent_id=hit.parent_id,
                doc_row_id=hit.doc_row_id,
                doc_id=hit.doc_id,
                version=hit.version,
                text=hit.text,
                bm25_rank=hit.bm25_rank,
                bm25_score=hit.bm25_score,
                dense_rank=hit.dense_rank,
                dense_score=hit.dense_score,
                rrf_score=rrf_scores[cid],
                lexical_score=hit.lexical_score,
                chunk_overlap=hit.chunk_overlap,
            )
        )

    fused.sort(key=lambda h: (h.rrf_score, h.dense_score, h.lexical_score), reverse=True)
    if mode == "hybrid" or not fused:
        return fused

    rerank_pool = fused[:rerank_top_n]
    rr_scores = rerank_passages(question, [h.text for h in rerank_pool])
    reranked = [
        CandidateHit(
            chunk_id=hit.chunk_id,
            parent_id=hit.parent_id,
            doc_row_id=hit.doc_row_id,
            doc_id=hit.doc_id,
            version=hit.version,
            text=hit.text,
            bm25_rank=hit.bm25_rank,
            bm25_score=hit.bm25_score,
            dense_rank=hit.dense_rank,
            dense_score=hit.dense_score,
            rrf_score=hit.rrf_score,
            rerank_score=rr_score,
            lexical_score=hit.lexical_score,
            chunk_overlap=hit.chunk_overlap,
        )
        for hit, rr_score in zip(rerank_pool, rr_scores)
    ]
    reranked.sort(key=lambda h: (h.rerank_score if h.rerank_score is not None else -1e9, h.rrf_score), reverse=True)
    return reranked


def _passes_evidence_gate(hit: CandidateHit, query_stem_count: int, mode: RetrievalMode) -> bool:
    min_overlap = 1 if query_stem_count <= 1 else 2
    has_lexical_support = hit.chunk_overlap >= min_overlap and hit.lexical_score >= 3.5

    if mode == "lexical":
        return has_lexical_support

    if mode == "hybrid":
        return hit.dense_score >= 0.67 or has_lexical_support

    rr_score = hit.rerank_score if hit.rerank_score is not None else -1e9
    if rr_score >= -4.0 and (hit.dense_score >= 0.58 or has_lexical_support):
        return True
    if rr_score >= -7.5 and hit.dense_score >= 0.67:
        return True
    return False


def _extract_concise_answer(candidate: CandidateHit, parent: _AuthorizedParent) -> str:
    if " | " in candidate.text and " — " in candidate.text:
        row_part = candidate.text.rsplit(" — ", 1)[-1].strip()
        if ":" in row_part:
            fields = [part.strip() for part in row_part.split(" | ") if part.strip()]
            return "; ".join(fields) + "."

    body_lines = [
        line.strip()
        for line in parent.content.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    if body_lines:
        return " ".join(body_lines)

    if ": " in candidate.text:
        return candidate.text.split(": ", 1)[1].strip()
    return candidate.text.strip()


def search_candidates(
    question: str,
    roles: tuple[str, ...],
    *,
    mode: RetrievalMode | None = None,
    index_path: str | Path | None = None,
    top_k: int = 5,
) -> list[CandidateHit]:
    cleaned = question.strip()
    if not cleaned or not roles:
        return []
    resolved_mode = get_retrieval_mode(mode)
    conn = connect(index_path)
    try:
        init_db(conn)
        conn.execute("BEGIN DEFERRED;")
        try:
            pub_id = get_current_publication_id(conn)
            if pub_id is None:
                return []
            return _rank_candidates(conn, pub_id, roles, cleaned, resolved_mode)[:top_k]
        finally:
            conn.execute("ROLLBACK;")
    finally:
        conn.close()


def answer_question(
    question: str,
    roles: tuple[str, ...],
    index_path: str | Path | None = None,
    *,
    mode: RetrievalMode | None = None,
) -> AnswerResult:
    cleaned_question = question.strip()
    if not cleaned_question or not roles:
        return _abstain()

    query_tokens = _tokenize_content(cleaned_question)
    if not query_tokens:
        return _abstain()
    query_stems = {_stem_token(t) for t in query_tokens}
    resolved_mode = get_retrieval_mode(mode)

    conn = connect(index_path)
    try:
        init_db(conn)
        conn.execute("BEGIN DEFERRED;")
        try:
            pub_id = get_current_publication_id(conn)
            if pub_id is None:
                return _abstain()

            ranked = _rank_candidates(conn, pub_id, roles, cleaned_question, resolved_mode)
            if not ranked:
                return _abstain()

            best = ranked[0]
            if not _passes_evidence_gate(best, len(query_stems), resolved_mode):
                return _abstain()

            parent = _load_authorized_parent(conn, best.parent_id, pub_id, roles)
            if parent is None:
                return _abstain()

            answer_text = _extract_concise_answer(best, parent)
            if not answer_text:
                return _abstain()

            return AnswerResult(
                answer=answer_text,
                abstained=False,
                citations=[
                    Citation(
                        doc_id=parent.doc_id,
                        version=parent.version,
                        locator=parent.locator,
                    )
                ],
            )
        finally:
            conn.execute("ROLLBACK;")
    finally:
        conn.close()
