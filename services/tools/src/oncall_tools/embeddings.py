"""Text embeddings for semantic search, computed locally on CPU (ONNX, no network)."""

from typing import Protocol

from oncall_common.db.models import EMBEDDING_DIM


class Embedder(Protocol):
    model: str

    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


class FastEmbedder:
    """fastembed with a model baked into the image; loading it takes a few seconds, so it is
    done once when the tool server starts."""

    def __init__(self, model: str, cache_dir: str | None = None, threads: int = 2) -> None:
        from fastembed import TextEmbedding

        self.model = model
        self._model = TextEmbedding(model_name=model, cache_dir=cache_dir, threads=threads)
        if self._model.embedding_size != EMBEDDING_DIM:
            raise ValueError(
                f"{model} has {self._model.embedding_size} dimensions; chunks store {EMBEDDING_DIM}"
            )

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [vector.tolist() for vector in self._model.passage_embed(texts)]

    def embed_query(self, text: str) -> list[float]:
        return next(iter(self._model.query_embed(text))).tolist()
