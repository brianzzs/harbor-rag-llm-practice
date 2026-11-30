from __future__ import annotations

import threading
from pathlib import Path

from app.db import connect
from app.retrieval import answer_question, reciprocal_rank_fusion, search_candidates
from app.sync import run_sync
from lab.source import SourceServer


def test_rrf_prefers_consensus_over_single_retriever_outlier() -> None:
    bm25_order = [10, 20, 30]
    dense_order = [40, 50, 30]
    scores = reciprocal_rank_fusion([bm25_order, dense_order], k=60)

    # Chunk 30 ranked #3 in both lists should easily beat chunk 10 (#1 in BM25 only)
    assert scores[30] > scores[10]
    assert scores[30] > scores[40]
    assert scores[10] == scores[40]


def test_hybrid_and_reranked_handle_paraphrases_acls_and_abstention(tmp_path: Path) -> None:
    server = SourceServer(0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    source_url = f"http://127.0.0.1:{server.server_port}"
    index_path = tmp_path / "hybrid.sqlite3"

    try:
        first = run_sync(source_url=source_url, index_path=str(index_path))
        assert first["parsed"] == 9
        assert first["indexed_chunks"] > 0

        conn = connect(index_path)
        embedded_count = conn.execute(
            "SELECT COUNT(*) AS n FROM chunks WHERE embedding IS NOT NULL"
        ).fetchone()["n"]
        assert embedded_count == first["indexed_chunks"]
        conn.close()

        # Hard paraphrase: "crushed box" -> Visible parcel damage (48 hours)
        crushed_reranked = answer_question(
            "How long do I have to file a claim for a crushed box?",
            roles=("support",),
            index_path=index_path,
            mode="reranked",
        )
        assert crushed_reranked.abstained is False
        assert "48 hours" in crushed_reranked.answer
        assert crushed_reranked.citations[0].doc_id == "CLM-220"

        # Hard paraphrase: "package that ended up on the wrong belt" -> Lane Q7
        belt_reranked = answer_question(
            "Where should I bring a package that ended up on the wrong belt?",
            roles=("dispatch",),
            index_path=index_path,
            mode="reranked",
        )
        assert belt_reranked.abstained is False
        assert "Q7" in belt_reranked.answer
        assert belt_reranked.citations[0].doc_id == "HUB-307"

        # Dense + RRF + rerank must still strictly enforce ACLs
        dispatch_hits = search_candidates(
            "What override reference goes in the vendor billing exception ticket?",
            roles=("dispatch",),
            mode="reranked",
            index_path=index_path,
        )
        assert all(hit.doc_id != "ESC-901" for hit in dispatch_hits)

        forbidden = answer_question(
            "What override reference goes in the vendor billing exception ticket?",
            roles=("dispatch",),
            index_path=index_path,
            mode="reranked",
        )
        assert forbidden.abstained is True
        assert forbidden.citations == []

        # Totally unrelated query still abstains cleanly
        unrelated = answer_question(
            "What is the recipe for chocolate cake?",
            roles=("supervisor",),
            index_path=index_path,
            mode="reranked",
        )
        assert unrelated.abstained is True
        assert unrelated.citations == []
    finally:
        server.shutdown()
        server.server_close()
