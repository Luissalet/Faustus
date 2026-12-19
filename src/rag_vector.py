"""
rag_vector.py

Vector-based RAG using ChromaDB for storage and API-based embeddings.
Features: persistent storage, hybrid search (vector + keyword), sentence-aware chunking,
configurable embedding endpoint via EMBEDDING_URL env var.
"""

import os
import hashlib
import uuid
import time as _time
import re
import logging
import unicodedata
import numpy as np
from typing import List, Dict, Any, Optional, Set

from src.constants import CHROMA_DIR
from src.index_walk import is_indexable_file, personal_registry_paths, prune_personal_dirs
from src.pii_redaction import redact_pii
from src.settings import get_setting
from pathlib import Path

from src.embedding_lanes import (
    LANE_CUSTOM,
    LANE_FASTEMBED,
    build_embedding_lanes,
    collection_name,
    dedupe_results,
    lane_count,
    migrate_legacy_collection,
    query_lanes,
    query_lanes_strict,
)

logger = logging.getLogger(__name__)

DEFAULT_FILE_EXTENSIONS: Set[str] = {
    '.txt', '.md', '.py', '.json', '.yaml', '.yml',
    '.csv', '.html', '.css', '.js', '.pdf'
}

# Tool-internal directories that match DEFAULT_FILE_EXTENSIONS but are never
# Directory-walk pruning is single-sourced in src.index_walk so the vector and
# keyword indexers apply the same hidden/junk policy and cannot drift (#5559).

VECTOR_WEIGHT = 0.7
KEYWORD_WEIGHT = 0.3

COLLECTION_NAME = "odysseus_rag"


def _origin(metadata):
    return str(metadata.get("owner") or ""), str(metadata.get("source") or "")


def _generate_doc_id(text: str, owner: str = "", source: Optional[str] = None) -> str:
    if source is not None:
        # Keep distinct documents independently citable and removable, even
        # when a redacted passage or a whole file has identical content.
        key = f"{len(owner)}:{owner}{len(source)}:{source}{text}"
        return f"doc_s_{hashlib.sha256(key.encode('utf-8')).hexdigest()[:16]}"
    # Existing citations use the legacy owner/text key.
    key = f"{owner}\x00{text}" if owner else text
    return f"doc_{hashlib.sha256(key.encode('utf-8')).hexdigest()[:16]}"


def _rewrite_owner_path(value: str, path_map: Dict[str, str], path_prefixes: List[tuple]) -> str:
    if not isinstance(value, str) or not value:
        return value
    abs_value = os.path.abspath(value)
    mapped = path_map.get(abs_value)
    if mapped:
        return mapped
    for old_prefix, new_prefix in path_prefixes:
        old_abs = os.path.abspath(old_prefix)
        new_abs = os.path.abspath(new_prefix)
        if abs_value == old_abs:
            return new_abs
        if abs_value.startswith(old_abs + os.sep):
            return new_abs + abs_value[len(old_abs):]
    return value


def _redaction_meta(redactions: Dict[str, int]) -> Dict[str, Any]:
    """Chroma metadata holds scalars only: a dict of counts made the whole
    chunk fail to index (seen live: with `rag_pii_redaction` on, a PDF with
    one e-mail address and one phone number indexed 0 chunks). Kept as a
    readable string plus a total."""
    if not redactions:
        return {}
    kinds = ",".join(f"{k}:{int(v)}" for k, v in sorted(redactions.items()))
    return {"redactions": kinds, "redaction_count": int(sum(int(v) for v in redactions.values()))}


def _document_filter(owner, source):
    if source is None:
        return {"owner": owner} if owner else None
    if not owner:
        return {"source": source}
    return {"$and": [{"owner": owner}, {"source": source}]}


def _scored_chunk(query_words, doc_id, doc_text, meta, distance, lane_name):
    vector_sim = 1.0 - distance
    overlap = len(query_words.intersection(doc_text.lower().split()))
    keyword_score = overlap / len(query_words) if query_words else 0.0
    return {
        "id": doc_id, "document": doc_text, "metadata": meta,
        "distance": round(distance, 4),
        "similarity": round(VECTOR_WEIGHT * vector_sim + KEYWORD_WEIGHT * keyword_score, 4),
        "vector_similarity": round(vector_sim, 4),
        "keyword_score": round(keyword_score, 4), "embedding_lane": lane_name,
    }


def _shadow_observe_rag(query: Any, k: int, owner: Optional[str], rows: List[Dict[str, Any]], started: float) -> None:
    """`rag_backend` shadow: hand the answered search to the Mopple comparison.
    Under `local` (the default) this reads one setting and returns: nothing is
    imported, no thread, no network. Never raises."""
    try:
        if not isinstance(query, str) or not query.strip():
            return
        from src import knowledge_shadow
        knowledge_shadow.observe_rag("search", owner, query, rows, k=k,
                                     local_ms=(_time.perf_counter() - started) * 1000.0)
    except Exception:  # noqa: BLE001 - the shadow never touches the answer
        pass


class VectorRAG:
    """RAG system using ChromaDB vector storage with hybrid search."""

    def __init__(self, persist_directory: str = CHROMA_DIR):
        self.persist_directory = persist_directory
        self._collection = None
        self._model = None
        self._lanes = []
        self._healthy = False

        Path(self.persist_directory).mkdir(parents=True, exist_ok=True)
        self._initialize_system()

    # ------------------------------------------------------------------
    # Initialization
    # ------------------------------------------------------------------

    def _initialize_system(self) -> bool:
        try:
            self._lanes = build_embedding_lanes(COLLECTION_NAME)
            if not self._lanes:
                raise RuntimeError("No embedding lanes available")
            self._collection = next(
                (lane.collection for lane in self._lanes if lane.name == LANE_FASTEMBED),
                self._lanes[0].collection,
            )
            self._model = self._lanes[0].client
            migrate_legacy_collection(COLLECTION_NAME, self._lanes)
            logger.info(
                "VectorRAG ready (lanes=%s docs=%s)",
                [lane.name for lane in self._lanes],
                lane_count(self._lanes),
            )
            self._healthy = True
            return True

        except Exception as e:
            logger.error(f"VectorRAG init failed: {e}")
            self._healthy = False
            return False

    def reconnect(self) -> bool:
        """Re-establish the ChromaDB connection in place (FAUSTUS).

        Called by src/service_recovery once the container is back. Re-runs the
        initializer on *this* object, so every holder — chat processor, routes,
        personal docs — sees a healthy store again without restarting Faustus.
        """
        try:
            from src.chroma_client import reset_client
            reset_client()
        except Exception:
            pass
        self._initialize_system()
        return self.healthy

    def _embed(self, texts: List[str]) -> List[List[float]]:
        if not self._lanes:
            return []
        return np.array(self._lanes[0].encode(texts), dtype=np.float32).tolist()

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def healthy(self) -> bool:
        if getattr(self, "_lanes", None):
            return self._healthy and bool(self._lanes)
        return self._healthy and getattr(self, "_collection", None) is not None

    @property
    def collection(self):
        """Expose the ChromaDB collection for direct access by personal_routes etc."""
        return self._collection

    def _active_collections(self):
        lanes = getattr(self, "_lanes", None)
        if lanes:
            return [(lane.name, lane.collection) for lane in lanes]
        collection = getattr(self, "_collection", None)
        return [("legacy", collection)] if collection is not None else []

    def _collections_for_delete(self, *, strict=False):
        collections = []
        seen = set()

        def add(lane_name: str, collection) -> None:
            if collection is None:
                return
            key = getattr(collection, "name", None) or id(collection)
            if key in seen:
                return
            seen.add(key)
            collections.append((lane_name, collection))

        for lane_name, collection in self._active_collections():
            add(lane_name, collection)

        if getattr(self, "_lanes", None):
            try:
                from src.chroma_client import get_chroma_client

                client = get_chroma_client()
                # A scoped removal must distinguish absent inactive lanes
                # from a storage failure before changing any collection.
                available = {getattr(c, "name", c) for c in client.list_collections()} if strict else None
                names = [("legacy", COLLECTION_NAME)] + [
                    (lane, collection_name(COLLECTION_NAME, lane)) for lane in (LANE_CUSTOM, LANE_FASTEMBED)
                ]
                for lane, name in names:
                    if name in seen or (available is not None and name not in available):
                        continue
                    try:
                        add(lane, client.get_collection(name))
                    except Exception:
                        if strict:
                            raise
            except Exception:
                if strict:
                    raise

        return collections

    # ------------------------------------------------------------------
    # Document operations
    # ------------------------------------------------------------------

    def add_document(self, text: str, metadata: Dict[str, Any]) -> bool:
        return self.add_documents_batch([(text, metadata)])["success"]

    def add_documents_batch(self, docs: List[tuple]) -> Dict[str, Any]:
        if not self.healthy:
            return {"success": False, "message": "Collection not initialized"}
        if not docs:
            return {"success": False, "message": "Empty document list"}

        valid = [
            (t, m) for t, m in docs
            if t and isinstance(t, str) and m and isinstance(m, dict)
        ]
        if not valid:
            return {"success": False, "message": "No valid documents"}

        # Match old owner/text IDs to their actual source before choosing an
        # ID. Use the same ID in every lane, including a newly added lane.
        candidates = {}
        for text, meta in valid:
            owner, source = _origin(meta)
            legacy = _generate_doc_id(text, owner)
            scoped = _generate_doc_id(text, owner, source)
            clean_meta = dict(meta)
            clean_meta.pop("rag_identity", None)
            candidates.setdefault(scoped, (legacy, text, clean_meta))

        lookup = list(candidates.keys() | {legacy for legacy, _, _ in candidates.values()})
        lanes = []
        origins = {}
        aliases = {}
        for lane in self._lanes:
            try:
                existing = lane.collection.get(ids=lookup, include=["metadatas"])
                # Renames keep their cited ID. Only those exceptions need an
                # index lookup by their current owner, path and text identity.
                moved = lane.collection.get(where={"rag_identity": {"$in": list(candidates)}},
                                            include=["metadatas"])
                ids = set()
                for result in (existing, moved):
                    for key, meta in zip(result["ids"], result["metadatas"] or [], strict=True):
                        ids.add(key)
                        origin = _origin(meta or {})
                        origins.setdefault(key, set()).add(origin)
                        alias = (meta or {}).get("rag_identity")
                        if alias in candidates and _origin(candidates[alias][2]) == origin:
                            aliases[alias] = key
                lanes.append((lane, ids))
            except Exception as e:
                logger.warning("Cannot check existing document sources in %s lane: %s", lane.name, e)

        pending = {}
        for scoped, (legacy, text, meta) in candidates.items():
            origin = _origin(meta)
            if scoped in aliases:
                key = aliases[scoped]
                meta["rag_identity"] = scoped
            elif origins.get(scoped) == {origin}:
                key = scoped
            elif origins.get(legacy) == {origin}:
                key = legacy
            elif len(lanes) != len(self._lanes):
                # An unavailable lane may already hold a legacy citation.
                # Never mint a competing ID that would survive its recovery.
                return {"success": False, "message": "Cannot verify document identities in every lane"}
            elif not origin[1] and legacy not in origins:
                key = legacy
            elif scoped in origins:
                # The original name was reused after a rename. Keep the
                # renamed row intact and remember the replacement's own ID.
                key = "doc_r_" + uuid.uuid4().hex
                meta["rag_identity"] = scoped
            else:
                key = scoped
            pending[key] = (text, meta)

        added_ids = set()
        accepted = False
        for lane, existing_ids in lanes:
            missing = [key for key in pending if key not in existing_ids]
            try:
                for i in range(0, len(missing), 100):
                    batch_ids = missing[i:i + 100]
                    texts = [pending[key][0] for key in batch_ids]
                    lane.collection.add(
                        ids=batch_ids, embeddings=lane.encode(texts), documents=texts,
                        metadatas=[pending[key][1] for key in batch_ids],
                    )
                added_ids.update(missing)
                accepted = True
            except Exception as e:
                logger.warning("add_documents_batch failed in %s lane: %s", lane.name, e)

        if not accepted:
            return {"success": False, "message": "No embedding lane accepted the batch"}

        return {
            "success": True,
            "added_count": len(added_ids),
            "total_count": len(docs),
            "failed_count": len(docs) - len(valid),
        }

    def rename_owner(
        self,
        old_owner: str,
        new_owner: str,
        *,
        path_map: Optional[Dict[str, str]] = None,
        path_prefixes: Optional[List[tuple]] = None,
    ) -> Dict[str, Any]:
        """Rewrite existing RAG metadata after an auth username rename."""
        if not self.healthy:
            return {"success": False, "updated_count": 0, "message": "Collection not initialized"}

        old_owner = (old_owner or "").strip().lower()
        new_owner = (new_owner or "").strip().lower()
        if not old_owner or not new_owner or old_owner == new_owner:
            return {"success": True, "updated_count": 0, "message": "No owner rename needed"}

        path_map = {os.path.abspath(k): os.path.abspath(v) for k, v in (path_map or {}).items()}
        path_prefixes = path_prefixes or []
        updated_ids = set()
        failed_count = 0

        for lane_name, collection in self._collections_for_delete():
            try:
                results = collection.get(
                    where={"owner": old_owner},
                    include=["metadatas", "documents"],
                )
            except Exception as e:
                logger.warning("rename_owner metadata scan failed in %s lane: %s", lane_name, e)
                failed_count += 1
                continue

            ids = results.get("ids") or []
            metadatas = results.get("metadatas") or []
            if not ids:
                continue

            new_metas = []
            selected_ids = []
            for doc_id, meta, text in zip(ids, metadatas, results["documents"]):
                if not isinstance(meta, dict):
                    continue
                next_meta = dict(meta)
                if str(next_meta.get("owner", "")).strip().lower() == old_owner:
                    next_meta["owner"] = new_owner
                for key in ("source", "directory"):
                    if key in next_meta:
                        next_meta[key] = _rewrite_owner_path(next_meta[key], path_map, path_prefixes)
                next_meta["rag_identity"] = _generate_doc_id(text, *_origin(next_meta))
                selected_ids.append(doc_id)
                new_metas.append(next_meta)

            if not selected_ids:
                continue

            try:
                collection.update(ids=selected_ids, metadatas=new_metas)
                updated_ids.update(selected_ids)
            except Exception as e:
                logger.warning("rename_owner metadata update failed in %s lane: %s", lane_name, e)
                failed_count += len(selected_ids)

        success = failed_count == 0
        return {
            "success": success,
            "updated_count": len(updated_ids),
            "failed_count": failed_count,
            "message": f"Updated {len(updated_ids)} RAG chunk(s)",
        }

    # ------------------------------------------------------------------
    # Search — hybrid: vector similarity + keyword overlap
    # ------------------------------------------------------------------

    def passage_neighbors(self, *, owner: str, document_source: str, passage_id: str,
                          expected_chunk_id: Optional[int] = None, expected_locator: Optional[str] = None):
        """Read only the adjacent indexed positions, without reranking or opening a file."""
        if not all(isinstance(s, str) and s.strip() for s in (owner, document_source, passage_id)):
            raise ValueError("An owner, exact source and passage ID are required")
        if not self.healthy:
            raise RuntimeError("Document index unavailable")

        result = {"document_source": document_source, "passage_id": passage_id,
                  "before": None, "after": None}
        scope = _document_filter(owner, document_source)
        position = expected_chunk_id
        window = {}
        for _, collection in self._active_collections():
            anchor = collection.get(ids=[passage_id], where=scope, include=["metadatas"])
            if not anchor["ids"]:
                continue
            meta = anchor["metadatas"][0] or {}
            if anchor["ids"] != [passage_id] or _origin(meta) != (owner, document_source):
                continue
            index = meta.get("chunk_id")
            if type(index) is not int or index < 0:
                return {**result, "status": "unordered"}
            # Text-based IDs can survive a refresh that moves a page.
            if expected_locator is not None and (meta.get("locator") or "") != expected_locator:
                return {**result, "status": "conflict"}
            if position is not None and position != index:
                return {**result, "status": "conflict"}
            position = index
            slots = [index - 1, index, index + 1]
            where = {"$and": [*scope["$and"], {"chunk_id": {"$in": slots}}]}
            rows = collection.get(where=where, include=["documents", "metadatas"], limit=4)
            # Duplicate positions indicate an edit or partial write. Never
            # guess which version belongs next to the selected citation.
            confirmed = False
            for key, fields, text in zip(rows["ids"], rows["metadatas"], rows["documents"], strict=True):
                if not fields or _origin(fields) != (owner, document_source):
                    continue
                slot = fields.get("chunk_id")
                if type(slot) is not int or slot < 0 or slot not in slots:
                    continue
                if not isinstance(text, str) or (key == passage_id) != (slot == index):
                    return {**result, "status": "conflict"}
                if key == passage_id and fields.get("locator") != meta.get("locator"):
                    return {**result, "status": "conflict"}
                row = {"id": key, "text": text, "locator": fields.get("locator"), "chunk_id": slot}
                if slot in window and window[slot] != row:
                    return {**result, "status": "conflict"}
                window[slot] = row
                confirmed |= key == passage_id
            if not confirmed:
                return {**result, "status": "conflict"}

        if not window:
            return {**result, "status": "missing"}
        return {**result, "status": "ok", "chunk_id": position,
                "before": window.get(position - 1), "after": window.get(position + 1)}

    def list_sources(self, *, owner: str, query: str = "", offset: int = 0, limit: int = 20):
        """Page over this owner's distinct local citation paths, without reading passage text."""
        if not isinstance(owner, str) or not owner.strip():
            raise ValueError("A document owner is required")
        if (type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 50
                or not isinstance(query, str) or len(query) > 512):
            raise ValueError("Invalid source filter or page")
        if not self.healthy:
            raise RuntimeError("Document index unavailable")

        def folded(value):
            return "".join(c for c in unicodedata.normalize("NFD", value.casefold().replace("\\", "/"))
                           if not unicodedata.combining(c))

        words = folded(query).split()
        sources = {}
        for _, collection in self._active_collections():
            start = 0
            while True:
                batch = collection.get(where={"owner": owner}, include=["metadatas"], limit=1000, offset=start)
                for key, meta in zip(batch["ids"], batch["metadatas"], strict=True):
                    source = (meta or {}).get("source")
                    if not isinstance(source, str) or not source.strip() or meta.get("owner") != owner:
                        continue
                    sources.setdefault(source, set()).add(key)
                if len(batch["ids"]) < 1000:
                    break
                start += len(batch["ids"])

        rows = []
        for source, keys in sources.items():
            path = folded(source)
            if all(word in path for word in words):
                filename = source.replace("\\", "/").rsplit("/", 1)[-1] or source
                rows.append({"source": source, "filename": filename, "passages": len(keys)})
        rows.sort(key=lambda row: (folded(row["filename"]), folded(row["source"]), row["source"]))
        return {"sources": rows[offset:offset + limit], "total": len(rows), "offset": offset, "limit": limit}

    def search(self, query: str, k: int = 5, owner: Optional[str] = None, *, strict: bool = False,
               document_source: Optional[str] = None) -> List[Dict[str, Any]]:
        # A global top-k (including a shadow comparison) cannot represent one
        # exact file. Filter in the local index before ranking in every lane.
        if document_source is not None:
            if not isinstance(document_source, str) or not document_source.strip():
                raise ValueError("document_source must be a non-empty source")
            return self._search_local(query, k, owner, strict=strict, document_source=document_source)
        started = _time.perf_counter()
        # A strict read checks all lanes. Unscoped searches span owners and cannot use one personal world.
        try:
            mode = str(get_setting("rag_backend", "local")).strip().lower()
        except Exception:
            mode = "local"
        if mode == "mopple" and not strict and owner and isinstance(query, str) and query.strip() and k > 0:
            from src import knowledge_shadow as ks, mopple_read as mr
            scope = ks.owner_scope(owner)
            args = {"scope": scope, "kinds": ["document"], "source_app": mr.SOURCE_APP,
                    "granularity": "passage", "compact_source": True, "limit": mr.recall_limit(k)}
            return mr.serve("rag", "search", query, args,
                            lambda hits: self._ranked_passages(query, k, owner, scope, hits),
                            lambda: self._search_local(query, k, owner))
        rows = self._search_local(query, k, owner, strict=strict)
        if mode == "shadow":
            _shadow_observe_rag(query, k, owner, rows, started)
        return rows

    def _ranked_passages(self, query, k, owner, scope, hits):
        """Hydrate cited ids from Chroma. Keep Mopple order and Faustus cosine/keyword thresholds."""
        from src import knowledge_shadow as ks, mopple_read as mr
        if not hits or not self.healthy:
            return []
        wanted = {}
        for hit in hits:
            if hit.get("kind") != "document" or not mr._same_scope(hit, scope):
                continue
            origin = hit.get("source") or {}
            locator = hit.get("locator")
            if not isinstance(origin, dict) or origin.get("store") != "chroma" or not locator:
                continue
            chunk = origin.get("chunks", {}).get(locator, {})
            chunk_id = chunk.get("id")
            source = origin.get("source")
            if (isinstance(chunk_id, str) and chunk_id and origin.get("database")
                    and hit.get("uri") == ks.document_uri(origin["database"], owner, source)):
                wanted.setdefault(chunk_id, (source, locator))
        if not wanted:
            return []
        query_words = set(query.lower().split())
        rows = {}
        for lane in self._lanes:
            result = lane.collection.get(ids=list(wanted), where={"owner": owner},
                                         include=["documents", "metadatas", "embeddings"])
            if not result["ids"]:
                continue
            vector = np.asarray(lane.encode([query])[0], dtype=float)
            for i, chunk_id in enumerate(result["ids"]):
                meta = result["metadatas"][i]
                source = meta.get("source") or ["source-less", chunk_id]
                if meta.get("owner") != owner or chunk_id not in wanted or wanted[chunk_id][0] != source:
                    continue
                locator = str(meta.get("locator") or "")
                if not locator.strip():
                    locator = f"chunk:{meta.get('chunk_id', chunk_id)}"
                if wanted[chunk_id][1] not in (locator, f"{locator}~{chunk_id}"):
                    continue
                stored = np.asarray(result["embeddings"][i], dtype=float)
                norm = np.linalg.norm(vector) * np.linalg.norm(stored)
                if not np.isfinite(norm) or norm <= 0:
                    continue
                distance = 1.0 - float(np.clip(np.dot(vector, stored) / norm, -1.0, 1.0))
                row = _scored_chunk(query_words, chunk_id, result["documents"][i], meta, distance, lane.name)
                if chunk_id not in rows or row["similarity"] > rows[chunk_id]["similarity"]:
                    rows[chunk_id] = row
        return [rows[key] for key in wanted if key in rows][:k]

    def _search_local(self, query: str, k: int = 5, owner: Optional[str] = None, *, strict: bool = False,
                      document_source: Optional[str] = None) -> List[Dict[str, Any]]:
        if not self.healthy:
            if strict:
                raise RuntimeError("strict document search is unavailable")
            return []
        if not query or not isinstance(query, str):
            if strict:
                raise ValueError("strict document search requires a query")
            return []
        if not strict and lane_count(self._lanes) == 0:
            return []

        try:
            where_filter = _document_filter(owner, document_source)
            query_words = set(query.lower().split())
            candidates = []

            if strict:
                queried = query_lanes_strict(
                    self._lanes, query,
                    n_results=lambda lane, count: min(k * 6 if owner else k * 3, max(k, 20), count),
                    where=where_filter, include=["documents", "metadatas", "distances"],
                )
            else:
                queried = query_lanes(
                    self._lanes,
                    query,
                    n_results=lambda lane: min(
                        (k * 6 if owner else k * 3),
                        max(k, 20),
                        lane.count(),
                    ),
                    where=where_filter,
                    include=["documents", "metadatas", "distances"],
                    raise_if_all_failed=True,
                )
            for lane, results in queried:
                for idx in range(len(results["ids"][0])):
                    doc_id = results["ids"][0][idx]
                    distance = results["distances"][0][idx]
                    doc_text = results["documents"][0][idx]
                    meta = results["metadatas"][0][idx]

                    if document_source is not None and (meta.get("source") != document_source
                                                        or (owner and meta.get("owner") != owner)):
                        continue
                    candidates.append(_scored_chunk(query_words, doc_id, doc_text, meta, distance, lane.name))

            candidates.sort(key=lambda c: c["similarity"], reverse=True)
            top = dedupe_results(candidates, limit=k)
            logger.info(f"Hybrid search for '{query[:60]}': {len(top)} results")
            return top

        except Exception as e:
            if strict:
                raise
            logger.error(f"search failed: {e}")
            return self._keyword_search_fallback(query, k, owner=owner, document_source=document_source)

    def _keyword_search_fallback(self, query: str, k: int = 5, owner: Optional[str] = None,
                                 *, document_source: Optional[str] = None) -> List[Dict[str, Any]]:
        try:
            if not self._active_collections():
                return []

            query_words = query.lower().split()
            scored = []
            for lane_name, collection in self._active_collections():
                if collection.count() == 0:
                    continue
                filters = {"where": _document_filter(owner, document_source)} if document_source is not None else {}
                all_docs = collection.get(include=["documents", "metadatas"], **filters)
                if not all_docs["ids"]:
                    continue
                for i, doc in enumerate(all_docs["documents"]):
                    meta = all_docs["metadatas"][i]
                    if owner and meta.get("owner") != owner:
                        continue
                    if document_source is not None and meta.get("source") != document_source:
                        continue
                    doc_lower = doc.lower()
                    score = sum(1 for w in query_words if w in doc_lower)
                    if score > 0:
                        scored.append({
                            "id": all_docs["ids"][i],
                            "document": doc,
                            "metadata": meta,
                            "distance": 0,
                            "similarity": score,
                            "search_type": "keyword_fallback",
                            "embedding_lane": lane_name,
                        })

            scored.sort(key=lambda x: x["similarity"], reverse=True)
            return dedupe_results(scored, limit=k)
        except Exception as e:
            logger.error(f"keyword fallback failed: {e}")
            return []

    # ------------------------------------------------------------------
    # Index management
    # ------------------------------------------------------------------

    def rebuild_index(self) -> bool:
        try:
            from src.chroma_client import get_chroma_client
            client = get_chroma_client()
            try:
                client.delete_collection(COLLECTION_NAME)
            except Exception:
                pass
            for name in (
                collection_name(COLLECTION_NAME, LANE_CUSTOM),
                collection_name(COLLECTION_NAME, LANE_FASTEMBED),
            ):
                try:
                    client.delete_collection(name)
                except Exception:
                    pass
            # Rebuild means empty current lanes. Clear the legacy unsuffixed
            # collection too so startup migration cannot resurrect stale docs.
            self._lanes = build_embedding_lanes(COLLECTION_NAME)
            self._collection = next(
                (lane.collection for lane in self._lanes if lane.name == LANE_FASTEMBED),
                self._lanes[0].collection if self._lanes else None,
            )
            self._healthy = True
            return True
        except Exception as e:
            logger.error(f"rebuild_index failed: {e}")
            self._healthy = False
            return False

    def get_stats(self) -> Dict[str, Any]:
        if not self.healthy:
            return {"error": "Collection not initialized"}
        try:
            return {
                "document_count": lane_count(self._lanes),
                "embedding_model": f"{self._lanes[0].model} @ {self._lanes[0].url}" if self._lanes else "N/A",
                "persist_directory": self.persist_directory,
                "collection_name": COLLECTION_NAME,
                "embedding_lanes": [lane.stats() for lane in self._lanes],
                "healthy": True,
            }
        except Exception as e:
            logger.error(f"get_stats failed: {e}")
            return {"error": str(e), "healthy": False}

    # ------------------------------------------------------------------
    # Directory indexing
    # ------------------------------------------------------------------

    def _file_passages(self, path: str, owner: Optional[str]):
        """Extract once for both the original import and incremental refresh."""
        ext = Path(path).suffix.lower()
        base = {"source": path, "filename": os.path.basename(path),
                "directory": os.path.dirname(path), "type": ext}
        if owner:
            base["owner"] = owner
        pii_enabled = bool(get_setting("rag_pii_redaction", False))
        if ext == ".pdf":
            from src.personal_docs import extract_pdf_pages
            pages = extract_pdf_pages(path)
            if not any(page.strip() for page in pages):
                raise ValueError("No readable PDF text")
            pieces = self._split_pdf_into_chunks(pages)
        else:
            with open(path, encoding="utf-8") as file:
                content = file.read()
            if not content.strip():
                return
            pieces = ({"text": text} for text in self._split_into_chunks(content))

        page_blocks = {}
        for index, piece in enumerate(pieces):
            meta = {**base, "chunk_id": index}
            if ext == ".pdf":
                start, end = piece["page_start"], piece["page_end"]
                block = page_blocks.get(start, 0)
                page_blocks[start] = block + 1
                span = f"p{start}" if start == end else f"p{start}-{end}"
                meta.update(page=start, page_end=end, block=block, locator=f"{span}#b{block}")
            text = piece["text"]
            if pii_enabled:
                text, counts = redact_pii(text)
                meta.update(_redaction_meta(counts))
            yield text, meta

    def index_personal_documents(
        self, directory: str, file_extensions: Optional[set] = None, owner: Optional[str] = None
    ) -> Dict[str, Any]:
        if file_extensions is None:
            file_extensions = DEFAULT_FILE_EXTENSIONS

        indexed = 0
        failed = 0

        internal = personal_registry_paths()
        try:
            for root, dirs, files in os.walk(directory):
                # Prune in place so os.walk never descends into hidden or junk
                # directories (#5559), via the shared index_walk policy. The
                # passed-in root is exempt: a user who deliberately targets a
                # hidden directory gets it.
                prune_personal_dirs(root, dirs)
                for fname in files:
                    if not is_indexable_file(fname):
                        continue
                    fpath = os.path.join(root, fname)
                    ext = Path(fname).suffix.lower()
                    if (ext not in file_extensions or os.path.islink(fpath)
                            or os.path.normcase(os.path.abspath(fpath)) in internal):
                        continue

                    try:
                        for chunk, chunk_meta in self._file_passages(fpath, owner):
                            if self.add_document(chunk, chunk_meta):
                                indexed += 1
                            else:
                                failed += 1
                    except Exception as e:
                        logger.error(f"index {fpath}: {e}")
                        failed += 1

            return {
                'success': True,
                'indexed_count': indexed,
                'failed_count': failed,
                'message': f'Indexed {indexed} chunks from {directory}',
            }
        except Exception as e:
            logger.error(f"index_personal_documents {directory}: {e}")
            return {'success': False, 'indexed_count': indexed, 'failed_count': failed, 'message': str(e)}

    def refresh_directory(self, directory: str, *, owner: str, excluded=()) -> Dict[str, Any]:
        """Reconcile a tracked folder for one owner, never deleting source files."""
        directory = os.path.abspath(directory)
        if not isinstance(owner, str) or not self.healthy or not os.path.isdir(directory):
            raise ValueError("Refresh requires an owner, an available index and an existing folder")
        excluded = {os.path.normcase(path) for path in excluded}
        # The metadata snapshot bounds retirement to rows present at the
        # start. Unchanged files need no further request to the index.
        previous = {}
        collections = self._active_collections()
        for name, collection in collections:
            rows = collection.get(where={"owner": owner} if owner else None, include=["metadatas"])
            for key, meta in zip(rows["ids"], rows["metadatas"], strict=True):
                if not meta:
                    continue
                path = meta.get("source")
                if ((meta.get("owner") or "") == owner and isinstance(path, str)
                        and path.startswith(os.path.join(directory, ""))
                        and meta.get("directory") == os.path.dirname(path)
                        and Path(path).suffix.lower() in DEFAULT_FILE_EXTENSIONS):
                    previous.setdefault(path, {}).setdefault(name, {})[key] = meta

        removed = set()
        added = unchanged = scanned = 0
        failed = []

        def remove_old(old, keep):
            for name, collection in collections:
                obsolete = old.get(name, {}).keys() - keep.get(name, set())
                if obsolete:
                    collection.delete(ids=list(obsolete))
                    removed.update(obsolete)

        verified = {}
        walk_errors = []

        def walk_error(exc):
            walk_errors.append(exc.filename or directory)

        def matches(old, wanted):
            for name, _ in collections:
                rows = old.get(name, {})
                if len(rows) != len(wanted):
                    return False
                for text, fields in wanted.items():
                    key = _generate_doc_id(text, *_origin(fields))
                    if rows.get(key) != fields:
                        return False
            return True

        internal = personal_registry_paths()
        for root, dirs, files in os.walk(directory, onerror=walk_error):
            prune_personal_dirs(root, dirs)
            for filename in files:
                path = os.path.join(root, filename)
                if (not is_indexable_file(filename) or Path(path).suffix.lower() not in DEFAULT_FILE_EXTENSIONS
                        or os.path.normcase(path) in excluded or os.path.islink(path)):
                    continue
                if os.path.normcase(path) in internal:
                    # An earlier import may have treated the two registries
                    # as documents. Refresh retires their citations only.
                    try:
                        remove_old(previous.pop(path, {}), {})
                    except Exception:
                        failed.append(path)
                    continue
                if not os.path.isfile(path):
                    failed.append(path)
                    continue
                old = previous.pop(path, {})
                scanned += 1
                try:
                    before = os.stat(path)
                    # An empty text file is a valid edit. A PDF extraction
                    # failure instead raises before any previous row is touched.
                    wanted = {}
                    for text, meta in self._file_passages(path, owner):
                        wanted.setdefault(text, meta)
                    after = os.stat(path)
                    if (before.st_mtime_ns, before.st_size, before.st_ino) != (
                            after.st_mtime_ns, after.st_size, after.st_ino):
                        raise OSError("File changed during extraction")
                    if matches(old, wanted):
                        verified[os.path.normcase(path)] = path
                        unchanged += 1
                        continue
                    if wanted:
                        out = self.add_documents_batch(list(wanted.items()))
                        if not out["success"]:
                            raise RuntimeError(out["message"])
                        added += out["added_count"]
                    keep = {}
                    changed = False
                    for name, collection in collections:
                        live = collection.get(where=_document_filter(owner, path),
                                              include=["documents", "metadatas"])
                        found = set()
                        keep[name] = set()
                        for key, text, meta in zip(live["ids"], live["documents"], live["metadatas"], strict=True):
                            if _origin(meta) != (owner, path) or text not in wanted or text in found:
                                continue
                            found.add(text)
                            keep[name].add(key)
                            # A retained PDF passage may have moved to another page.
                            fields = wanted[text]
                            if any(meta.get(k) != v for k, v in fields.items()):
                                collection.update(ids=[key], metadatas=[fields])
                                changed = True
                        if found != wanted.keys():
                            raise RuntimeError("Not all passages could be read back")
                    remove_old(old, keep)
                    verified[os.path.normcase(path)] = path
                    if not changed and all(old.get(name, {}).keys() == ids for name, ids in keep.items()):
                        unchanged += 1
                except Exception as exc:
                    logger.warning("Cannot refresh %s: %s", path, exc)
                    failed.append(path)

        # A partial walk, an offline root or an excluded file is not proof
        # that a source was deleted. Only retire confirmed missing files.
        if not os.path.isdir(directory):
            walk_errors.append(directory)
        failed.extend(walk_errors)
        if not walk_errors:
            for path, old in previous.items():
                key = os.path.normcase(path)
                if key in excluded:
                    continue
                try:
                    os.lstat(path)
                except FileNotFoundError:
                    pass
                except OSError:
                    failed.append(path)
                    continue
                else:
                    # On Windows the old spelling can still resolve after a
                    # case-only rename. Retire it only after verifying its replacement.
                    replacement = verified.get(key)
                    try:
                        if not replacement or not os.path.samefile(path, replacement):
                            continue
                    except OSError:
                        failed.append(path)
                        continue
                try:
                    remove_old(old, {})
                except Exception:
                    failed.append(path)

        return {"success": not failed, "directory": directory, "scanned_files": scanned,
                "unchanged_files": unchanged, "added_count": added, "removed_count": len(removed),
                "failed_count": len(failed), "failed_paths": failed}

    def remove_directory(self, directory: str, *, owner: Optional[str] = None) -> Dict[str, Any]:
        """Remove all chunks under ``directory`` (recursively), and nothing else.

        Selection is a Python-side path-boundary match on each chunk's stored
        ``source`` full path, NOT a Chroma metadata ``where`` filter. No Chroma
        metadata operator selects a scalar string by path prefix (``$contains``
        targets document content / list membership, not a ``source`` substring),
        and a plain substring would over-delete siblings — removing ``/docs``
        must not touch ``/docs2`` or ``/docs_personal``. We therefore match
        ``source == directory`` or ``source`` startswith ``directory + os.sep``,
        the same boundary rule add_directory uses for exclusions. ``directory``
        is abspath-normalized so it matches the absolute ``source`` that indexing
        always stores, regardless of how the caller passed it in.
        """
        return self._remove_path(directory, owner=owner, recursive=True)

    def remove_source(self, source: str, *, owner: str) -> Dict[str, Any]:
        """Retire only one owner's exact file. Report other citations before disk cleanup."""
        if not isinstance(owner, str):
            raise ValueError("An owner is required")
        return self._remove_path(source, owner=owner, recursive=False)

    def _remove_path(self, target: str, *, owner: Optional[str], recursive: bool) -> Dict[str, Any]:
        if not self.healthy:
            return {"success": False, "message": "Collection not initialized"}
        if not target or (owner is not None and not isinstance(owner, str)):
            raise ValueError("Invalid path or owner")
        target = os.path.normcase(os.path.abspath(target))
        prefix = os.path.join(target, "")
        try:
            # None retains the legacy maintenance operation. An explicit
            # empty owner selects only documents imported without an owner.
            plan = []
            shared = False
            for _, collection in self._collections_for_delete(strict=owner is not None):
                rows = collection.get(include=["metadatas"])
                ids = []
                for key, meta in zip(rows["ids"], rows["metadatas"], strict=True):
                    if not isinstance(meta, dict) or not isinstance(meta.get("source"), str):
                        continue
                    path = os.path.normcase(meta["source"])
                    if path != target and not (recursive and path.startswith(prefix)):
                        continue
                    if owner is not None and (meta.get("owner") or "") != owner:
                        shared = True
                        continue
                    ids.append(key)
                if ids:
                    plan.append((collection, ids))

            removed = set()
            for collection, ids in plan:
                for start in range(0, len(ids), 1000):
                    batch = ids[start:start + 1000]
                    collection.delete(ids=batch)
                    if owner is not None and collection.get(ids=batch, include=[])["ids"]:
                        raise RuntimeError("The index still contains selected passages")
                    removed.update(batch)
            n = len(removed)
            logger.info("Removed %d chunks from %s", n, target)
            return {"success": True, "removed_count": n, "shared": shared,
                    "message": f"Removed {n} chunks" if n else "No docs found"}
        except Exception as e:
            logger.error("Removal failed for %s: %s", target, e)
            return {"success": False, "message": str(e)}

    def reindex_directory(
        self, directory: str, file_extensions: Optional[set] = None
    ) -> Dict[str, Any]:
        remove_result = self.remove_directory(directory)
        if not remove_result.get("success"):
            return remove_result
        index_result = self.index_personal_documents(directory, file_extensions)
        return {
            "success": index_result.get("success", False),
            "message": (
                f"Re-index for {directory}: removed {remove_result.get('removed_count', 0)}, "
                f"{index_result.get('message', '')}"
            ),
            "removed_count": remove_result.get("removed_count", 0),
            "indexed_count": index_result.get("indexed_count", 0),
            "failed_count": index_result.get("failed_count", 0),
        }

    # ------------------------------------------------------------------
    # Sentence-boundary-aware chunking
    # ------------------------------------------------------------------

    def _split_into_chunks(
        self, text: str, chunk_size: int = 1000, overlap: int = 200
    ) -> List[str]:
        if not text:
            return []
        if len(text) <= chunk_size:
            return [text]

        # Split into sentences first
        sentences = re.split(r'(?<=[.!?])\s+|\n{2,}', text)
        sentences = [s.strip() for s in sentences if s.strip()]

        chunks: List[str] = []
        current_chunk: List[str] = []
        current_len = 0

        for sentence in sentences:
            sent_len = len(sentence)

            # If a single sentence exceeds chunk_size, split it by character
            if sent_len > chunk_size:
                # Flush current chunk first
                if current_chunk:
                    chunks.append(' '.join(current_chunk))
                    current_chunk = []
                    current_len = 0

                # Hard-split the long sentence
                for start in range(0, sent_len, chunk_size - overlap):
                    chunks.append(sentence[start:start + chunk_size])
                continue

            if current_len + sent_len + 1 > chunk_size and current_chunk:
                chunks.append(' '.join(current_chunk))
                # Keep last few sentences for overlap
                overlap_sentences: List[str] = []
                overlap_len = 0
                for s in reversed(current_chunk):
                    if overlap_len + len(s) > overlap:
                        break
                    overlap_sentences.insert(0, s)
                    overlap_len += len(s) + 1
                current_chunk = overlap_sentences
                current_len = sum(len(s) for s in current_chunk) + max(0, len(current_chunk) - 1)

            current_chunk.append(sentence)
            current_len += sent_len + (1 if current_len > 0 else 0)

        if current_chunk:
            chunks.append(' '.join(current_chunk))

        return chunks if chunks else [text]

    def _split_pdf_into_chunks(
        self, page_texts: List[str], chunk_size: int = 1000, overlap: int = 200
    ) -> List[Dict[str, Any]]:
        """Page-tracking sibling of :meth:`_split_into_chunks`.

        Same sentence-boundary chunking (same ``chunk_size``/``overlap``,
        same sentence regex), but every sentence carries its 1-based source
        page, so each returned chunk knows the ``page_start``/``page_end`` it
        was built from — deterministic for the same PDF, and accurate even
        for a chunk that happens to straddle a page boundary. Returns
        ``[{"text", "page_start", "page_end"}, ...]``.
        """
        sentences: List[tuple] = []
        for page_num, text in enumerate(page_texts, start=1):
            if not text:
                continue
            for s in re.split(r'(?<=[.!?])\s+|\n{2,}', text):
                s = s.strip()
                if s:
                    sentences.append((page_num, s))

        if not sentences:
            return []

        chunks: List[Dict[str, Any]] = []
        current: List[tuple] = []
        current_len = 0

        def _flush() -> None:
            if not current:
                return
            pages = [p for p, _ in current]
            chunks.append({
                'text': ' '.join(s for _, s in current),
                'page_start': min(pages),
                'page_end': max(pages),
            })

        for page_num, sentence in sentences:
            sent_len = len(sentence)

            if sent_len > chunk_size:
                _flush()
                current = []
                current_len = 0
                for start in range(0, sent_len, chunk_size - overlap):
                    chunks.append({
                        'text': sentence[start:start + chunk_size],
                        'page_start': page_num,
                        'page_end': page_num,
                    })
                continue

            if current_len + sent_len + 1 > chunk_size and current:
                _flush()
                overlap_items: List[tuple] = []
                overlap_len = 0
                for item in reversed(current):
                    if overlap_len + len(item[1]) > overlap:
                        break
                    overlap_items.insert(0, item)
                    overlap_len += len(item[1]) + 1
                current = overlap_items
                current_len = sum(len(s) for _, s in current) + max(0, len(current) - 1)

            current.append((page_num, sentence))
            current_len += sent_len + (1 if current_len > 0 else 0)

        _flush()
        return chunks

    # ------------------------------------------------------------------
    # Delete by metadata
    # ------------------------------------------------------------------

    def delete_by_source(self, source: str) -> int:
        """Remove all chunks whose metadata['source'] matches *source*.
        Returns the number of removed chunks."""
        if not self.healthy:
            return 0
        try:
            removed_ids = set()
            for _lane_name, collection in self._collections_for_delete():
                results = collection.get(
                    where={"source": source},
                    include=[],
                )
                ids = results.get("ids", [])
                if ids:
                    collection.delete(ids=ids)
                    removed_ids.update(ids)
            logger.info(f"Deleted {len(removed_ids)} chunks for source={source}")
            return len(removed_ids)
        except Exception as e:
            logger.error(f"delete_by_source failed: {e}")
            return 0

    # ------------------------------------------------------------------
    # Convenience
    # ------------------------------------------------------------------

    def retrieve(self, query: str, k: int = 5) -> List[str]:
        return [r['document'] for r in self.search(query, k)]
