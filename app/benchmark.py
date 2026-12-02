"""Compare lexical, hybrid (RRF), and reranked retrieval on exact codes, paraphrases, and abstentions."""

from __future__ import annotations

import argparse
import json
import math
import tempfile
import time
from pathlib import Path
from typing import Any

from app.embeddings import embed_query
from app.reranker import rerank_passages
from app.retrieval import CandidateHit, RetrievalMode, answer_question, search_candidates
from app.sync import run_sync
from lab.identity import PERSONAS
from lab.runtime import running_source

DEFAULT_CASES_PATH = Path(__file__).resolve().parents[1] / "eval" / "benchmark_cases.json"
MODES: tuple[RetrievalMode, ...] = ("lexical", "hybrid", "reranked")


def _hit_matches_case(hit: CandidateHit, case: dict[str, Any]) -> bool:
    expected_doc = case.get("expected_doc_id")
    if expected_doc and hit.doc_id != expected_doc:
        return False
    text_lower = " ".join(hit.text.casefold().split())
    return all(term.casefold() in text_lower for term in case.get("contains", []))


def _answer_matches_case(answer_text: str, citations: list[dict[str, str]], abstained: bool, case: dict[str, Any]) -> tuple[bool, bool]:
    expect_abstain = bool(case.get("abstain", False))
    combined = (answer_text + " " + json.dumps(citations)).casefold()
    leaked = any(term.casefold() in combined for term in case.get("excludes", []))

    if expect_abstain:
        passed = abstained and not citations and not leaked
        return passed, leaked

    if abstained or not citations:
        return False, leaked

    expected_doc = case.get("expected_doc_id")
    doc_ok = all(c.get("doc_id") == expected_doc for c in citations) if expected_doc else True
    normalized = " ".join(answer_text.casefold().split())
    terms_ok = all(term.casefold() in normalized for term in case.get("contains", []))
    return (doc_ok and terms_ok and not leaked), leaked


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return ordered[idx]


def _evaluate_mode(
    cases: list[dict[str, Any]],
    mode: RetrievalMode,
    index_path: Path,
) -> dict[str, Any]:
    per_case: list[dict[str, Any]] = []
    latencies_ms: list[float] = []
    permission_leaks = 0

    for case in cases:
        roles = PERSONAS[case["persona"]]
        question = case["question"]
        forbidden_docs = set(case.get("forbidden_doc_ids", []))

        hits = search_candidates(question, roles, mode=mode, index_path=index_path, top_k=5)
        t0 = time.perf_counter()
        result = answer_question(question, roles, index_path=index_path, mode=mode)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        latencies_ms.append(elapsed_ms)

        candidate_leak = any(h.doc_id in forbidden_docs for h in hits)
        passed, answer_leak = _answer_matches_case(
            result.answer,
            [c.as_dict() for c in result.citations],
            result.abstained,
            case,
        )
        if candidate_leak or answer_leak:
            permission_leaks += 1

        rank: int | None = None
        if not case.get("abstain", False):
            for idx, hit in enumerate(hits, start=1):
                if _hit_matches_case(hit, case):
                    rank = idx
                    break

        per_case.append(
            {
                "id": case["id"],
                "category": case["category"],
                "abstain": bool(case.get("abstain", False)),
                "rank": rank,
                "passed": passed,
                "leaked": candidate_leak or answer_leak,
                "latency_ms": round(elapsed_ms, 2),
                "top_doc": hits[0].doc_id if hits else None,
            }
        )

    def _summarize(subset: list[dict[str, Any]]) -> dict[str, Any]:
        answerable = [c for c in subset if not c["abstain"]]
        abstentions = [c for c in subset if c["abstain"]]
        n_ans = len(answerable)
        n_abs = len(abstentions)

        recall_at_1 = sum(1 for c in answerable if c["rank"] == 1) / n_ans if n_ans else None
        recall_at_3 = sum(1 for c in answerable if c["rank"] is not None and c["rank"] <= 3) / n_ans if n_ans else None
        mrr = sum((1.0 / c["rank"]) if c["rank"] else 0.0 for c in answerable) / n_ans if n_ans else None
        answer_acc = sum(1 for c in answerable if c["passed"]) / n_ans if n_ans else None
        abstain_acc = sum(1 for c in abstentions if c["passed"]) / n_abs if n_abs else None

        return {
            "count": len(subset),
            "recall_at_1": round(recall_at_1, 4) if recall_at_1 is not None else None,
            "recall_at_3": round(recall_at_3, 4) if recall_at_3 is not None else None,
            "mrr": round(mrr, 4) if mrr is not None else None,
            "answer_accuracy": round(answer_acc, 4) if answer_acc is not None else None,
            "abstention_accuracy": round(abstain_acc, 4) if abstain_acc is not None else None,
        }

    categories = sorted({c["category"] for c in per_case})
    by_category = {
        cat: _summarize([c for c in per_case if c["category"] == cat])
        for cat in categories
    }
    overall = _summarize(per_case)
    overall["permission_leaks"] = permission_leaks
    overall["avg_latency_ms"] = round(sum(latencies_ms) / max(len(latencies_ms), 1), 2)
    overall["p95_latency_ms"] = round(_percentile(latencies_ms, 95), 2)

    return {
        "mode": mode,
        "overall": overall,
        "by_category": by_category,
        "cases": per_case,
    }


def run_benchmark(cases_path: Path = DEFAULT_CASES_PATH) -> dict[str, Any]:
    cases = json.loads(cases_path.read_text(encoding="utf-8"))
    # Warm up local ONNX models so timings measure steady-state query latency.
    embed_query("warmup query")
    rerank_passages("warmup query", ["warmup passage"])

    with tempfile.TemporaryDirectory() as tmp_dir:
        index_path = Path(tmp_dir) / "benchmark.sqlite3"
        with running_source() as source_url:
            run_sync(source_url=source_url, index_path=str(index_path))

        results = {
            mode: _evaluate_mode(cases, mode, index_path)
            for mode in MODES
        }

    return {
        "cases_file": str(cases_path),
        "total_cases": len(cases),
        "modes": results,
    }


def _fmt_pct(val: float | None) -> str:
    return "-" if val is None else f"{val * 100:5.1f}%"


def _fmt_num(val: float | None) -> str:
    return "-" if val is None else f"{val:.3f}"


def format_report(report: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append(f"Harborline Retrieval Benchmark ({report['total_cases']} cases)")
    lines.append("")
    lines.append(
        f"{'Mode':<10} {'Category':<13} {'R@1':>7} {'R@3':>7} {'MRR':>7} {'AnsAcc':>8} {'AbsAcc':>8} {'Leaks':>6} {'P95ms':>7}"
    )
    lines.append("-" * 82)

    for mode in MODES:
        m = report["modes"][mode]
        ov = m["overall"]
        lines.append(
            f"{mode:<10} {'OVERALL':<13} {_fmt_pct(ov['recall_at_1']):>7} {_fmt_pct(ov['recall_at_3']):>7} "
            f"{_fmt_num(ov['mrr']):>7} {_fmt_pct(ov['answer_accuracy']):>8} {_fmt_pct(ov['abstention_accuracy']):>8} "
            f"{ov['permission_leaks']:>6d} {ov['p95_latency_ms']:>7.1f}"
        )
        for cat in ("exact_codes", "paraphrases", "abstentions"):
            c = m["by_category"].get(cat)
            if not c:
                continue
            lines.append(
                f"{'':<10} {cat:<13} {_fmt_pct(c['recall_at_1']):>7} {_fmt_pct(c['recall_at_3']):>7} "
                f"{_fmt_num(c['mrr']):>7} {_fmt_pct(c['answer_accuracy']):>8} {_fmt_pct(c['abstention_accuracy']):>8} "
                f"{'-':>6} {'-':>7}"
            )
        lines.append("-" * 82)

    lex_cases = {c["id"]: c for c in report["modes"]["lexical"]["cases"]}
    hyb_cases = {c["id"]: c for c in report["modes"]["hybrid"]["cases"]}
    rer_cases = {c["id"]: c for c in report["modes"]["reranked"]["cases"]}

    diffs: list[str] = []
    for cid in lex_cases:
        l_ok, h_ok, r_ok = lex_cases[cid]["passed"], hyb_cases[cid]["passed"], rer_cases[cid]["passed"]
        l_rk, h_rk, r_rk = lex_cases[cid]["rank"], hyb_cases[cid]["rank"], rer_cases[cid]["rank"]
        if (l_ok, l_rk) != (h_ok, h_rk) or (h_ok, h_rk) != (r_ok, r_rk):
            diffs.append(
                f"  - {cid:<28} lexical=(pass={l_ok}, rank={l_rk}) | hybrid=(pass={h_ok}, rank={h_rk}) | reranked=(pass={r_ok}, rank={r_rk})"
            )

    if diffs:
        lines.append("")
        lines.append("Per-case differences across modes:")
        lines.extend(diffs)

    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Benchmark lexical vs. hybrid vs. reranked retrieval.")
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES_PATH)
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args()

    report = run_benchmark(args.cases)
    if args.as_json:
        print(json.dumps(report, indent=2))
    else:
        print(format_report(report))


if __name__ == "__main__":
    main()
