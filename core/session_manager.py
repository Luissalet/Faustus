# core/session_manager.py
"""
Session management — all session business logic and DB operations.

This is the single place that handles:
- Loading/saving sessions to database
- Adding messages to sessions
- Session lifecycle (create, archive, delete)
"""

import json
import uuid
import logging
import time
from datetime import datetime, timezone, timedelta
from typing import Dict, Optional

from sqlalchemy import func, not_, or_

from .database import Session as DbSession, ChatMessage as DbChatMessage, Document as DbDocument, SessionWire as DbSessionWire, SessionLocal, utcnow_naive
from .message_folds import FOLD_ID, FOLDED_INTO, fold_in_place, folded_metadata, folded_rows, metadata_of, open_metadata
from .models import Session, ChatMessage
from src.attachment_refs import persistable_message_content
from src.stalled_requests import KINDS
from src.upload_handler import reserve_message_upload_references

# Re-export singleton accessors from models for convenience
from .models import set_session_manager_instance, get_session_manager_instance

logger = logging.getLogger(__name__)


def _message_timestamp_iso(value: Optional[datetime]) -> Optional[str]:
    """Return a stable ISO timestamp for chat message metadata."""
    if not value:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat().replace("+00:00", "Z")


def _parse_msg_content(raw):
    """Parse message content from DB — deserialises JSON arrays back to lists
    (multimodal content with image/audio attachments)."""
    if isinstance(raw, list):
        return raw
    if isinstance(raw, str) and raw.startswith('[{') and '"type"' in raw:
        try:
            parsed = json.loads(raw)
            # Only treat as serialized multimodal content when EVERY element is
            # a dict whose "type" is a recognized content-block kind. Otherwise a
            # plain text message that merely *looks* like a JSON array of objects
            # (e.g. a user pasting an API schema/sample with a "type" field) was
            # silently parsed back into a list, destroying the original string.
            _BLOCK_TYPES = {
                "text", "image", "image_url", "audio", "input_audio",
                "input_image", "document", "file",
            }
            if (isinstance(parsed, list) and parsed
                    and all(isinstance(p, dict) and p.get("type") in _BLOCK_TYPES
                            for p in parsed)):
                return parsed
        except (json.JSONDecodeError, ValueError):
            pass
    return raw


MACHINE_CHATS_LISTED = 100      # of the chats that apps, tasks and jobs open; the older ones are still found by asking for them


class SessionManager:
    """
    Manages chat sessions with database persistence.

    Usage:
        manager = SessionManager()
        session = manager.create_session(id, name, url, model)
        manager.add_message(session.id, ChatMessage("user", "hello"))
        session = manager.get_session(session_id)
    """

    def __init__(self, sessions_file: str = None):
        # sessions_file kept for backward compat, not used
        self.sessions: Dict[str, Session] = {}
        self.upload_handler = None
        self.load_sessions()

    # ------------------------------------------------------------------
    # Loading
    # ------------------------------------------------------------------

    def load_sessions(self):
        """Load session METADATA from the database — messages are
        hydrated on demand by `get_session`. Every chat of the person, and the
        last ones machines opened: an app that opens dozens a day used to push
        the person's own chats out of the list at each restart. Previously this walked every
        message of every session into RAM at boot, which on a long-running
        personal-server box could be tens of thousands of rows held forever
        in `self.sessions`.
        """
        db = SessionLocal()
        try:
            there = db.query(DbSession).filter(
                DbSession.archived == False,
                DbSession.messages.any(),
            ).order_by(DbSession.last_accessed.desc())
            machine = DbSession.origin_kind.in_(KINDS)
            db_sessions = [
                *there.filter(or_(DbSession.origin_kind.is_(None), not_(machine))).all(),
                *there.filter(machine).limit(MACHINE_CHATS_LISTED).all(),
            ]

            # message_count is derived metadata and can drift after interrupted
            # or legacy writes. Count only the chats that are listed so startup
            # remains metadata-only while lazy hydration sees an authoritative
            # positive count for every discovered non-empty session.
            message_counts = {}
            ids = [row.id for row in db_sessions]
            for start in range(0, len(ids), 500):
                message_counts.update(
                    db.query(DbChatMessage.session_id, func.count(DbChatMessage.id))
                    .filter(DbChatMessage.session_id.in_(ids[start:start + 500]))
                    .group_by(DbChatMessage.session_id)
                    .all()
                )

            loaded_count = 0
            for db_session in db_sessions:
                try:
                    session = self._db_to_session_meta(db_session)
                    if session is not None:
                        session.message_count = message_counts[db_session.id]
                        self.sessions[db_session.id] = session
                        loaded_count += 1
                except Exception as e:
                    logger.error(f"Error loading session {db_session.id}: {e}")
                    continue

            logger.info(f"Loaded {loaded_count} session(s) (metadata only)")

        except Exception as e:
            logger.error(f"Error loading sessions: {e}")
            self.sessions = {}
        finally:
            db.close()

    def _db_to_session_meta(self, db_session: DbSession) -> Optional[Session]:
        """Build a Session with empty history. `get_session` will hydrate
        messages from the DB on first read."""
        headers = db_session.headers
        if isinstance(headers, str):
            try:
                headers = json.loads(headers)
            except json.JSONDecodeError:
                headers = {}
        session = Session(
            id=db_session.id,
            name=db_session.name,
            endpoint_url=db_session.endpoint_url,
            model=db_session.model,
            rag=db_session.rag,
            archived=db_session.archived,
            headers=headers,
            history=[],
            owner=getattr(db_session, "owner", None),
            is_important=getattr(db_session, "is_important", False) or False,
            folder=getattr(db_session, "folder", None),
            mode=getattr(db_session, "mode", None),
            project_id=getattr(db_session, "project_id", None),
            forked_from=getattr(db_session, "forked_from", None),
        )
        session.message_count = getattr(db_session, "message_count", 0) or 0
        return session

    def _db_to_session(self, db_session: DbSession, db) -> Optional[Session]:
        """Convert a database session to a Session object."""
        history = []

        # Try relationship first, then direct query
        if db_session.messages:
            for db_msg in db_session.messages:
                meta = json.loads(db_msg.meta_data) if db_msg.meta_data else {}
                if meta is None: meta = {}
                meta['_db_id'] = db_msg.id
                meta.setdefault('timestamp', _message_timestamp_iso(db_msg.timestamp))
                history.append(ChatMessage(
                    role=db_msg.role,
                    content=_parse_msg_content(db_msg.content),
                    metadata=meta,
                ))
        else:
            db_messages = db.query(DbChatMessage).filter(
                DbChatMessage.session_id == db_session.id
            ).order_by(DbChatMessage.timestamp).all()

            for db_msg in db_messages:
                meta = json.loads(db_msg.meta_data) if db_msg.meta_data else {}
                if meta is None: meta = {}
                meta['_db_id'] = db_msg.id
                meta.setdefault('timestamp', _message_timestamp_iso(db_msg.timestamp))
                history.append(ChatMessage(
                    role=db_msg.role,
                    content=_parse_msg_content(db_msg.content),
                    metadata=meta,
                ))

        if not history:
            return None

        # Parse headers
        headers = db_session.headers
        if isinstance(headers, str):
            try:
                headers = json.loads(headers)
            except json.JSONDecodeError:
                headers = {}

        session = Session(
            id=db_session.id,
            name=db_session.name,
            endpoint_url=db_session.endpoint_url,
            model=db_session.model,
            rag=db_session.rag,
            archived=db_session.archived,
            headers=headers,
            history=history,
            owner=getattr(db_session, 'owner', None),
            is_important=getattr(db_session, 'is_important', False) or False,
            folder=getattr(db_session, 'folder', None),
            mode=getattr(db_session, 'mode', None),
            project_id=getattr(db_session, 'project_id', None),
            forked_from=getattr(db_session, 'forked_from', None),
        )

        # The rows just loaded are the whole transcript, so they — not the
        # denormalized sessions.message_count column — are the truth for this
        # cached object. get_session's hydration gate compares against this
        # number; seeding it from a drifted column would ask for a reload that
        # can never close the gap.
        session.message_count = len(history)
        return session

    # ------------------------------------------------------------------
    # Message operations
    # ------------------------------------------------------------------

    def add_message(self, session_id: str, message: ChatMessage):
        """
        Add a message to a session and persist to database.

        Updates the authoritative history list and persists through this
        manager directly so tests and temporary managers do not depend on the
        process-wide session-manager singleton.

        Args:
            session_id: Session ID
            message: ChatMessage to add
        """
        session = self.get_session(session_id)
        session.history.append(message)
        session._history = session.history
        session.message_count = len(session.history)

        self._persist_message(session_id, message)

    def _persist_message(self, session_id: str, message: ChatMessage):
        """Persist a single message to the database."""
        db = SessionLocal()
        try:
            db_session = db.query(DbSession).filter(DbSession.id == session_id).first()
            if db_session is None:
                # A stream/tool callback can outlive a session delete. Do not
                # create a chat_messages row with no parent session; also drop
                # any stale cached session so later writes fail closed too.
                self.sessions.pop(session_id, None)
                logger.warning("Dropping message for deleted session %s", session_id)
                return

            missing_upload_id = reserve_message_upload_references(
                getattr(self, "upload_handler", None),
                getattr(db_session, "owner", None),
                message.content,
                message.metadata,
            )
            if missing_upload_id:
                raise ValueError(
                    f"Referenced upload is no longer available: {missing_upload_id}"
                )

            msg_id = str(uuid.uuid4())
            msg_time = utcnow_naive()
            if message.metadata is None:
                message.metadata = {}
            message.metadata.setdefault('timestamp', _message_timestamp_iso(msg_time))
            # Multimodal content may contain provider data URLs for the live
            # model call. Persist only readable text plus attachment references
            # so chat_messages/FTS do not duplicate upload bytes.
            _content = persistable_message_content(message.content, message.metadata)
            db_message = DbChatMessage(
                id=msg_id,
                session_id=session_id,
                role=message.role,
                content=_content,
                meta_data=json.dumps(message.metadata) if message.metadata else None,
                timestamp=msg_time,
            )
            db.add(db_message)

            if session_id in self.sessions:
                db_session.message_count = len(self.sessions[session_id].history)
            else:
                db_session.message_count = 0
            _now = datetime.now(timezone.utc)
            db_session.last_accessed = _now
            # Clean "last conversation" timestamp — only bumped here on a
            # real message persist, so it powers an accurate "Last active"
            # sort that ignores renames / model swaps / mere opens.
            db_session.last_message_at = _now

            db.commit()

            # Store DB ID on the in-memory message for edit/delete by ID
            message.metadata['_db_id'] = msg_id

            logger.debug(f"Persisted message to session {session_id}")

        except Exception as e:
            logger.error(f"Error persisting message: {e}")
            db.rollback()
        finally:
            db.close()

    def persist_recovered_message(self, session_id: str, message: ChatMessage) -> bool:
        """Commit one recovery message by run identity before marking its log.

        Unlike save_sessions (compatibility no-op), success confirms a database
        commit. Startup recovery is sequential; this is not a concurrent outbox.
        """
        run_id = (message.metadata or {}).get("run_id")
        if not run_id:
            raise ValueError("recovery requires a run_id")
        session = self.get_session(session_id)
        if session is None:
            return False
        db = SessionLocal()
        try:
            parent = db.query(DbSession).filter(DbSession.id == session_id).first()
            if parent is None:
                return False
            existing = None
            for row in db.query(DbChatMessage).filter(
                DbChatMessage.session_id == session_id, DbChatMessage.role == "assistant"
            ).all():
                try:
                    metadata = json.loads(row.meta_data or "{}")
                except (TypeError, ValueError):
                    continue
                if isinstance(metadata, dict) and metadata.get("run_id") == run_id:
                    existing = row
                    break
            missing_upload = reserve_message_upload_references(
                getattr(self, "upload_handler", None), parent.owner,
                message.content, message.metadata,
            )
            if missing_upload:
                raise ValueError("Recovery references an unavailable upload")
            if existing is None:
                existing = DbChatMessage(id=str(uuid.uuid4()), session_id=session_id,
                                         role="assistant", timestamp=utcnow_naive())
                db.add(existing)
            message.metadata.setdefault("timestamp", _message_timestamp_iso(existing.timestamp))
            existing.content = persistable_message_content(message.content, message.metadata)
            existing.meta_data = json.dumps(message.metadata or {})
            db.flush()
            parent.message_count = db.query(DbChatMessage).filter(DbChatMessage.session_id == session_id).count()
            parent.last_accessed = parent.last_message_at = utcnow_naive()
            message_id = existing.id
            db.commit()
            message.metadata["_db_id"] = message_id
            for index, old in enumerate(session.history):
                if (old.metadata or {}).get("run_id") == run_id:
                    session.history[index] = message
                    break
            else:
                session.history.append(message)
            session.message_count = len(session.history)
            return True
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def truncate_messages(self, session_id: str, keep_count: int) -> bool:
        """Truncate session history, keeping only the first `keep_count` messages."""
        session = self.get_session(session_id)

        if keep_count < 0:
            return False

        db = SessionLocal()
        try:
            db_messages = db.query(DbChatMessage).filter(
                DbChatMessage.session_id == session_id
            ).order_by(DbChatMessage.timestamp).all()

            deleted = 0
            for msg in db_messages[keep_count:]:
                db.delete(msg)
                deleted += 1

            db_session = db.query(DbSession).filter(DbSession.id == session_id).first()
            if db_session:
                # keep_count can exceed the real message total (e.g. the AI tool
                # defaults to keep_count=10 on a short session); message_count must
                # track the rows that actually remain, not the requested cap.
                db_session.message_count = min(keep_count, len(db_messages))
                db_session.updated_at = datetime.now(timezone.utc)

            db.commit()

            # Update in-memory
            session.history = session.history[:keep_count]
            session._history = session.history

            logger.info(f"Truncated session {session_id} to {keep_count} messages")
            return True

        except Exception as e:
            logger.error(f"Error truncating session: {e}")
            db.rollback()
            return False
        finally:
            db.close()

    def fold_messages(self, session_id: str, positions: list, summary: ChatMessage,
                      rows: Optional[list] = None) -> bool:
        """Put `summary` in the chat and stop sending the rows it stands for.

        `positions` index `session.history`. No row is deleted, rewritten or
        given a new id: the covered ones get a mark in their metadata
        (core/message_folds.py) and the summary goes right after the last of
        them. All of it is one transaction; False means nothing changed.

        `rows`: the messages the summary was written from, in the order of
        `positions`. Writing it takes a while, and if the chat was edited
        meanwhile those positions hold something else: nothing is touched.
        """
        session = self.get_session(session_id)
        history = session.history
        if rows is not None:
            now_there = [metadata_of(history[i]).get("_db_id") if 0 <= i < len(history) else None for i in positions]
            if now_there != [metadata_of(row).get("_db_id") for row in rows]:
                logger.warning("Session %s changed while it was being summarized", session_id)
                return False
        already = folded_rows(history)
        positions = sorted({int(i) for i in positions} - already)
        if not positions or positions[0] < 0 or positions[-1] >= len(history):
            return False
        ids = [(history[i].metadata or {}).get("_db_id") for i in positions]
        at = positions[-1] + 1
        if summary.metadata is None:
            summary.metadata = {}
        fold_id = str(summary.metadata.setdefault(FOLD_ID, uuid.uuid4().hex))

        db = SessionLocal()
        try:
            db_session = db.query(DbSession).filter(DbSession.id == session_id).first()
            if db_session is None:
                logger.warning("Cannot summarize a missing session %s", session_id)
                return False
            stored = (
                db.query(DbChatMessage.id, DbChatMessage.timestamp)
                .filter(DbChatMessage.session_id == session_id)
                .order_by(DbChatMessage.timestamp)
                .all()
            )
            place = {row.id: i for i, row in enumerate(stored)}
            if any(row_id not in place for row_id in ids):
                logger.warning("Not summarizing session %s: a message is not stored yet", session_id)
                return False

            updates = {row_id: {"id": row_id} for row_id in ids}
            for start in range(0, len(ids), 500):
                chunk = ids[start:start + 500]
                for row in db.query(DbChatMessage.id, DbChatMessage.meta_data).filter(DbChatMessage.id.in_(chunk)):
                    meta = json.loads(row.meta_data) if row.meta_data else {}
                    updates[row.id]["meta_data"] = json.dumps(
                        folded_metadata(meta if isinstance(meta, dict) else {}, fold_id))

            # The summary takes the instant after the last row it covers. Rows
            # written together sit a microsecond apart: those behind it move on
            # by one, only as far as the first gap.
            now = utcnow_naive()
            last = place[ids[-1]]
            previous = (stored[last].timestamp or now) + timedelta(microseconds=1)
            summary_time = previous
            for row in stored[last + 1:]:
                if row.timestamp is not None and row.timestamp > previous:
                    break
                previous += timedelta(microseconds=1)
                updates.setdefault(row.id, {"id": row.id})["timestamp"] = previous
            for keys in ({"id", "meta_data"}, {"id", "timestamp"}, {"id", "meta_data", "timestamp"}):
                batch = [u for u in updates.values() if set(u) == keys]
                if batch:
                    db.bulk_update_mappings(DbChatMessage, batch)

            summary_id = str(uuid.uuid4())
            summary.metadata.setdefault("timestamp", _message_timestamp_iso(now))
            db.add(DbChatMessage(
                id=summary_id, session_id=session_id, role=summary.role,
                content=persistable_message_content(summary.content, summary.metadata),
                meta_data=json.dumps({k: v for k, v in summary.metadata.items() if k != "_db_id"}),
                timestamp=summary_time,
            ))
            # A side thread remembers the position it was opened from.
            db.query(DbSessionWire).filter(
                DbSessionWire.source_session_id == session_id,
                DbSessionWire.anchor_index >= at,
            ).update({DbSessionWire.anchor_index: DbSessionWire.anchor_index + 1}, synchronize_session=False)
            db_session.message_count = len(stored) + 1
            db_session.updated_at = db_session.last_accessed = datetime.now(timezone.utc)
            db.commit()
        except Exception as e:
            logger.error("Error summarizing session %s: %s", session_id, e)
            db.rollback()
            return False
        finally:
            db.close()

        summary.metadata["_db_id"] = summary_id
        fold_in_place(history, positions, summary, fold_id)
        session.message_count = len(history)
        try:
            # Answers set aside by an edit remember a position too.
            from src import chat_versions
            chat_versions.move_cuts(session_id, at, 1)
        except Exception as e:  # noqa: BLE001 - the chat itself is already saved
            logger.debug("Saved versions of %s were not moved: %s", session_id, e)
        logger.info("Session %s: %d messages covered by a summary, all kept", session_id, len(positions))
        return True

    def unfold_messages(self, session_id: str, position: int) -> int:
        """Take out the summary at `position` and send its messages again.

        The reverse of `fold_messages`, also in one transaction. Returns how
        many messages came back; 0 means that row is not such a summary, or
        that nothing could be written.
        """
        session = self.get_session(session_id)
        history = session.history
        if not 0 <= position < len(history):
            return 0
        own = metadata_of(history[position])
        fold_id, summary_id, over = own.get(FOLD_ID), own.get("_db_id"), own.get(FOLDED_INTO)
        if not fold_id or not summary_id:
            return 0

        def freed(meta):
            # Under a summary that is itself covered, they pass to the one above.
            return folded_metadata(meta, over) if over else open_metadata(meta)

        db = SessionLocal()
        try:
            batch = []
            for row in db.query(DbChatMessage.id, DbChatMessage.meta_data).filter(
                DbChatMessage.session_id == session_id, DbChatMessage.meta_data.like(f"%{fold_id}%")
            ):
                meta = json.loads(row.meta_data)
                if isinstance(meta, dict) and meta.get(FOLDED_INTO) == fold_id:
                    batch.append({"id": row.id, "meta_data": json.dumps(freed(meta))})
            if not batch:
                return 0
            db.bulk_update_mappings(DbChatMessage, batch)
            db.query(DbChatMessage).filter(DbChatMessage.id == summary_id).delete()
            db.query(DbSessionWire).filter(
                DbSessionWire.source_session_id == session_id,
                DbSessionWire.anchor_index >= position,
            ).update({DbSessionWire.anchor_index: DbSessionWire.anchor_index - 1}, synchronize_session=False)
            db_session = db.query(DbSession).filter(DbSession.id == session_id).first()
            if db_session:
                db_session.message_count = (
                    db.query(DbChatMessage).filter(DbChatMessage.session_id == session_id).count())
                db_session.updated_at = datetime.now(timezone.utc)
            db.commit()
        except Exception as e:
            logger.error("Error taking a summary out of session %s: %s", session_id, e)
            db.rollback()
            return 0
        finally:
            db.close()

        for message in history:
            if metadata_of(message).get(FOLDED_INTO) == fold_id:
                message.metadata = freed(message.metadata)
        history.pop(position)
        session.message_count = len(history)
        try:
            from src import chat_versions
            chat_versions.move_cuts(session_id, position + 1, -1)
        except Exception as e:  # noqa: BLE001 - the chat itself is already saved
            logger.debug("Saved versions of %s were not moved: %s", session_id, e)
        return len(batch)

    def replace_messages(self, session_id: str, messages: list) -> bool:
        """Replace a session's persisted and in-memory history atomically."""
        session = self.get_session(session_id)
        db = SessionLocal()
        try:
            db_session = db.query(DbSession).filter(DbSession.id == session_id).first()
            if db_session is None:
                logger.warning("Cannot replace history for missing session %s", session_id)
                return False

            # Reserve every incoming attachment before removing any durable
            # message row. reserve_upload() shares the upload lifecycle lock
            # with cleanup, so an upload cannot be deleted between this
            # ownership check/access touch and the replacement transaction.
            # A failed reservation must leave the existing transcript intact.
            for message in messages:
                missing_upload_id = reserve_message_upload_references(
                    getattr(self, "upload_handler", None),
                    getattr(db_session, "owner", None),
                    message.content,
                    message.metadata,
                )
                if missing_upload_id:
                    raise ValueError(
                        f"Referenced upload is no longer available: {missing_upload_id}"
                    )

            db.query(DbChatMessage).filter(DbChatMessage.session_id == session_id).delete()
            now = datetime.now(timezone.utc)
            for i, message in enumerate(messages):
                msg_id = str(uuid.uuid4())
                db_message = DbChatMessage(
                    id=msg_id,
                    session_id=session_id,
                    role=message.role,
                    # Mirrors _persist_message: keep raw media bytes out of the
                    # persisted transcript and search index.
                    content=persistable_message_content(message.content, message.metadata),
                    meta_data=json.dumps(message.metadata) if message.metadata else None,
                    timestamp=now + timedelta(microseconds=i),
                )
                db.add(db_message)
                if message.metadata is None:
                    message.metadata = {}
                message.metadata["_db_id"] = msg_id

            db_session.message_count = len(messages)
            db_session.updated_at = now
            db_session.last_accessed = now
            db_session.last_message_at = now

            db.commit()
            session.history = list(messages)
            session._history = session.history
            session.message_count = len(messages)
            logger.info("Replaced session %s history with %d messages", session_id, len(messages))
            return True
        except Exception as e:
            logger.error("Error replacing session history: %s", e)
            db.rollback()
            return False
        finally:
            db.close()

    # ------------------------------------------------------------------
    # Session CRUD
    # ------------------------------------------------------------------

    def get_session(self, session_id: str) -> Session:
        """Get a session by ID, loading complete DB history when needed.

        Sessions seeded by ``load_sessions`` start with empty history, and a
        cached session can also become partially stale. Refresh metadata first,
        then hydrate whenever the cached transcript is short of the stored rows.
        Model-send routes enter through this method before building context,
        while paginated display history reads SQLite directly.

        The gate compares against ``sync_session_metadata``'s reconciled count
        (the real ``chat_messages`` total), never the denormalized column, so a
        hydrate always closes the gap and the next read is a cache hit.
        """
        if session_id not in self.sessions:
            self._load_session_from_db(session_id)

        # Keep model/endpoint metadata fresh. Endpoint deletion can clear the
        # DB row while a session object is still cached in RAM. Refreshing first
        # also exposes the authoritative message count before completeness is
        # checked.
        self.sync_session_metadata(session_id)

        cached = self.sessions[session_id]
        cached_count = len(cached.history or [])
        stored_count = int(getattr(cached, "message_count", 0) or 0)
        if cached_count < stored_count:
            self._load_session_from_db(session_id)

        # Update last_accessed
        self._touch_session(session_id)

        return self.sessions[session_id]

    def sync_session_metadata(self, session_id: str) -> bool:
        """Refresh non-message session fields from the DB into the cached object.

        ``message_count`` is reconciled against the real ``chat_messages`` rows
        rather than copied from the denormalized ``sessions.message_count``
        column. That column drifts in normal operation — ``_persist_message``
        swallows a failed insert but ``add_message`` has already appended in
        memory, so the next successful persist writes rows+1, and a persist for
        an uncached session writes 0. Hydration keys off this number: a
        drifted-high column would reload the whole transcript on every warm
        read, and a drifted-low one would leave the model a truncated one.
        """
        session = self.sessions.get(session_id)
        if session is None:
            return False
        db = SessionLocal()
        try:
            db_session = db.query(DbSession).filter(DbSession.id == session_id).first()
            if db_session is None:
                return False
            headers = db_session.headers
            if isinstance(headers, str):
                try:
                    headers = json.loads(headers)
                except json.JSONDecodeError:
                    headers = {}
            session.name = db_session.name
            session.endpoint_url = db_session.endpoint_url or ""
            session.model = db_session.model or ""
            session.headers = headers or {}
            session.rag = db_session.rag
            session.archived = db_session.archived
            session.owner = getattr(db_session, "owner", None)
            session.is_important = getattr(db_session, "is_important", False) or False
            # Organisation and project identity are refreshed here too: they are
            # real fields on the cached object now, and both are written by
            # paths that do not go through this manager (the folder by
            # PATCH /session/{sid}, project_id by the lazy backfill in
            # services.projects), so a cached copy would otherwise go stale.
            session.folder = getattr(db_session, "folder", None)
            session.mode = getattr(db_session, "mode", None)
            session.project_id = getattr(db_session, "project_id", None)
            session.forked_from = getattr(db_session, "forked_from", None)
            session.message_count = (
                db.query(DbChatMessage)
                .filter(DbChatMessage.session_id == session_id)
                .count()
            )
            return True
        except Exception as e:
            logger.error(f"Error syncing session metadata {session_id}: {e}")
            return False
        finally:
            db.close()

    def _load_session_from_db(self, session_id: str):
        """Hydrate a single session (with messages) from the database."""
        db = SessionLocal()
        try:
            db_session = db.query(DbSession).filter(DbSession.id == session_id).first()
            if db_session is None:
                raise KeyError(f"Session {session_id} not found")

            session = self._db_to_session(db_session, db)
            if session:
                self.sessions[session_id] = session
            else:
                # No messages — fall back to metadata-only entry so callers
                # don't crash on KeyError for empty sessions.
                meta = self._db_to_session_meta(db_session)
                if meta is None:
                    raise KeyError(f"Session {session_id} could not be loaded")
                self.sessions[session_id] = meta

        except KeyError:
            raise
        except Exception as e:
            logger.error(f"Error loading session {session_id}: {e}")
            raise
        finally:
            db.close()

    #: Seconds between two writes of a chat's `last_accessed`. A turn reads its
    #: session about ten times and each read used to commit.
    TOUCH_EVERY_S = 30.0

    def _touch_session(self, session_id: str):
        """Update last_accessed timestamp."""
        touched = self.__dict__.setdefault("_touched", {})
        now = time.monotonic()
        if now - touched.get(session_id, -self.TOUCH_EVERY_S) < self.TOUCH_EVERY_S:
            return
        if len(touched) > 2000:
            touched.clear()
        touched[session_id] = now
        db = SessionLocal()
        try:
            db_session = db.query(DbSession).filter(DbSession.id == session_id).first()
            if db_session:
                db_session.last_accessed = datetime.now(timezone.utc)
                db.commit()
        except Exception as e:
            logger.error(f"Error updating last_accessed: {e}")
            db.rollback()
        finally:
            db.close()

    def create_session(
        self,
        session_id: str,
        name: str,
        endpoint_url: str,
        model: str,
        rag: bool = False,
        owner: str = None,
        folder: Optional[str] = None,
        mode: Optional[str] = None,
        project_id: Optional[str] = None,
        forked_from: Optional[str] = None,
    ) -> Session:
        """Create a new session and save to database.

        ``folder``, ``mode``, ``project_id`` and ``forked_from`` are persisted
        on the row here rather than left for the caller to set afterwards. Callers used to do
        the latter — ``subagent_tools`` assigns ``child.folder`` /
        ``child.mode`` on the returned object inside a try/except — and because
        the dataclass silently accepted unknown attributes, those assignments
        wrote to nothing durable: the child's row kept folder NULL, and with a
        NULL folder the chat had no project at all. New parameters are keyword-
        friendly and last with defaults so no existing call site changes.
        """
        db = SessionLocal()
        try:
            db_session = DbSession(
                id=session_id,
                name=name,
                endpoint_url=endpoint_url,
                model=model,
                rag=rag,
                headers={},
                owner=owner,
                folder=folder or None,
                mode=mode or None,
                project_id=project_id or None,
                forked_from=forked_from or None,
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc)
            )
            db.add(db_session)
            db.commit()

            session = Session(
                id=session_id,
                name=name,
                endpoint_url=endpoint_url,
                model=model,
                rag=rag,
                headers={},
                owner=owner,
                folder=folder or None,
                mode=mode or None,
                project_id=project_id or None,
                forked_from=forked_from or None,
            )

            self.sessions[session_id] = session
            return session

        except Exception as e:
            db.rollback()
            logger.error(f"Error creating session: {e}")
            raise
        finally:
            db.close()

    def delete_session(self, session_id: str) -> bool:
        """Permanently delete a session and all its messages."""
        db = SessionLocal()
        try:
            try:
                from src.session_image_cleanup import cleanup_session_images
                cleanup_session_images(session_id, db=db)
            except Exception as e:
                logger.warning(f"Image cleanup failed while deleting session {session_id}: {e}")

            # Detach documents so they survive as orphans in the library
            db.query(DbDocument).filter(DbDocument.session_id == session_id).update(
                {DbDocument.session_id: None}, synchronize_session=False
            )

            # Delete messages
            db.query(DbChatMessage).filter(DbChatMessage.session_id == session_id).delete()

            # Delete session
            db_session = db.query(DbSession).filter(DbSession.id == session_id).first()
            if db_session:
                db.delete(db_session)

            # Drop the in-memory copy even when there is no DB row. A "ghost"
            # session lives only here (never persisted, or its row was removed
            # out-of-band); without this it can never be cleared and keeps
            # 404ing on every operation (issue #1044).
            removed_in_memory = self.sessions.pop(session_id, None) is not None

            if db_session or removed_in_memory:
                # Commit the document-detach / message-delete above (a no-op when
                # the ghost had no rows) together with the session delete.
                db.commit()
                logger.info(f"Deleted session {session_id}")
                try:
                    from src.conversation_objective import get_store as objective_store
                    objective_store().delete_session(session_id)
                except Exception as e:
                    logger.warning(f"Objective cleanup failed for deleted session {session_id}: {e}")
                try:
                    # A saved llama-server slot holds the conversation's text:
                    # it goes with the chat (src/slot_cache.py).
                    from src import slot_cache
                    slot_cache.clear(session_id)
                except Exception as e:  # noqa: BLE001 - never blocks a delete
                    logger.debug(f"Slot cache clear failed for deleted session {session_id}: {e}")
                try:
                    # What the session fetched of a project's published history goes
                    # with it (src/origin_session.py).
                    from src import origin_session
                    origin_session.forget(session_id)
                except Exception as e:  # noqa: BLE001 - never blocks a delete
                    logger.debug(f"Published history cleanup failed for deleted session {session_id}: {e}")
                try:
                    from src import web_fetch_pages
                    web_fetch_pages.forget(session_id)
                except Exception as e:  # noqa: BLE001 - the database commit already succeeded
                    logger.warning("Saved web page cleanup failed for deleted session %s: %s", session_id, e)
                try:
                    from src.procedures import store as procedure_store
                    procedure_store.forget_session(session_id)
                except Exception as e:  # noqa: BLE001 - never blocks a delete
                    logger.warning("Could not forget the solved cases of deleted session %s: %s", session_id, e)
                return True
            return False

        except Exception as e:
            logger.error(f"Error deleting session: {e}")
            db.rollback()
            return False
        finally:
            db.close()

    # ------------------------------------------------------------------
    # Session updates
    # ------------------------------------------------------------------

    def set_session_project(
        self, session_id: str, project_id: Optional[str], *, owner: Optional[str] = None
    ) -> bool:
        """Bind a chat to a project (or unbind it with ``project_id=None``).

        Changing project membership is a deliberate act and gets its own entry
        point, separate from renaming or moving the chat: moving a chat between
        sidebar folders must no longer drag its project along with it. Returns
        False — never raises — when the row is absent or belongs to somebody
        else, so a caller cannot use it to discover that a session exists.

        ``owner=None`` means "unscoped caller" (single-user / internal), matching
        how the rest of the codebase treats the nullable owner column.
        """
        db = SessionLocal()
        try:
            row = db.query(DbSession).filter(DbSession.id == session_id).first()
            if row is None:
                return False
            row_owner = getattr(row, "owner", None)
            if owner is not None and row_owner is not None and row_owner != owner:
                return False
            row.project_id = project_id or None
            row.updated_at = datetime.now(timezone.utc)
            db.commit()
            cached = self.sessions.get(session_id)
            if cached is not None:
                cached.project_id = project_id or None
            return True
        except Exception as e:
            db.rollback()
            logger.error(f"Error setting project on session {session_id}: {e}")
            return False
        finally:
            db.close()

    def update_session_name(self, session_id: str, name: str):
        """Update session name."""
        if session_id not in self.sessions:
            return

        db = SessionLocal()
        try:
            db_session = db.query(DbSession).filter(DbSession.id == session_id).first()
            if db_session:
                db_session.name = name
                db_session.updated_at = datetime.now(timezone.utc)
                db.commit()
                self.sessions[session_id].name = name
        except Exception as e:
            db.rollback()
            logger.error(f"Error updating session name: {e}")
            raise
        finally:
            db.close()

    def archive_session(self, session_id: str):
        """Archive a session."""
        if session_id not in self.sessions:
            return

        db = SessionLocal()
        try:
            db_session = db.query(DbSession).filter(DbSession.id == session_id).first()
            if db_session:
                db_session.archived = True
                db_session.updated_at = datetime.now(timezone.utc)
                db.commit()
                self.sessions[session_id].archived = True
        except Exception as e:
            db.rollback()
            logger.error(f"Error archiving session: {e}")
            raise
        finally:
            db.close()

    def mark_important(self, session_id: str, important: bool = True):
        """Mark session as important."""
        db = SessionLocal()
        try:
            db_session = db.query(DbSession).filter(DbSession.id == session_id).first()
            if db_session:
                db_session.is_important = important
                db_session.updated_at = datetime.now(timezone.utc)
                db.commit()

                if session_id in self.sessions:
                    self.sessions[session_id].is_important = important
            else:
                raise KeyError(f"Session {session_id} not found")
        except Exception as e:
            db.rollback()
            logger.error(f"Error marking session important: {e}")
            raise
        finally:
            db.close()

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------

    def get_sessions_for_user(self, username: Optional[str] = None) -> Dict[str, Session]:
        """Return sessions for a specific user (or all if username is None)."""
        if username is None:
            return self.sessions
        return {
            sid: s for sid, s in self.sessions.items()
            if s.owner == username
        }

    def save_sessions(self):
        """No-op for DB compatibility."""

    def ensure_task_session(self, session_id: str, name: str, endpoint_url: str, model: str, owner: str = None, task: object = None) -> Session:
        """Create a task session if it doesn't exist, or return the existing one.

        Unlike create_session, this checks the cache first and does NOT
        overwrite an existing in-memory session. The task scheduler must
        use this instead of direct dict assignment.
        """
        if session_id in self.sessions:
            return self.sessions[session_id]

        # The scheduler may already have committed this session before asking
        # the manager to cache it. Rehydrate instead of inserting its ID again.
        try:
            self._load_session_from_db(session_id)
        except KeyError:
            pass
        else:
            return self.sessions[session_id]
        session = self.create_session(session_id, name, endpoint_url, model, owner=owner)
        if task is not None:
            task.session_id = session_id
        return session

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------

    def cleanup_empty_sessions(self, auto_archive_days: int = 30, min_age_hours: int = 1) -> dict:
        """Clean up empty and old sessions.

        Args:
            auto_archive_days: Age in days before non-important sessions are archived.
            min_age_hours: Minimum age in hours before an empty session can be deleted.
                          Prevents deleting sessions that were just created.
        """
        db = SessionLocal()
        stats = {'deleted_empty': 0, 'archived_old': 0, 'total_checked': 0}

        try:
            all_sessions = db.query(DbSession).all()
            cutoff_date = utcnow_naive() - timedelta(days=auto_archive_days)
            min_age = utcnow_naive() - timedelta(hours=min_age_hours)

            for db_session in all_sessions:
                stats['total_checked'] += 1

                # Delete empty sessions only if older than min_age_hours
                if db_session.message_count == 0:
                    if db_session.created_at is not None:
                        created = db_session.created_at
                        if created.tzinfo is None:
                            created = created.replace(tzinfo=timezone.utc)
                        if created > min_age:
                            continue  # Too young to delete
                    if db_session.id in self.sessions:
                        del self.sessions[db_session.id]
                    db.delete(db_session)
                    stats['deleted_empty'] += 1

                # Archive old sessions
                elif (not db_session.archived and
                      db_session.last_accessed and
                      db_session.last_accessed < cutoff_date and
                      db_session.message_count > 0 and
                      not getattr(db_session, 'is_important', False)):
                    db_session.archived = True
                    stats['archived_old'] += 1

            db.commit()
            logger.info(f"Cleanup: {stats['deleted_empty']} deleted, {stats['archived_old']} archived")

        except Exception as e:
            logger.error(f"Cleanup error: {e}")
            db.rollback()
            raise
        finally:
            db.close()

        return stats
