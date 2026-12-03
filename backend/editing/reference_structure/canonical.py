"""Canonical serialization and hashing primitives (CP-6B.0).

The rule matches ``backend.app.composition.canonical_hash``: ``json.dumps`` with sorted
keys, ``ensure_ascii=False`` and ``allow_nan=False``, encoded as UTF-8, hashed with
SHA-256. It is re-implemented here because ``backend/editing`` does not import
``backend/app``; a test asserts equality. Values are checked first, so a non-finite
number, a non-string key or a non-JSON value raises ``structure_invalid``.
"""

from __future__ import annotations

import hashlib
import json
import math

from .errors import StructureError

APPROVAL_KEY = "approval"


def _check(value, path: str) -> None:
    if value is None or isinstance(value, (bool, str)):
        return
    if isinstance(value, int):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise StructureError("structure_invalid", path or "value")
        return
    if isinstance(value, dict):
        for k, v in value.items():
            if not isinstance(k, str):
                raise StructureError("structure_invalid", path or "value")
            _check(v, f"{path}.{k}" if path else k)
        return
    if isinstance(value, (list, tuple)):
        for i, v in enumerate(value):
            _check(v, f"{path}[{i}]")
        return
    raise StructureError("structure_invalid", path or "value")


def canonical_bytes(value) -> bytes:
    _check(value, "")
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    if not isinstance(data, (bytes, bytearray)):
        raise StructureError("structure_invalid", "data")
    return hashlib.sha256(bytes(data)).hexdigest()


def canonical_hash(value) -> str:
    return sha256_hex(canonical_bytes(value))


def content_hash(document: dict) -> str:
    """Content_Hash: canonical hash of the document without its top-level ``approval``."""
    if not isinstance(document, dict):
        raise StructureError("structure_invalid", "document")
    return canonical_hash({k: v for k, v in document.items() if k != APPROVAL_KEY})
