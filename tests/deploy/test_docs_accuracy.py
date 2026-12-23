"""Spec docker-deploy-hardening, task 9.3: the model change procedure lives in
one document, doc/MODEL_CHANGE.md, and its message table matches the messages
the code prints (Requirement 8)."""

import re
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).parent.parent.parent
sys.path.insert(0, str(_REPO / "src"))

from rag_mcp.collection_stamp import (
    CollectionDeleteError,
    CollectionStamp,
    Reason,
    StampMismatchError,
    StampWriteError,
    StoredDimUnreadableError,
)

DOC = _REPO / "doc/MODEL_CHANGE.md"
CONFIGURED = CollectionStamp("BAAI/bge-m3", 1024, "")


def _doc() -> str:
    return DOC.read_text(encoding="utf-8")


def _flat(text: str) -> str:
    return " ".join(text.split())


@pytest.mark.parametrize(
    "statement",
    [
        "A model change needs a reset reindex of every affected collection.",  # R8.2
        "The container reads `/app/data/config.yaml` in the data volume (`RAG_CONFIG_PATH`).",  # R8.3
        "The `config/` files in the repository only seed a new, empty volume. Once the volume holds a "
        "`config.yaml`, editing the repository files changes nothing.",  # R8.4
        "Rebuilding the image does not change the model.",  # R8.5
        "A model that is not in the image needs either a rebuild that includes it, or a run with offline "
        "mode turned off.",  # R8.6
    ],
)
def test_the_required_statements_are_there(statement):
    assert statement in _flat(_doc())


def _steps(section: str) -> list[str]:
    text = _doc().split(f"## Steps: {section}", 1)[1].split("\n## ", 1)[0]
    return re.findall(r"^\d+\. (.+(?:\n   .+)*)", text, flags=re.M)


def test_the_docker_steps_are_ordered_and_each_names_its_command():
    """R8.7. The Docker steps are the ones with a command each: the edit
    happens inside a container and the restart is the MCP client's."""
    steps = _steps("Docker")
    assert len(steps) == 5
    for step in steps[:4]:
        assert re.search(r"`(docker [^`]+)`", step), step
    assert "--reset" in steps[3]


@pytest.mark.parametrize("section, command", [
    ("pip, uvx or `uv tool install`", "`rag-mcp index --reset`"),
    ("repository checkout", "`python indexer.py --reset`"),
])
def test_the_other_install_modes_reset_reindex(section, command):
    assert any(command in step for step in _steps(section))


# One message of each family, built by the code that prints it (R8.8).
MESSAGES = {
    "model mismatch": str(StampMismatchError("rag_docs", "docs", CONFIGURED, frozenset({Reason.MODEL_ID_MISMATCH}),
                                             stamped_model="BAAI/bge-small-en-v1.5", stamped_dim=1024)),
    "dimension mismatch": str(StampMismatchError("rag_docs", "docs", CONFIGURED, frozenset({Reason.DIMENSION_MISMATCH}),
                                                 stamped_model="BAAI/bge-m3", stamped_dim=384)),
    "unstamped mismatch": str(StampMismatchError("rag_docs", "docs", CONFIGURED, frozenset({Reason.UNSTAMPED_DIM_MISMATCH}),
                                                 stored_dim=384)),
    "chromadb rejection": str(StampMismatchError.from_dimension_rejection("rag_docs", "docs", CONFIGURED, 384)),
    "unreadable dimension": str(StoredDimUnreadableError("rag_docs", 9000)),
    "stamp write": str(StampWriteError("rag_docs", "rag:embedding_dim")),
    "reset failure": str(CollectionDeleteError("rag_docs", RuntimeError("database is locked"))),
}
# The fixed part of each message, as the table quotes it.
FIXED = {
    "model mismatch": "Collection 'rag_docs' was indexed with embedding model ",
    "dimension mismatch": "Collection 'rag_docs' was indexed with embedding dimension ",
    "unstamped mismatch": "Collection 'rag_docs' has no embedding stamp and its stored vectors have dimension 384, but ",
    "chromadb rejection": "ChromaDB rejected a write to collection 'rag_docs' ",
    "unreadable dimension": "Collection 'rag_docs' has no embedding stamp and its stored vectors have dimension 9000, outside the valid range 1 to 8192",
    "stamp write": "Could not write the embedding stamp of collection 'rag_docs' ",
    "reset failure": "Could not reset collection 'rag_docs' ",
}


@pytest.mark.parametrize("family", list(MESSAGES))
def test_every_message_family_is_in_the_table(family):
    message = MESSAGES[family]
    fixed = FIXED[family]
    assert message.startswith(fixed.rstrip(" ")) or fixed.rstrip(" ") in message, message
    quoted = fixed.replace("'rag_docs'", "'<collection>'").replace("384", "N").replace("9000", "N")
    assert quoted.rstrip(" ") in _doc(), f"{family}: {quoted!r} is not in the table"


def test_the_search_dimension_line_is_in_the_table():
    from rag_mcp.tools.search_diagnostics import classify
    from chromadb.errors import InvalidArgumentError

    _, wording = classify(InvalidArgumentError("Collection expecting embedding with dimension of 384, got 1024"), "docs")
    assert wording.startswith("the collection stores 384-dimension vectors but the configured embedding model produces 1024-dimension vectors")
    assert "`<collection>: the collection stores N-dimension vectors but the configured embedding model produces M-dimension vectors`" in _doc()


def test_the_reset_command_of_the_messages_is_the_first_form_in_the_doc():
    assert "To rebuild it with the configured model, run: rag-mcp index --reset --project docs" in MESSAGES["model mismatch"]
    assert "`rag-mcp index --reset --project <project>`" in _doc()


OTHER_DOCS = [p for p in sorted((_REPO / "doc").glob("*.md")) if p.name not in ("MODEL_CHANGE.md", "Docker_deploy_eval.md")]
OTHER_DOCS.append(_REPO / "README.md")


@pytest.mark.parametrize("path", OTHER_DOCS, ids=lambda p: p.name)
def test_no_other_document_restates_the_procedure(path):
    """R8.1: a paragraph that tells how to change the model links here
    instead of giving the steps."""
    for paragraph in path.read_text(encoding="utf-8").split("\n\n"):
        talks_about_change = re.search(r"chang\w* (the )?(embedding )?model", paragraph, flags=re.I)
        if talks_about_change and "--reset" in paragraph:
            pytest.fail(f"{path.name} restates the procedure: {paragraph[:200]!r}")
        if talks_about_change and "embedding.model" in paragraph:
            assert "MODEL_CHANGE.md" in paragraph, f"{path.name}: {paragraph[:200]!r}"


def test_the_doc_is_bundled():
    assert (_REPO / "src/rag_mcp/data/docs/MODEL_CHANGE.md").read_bytes() == DOC.read_bytes()
