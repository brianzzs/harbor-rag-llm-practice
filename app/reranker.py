"""Local ONNX cross-encoder reranker via FastEmbed."""

from __future__ import annotations

import os
from functools import lru_cache

from fastembed.rerank.cross_encoder import TextCrossEncoder

DEFAULT_RERANKER_MODEL = "Xenova/ms-marco-MiniLM-L-6-v2"


def get_reranker_model_name() -> str:
    return os.environ.get("HARBORLINE_RERANKER_MODEL", DEFAULT_RERANKER_MODEL)


@lru_cache(maxsize=2)
def _load_reranker_model(model_name: str) -> TextCrossEncoder:
    return TextCrossEncoder(model_name=model_name)


def rerank_passages(
    query: str,
    passages: list[str],
    model_name: str | None = None,
) -> list[float]:
    if not passages:
        return []
    model = _load_reranker_model(model_name or get_reranker_model_name())
    return [float(score) for score in model.rerank(query, passages)]
