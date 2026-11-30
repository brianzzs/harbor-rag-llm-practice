"""Local ONNX bi-encoder embeddings via FastEmbed."""

from __future__ import annotations

import hashlib
import os
from functools import lru_cache

import numpy as np
from fastembed import TextEmbedding

DEFAULT_EMBEDDING_MODEL = "BAAI/bge-small-en-v1.5"


def get_embedding_model_name() -> str:
    return os.environ.get("HARBORLINE_EMBEDDING_MODEL", DEFAULT_EMBEDDING_MODEL)


@lru_cache(maxsize=2)
def _load_embedding_model(model_name: str) -> TextEmbedding:
    return TextEmbedding(model_name=model_name)


def text_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _normalize(vec: np.ndarray) -> np.ndarray:
    arr = np.asarray(vec, dtype=np.float32)
    norm = float(np.linalg.norm(arr))
    if norm > 0.0:
        arr = arr / norm
    return arr


def vector_to_bytes(vec: np.ndarray) -> bytes:
    return _normalize(vec).tobytes()


def bytes_to_vector(blob: bytes) -> np.ndarray:
    return np.frombuffer(blob, dtype=np.float32)


def embed_passages(texts: list[str], model_name: str | None = None) -> list[bytes]:
    if not texts:
        return []
    model = _load_embedding_model(model_name or get_embedding_model_name())
    return [vector_to_bytes(vec) for vec in model.embed(texts)]


def embed_query(query: str, model_name: str | None = None) -> np.ndarray:
    model = _load_embedding_model(model_name or get_embedding_model_name())
    vec = next(iter(model.query_embed(query)))
    return _normalize(vec)
