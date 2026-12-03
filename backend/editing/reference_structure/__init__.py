"""Reference Structure Interpretation (CP-6B.0): human-reviewed structure on top of ReferenceGrammarV1.

Checkpoint A provides the domain models, canonical hashing primitives, interpretation
parameters, the read-only analysis binding with its candidate inventory, and review
validation. Interpretation, approval, rhythm export and the CLI follow in later checkpoints.
Stdlib only; reads JSON bytes only and never opens media.
"""

from __future__ import annotations

from .errors import CODES, StructureError

INTERPRETER_VERSION = "reference-structure/0.1.0"

__all__ = ["CODES", "INTERPRETER_VERSION", "StructureError"]
