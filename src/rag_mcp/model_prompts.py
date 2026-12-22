"""Prompt table: the query and document prompts each embedding model expects.

Spec ``docker-deploy-hardening``, Requirement 13. The table is keyed by the
**exact** model id, with no model-family or pattern matching, so
``BAAI/bge-small-en-v1.5`` and ``BAAI/bge-m3`` are distinct entries.

Every shipped document prompt is empty: the collection stamp records no
document prompt, so a change of it would need a reindex that the mismatch
guard does not detect (R13.13).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ModelPrompts:
    query: str
    document: str


PROMPT_TABLE: dict[str, ModelPrompts] = {
    "BAAI/bge-m3": ModelPrompts(query="", document=""),
    "BAAI/bge-small-en-v1.5": ModelPrompts(
        query="Represent this sentence for searching relevant passages: ", document=""
    ),
}


def resolve_query_instruction(model_id: str, configured: str | None) -> str:
    """The effective query instruction (R13.1-R13.4).

    1. ``configured`` is a string, including "": used verbatim.
    2. ``configured`` is None (key absent or null) and the model is in the
       table: the table's query prompt, which may be "".
    3. ``configured`` is None and the model is not in the table: "".
    """
    if configured is not None:
        return configured
    entry = PROMPT_TABLE.get(model_id)
    return entry.query if entry is not None else ""


def document_prompt(model_id: str) -> str:
    """The document prompt prepended by ``EmbeddingGenerator.encode()``, ""
    for a model with no entry (R13.8)."""
    entry = PROMPT_TABLE.get(model_id)
    return entry.document if entry is not None else ""


def prompt_warning(model_id: str, configured: str | None) -> str | None:
    """The one startup warning of R13.4 or R13.12, or None.

    R13.4: no configured value and no table entry. R13.12: a configured value
    that differs from the table's query prompt for the model.
    """
    entry = PROMPT_TABLE.get(model_id)
    if configured is None:
        if entry is None:
            return (
                f"Embedding model {model_id!r} has no entry in the prompt table, so no query "
                f"instruction is used. Set embedding.query_instruction in config.yaml if the "
                f"model needs one."
            )
        return None
    if entry is not None and configured != entry.query:
        return (
            f"embedding.query_instruction is set to {configured!r} for model {model_id!r}, but "
            f"the prompt table value for that model is {entry.query!r}. The configured value is used."
        )
    return None
