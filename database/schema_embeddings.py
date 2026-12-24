import os
from threading import RLock

import numpy as np


_DEFAULT_MODEL_NAME = "sentence-transformers/all-MiniLM-L6-v2"
_DEFAULT_SIMILARITY_THRESHOLD = 0.35
_MODEL = None
_MODEL_NAME = None
_MODEL_LOCK = RLock()
_INDEX_SCHEMA_KEY = None
_INDEX = None
_INDEX_LOCK = RLock()


def invalidate_schema_index():
    global _INDEX, _INDEX_SCHEMA_KEY
    with _INDEX_LOCK:
        _INDEX = None
        _INDEX_SCHEMA_KEY = None


def _configured_model_name():
    return os.getenv(
        "SCHEMA_EMBEDDING_MODEL",
        _DEFAULT_MODEL_NAME,
    ).strip()


def _get_embedding_model():
    global _MODEL, _MODEL_NAME

    model_name = _configured_model_name()
    if not model_name:
        raise ValueError("SCHEMA_EMBEDDING_MODEL cannot be empty.")

    with _MODEL_LOCK:
        if _MODEL is None or _MODEL_NAME != model_name:
            from sentence_transformers import SentenceTransformer

            _MODEL = SentenceTransformer(model_name)
            _MODEL_NAME = model_name
        return _MODEL


def _similarity_threshold():
    raw_threshold = os.getenv(
        "SCHEMA_SIMILARITY_THRESHOLD",
        str(_DEFAULT_SIMILARITY_THRESHOLD),
    )
    try:
        threshold = float(raw_threshold)
    except ValueError as exc:
        raise ValueError(
            "SCHEMA_SIMILARITY_THRESHOLD must be a number between -1 and 1."
        ) from exc
    if not -1 <= threshold <= 1:
        raise ValueError(
            "SCHEMA_SIMILARITY_THRESHOLD must be between -1 and 1."
        )
    return threshold


def _table_document(table_name, details):
    parts = [table_name.replace(".", " ").replace("_", " ")]
    for column in details.get("columns", []):
        parts.extend(
            (
                str(column.get("name", "")).replace("_", " "),
                str(column.get("type", "")),
            )
        )
    parts.extend(details.get("primary_keys", []))
    for foreign_key in details.get("foreign_keys", []):
        parts.append(str(foreign_key.get("references", "")).replace(".", " "))
        parts.extend(foreign_key.get("columns", []))
        parts.extend(foreign_key.get("referred_columns", []))
    return " ".join(parts)


class SchemaEmbeddingIndex:
    """Local semantic embeddings of database schema metadata."""

    def __init__(self, schema, embedding_model=None):
        self.embedding_model = embedding_model or _get_embedding_model()
        self.tables = list(schema)
        documents = [
            _table_document(table, schema[table])
            for table in self.tables
        ]
        self.vectors = self.embedding_model.encode(
            documents,
            convert_to_numpy=True,
            normalize_embeddings=True,
        )

    def search(self, query, limit=8):
        if not query.strip():
            return []

        query_vector = np.asarray(
            self.embedding_model.encode(
                [query],
                convert_to_numpy=True,
                normalize_embeddings=True,
            )[0],
            dtype=float,
        )
        vectors = np.asarray(self.vectors, dtype=float)
        if vectors.ndim != 2 or query_vector.ndim != 1:
            raise ValueError(
                "The embedding model returned vectors in an unexpected shape."
            )
        if vectors.shape[1] != query_vector.shape[0]:
            raise ValueError(
                "The embedding model returned vectors with different dimensions."
            )
        scores = vectors @ query_vector
        threshold = _similarity_threshold()
        ranked = sorted(
            (
                (float(score), table)
                for score, table in zip(scores, self.tables)
            ),
            key=lambda result: (-result[0], result[1]),
        )
        return [
            (score, table)
            for score, table in ranked[:limit]
            if score >= threshold
        ]


def find_relevant_schema(schema, query, limit=8):
    if not schema or limit <= 0:
        return {}

    global _INDEX, _INDEX_SCHEMA_KEY
    model_name = _configured_model_name()
    schema_key = (
        model_name,
        tuple(
            (table, repr(schema[table]))
            for table in sorted(schema)
        ),
    )
    with _INDEX_LOCK:
        if _INDEX is None or schema_key != _INDEX_SCHEMA_KEY:
            _INDEX = SchemaEmbeddingIndex(schema)
            _INDEX_SCHEMA_KEY = schema_key
        ranked = _INDEX.search(query, limit=limit)
    if not ranked:
        return {}

    selected = [table for _, table in ranked]
    selected_set = set(selected)
    for table in selected:
        for foreign_key in schema[table].get("foreign_keys", []):
            reference = foreign_key.get("references")
            if (
                reference in schema
                and reference not in selected_set
                and len(selected) < limit
            ):
                selected.append(reference)
                selected_set.add(reference)

    return {
        table: schema[table]
        for table in schema
        if table in selected_set
    }