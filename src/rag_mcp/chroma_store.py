"""
ChromaDB storage layer.

Manages connections to ChromaDB and provides operations for storing,
querying, and managing document chunks and their embeddings.
"""

import sys
import time
from pathlib import Path
from typing import Callable

import chromadb
from chromadb.errors import NotFoundError

from rag_mcp import observability
from rag_mcp.collection_stamp import (
    CollectionDeleteError,
    CollectionStamp,
    Decision,
    Reason,
    StampMismatchError,
    StampWriteError,
    StoredDimUnreadableError,
    Verdict,
    decide_read,
    decide_write,
    dimension_rejection,
    format_query_instruction_warning,
    format_unstamped_warning,
    merge_stamp,
    read_stamp,
    stamp_metadata,
)
from rag_mcp.config_loader import StorageConfig

WARNING_PREFIX = "[stamp] warning: "


def _space_of(collection) -> str | None:
    """The distance function, read from the collection configuration."""
    try:
        return (collection.configuration_json or {}).get("hnsw", {}).get("space")
    except Exception:
        return None


class ChromaStore:
    """Manages ChromaDB persistent storage and collection operations.

    Spec docker-deploy-hardening, Requirements 1-4: every collection carries a
    stamp of the embedding model that produced its vectors. Writers call
    ``ensure_writable()`` right after opening a collection and searches call
    ``stamp_verdict()``. A store is one run: the decisions are memoized for
    its lifetime, keyed by collection id.
    """

    def __init__(
        self,
        storage_config: StorageConfig,
        identity_provider: Callable[[], CollectionStamp] | None = None,
    ):
        self.config = storage_config
        self.client: chromadb.PersistentClient | None = None
        # None: a read-only caller (list projects). It never writes or searches.
        self._identity_provider = identity_provider
        self._identity: CollectionStamp | None = None
        self._reset_this_run: set[str] = set()          # collection names
        self._write_decisions: dict[str, Decision] = {}  # key: collection id
        self._write_rejections: dict[str, Exception] = {}  # key: collection id
        self._read_decisions: dict[str, Decision] = {}   # key: collection id
        self._names_by_id: dict[str, str] = {}
        self._warned: set[tuple[str, str]] = set()       # (kind, collection id)

    def connect(self) -> None:
        """Connect to ChromaDB (local persistent or remote)."""
        if self.config.mode == "remote" and self.config.url:
            # Phase 2: remote connection
            self.client = chromadb.HttpClient(host=self.config.url)
        else:
            storage_path = Path(self.config.path)
            storage_path.mkdir(parents=True, exist_ok=True)
            self.client = chromadb.PersistentClient(path=str(storage_path))
        print("[startup] ChromaDB connected", file=sys.stderr)

    # ------------------------------------------------------------------
    # Embedding identity (R1.9)
    # ------------------------------------------------------------------

    def embedding_identity(self) -> CollectionStamp:
        """The configured identity. The provider runs on first use (it loads
        the model when needed) and the result is cached for the run."""
        if self._identity is None:
            if self._identity_provider is None:
                raise RuntimeError(
                    "this ChromaStore has no embedding identity provider, so it cannot "
                    "create, stamp or check a collection"
                )
            self._identity = self._identity_provider()
        return self._identity

    def get_or_create_collection(self, project_name: str, description: str = ""):
        """Get or create a collection for a project.

        A new collection is stamped with the configured identity and gets the
        cosine distance through its configuration (R1.1). chromadb ignores
        both arguments for a collection that already exists.
        """
        collection_name = self._collection_name(project_name)
        identity = self.embedding_identity()
        return self.client.get_or_create_collection(
            name=collection_name,
            metadata={"description": description, **stamp_metadata(identity)},
            configuration={"hnsw": {"space": "cosine"}},
        )

    def get_collection(self, project_name: str):
        """Get an existing collection. Returns None if it does not exist.

        Only ``NotFoundError`` means "does not exist" (chromadb 1.5.9 raises it
        for a missing name and for a name it cannot accept). Any other error
        (locked, corrupt, unreachable remote) propagates, so it is no longer
        reported as "Project not found" (plan item P0-3(b)2).
        """
        collection_name = self._collection_name(project_name)
        try:
            return self.client.get_collection(name=collection_name)
        except NotFoundError:
            return None

    def delete_collection(self, project_name: str) -> None:
        """Delete a project's collection. A collection that does not exist is
        not an error. Any other failure propagates."""
        collection_name = self._collection_name(project_name)
        self._forget(collection_name)
        try:
            self.client.delete_collection(collection_name)
        except NotFoundError:
            pass

    def reset_collection(self, project_name: str) -> None:
        """Delete the collection and observe it as absent (R2.3). Only then is
        the stamp comparison skipped for it for the rest of the run (R2.4).
        Raises ``CollectionDeleteError`` when the delete fails or the
        collection still opens afterwards (R2.8)."""
        collection_name = self._collection_name(project_name)
        try:
            self.delete_collection(project_name)
        except Exception as e:
            raise CollectionDeleteError(collection_name, failure=e) from e
        try:
            self.client.get_collection(name=collection_name)
        except NotFoundError:
            self._reset_this_run.add(collection_name)
            return
        except Exception as e:
            raise CollectionDeleteError(collection_name, failure=e) from e
        raise CollectionDeleteError(collection_name)

    def list_collections(self) -> list:
        """List all collections with the configured prefix."""
        all_cols = self.client.list_collections()
        prefix = self.config.collection_prefix
        return [c for c in all_cols if c.name.startswith(prefix)]

    # ------------------------------------------------------------------
    # Collection stamp (Requirements 1, 2 and 4)
    # ------------------------------------------------------------------

    def read_stamp_of(self, collection) -> CollectionStamp | None:
        return read_stamp(collection.metadata)

    def stored_dim(self, collection) -> int | None:
        """Length of one stored vector, None when the collection holds no
        record (R4.11). Offset tracker records count: chromadb enforces one
        dimension per collection. The embeddings value is a numpy array, so
        it is never used in a truth test."""
        result = collection.get(limit=1, include=["embeddings"])
        ids = result.get("ids")
        if ids is None or len(ids) == 0:
            return None
        embeddings = result.get("embeddings")
        if embeddings is None or len(embeddings) == 0:
            return None
        return len(embeddings[0])

    def write_stamp(self, collection, stamp: CollectionStamp) -> None:
        """Rewrite the whole metadata with the stamp and verify it through a
        fresh handle (R1.3, R1.6). chromadb 1.5.9 ``modify()`` replaces the
        mapping and rejects ``hnsw:space``, so every key not starting with
        ``hnsw:`` is sent back and no ``hnsw:`` key is sent."""
        name = collection.name
        current = self.client.get_collection(name=name)
        before = dict(current.metadata or {})
        space = _space_of(current)
        target = merge_stamp(before, stamp)
        keep = {k: v for k, v in before.items() if not str(k).startswith("hnsw:")}

        try:
            current.modify(metadata=target)
        except Exception as e:
            raise StampWriteError(name, failure=e) from e

        after = self.client.get_collection(name=name)
        stored = after.metadata or {}
        for key, value in target.items():
            if stored.get(key) != value:
                restore_failure = None
                try:
                    after.modify(metadata=keep)
                except Exception as e:  # best effort, R1.6
                    restore_failure = e
                raise StampWriteError(name, key, restore_failure=restore_failure)
        space_after = _space_of(after)
        if space_after != space:
            raise StampWriteError(name, "hnsw:space", space_before=space, space_after=space_after)

    def ensure_writable(self, collection) -> Decision:
        """The write-path stamp comparison, once per collection per run,
        before any chunk is deleted or written (R2.7, R2.10).

        Raises ``StoredDimUnreadableError`` for row W2a, ``StampMismatchError``
        for every other rejection and ``StampWriteError`` when a legacy stamp
        cannot be written. ``STAMP_THEN_ACCEPT`` writes the stamp first. A
        rejection is memoized too: a later writer of the same run gets the
        same error without a new comparison.
        """
        key = str(collection.id)
        memo = self._write_decisions.get(key)
        if memo is not None:
            return memo
        rejection = self._write_rejections.get(key)
        if rejection is not None:
            raise rejection
        identity = self.embedding_identity()
        name = collection.name
        stamp = self.read_stamp_of(collection)
        is_reset = name in self._reset_this_run
        stored = self.stored_dim(collection) if stamp is None and not is_reset else None
        decision = decide_write(stamp, stored, identity, is_reset)

        if decision.verdict is Verdict.REJECT:
            if Reason.STORED_DIM_UNREADABLE in decision.reasons:
                rejection = StoredDimUnreadableError(name, stored)
            else:
                rejection = StampMismatchError(
                    name,
                    self._project_of(name),
                    identity,
                    decision.reasons,
                    stamped_model=stamp.embedding_model if stamp else None,
                    stamped_dim=stamp.embedding_dim if stamp else None,
                    stored_dim=stored if stamp is None else None,
                )
            self._write_rejections[key] = rejection
            self._names_by_id[key] = name
            raise rejection
        if decision.verdict is Verdict.STAMP_THEN_ACCEPT:
            if decision.reasons == {Reason.UNSTAMPED_DIM_MATCH}:
                self._warn_once("unstamped", collection, format_unstamped_warning(
                    name, self._project_of(name), writing=True))
            self.write_stamp(collection, identity)
        elif Reason.QUERY_INSTRUCTION_MISMATCH in decision.reasons:
            self._warn_once("query_instruction", collection, format_query_instruction_warning(
                name, stamp.query_instruction, identity.query_instruction))

        self._write_decisions[key] = decision
        self._names_by_id[key] = name
        return decision

    def stamp_verdict(self, collection, stored_dim: int | None = None) -> Decision:
        """The read-path stamp comparison, once per collection per process
        (R3.7). Leaves the metadata unchanged (R1.7) and emits the warnings
        of R4.2 and R3.9 at most once per collection, however the collection
        was opened. ``stored_dim`` is the N of a dimension rejection, when
        the search already has it (R4.11). A decision made with it is not
        memoized, because it depends on that error."""
        key = str(collection.id)
        if stored_dim is None:
            memo = self._read_decisions.get(key)
            if memo is not None:
                return memo
        identity = self.embedding_identity()
        name = collection.name
        stamp = self.read_stamp_of(collection)
        decision = decide_read(stamp, identity, stored_dim)
        if stamp is None and decision.verdict is not Verdict.REJECT:
            self._warn_once("unstamped", collection, format_unstamped_warning(
                name, self._project_of(name), writing=False))
        elif stamp is not None and Reason.QUERY_INSTRUCTION_MISMATCH in decision.reasons:
            self._warn_once("query_instruction", collection, format_query_instruction_warning(
                name, stamp.query_instruction, identity.query_instruction))
        if stored_dim is None:
            self._read_decisions[key] = decision
            self._names_by_id[key] = name
        return decision

    def as_stamp_error(self, collection, exc: BaseException) -> StampMismatchError | None:
        """The R2.14 error for chromadb's dimension rejection on a write, or
        None when ``exc`` is something else."""
        stored = dimension_rejection(exc)
        if stored is None:
            return None
        return StampMismatchError.from_dimension_rejection(
            collection.name, self._project_of(collection.name), self.embedding_identity(), stored
        )

    def require_accepted(self, collection) -> None:
        """Raise when a writer skipped ``ensure_writable()`` for this
        collection in this run. Called before every delete or write of
        chunks, including the writers that call ``collection.upsert``."""
        decision = self._write_decisions.get(str(collection.id))
        if decision is None:
            raise RuntimeError(
                f"collection '{collection.name}' was written before ensure_writable() "
                f"accepted it in this run"
            )

    def _warn_once(self, kind: str, collection, message: str) -> None:
        marker = (kind, str(collection.id))
        if marker in self._warned:
            return
        self._warned.add(marker)
        print(f"{WARNING_PREFIX}{message}", file=sys.stderr)

    def _forget(self, collection_name: str) -> None:
        """Drop the decisions of a name, so a recreated collection is decided
        afresh (management.py remove_project, clear_project_index)."""
        for key in [k for k, n in self._names_by_id.items() if n == collection_name]:
            self._write_decisions.pop(key, None)
            self._write_rejections.pop(key, None)
            self._read_decisions.pop(key, None)
            self._names_by_id.pop(key, None)

    def _project_of(self, collection_name: str) -> str:
        prefix = f"{self.config.collection_prefix}_"
        if collection_name.startswith(prefix):
            return collection_name[len(prefix):]
        return collection_name

    # ------------------------------------------------------------------
    # Chunks
    # ------------------------------------------------------------------

    def get_existing_hash(self, collection, file_path: str) -> str | None:
        """Get the stored hash for a file, or None if not indexed."""
        results = collection.get(
            where={"file_path": file_path},
            include=["metadatas"],
        )
        if results["ids"] and results["metadatas"]:
            return results["metadatas"][0].get("file_hash")
        return None

    def delete_file_chunks(self, collection, file_path: str) -> None:
        """Delete all chunks for a specific file."""
        self.require_accepted(collection)
        results = collection.get(where={"file_path": file_path})
        if results["ids"]:
            collection.delete(ids=results["ids"])
    def upsert_chunks(
        self,
        collection,
        file_path: str,
        chunks: list[str],
        embeddings: list[list[float]],
        metadata_base: dict,
        chunk_metadatas: list[dict] | None = None,
    ) -> None:
        """Store chunks with embeddings and metadata. Handles batch size limits.

        ``chunk_metadatas`` optionally supplies per-chunk fields (e.g. the
        section ``breadcrumb``) merged on top of ``metadata_base``.
        """
        self.require_accepted(collection)
        if chunk_metadatas is not None and len(chunk_metadatas) != len(chunks):
            raise ValueError("chunk_metadatas must have one entry per chunk")
        ids = [f"{file_path}::chunk_{i}" for i in range(len(chunks))]
        metadatas = [
            {
                **metadata_base,
                **(chunk_metadatas[i] if chunk_metadatas else {}),
                "chunk_index": i,
                "total_chunks": len(chunks),
            }
            for i in range(len(chunks))
        ]

        # ChromaDB has a max batch size (typically 5461). Batch in groups.
        batch_size = 5000
        for start in range(0, len(ids), batch_size):
            end = start + batch_size
            collection.upsert(
                ids=ids[start:end],
                embeddings=embeddings[start:end],
                documents=chunks[start:end],
                metadatas=metadatas[start:end],
            )

    def get_all_indexed_files(self, collection) -> set[str]:
        """Get all unique file_path values in a collection.

        Filters out offset_tracker records (used for incremental log indexing)
        so they don't appear as real indexed files.
        """
        results = collection.get(include=["metadatas"])
        files = set()
        if results["metadatas"]:
            for meta in results["metadatas"]:
                # Skip offset_tracker records — they are internal bookkeeping
                if meta.get("record_type") == "offset_tracker":
                    continue
                fp = meta.get("file_path")
                if fp:
                    files.add(fp)
        return files

    def backfill_log_epochs(self, collection) -> int:
        """Add numeric epoch fields to log chunks indexed before they existed.

        Log chunks written by older versions only carry ISO string timestamps
        (``timestamp_range_start`` / ``timestamp_range_end``), which ChromaDB
        cannot range-filter. This lazily derives ``ts_start_epoch`` /
        ``ts_end_epoch`` for those records in place, so no re-index is needed.

        Records whose ISO timestamps don't parse are left untouched (they
        have no usable time and are excluded from time-range queries).

        Returns the number of records updated.
        """
        from rag_mcp.log.timestamps import TS_START_EPOCH_KEY, epoch_fields

        start_perf = time.perf_counter()  # monotonic: the event's duration_ms
        all_log = collection.get(where={"file_type": "log"}, include=[])
        all_ids = all_log["ids"] if all_log and all_log["ids"] else []
        if not all_ids:
            return 0

        # Records that already carry an epoch field need no work.
        with_epoch = collection.get(
            where={"$and": [{"file_type": "log"}, {TS_START_EPOCH_KEY: {"$gte": 0}}]},
            include=[],
        )
        done = set(with_epoch["ids"]) if with_epoch and with_epoch["ids"] else set()
        missing = [i for i in all_ids if i not in done]
        if not missing:
            return 0

        updated = 0
        batch_size = 5000
        for start in range(0, len(missing), batch_size):
            batch_ids = missing[start : start + batch_size]
            rows = collection.get(ids=batch_ids, include=["metadatas"])
            upd_ids: list[str] = []
            upd_meta: list[dict] = []
            for rid, meta in zip(rows["ids"], rows["metadatas"]):
                meta = meta or {}
                fields = epoch_fields(
                    meta.get("timestamp_range_start"),
                    meta.get("timestamp_range_end"),
                )
                if not fields:
                    continue
                upd_ids.append(rid)
                # collection.update merges metadata keys; existing ones are kept.
                upd_meta.append(fields)
            if upd_ids:
                collection.update(ids=upd_ids, metadatas=upd_meta)
                updated += len(upd_ids)

        if updated:
            # Structured event (stderr + JSONL), only when something changed:
            # a no-op check is the steady state and would just be noise.
            observability.log_log_epoch_backfill_event(
                collection=collection.name,
                records_checked=len(all_ids),
                records_missing=len(missing),
                records_updated=updated,
                duration_ms=(time.perf_counter() - start_perf) * 1000,
            )
        return updated

    def _collection_name(self, project_name: str) -> str:
        """Build collection name from prefix and project name."""
        return f"{self.config.collection_prefix}_{project_name}"
