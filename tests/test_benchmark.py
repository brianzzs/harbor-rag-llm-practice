from __future__ import annotations

from app.benchmark import format_report, run_benchmark


def test_retrieval_benchmark_compares_modes_with_zero_leaks() -> None:
    report = run_benchmark()
    modes = report["modes"]

    for name in ("lexical", "hybrid", "reranked"):
        overall = modes[name]["overall"]
        assert overall["permission_leaks"] == 0
        assert overall["abstention_accuracy"] == 1.0
        assert modes[name]["by_category"]["exact_codes"]["answer_accuracy"] == 1.0

    lex_para = modes["lexical"]["by_category"]["paraphrases"]
    hyb_para = modes["hybrid"]["by_category"]["paraphrases"]
    rer_para = modes["reranked"]["by_category"]["paraphrases"]

    assert hyb_para["answer_accuracy"] > lex_para["answer_accuracy"]
    assert rer_para["answer_accuracy"] >= hyb_para["answer_accuracy"]
    assert rer_para["mrr"] >= hyb_para["mrr"] > lex_para["mrr"]

    rendered = format_report(report)
    assert "Harborline Retrieval Benchmark" in rendered
    assert "paraphrases" in rendered
