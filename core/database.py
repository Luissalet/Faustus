import os
import logging
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import unquote, urlparse
from sqlalchemy import DDL, event, create_engine, Column, String, Text, Boolean, DateTime, Integer, ForeignKey, JSON, Index, func, inspect, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.types import TypeDecorator
from sqlalchemy.orm import Session as OrmSession
from sqlalchemy.orm.attributes import flag_dirty
from sqlalchemy.orm import declarative_base, declared_attr, relationship, sessionmaker, backref

from src.runtime_paths import get_app_root
from core.platform_compat import safe_chmod, IS_WINDOWS

logger = logging.getLogger(__name__)

# Create base class for declarative models
Base = declarative_base()


def utcnow_naive() -> datetime:
    """Return naive UTC for existing DateTime columns."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class TimestampMixin:
    """Mixin that adds timestamp fields to models"""
    @declared_attr
    def created_at(cls):
        return Column(DateTime, default=utcnow_naive, nullable=False)
    
    @declared_attr
    def updated_at(cls):
        return Column(DateTime, default=utcnow_naive, onupdate=utcnow_naive, nullable=False)

# Ensure the writable data directory exists before SQLite connects.
from src.constants import DATA_DIR, AUTH_FILE, MEMORY_FILE, USER_PREFS_FILE, SETTINGS_FILE
Path(DATA_DIR).mkdir(parents=True, exist_ok=True)


def _default_database_url() -> str:
    return f"sqlite:///{Path(DATA_DIR) / 'app.db'}"


def _normalize_sqlite_url(url: str) -> str:
    """Resolve relative ordinary SQLite paths without rewriting URI filenames."""
    try:
        parsed = make_url(url)
    except Exception:
        return url

    if parsed.get_backend_name() != "sqlite":
        return url

    db_path = parsed.database
    if (
        not db_path
        or db_path == ":memory:"
        or str(db_path).lower().startswith("file:")
        or os.path.isabs(str(db_path))
    ):
        return url

    absolute_path = (Path(get_app_root()) / str(db_path)).resolve().as_posix()
    return parsed.set(database=absolute_path).render_as_string(
        hide_password=False
    )


# Get database URL from environment, default to SQLite in DATA_DIR
DATABASE_URL = _normalize_sqlite_url(os.getenv("DATABASE_URL", _default_database_url()))

# Create engine. An in-memory SQLite database (the test suite's default) lives
# inside ONE connection: SQLAlchemy's default pool for it keeps a connection
# per thread and drops the oldest past five threads, and a test that touched
# the database from a few worker threads then left the main thread with a
# fresh, empty database ("no such table: sessions" in whatever ran next).
# StaticPool shares the single connection instead.
_engine_kwargs = {}
if "sqlite" in DATABASE_URL and (":memory:" in DATABASE_URL or "mode=memory" in DATABASE_URL):
    from sqlalchemy.pool import StaticPool
    _engine_kwargs["poolclass"] = StaticPool
engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False} if "sqlite" in DATABASE_URL else {},
    **_engine_kwargs,
)


# Sidecar files SQLite can create next to the main DB. -journal is the default
# rollback journal; -wal/-shm appear once WAL is enabled. Each can hold copies of
# secret-bearing pages, so they get the same 0o600 lockdown as the DB itself.
_SQLITE_SIDECARS = ("-journal", "-wal", "-shm")


def _sqlite_db_path(url) -> Optional[str]:
    """Return the filesystem path for a file-backed SQLite URL.

    SQLite query parameters such as ``mode=memory`` only affect filename
    semantics when SQLAlchemy enables URI handling with ``uri=true``. Ordinary
    file URLs must therefore remain file-backed even when they contain a query
    parameter named ``mode``.

    For SQLite ``file:`` URIs, an empty authority or ``localhost`` identifies a
    local path. Other authorities are retained as UNC-style paths.
    """
    if url.get_backend_name() != "sqlite":
        return None

    db_path = url.database
    if not db_path or db_path == ":memory:":
        return None

    db_path = str(db_path)
    query = {
        str(key).lower(): str(value).strip().lower()
        for key, value in dict(getattr(url, "query", {}) or {}).items()
    }
    uri_enabled = query.get("uri") in {"1", "true", "yes", "on"}
    is_file_uri = db_path.lower().startswith("file:")

    if not uri_enabled or not is_file_uri:
        return db_path

    if (
        db_path.lower().startswith("file::memory:")
        or query.get("mode") == "memory"
    ):
        return None

    parsed = urlparse(db_path)
    fs_path = parsed.path or ""
    if not fs_path or fs_path == ":memory:":
        return None

    authority = parsed.netloc
    if authority and authority.lower() != "localhost":
        fs_path = f"//{authority}{fs_path}"

    return unquote(fs_path)

# Create session factory
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


# Listening on the Engine class ensures this listener fires for all Engine
# instances created within the process, not just the primary application engine.
# The isinstance(sqlite3.Connection) check ensures that this PRAGMA foreign_keys=ON
# configuration remains a no-op when using non-SQLite database backends.
@event.listens_for(Engine, "connect")
def set_sqlite_pragma(dbapi_connection, connection_record):
    if isinstance(dbapi_connection, sqlite3.Connection):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        # With the write-ahead log a commit does not wait for the disk and a
        # reader does not wait for a writer (`_use_write_ahead_log`).
        if str(cursor.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal":
            cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.close()


def _use_write_ahead_log() -> bool:
    """Put the main database in WAL once its schema is ready. The mode stays in
    the file. Where it cannot (a network folder), SQLite keeps the one it had."""
    try:
        with engine.connect() as conn:
            mode = conn.execute(text("PRAGMA journal_mode")).scalar()
            changed = str(mode).lower() != "wal"
            if changed:
                mode = conn.execute(text("PRAGMA journal_mode=WAL")).scalar()
        if changed:
            engine.dispose()  # connections opened before the change would keep waiting for the disk
        return str(mode).lower() == "wal"
    except Exception as e:  # noqa: BLE001 - the previous mode works too
        logger.info("app.db keeps its journal mode: %s", e)
        return False


class EncryptedText(TypeDecorator):
    """Text column transparently encrypted at rest via src.secret_storage.

    Writes are Fernet-encrypted (`enc:` prefix); reads decrypt back to
    plaintext, so all consumers use the column normally. Legacy plaintext
    rows pass through unchanged until their next write (a startup migration
    encrypts them). Protects the SQLite file at rest (stolen backup / leaked
    image), not a live process that can read the key.
    """
    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        from src.secret_storage import encrypt
        return encrypt(value)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        from src.secret_storage import decrypt
        return decrypt(value)


class EncryptedHeaders(TypeDecorator):
    """Keep the existing JSON column, encrypting new session credentials.

    Legacy JSON objects remain readable without rewriting unrelated sessions.
    Application code still receives the same dictionary after a restart.
    """
    impl = JSON
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if not value:
            return value
        import json
        from src.secret_storage import encrypt, is_encrypted
        if isinstance(value, str) and is_encrypted(value):
            return value
        return encrypt(json.dumps(value, ensure_ascii=False))

    def process_result_value(self, value, dialect):
        from src.secret_storage import decrypt, is_encrypted
        if isinstance(value, str) and is_encrypted(value):
            import json
            decoded = decrypt(value)
            return json.loads(decoded) if decoded else {}
        return value


class Session(TimestampMixin, Base):
    """
    SQLAlchemy model for Session table.
    Represents a chat session with its configuration and metadata.
    """
    __tablename__ = "sessions"
    
    # Primary key
    id = Column(String, primary_key=True, index=True)
    
    # Session metadata
    name = Column(String, nullable=False)
    endpoint_url = Column(String, nullable=False)
    model = Column(String, nullable=False)
    owner = Column(String, nullable=True, index=True)  # username; null = legacy/shared
    
    # Configuration flags
    rag = Column(Boolean, default=False)
    archived = Column(Boolean, default=False)

    # Organization
    folder = Column(String, nullable=True, default=None)

    # Stable project identity. The folder above organises chats in the sidebar
    # and the user renames it freely; until now it was ALSO how a chat found
    # its project (ProjectStore.get_by_folder), so a rename silently broke the
    # link and moving a chat silently changed its project. This column is the
    # identity, the folder is only organisation. No foreign key: projects live
    # in data/projects.json, so this is a logical reference validated by
    # ProjectStore, and a dangling id degrades to "no project" rather than
    # blocking a write.
    project_id = Column(String, nullable=True, index=True)
    # Chat this one was forked from (POST /api/session/{id}/fork). Null when
    # the session was created fresh. Lets Studio indent clones under their
    # source without inventing a side-thread wire.
    forked_from = Column(String, ForeignKey("sessions.id", ondelete="SET NULL"), nullable=True, index=True)

    # Existing JSON shape in memory; credentials encrypted at rest.
    headers = Column(EncryptedHeaders, default=dict)
    
    # Timestamps are provided by TimestampMixin
    last_accessed = Column(DateTime, default=func.now(), onupdate=func.now())
    # Timestamp of the last actual MESSAGE in this session. Set explicitly
    # only when a message is persisted (NOT onupdate) — so it's a clean
    # "last conversation" signal, immune to renames / model swaps / merely
    # opening the chat (all of which bump updated_at and last_accessed).
    # The "Last active" sort uses this.
    last_message_at = Column(DateTime, nullable=True, default=None)
    
    
    # Indexes - optimized composites
    __table_args__ = (
        Index('ix_sessions_active', 'archived', 'last_accessed'),
        Index('ix_sessions_search', 'name', 'archived'),
    )
    
    # Properties
    is_important = Column(Boolean, default=False)
    message_count = Column(Integer, default=0)
    total_input_tokens = Column(Integer, default=0)
    total_output_tokens = Column(Integer, default=0)
    mode = Column(String, nullable=True)  # 'agent', 'chat', or 'research'
    crew_member_id = Column(String, nullable=True)  # links to crew_members.id
    # CONTRATO_MODOS: this session's behaviour-mode override (an id from
    # `src.behavior_modes`), or NULL to defer to the `behavior_mode_default`
    # setting. Deliberately separate from `mode` above — that is Chat/Agent/
    # research (WHAT the session can do); this is HOW it talks, and the two
    # are picked independently.
    behavior_mode = Column(String, nullable=True)

    # CONTRATO_CONECTORES F2.2: this session's own connector allowlist —
    # JSON array of `McpServer.id` strings, or NULL. NULL means "no explicit
    # per-session override": `src.connector_policy.resolve_allowed_servers`
    # then falls through to the session's project (if any) and, failing
    # that, to today's behavior (every enabled connector, unrestricted).
    # An explicit `[]` is NOT the same as NULL — it is "this chat may call
    # zero MCP connectors" and is honoured as such. Stored as TEXT (not the
    # JSON column type) so the idempotent ALTER TABLE migration below is a
    # plain `ADD COLUMN ... TEXT`, same as every other JSON-in-TEXT column
    # in this file (see `McpServer.disabled_tools` right above its class).
    connector_ids = Column(Text, nullable=True)

    # Lean mode pinned per chat (src/chat_mode.py): JSON object
    # {"v": 1, "mode": "normal"|"lean", "pinned": {setting: value, ...},
    # "pinned_at": epoch seconds}, or NULL for a chat that never had a turn
    # since the column existed. TEXT for the same reason as `connector_ids`.
    chat_profile = Column(Text, nullable=True)

    # Whose chat it is (src/session_origin.py). NULL or 'person' = the person's;
    # 'app', 'schedule', 'job', 'background', 'workflow' = a machine opened it.
    # `origin_key`/`origin_label` name what repeats; the two counters say how
    # many machine turns it had and how many found something.
    origin_kind = Column(String, nullable=True, index=True)
    origin_name = Column(String, nullable=True)
    origin_key = Column(String, nullable=True)
    origin_label = Column(String, nullable=True)
    origin_turns = Column(Integer, default=0)
    origin_useful = Column(Integer, default=0)

    # Relationship to chat messages
    messages = relationship("ChatMessage", back_populates="session", cascade="all, delete-orphan",
                            order_by="ChatMessage.timestamp")
    
    @property
    def is_active(self):
        """Check if session is active (not archived)"""
        return not self.archived
    
    def to_dict(self):
        """Convert session to dictionary for JSON serialization"""
        return {
            'id': self.id,
            'name': self.name,
            'model': self.model,
            'endpoint_url': self.endpoint_url,
            'rag': self.rag,
            'archived': self.archived,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'updated_at': self.updated_at.isoformat() if self.updated_at else None,
            'last_accessed': self.last_accessed.isoformat() if self.last_accessed else None,
            'last_message_at': self.last_message_at.isoformat() if self.last_message_at else None,
            'message_count': self.message_count,
            'is_important': self.is_important,
            'folder': self.folder,
            'project_id': self.project_id,
            'total_input_tokens': self.total_input_tokens or 0,
            'total_output_tokens': self.total_output_tokens or 0,
            'crew_member_id': self.crew_member_id,
        }

class ChatMessage(Base):
    """
    SQLAlchemy model for ChatMessage table.
    Represents individual chat messages within a session.
    """
    __tablename__ = "chat_messages"
    
    # Primary key - using String to support UUIDs
    id = Column(String, primary_key=True, index=True)
    
    # Foreign key to Session
    session_id = Column(String, ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True)
    
    # Message content
    role = Column(String, nullable=False)
    content = Column(Text, nullable=False)
    meta_data = Column("metadata", Text, nullable=True)  # JSON string for metrics etc.

    # Timestamp
    timestamp = Column(DateTime, default=utcnow_naive)
    
    # Relationship to Session
    session = relationship("Session", back_populates="messages")
    
    # Indexes - optimized composite
    __table_args__ = (
        Index('ix_messages_session_time', 'session_id', 'timestamp'),  # Composite for efficient message retrieval
    )

class SessionWire(Base):
    """A cable between two sessions — the only channel context crosses
    between conversations (CONTRATO_EXCURSOS: "lo que el modelo ve es
    exactamente lo que está cableado al nodo"). Two kinds share one table
    because every consumer (the Studio wiring panel, the thought-map) wants
    "everything touching this session" in one query, not a UNION of two:

    - ``branch`` (structural, "sólido"): ``source`` is the parent session,
      ``target`` the side thread created from it. At most one per
      ``target`` — a side thread has exactly one parent — held by
      construction: ``src.side_threads.create_side_thread`` is the only
      place a ``branch`` wire is ever inserted, and it always pairs one with
      a session it just created, so no later code path can attach a second
      one to an existing ``target``.
    - ``reference`` ("discontinuo"): ``source`` is the side thread being
      brought back, ``target`` the session receiving it as one
      ``[Reference: ...]`` block. Several can point at the same ``target``
      (``context_order`` sequences them); ``archived`` retires one without
      deleting the side thread it points at, and a row can also be deleted
      outright without touching either session.
    - ``document`` / ``note`` (CONTRATO_CABLES2 F2, "materiales cableados"):
      a document fragment or a free-form note pinned into ONE session's own
      context, permanently (until withdrawn/removed) rather than as a
      one-message chip. These have no separate "other" session to point at —
      the material belongs to the session it is cabled into — so both FKs
      are set to that same session id, satisfying ``source_session_id NOT
      NULL`` without meaning anything relational for these two kinds. The
      ``source != target`` / no-cycles invariants below apply only to
      ``branch``/``reference``.

    Both foreign keys cascade on delete, so a wire never outlives either
    session it names and needs no side-thread-specific cleanup wherever a
    session is deleted.
    """
    __tablename__ = "session_wires"

    id = Column(String, primary_key=True, index=True)
    owner = Column(String, nullable=True, index=True)
    kind = Column(String, nullable=False)  # 'branch' | 'reference' | 'document' | 'note'

    source_session_id = Column(String, ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True)
    target_session_id = Column(String, ForeignKey("sessions.id", ondelete="CASCADE"), nullable=False, index=True)

    # branch-only: where in source.history this side thread branched from,
    # and the (optional) passage of text the user selected to branch on.
    anchor_index = Column(Integer, nullable=True)
    anchor_passage = Column(Text, nullable=True)  # <= 2000 chars, enforced in src.side_threads

    # reference/document: 'quote'|'full' (reference) or 'selection'|'full' (document)
    depth = Column(String, nullable=False, default="quote")
    context_order = Column(Integer, nullable=False, default=0)
    archived = Column(Boolean, nullable=False, default=False)
    source_fingerprint = Column(String, nullable=True)  # src.side_threads.fingerprint() at wiring time

    # document-only (F2): the wired Document's id.
    document_id = Column(String, nullable=True, index=True)
    # note-only (F2): the note's own text, 1..8000 chars (enforced in src.side_threads).
    note_text = Column(Text, nullable=True)
    # document-only, depth='selection': JSON list of quoted substrings (<= 8, each <= 4000 chars).
    quotes = Column(Text, nullable=True)
    # document-only: JSON list of {"start","end"} character ranges the quotes came from (display only).
    ranges = Column(Text, nullable=True)

    created_at = Column(DateTime, default=utcnow_naive)

    __table_args__ = (
        Index("ix_session_wires_kind_target", "kind", "target_session_id"),
        Index("ix_session_wires_kind_source", "kind", "source_session_id"),
    )


class Document(TimestampMixin, Base):
    """Living document that the AI can create and edit in-place."""
    __tablename__ = "documents"

    id              = Column(String, primary_key=True, index=True)
    session_id      = Column(String, ForeignKey("sessions.id", ondelete="SET NULL"), nullable=True, index=True)
    title           = Column(String, nullable=False, default="Untitled")
    language        = Column(String, nullable=True)          # "python", "markdown", "text", etc.
    current_content = Column(Text, nullable=False, default="")
    version_count   = Column(Integer, default=1)
    is_active       = Column(Boolean, default=True)
    # Soft-archive: hidden from the Library's Documents list/search/Tidy until
    # restored. Distinct from is_active (which tracks "open in a session").
    archived        = Column(Boolean, default=False)
    # Owner of this document. Documents used to derive ownership from their
    # linked chat session, but a session can be deleted (session_id → NULL via
    # SET NULL), orphaning the doc and making it vanish from the owner's
    # Library + search. Owning the row directly is robust against that.
    owner           = Column(String, nullable=True, index=True)
    tidy_verdict    = Column(String, nullable=True)        # "keep", "junk", or None (not yet reviewed)
    # Provenance: if this document was created by opening an email attachment,
    # these point back to the source email so the "Sign and reply" flow can
    # thread a response on the original conversation.
    source_email_uid         = Column(String, nullable=True)
    source_email_folder      = Column(String, nullable=True)
    source_email_account_id  = Column(String, nullable=True)
    source_email_message_id  = Column(String, nullable=True, index=True)

    session  = relationship("Session", backref=backref("documents", cascade="save-update, merge"))
    versions = relationship("DocumentVersion", back_populates="document",
                           cascade="all, delete-orphan", order_by="DocumentVersion.version_number")


class DocumentVersion(Base):
    """Immutable snapshot of a document at a point in time."""
    __tablename__ = "document_versions"

    id             = Column(String, primary_key=True, index=True)
    document_id    = Column(String, ForeignKey("documents.id", ondelete="CASCADE"), nullable=False, index=True)
    version_number = Column(Integer, nullable=False)
    content        = Column(Text, nullable=False)
    summary        = Column(String, nullable=True)     # Edit description
    source         = Column(String, default="ai")      # "ai" or "user"
    created_at     = Column(DateTime, default=utcnow_naive)

    document = relationship("Document", back_populates="versions")


class DocumentComment(TimestampMixin, Base):
    """A comment anchored to a quote+context inside a Document (ADP-05, W1-E).

    Deliberately NOT a new state machine for documents: this table only
    records where a comment points and what it proposes: it never mutates
    `Document.current_content` on its own. `src/document_comments.py` owns
    all anchoring/relocation/accept logic; this row is its storage.

    `quote`/`before_ctx`/`after_ctx` are the anchor: relocation re-finds the
    same span in the CURRENT content by that quote plus its immediate
    surrounding text (never by a stored character offset, which would be
    stale after the very next edit). `structural_pos` (index of the
    markdown block the anchor last resolved into) is a cheap hint for the UI
    to jump to roughly the right place — never the source of truth for
    relocation or for what `accept` rewrites.

    `base_version` is the `Document.version_count` the comment was created
    or last successfully relocated against; `state` degrades to `orphan`
    (never silently reattaches to a different paragraph) when the quote is
    missing or the surrounding text no longer disambiguates a repeated
    quote — see `document_comments.relocate`.
    """
    __tablename__ = "document_comments"

    id            = Column(String, primary_key=True, index=True)
    document_id   = Column(String, ForeignKey("documents.id", ondelete="CASCADE"), nullable=False, index=True)
    owner         = Column(String, nullable=True, index=True)
    base_version  = Column(Integer, nullable=False, default=1)
    quote         = Column(Text, nullable=False)
    before_ctx    = Column(Text, nullable=False, default="")
    after_ctx     = Column(Text, nullable=False, default="")
    structural_pos = Column(Integer, nullable=True)   # markdown block index, best-effort
    body          = Column(Text, nullable=False, default="")
    author        = Column(String, nullable=False, default="human")   # "human" | "model"
    state         = Column(String, nullable=False, default="open")    # "open" | "resolved" | "orphan"
    # Optional proposed edit, applied ONLY at this anchor's span on accept —
    # never as a global first-occurrence `str.replace`.
    proposal_find    = Column(Text, nullable=True)
    proposal_replace = Column(Text, nullable=True)

    document = relationship("Document", backref=backref("comments", cascade="all, delete-orphan"))

    __table_args__ = (
        Index('ix_document_comments_document_state', 'document_id', 'state'),
    )


class GalleryAlbum(TimestampMixin, Base):
    """A photo album/folder."""
    __tablename__ = "gallery_albums"

    id          = Column(String, primary_key=True, index=True)
    name        = Column(String, nullable=False)
    description = Column(Text, default="")
    cover_id    = Column(String, nullable=True)  # GalleryImage.id for cover photo
    owner       = Column(String, nullable=True, index=True)

    images = relationship("GalleryImage", back_populates="album")


class GalleryImage(TimestampMixin, Base):
    """Stores metadata for photos and AI-generated images."""
    __tablename__ = "gallery_images"

    id         = Column(String, primary_key=True, index=True)
    filename   = Column(String, nullable=False, unique=True)
    prompt     = Column(Text, nullable=False, default="")
    caption    = Column(Text, nullable=True, default="")
    model      = Column(String, nullable=True)
    size       = Column(String, nullable=True)
    quality    = Column(String, nullable=True)
    tags       = Column(String, nullable=True, default="")
    ai_tags    = Column(Text, nullable=True, default="")       # AI-generated tags (comma-separated)
    session_id = Column(String, ForeignKey("sessions.id", ondelete="SET NULL"), nullable=True, index=True)
    album_id   = Column(String, ForeignKey("gallery_albums.id", ondelete="SET NULL"), nullable=True, index=True)
    owner      = Column(String, nullable=True, index=True)
    is_active  = Column(Boolean, default=True)
    favorite   = Column(Boolean, default=False)

    # File integrity
    file_hash  = Column(String(64), nullable=True, index=True)  # SHA-256

    # EXIF / photo metadata
    taken_at       = Column(DateTime, nullable=True, index=True)  # EXIF DateTimeOriginal
    camera_make    = Column(String, nullable=True)
    camera_model   = Column(String, nullable=True)
    gps_lat        = Column(String, nullable=True)  # stored as string for precision
    gps_lng        = Column(String, nullable=True)
    width          = Column(Integer, nullable=True)
    height         = Column(Integer, nullable=True)
    file_size      = Column(Integer, nullable=True)  # bytes

    session = relationship("Session", backref=backref("gallery_images"))
    album   = relationship("GalleryAlbum", back_populates="images")

    __table_args__ = (
        Index('ix_gallery_images_tags', 'tags'),
        Index('ix_gallery_images_model', 'model'),
        Index('ix_gallery_images_active', 'is_active', 'created_at'),
    )


class ArtifactRow(TimestampMixin, Base):
    """Every typed output of a run: image, video, audio, document, code, data.

    Deliberately a *new* table that touches nothing.  The masterplan asks for
    reversible migrations, and the cheapest reversible migration is the one
    that adds a table and edits no other: the bridge back to the gallery lives
    here in `legacy_gallery_id`, so undoing this is `DROP TABLE artifacts` and
    the old schema is byte-identical afterwards.  Had the column gone on
    `gallery_images` instead, the reverse would depend on the SQLite version
    the user happens to have.

    The contract is `src.contracts.Artifact`; this row is its storage.  Fields
    it cannot know stay NULL — an image imported from the gallery has no run
    and no recipe, and recording that gap is the point.
    """
    __tablename__ = "artifacts"

    id          = Column(String, primary_key=True, index=True)
    kind        = Column(String, nullable=False, index=True)   # contracts.ARTIFACT_KINDS
    filename    = Column(String, nullable=False)               # bare name inside the store
    sha256      = Column(String(64), nullable=True, index=True)
    media_type  = Column(String, nullable=True)
    byte_size   = Column(Integer, nullable=True)
    label       = Column(Text, nullable=True, default="")
    partial     = Column(Boolean, default=False)
    preview_filename = Column(String, nullable=True)

    owner       = Column(String, nullable=True, index=True)
    project_id  = Column(String, nullable=True, index=True)
    run_id      = Column(String, nullable=True, index=True)
    session_id  = Column(String, nullable=True, index=True)
    skill_id    = Column(String, nullable=True, index=True)
    skill_version = Column(String, nullable=True)

    # Provenance — every one of these is nullable, and NULL means "unknown",
    # never "none".  See contracts.Provenance.unknowns().
    model         = Column(String, nullable=True)
    model_license = Column(String, nullable=True)
    backend       = Column(String, nullable=True)
    recipe        = Column(String, nullable=True)
    recipe_version = Column(String, nullable=True)
    #: Not the same as recipe+version: this says the recipe FILE had not been
    #: edited underneath that name. "Made by image.product 1.0.0" and "made by
    #: whatever image.product 1.0.0 was that week" are different claims.
    recipe_fingerprint = Column(String(64), nullable=True)
    inputs_digest = Column(String(64), nullable=True)
    #: The seed, when whatever made this had one — kept out of the digest
    #: because a digest proves two runs matched and a seed is what somebody
    #: types to make the picture again.
    seed          = Column(Integer, nullable=True)
    #: Where it ran when it was not this process, and the job it ran as.
    engine        = Column(String, nullable=True)
    engine_job_id = Column(String, nullable=True, index=True)
    provenance_note = Column(Text, nullable=True, default="")

    retention_policy = Column(String, nullable=False, default="keep")
    retention_days   = Column(Integer, nullable=True)
    retention_reason = Column(Text, nullable=True, default="")

    #: The one link back to the old world.  Unique so the backfill is
    #: idempotent: running it twice imports nothing the second time.
    legacy_gallery_id = Column(String, nullable=True, unique=True, index=True)

    schema_version = Column(Integer, nullable=False, default=1)

    __table_args__ = (
        Index("ix_artifacts_run_kind", "run_id", "kind"),
        Index("ix_artifacts_owner_created", "owner", "created_at"),
    )


class ArtifactTombstoneRow(Base):
    """Prevent legacy fallback or migration from resurrecting a removed output.

    No foreign key: this minimal identity record deliberately outlives the
    occurrence. Historical rows and files are never edited by this mechanism.
    """
    __tablename__ = 'artifact_tombstones'
    id = Column(String, primary_key=True)
    legacy_artifact_id = Column(String, nullable=True, unique=True, index=True)


class BlobRow(TimestampMixin, Base):
    """Immutable bytes, addressed by hash, owned by nobody (B-017).

    `artifacts` conflates these two things: its primary key is derived from the
    content, so a second run producing identical bytes is indistinguishable
    from the first and gets dropped as already stored. Here the content hash is
    the identity of the BYTES and nothing else — no owner, no run, no
    provenance columns, because bytes belong to nobody.

    The primary key being `blob_<sha256>` is what makes creation atomic: two
    writers of the same content race on a unique key instead of on an
    `os.path.exists()` check, and the loser reads the winner's row.

    `refcount` is a fast index over the occurrences that point here, not the
    authority on them. `src.artifact_identity.collect_garbage()` counts the
    occurrences and reports the difference, because a refcount that drifted low
    is exactly how a collector deletes bytes somebody still references.

    Additive like `artifacts` was: a new table that edits none, so the reverse
    is `rollback_artifact_identity_tables()` and nothing else moves.
    """
    __tablename__ = "artifact_blobs"

    id          = Column(String, primary_key=True, index=True)   # blob_<sha256>
    sha256      = Column(String(64), nullable=False, unique=True, index=True)
    byte_size   = Column(Integer, nullable=False)
    media_type  = Column(String, nullable=True)
    #: The bare name inside ARTIFACT_STORE_DIR. Already `<sha256>.<ext>` today,
    #: which is why the split moves no files.
    filename    = Column(String, nullable=False)
    refcount    = Column(Integer, nullable=False, default=0)
    created_at_iso = Column(String, nullable=False)
    schema_version = Column(Integer, nullable=False, default=1)


class ArtifactOccurrenceRow(TimestampMixin, Base):
    """One logical output, owned — the row `artifacts` loses on a hash collision.

    Its id names an event (`occ_<random>`), never its content, so two runs that
    write the same bytes produce two rows with two owners, two provenances and
    two retentions instead of one row and a silent discard.

    `legacy_artifact_id` is the alias B-017 asks for: the old `art_<hash[:24]>`
    id, stored and uniquely indexed rather than recomputed, because that id
    truncated the hash and cannot be inverted back into one. Unique, so the
    copy from `artifacts` is idempotent the same way `legacy_gallery_id` makes
    the gallery backfill idempotent.

    Provenance columns are duplicated from `artifacts` on purpose rather than
    shared through a join: they describe the occurrence, and the whole defect is
    that the old schema attached them to the content.
    """
    __tablename__ = "artifact_occurrences"

    id          = Column(String, primary_key=True, index=True)
    #: A reference, not an identity. Two occurrences of one blob are two artifacts.
    blob_sha256 = Column(String(64), nullable=False, index=True)
    kind        = Column(String, nullable=False, index=True)   # contracts.ARTIFACT_KINDS
    label       = Column(Text, nullable=True, default="")      # the name the run chose
    partial     = Column(Boolean, nullable=False, default=False)

    owner       = Column(String, nullable=True, index=True)
    project_id  = Column(String, nullable=True, index=True)
    run_id      = Column(String, nullable=True, index=True)
    session_id  = Column(String, nullable=True, index=True)
    skill_id    = Column(String, nullable=True, index=True)
    skill_version = Column(String, nullable=True)
    approval_id = Column(String, nullable=True, index=True)

    # Provenance — nullable, and NULL means "unknown", never "none".
    model         = Column(String, nullable=True)
    model_license = Column(String, nullable=True)
    backend       = Column(String, nullable=True)
    recipe        = Column(String, nullable=True)
    recipe_version = Column(String, nullable=True)
    recipe_fingerprint = Column(String(64), nullable=True)
    inputs_digest = Column(String(64), nullable=True)
    seed          = Column(Integer, nullable=True)
    engine        = Column(String, nullable=True)
    engine_job_id = Column(String, nullable=True, index=True)
    #: JSON list of occurrence ids, kept as text for the same reason the
    #: workflow definition is: a list this table never filters on does not earn
    #: a second table.
    source_artifact_ids = Column(Text, nullable=True)
    provenance_note = Column(Text, nullable=True, default="")

    #: Retention is per occurrence, never per blob. An ephemeral attachment and
    #: a kept artifact can share bytes, and evaluating the policy on the blob
    #: would let one of them decide the other's lifetime.
    retention_policy = Column(String, nullable=False, default="keep")
    retention_days   = Column(Integer, nullable=True)
    retention_reason = Column(Text, nullable=True, default="")

    #: variation_of / derived_from / supersedes / part_of, as JSON (F-012).
    relations_json = Column(Text, nullable=True)

    legacy_artifact_id = Column(String, nullable=True, unique=True, index=True)
    created_at_iso = Column(String, nullable=False)
    schema_version = Column(Integer, nullable=False, default=1)

    __table_args__ = (
        Index("ix_occurrences_owner_created", "owner", "created_at_iso"),
        #: The pair every read path uses: which of this blob's occurrences may
        #: this caller see. Physical dedupe must not grant logical access, and
        #: this index is what makes asking cheap enough to always ask.
        Index("ix_occurrences_blob_owner", "blob_sha256", "owner"),
        Index("ix_occurrences_run_kind", "run_id", "kind"),
    )


class DerivedArtifactRow(TimestampMixin, Base):
    """A regenerable rendering of a blob: preview, thumbnail, proxy, waveform,
    subtitle, transcode, embedding.

    It hangs off the BLOB, not off the occurrence: a thumbnail of some bytes is
    a function of those bytes, and hanging it off the occurrence would store two
    byte-identical thumbnails for two owners of one original. Access control
    does not leak through it because a derivative is only reached via an
    occurrence the caller may already see.

    The id is derived from (source, kind, recipe, recipe version), so a
    regeneration updates one row instead of appending one per pass.
    """
    __tablename__ = "artifact_derivatives"

    id          = Column(String, primary_key=True, index=True)
    source_sha256 = Column(String(64), nullable=False, index=True)
    derived_kind = Column(String, nullable=False, index=True)
    filename    = Column(String, nullable=False)
    sha256      = Column(String(64), nullable=True, index=True)
    byte_size   = Column(Integer, nullable=True)
    media_type  = Column(String, nullable=True)
    #: What made it, so it can be made again — and so a derivative produced by
    #: an older recipe is recognisable as stale instead of merely present.
    recipe      = Column(String, nullable=True)
    recipe_version = Column(String, nullable=True)
    created_at_iso = Column(String, nullable=False)
    schema_version = Column(Integer, nullable=False, default=1)

    __table_args__ = (
        Index("ix_derivatives_source_kind", "source_sha256", "derived_kind"),
    )


class ApprovalRow(TimestampMixin, Base):
    """A card that was shown to a person, and what they said.

    The plan is stored whole (`plan_json`) next to its fingerprint, not just
    the fingerprint, because when a later plan does not match, the useful
    answer is *which field moved* — "the recipient changed from a@x to b@y"
    rather than "approval expired". `contracts.Approval.covers()` does that
    diff and needs both plans to do it.

    Additive like `artifacts`: one new table, nothing else touched, so the
    reverse is a `DROP TABLE`.
    """
    __tablename__ = "approvals"

    id            = Column(String, primary_key=True, index=True)
    status        = Column(String, nullable=False, default="pending", index=True)
    action        = Column(String, nullable=False, index=True)   # contracts.APPROVAL_TRIGGERS
    plan_fingerprint = Column(String(64), nullable=False, index=True)
    plan_json     = Column(Text, nullable=False)

    owner         = Column(String, nullable=True, index=True)
    project_id    = Column(String, nullable=True, index=True)
    run_id        = Column(String, nullable=True, index=True)
    session_id    = Column(String, nullable=True, index=True)

    requested_at  = Column(String, nullable=False)
    decided_at    = Column(String, nullable=True)
    decided_by    = Column(String, nullable=True)
    expires_at    = Column(String, nullable=True)
    uses_left     = Column(Integer, nullable=False, default=1)
    reason        = Column(Text, nullable=True, default="")
    schema_version = Column(Integer, nullable=False, default=1)

    __table_args__ = (
        Index("ix_approvals_owner_status", "owner", "status"),
        Index("ix_approvals_fp_status", "plan_fingerprint", "status"),
    )


class WorkflowRunRow(TimestampMixin, Base):
    """One execution of a workflow definition.

    The definition is stored as JSON on the row, not looked up by id at each
    step: a definition edited while a run is paused must not change what the
    rest of that run does. Same rule as an approval naming a skill version, and
    for the same reason.
    """
    __tablename__ = "workflow_runs"

    id          = Column(String, primary_key=True, index=True)
    workflow_id = Column(String, nullable=False, index=True)
    workflow_version = Column(String, nullable=False)
    definition_fingerprint = Column(String(64), nullable=True, index=True)
    definition_json = Column(Text, nullable=False)

    status      = Column(String, nullable=False, default="pending", index=True)
    owner       = Column(String, nullable=True, index=True)
    project_id  = Column(String, nullable=True, index=True)
    trigger     = Column(String, nullable=False, default="manual")
    inputs_json = Column(Text, nullable=True)

    created_at_iso = Column(String, nullable=False)
    started_at  = Column(String, nullable=True)
    ended_at    = Column(String, nullable=True)
    reason      = Column(Text, nullable=True, default="")

    #: Set by the caller when a trigger could fire twice for one real event (a
    #: webhook redelivery, a scheduler that ran late and then on time). Unique,
    #: so the second attempt to create the run loses instead of duplicating it.
    dedupe_key  = Column(String, nullable=True, unique=True, index=True)
    schema_version = Column(Integer, nullable=False, default=1)

    __table_args__ = (
        Index("ix_workflow_runs_owner_status", "owner", "status"),
    )


class NodeRunRow(TimestampMixin, Base):
    """One node's attempt, written BEFORE the work happens.

    `idempotency_key` is unique across the table: it is derived from the run,
    the node and its config, so a retry carries the same key and the row
    already there is the answer. That is what makes a restart cheap instead of
    dangerous.
    """
    __tablename__ = "workflow_node_runs"

    id          = Column(String, primary_key=True, index=True)
    workflow_run_id = Column(String, nullable=False, index=True)
    node_id     = Column(String, nullable=False, index=True)
    status      = Column(String, nullable=False, default="pending", index=True)
    attempt     = Column(Integer, nullable=False, default=0)
    idempotency_key = Column(String(64), nullable=True, unique=True, index=True)

    started_at  = Column(String, nullable=True)
    ended_at    = Column(String, nullable=True)
    reason      = Column(Text, nullable=True, default="")
    approval_id = Column(String, nullable=True, index=True)
    result_json = Column(Text, nullable=True)
    schema_version = Column(Integer, nullable=False, default=1)

    #: Who is holding this claim and until when (ISO-8601 UTC, the same shape
    #: as started_at). `running` on its own is a status nobody can ever clear:
    #: a process killed after claiming leaves a row that says it is working
    #: forever, and the key on that row then refuses every retry. A lease that
    #: expires turns that permanent lie into a recoverable one.
    lease_owner = Column(String, nullable=True, index=True)
    lease_expires_at = Column(String, nullable=True)
    lease_heartbeat_at = Column(String, nullable=True)
    # A06: same fencing generation as ScheduledTask.lease_generation —
    # bumped on every successful claim_active(), never reset by a release.
    # A node handler compares the generation start_node/claim_active handed
    # it against this column right before its own external effect, via
    # WorkflowStore.claim_active's own return value or a fresh read.
    lease_generation = Column(Integer, nullable=False, default=0)

    #: What is known about the node's side effect, which is NOT what is known
    #: about the attempt. A node that reaches outside and whose worker died
    #: mid-call is `failed` with an effect nobody observed -- retrying it might
    #: send the message twice and refusing to might mean it never went. That
    #: is `unknown`, and it needs a person or a reconciliation pass, not a
    #: retry policy.
    effect_state = Column(String, nullable=False, default="none", index=True)

    __table_args__ = (
        Index("ix_node_runs_run_node", "workflow_run_id", "node_id"),
        Index("ix_node_runs_lease", "status", "lease_expires_at"),
    )


class IterationRunRow(TimestampMixin, Base):
    """One pass of one `loop` node, written BEFORE the pass starts.

    `idempotency_key` is `loop_effect_idempotency_key(run, node, iteration,
    config)`: unique across the table, so two workers opening iteration 3 of
    the same loop lose to one row, while iteration 4 gets a key of its own.
    `result_json` holds the pass's progress, node by node (status, result,
    effect state, and the partial result of a body node that paused), which is
    what lets a process that died mid-pass resume at the same iteration and
    at the same body node rather than start the loop again.
    """
    __tablename__ = "workflow_iteration_runs"

    id          = Column(String, primary_key=True, index=True)
    workflow_run_id = Column(String, nullable=False, index=True)
    node_id     = Column(String, nullable=False, index=True)
    iteration   = Column(Integer, nullable=False, default=1)
    status      = Column(String, nullable=False, default="running", index=True)
    idempotency_key = Column(String(64), nullable=False, unique=True, index=True)
    started_at  = Column(String, nullable=True)
    ended_at    = Column(String, nullable=True)
    reason      = Column(Text, nullable=True, default="")
    result_json = Column(Text, nullable=True)
    budget_json = Column(Text, nullable=True)
    schema_version = Column(Integer, nullable=False, default=1)

    __table_args__ = (
        Index("ix_iteration_runs_run_node", "workflow_run_id", "node_id", "iteration"),
    )


class LoopStateRow(TimestampMixin, Base):
    """What a person added to a loop's ceiling after it ran out.

    Kept apart from the definition (which a run snapshots and never edits) and
    from the iteration rows (which are a record, not a setting): the stored
    ceiling is `definition budget + extra`, so extending a loop is one small,
    visible write that names who asked.
    """
    __tablename__ = "workflow_loop_state"

    id          = Column(String, primary_key=True, index=True)
    workflow_run_id = Column(String, nullable=False, index=True)
    node_id     = Column(String, nullable=False, index=True)
    extra_json  = Column(Text, nullable=True)
    history_json = Column(Text, nullable=True)

    __table_args__ = (
        Index("ix_loop_state_run_node", "workflow_run_id", "node_id", unique=True),
    )


class SavedWorkflowRow(TimestampMixin, Base):
    """A workflow definition kept under a name, per owner.

    Runs snapshot the definition they start from, so editing this row never
    changes a run in flight. `enabled` is the switch that publishes the
    workflow as a tool for outside callers (only when it declares an input
    schema); it is off until somebody turns it on, because publishing is what
    lets another assistant start real work.
    """
    __tablename__ = "workflow_library"

    id          = Column(String, primary_key=True, index=True)
    owner       = Column(String, nullable=False, index=True)
    name        = Column(String, nullable=False)
    title       = Column(String, nullable=True)
    description = Column(Text, nullable=True)
    workflow_id = Column(String, nullable=False, index=True)
    workflow_version = Column(String, nullable=False)
    definition_json = Column(Text, nullable=False)
    enabled     = Column(Boolean, nullable=False, default=False)
    allow_overrides = Column(Boolean, nullable=False, default=True)
    schema_version = Column(Integer, nullable=False, default=1)

    __table_args__ = (
        Index("ix_workflow_library_owner_name", "owner", "name", unique=True),
    )


class WorkflowEvalSetRow(TimestampMixin, Base):
    """A saved set of input cases to run a workflow against, with the checks
    that decide whether each output is acceptable."""
    __tablename__ = "workflow_eval_sets"

    id          = Column(String, primary_key=True, index=True)
    owner       = Column(String, nullable=False, index=True)
    workflow_name = Column(String, nullable=False, index=True)
    name        = Column(String, nullable=False)
    cases_json  = Column(Text, nullable=False)
    schema_version = Column(Integer, nullable=False, default=1)

    __table_args__ = (
        Index("ix_workflow_eval_sets_owner_wf_name", "owner", "workflow_name", "name", unique=True),
    )


class WorkflowEvalReportRow(TimestampMixin, Base):
    """What one evaluation run found: a summary and a verdict per case."""
    __tablename__ = "workflow_eval_reports"

    id          = Column(String, primary_key=True, index=True)
    owner       = Column(String, nullable=False, index=True)
    workflow_name = Column(String, nullable=False, index=True)
    set_id      = Column(String, nullable=True, index=True)
    set_name    = Column(String, nullable=True)
    status      = Column(String, nullable=False, default="running", index=True)
    started_at  = Column(String, nullable=True)
    ended_at    = Column(String, nullable=True)
    summary_json = Column(Text, nullable=True)
    report_json = Column(Text, nullable=True)
    schema_version = Column(Integer, nullable=False, default=1)


class MediaRunRow(TimestampMixin, Base):
    """One render on a media engine, and everything needed to do it again.

    The row exists so a render survives the web process. ComfyUI keeps its own
    history keyed by `engine_job_id`, so after a restart Faustus reconciles by
    asking the engine about that id rather than by trusting a status it wrote
    before it died.

    `values_json` is the whole resolved input set — defaults and the generated
    seed included, not only what the caller typed. A default nobody wrote down
    is a picture that cannot be made again, which defeats the point of keeping
    the row at all.
    """
    __tablename__ = "media_runs"

    id          = Column(String, primary_key=True, index=True)
    workflow_id = Column(String, nullable=False, index=True)
    workflow_version = Column(String, nullable=False)
    workflow_fingerprint = Column(String(64), nullable=True, index=True)

    engine      = Column(String, nullable=False, default="comfyui")
    engine_url  = Column(String, nullable=True)
    engine_job_id = Column(String, nullable=True, index=True)

    #: What we told the engine to call us, derived from this run's id. ComfyUI
    #: echoes it back in `extra_data` on both /queue and /history, which makes
    #: it the only thread that survives a crash between "the server accepted
    #: the prompt" and "we wrote its id down". With the old constant
    #: `faustus` there was nothing to tell one render from another, so a job
    #: burning GPU with no row pointing at it could never be found again.
    client_id   = Column(String, nullable=True, index=True)

    status      = Column(String, nullable=False, default="pending", index=True)
    reason      = Column(Text, nullable=True, default="")
    values_json = Column(Text, nullable=True)
    models_json = Column(Text, nullable=True)
    artifact_ids = Column(Text, nullable=True)      # comma-separated, in order

    owner       = Column(String, nullable=True, index=True)
    project_id  = Column(String, nullable=True, index=True)
    session_id  = Column(String, nullable=True, index=True)
    approval_id = Column(String, nullable=True, index=True)

    created_at_iso = Column(String, nullable=False)
    started_at  = Column(String, nullable=True)
    ended_at    = Column(String, nullable=True)
    schema_version = Column(Integer, nullable=False, default=1)

    __table_args__ = (
        Index("ix_media_runs_owner_status", "owner", "status"),
    )


class EmailAccount(TimestampMixin, Base):
    """A configured IMAP/SMTP account. Supports multiple accounts per user —
    exactly one row per owner has is_default=True.

    Security note: imap_password / smtp_password are stored Fernet-encrypted
    via src/secret_storage.py. The key lives at data/.app_key (mode 0o600,
    gitignored). Anyone with read access to that file can decrypt every
    row, so the threat model is "stolen SQLite backup" rather than
    "process compromise". On first start any legacy plaintext rows are
    migrated automatically (see _migrate_encrypt_email_passwords).
    """
    __tablename__ = "email_accounts"

    id             = Column(String, primary_key=True, index=True)
    owner          = Column(String, nullable=True, index=True)
    name           = Column(String, nullable=False)  # Display name: "Work", "Personal", etc.
    is_default     = Column(Boolean, default=False, nullable=False)
    enabled        = Column(Boolean, default=True, nullable=False)

    # IMAP (receiving)
    imap_host      = Column(String, default="")
    imap_port      = Column(Integer, default=993)
    imap_user      = Column(String, default="")
    imap_password  = Column(String, default="")
    imap_starttls  = Column(Boolean, default=True)

    # SMTP (sending)
    smtp_host      = Column(String, default="")
    smtp_port      = Column(Integer, default=465)
    smtp_security  = Column(String, default="ssl")  # ssl | starttls | none
    smtp_user      = Column(String, default="")
    smtp_password  = Column(String, default="")

    from_address   = Column(String, default="")
    display_name   = Column(String, nullable=True)   # "Hriday Ranka" — used in From: header

    # OAuth2 (Google / Google Workspace). Tokens stored encrypted via secret_storage.
    oauth_provider      = Column(String, nullable=True)   # "google" or None
    oauth_access_token  = Column(String, nullable=True)   # encrypted
    oauth_refresh_token = Column(String, nullable=True)   # encrypted
    oauth_token_expiry  = Column(String, nullable=True)   # unix timestamp string

    __table_args__ = (
        Index('ix_email_accounts_owner_default', 'owner', 'is_default'),
    )


class EmailAccountOwnerLock(Base):
    """Durable per-owner mutex for email-account default mutations.

    Row-locking databases serialize mutations by locking this row before they
    inspect or stage EmailAccount changes.  SQLite uses ``BEGIN IMMEDIATE``
    instead, because it ignores ``SELECT ... FOR UPDATE``; keeping the table in
    the shared metadata still makes the non-SQLite path available without a
    separate migration.  The empty key represents the normalized legacy /
    unconfigured scope shared by ``owner IS NULL`` and ``owner = ''`` rows.
    """
    __tablename__ = "email_account_owner_locks"

    owner_key = Column(String, primary_key=True)


_EMAIL_ACCOUNT_DEFAULT_INDEX = "ux_email_accounts_one_default_per_owner"
_EMAIL_ACCOUNT_DEFAULT_INDEX_DDL = {
    "sqlite": (
        f"CREATE UNIQUE INDEX IF NOT EXISTS {_EMAIL_ACCOUNT_DEFAULT_INDEX} "
        "ON email_accounts (COALESCE(owner, '')) WHERE is_default = 1"
    ),
    "postgresql": (
        f"CREATE UNIQUE INDEX IF NOT EXISTS {_EMAIL_ACCOUNT_DEFAULT_INDEX} "
        "ON email_accounts ((COALESCE(owner, ''))) WHERE is_default IS TRUE"
    ),
}


# SQLAlchemy cannot express one portable partial, functional index across the
# two supported database families.  Register dialect-specific DDL so fresh
# databases get the invariant as part of create_all(); the startup migration
# below installs the same index on existing databases after normalizing legacy
# duplicate rows.
for _dialect_name, _index_ddl in _EMAIL_ACCOUNT_DEFAULT_INDEX_DDL.items():
    event.listen(
        EmailAccount.__table__,
        "after_create",
        DDL(_index_ddl).execute_if(dialect=_dialect_name),
    )


def lock_email_account_owner_mutations(db, *owners: str) -> None:
    """Lock normalized email-account owner scopes in canonical order.

    ``NULL`` and the empty string are one legacy/single-user owner partition,
    matching the unique default-account index.  SQLite has only a database
    writer reservation, while row-locking databases use durable mutex rows.
    Sorting all requested owner keys keeps multi-owner operations such as user
    rename from deadlocking with another mutation that requests the same keys
    in the opposite order.
    """
    from sqlalchemy.exc import IntegrityError

    owner_keys = sorted({owner or "" for owner in owners} or {""})
    if db.get_bind().dialect.name == "sqlite":
        db.execute(text("BEGIN IMMEDIATE"))
        return

    for owner_key in owner_keys:
        lock_row = db.get(
            EmailAccountOwnerLock,
            owner_key,
            with_for_update=True,
        )
        if lock_row is not None:
            continue

        inserted = False
        try:
            with db.begin_nested():
                db.add(EmailAccountOwnerLock(owner_key=owner_key))
                db.flush()
                inserted = True
        except IntegrityError:
            # A competing transaction created the mutex row first.  Once its
            # insert commits, lock that durable row before touching accounts.
            pass

        if not inserted:
            (
                db.query(EmailAccountOwnerLock)
                .filter(EmailAccountOwnerLock.owner_key == owner_key)
                .with_for_update()
                .one()
            )


class ModelEndpoint(TimestampMixin, Base):
    """Admin-configured model endpoints. Models are auto-discovered via /v1/models."""
    __tablename__ = "model_endpoints"

    id = Column(String, primary_key=True, index=True)
    connection_revision = Column(String, nullable=False, default=lambda: uuid.uuid4().hex)
    name = Column(String, nullable=False)          # Display label, e.g. "Local vLLM", "OpenRouter"
    base_url = Column(String, nullable=False)      # Base URL, e.g. "http://localhost:8002/v1"
    api_key = Column(EncryptedText, nullable=True)  # Optional provider API key, encrypted at rest
    is_enabled = Column(Boolean, default=True)
    hidden_models = Column(Text, nullable=True)    # JSON list of model IDs that failed probing
    cached_models = Column(Text, nullable=True)    # JSON list of last-known model IDs (avoids probe on list)
    pinned_models = Column(Text, nullable=True)    # JSON list of admin-pinned model IDs (manual, may not appear in /v1/models)
    model_type = Column(String, nullable=True, default="llm")  # "llm" or "image"
    # auto = classify by URL; local = self-hosted server; api/proxy = external
    # OpenAI-compatible API even when reachable through a private/tailnet IP.
    endpoint_kind = Column(String, nullable=True, default="auto")
    # auto = background refresh with TTL/backoff; manual/disabled = cached-first
    # only unless an explicit endpoint probe is requested.
    model_refresh_mode = Column(String, nullable=True, default="auto")
    model_refresh_interval = Column(Integer, nullable=True, default=None)
    model_refresh_timeout = Column(Integer, nullable=True, default=None)
    # Whether models on this endpoint accept OpenAI-style function
    # schemas + emit `tool_calls`. Auto-detected at Cookbook auto-
    # register time from `--enable-auto-tool-choice` in the serve cmd;
    # can be toggled per-endpoint in the UI. NULL = unknown, falls
    # back to the model-name keyword heuristic in agent_loop.py.
    supports_tools = Column(Boolean, nullable=True, default=None)
    # Per-user ownership. NULL = legacy/shared (visible to every user) — this
    # is the historical default. When non-null, the model picker only shows
    # the endpoint to that user (admins always see everything).
    owner = Column(String, nullable=True, index=True)
    # Optional OAuth/session-backed credential row. Used by subscription-backed
    # providers that need refresh tokens instead of a static API key.
    provider_auth_id = Column(String, nullable=True, index=True)


# Configuration identity is server-owned and changes in the same ORM transaction.
# Bulk SQL is outside these ORM hooks.
@event.listens_for(ModelEndpoint, "before_insert")
def _new_endpoint_connection_revision(mapper, connection, endpoint):
    endpoint.connection_revision = uuid.uuid4().hex


@event.listens_for(ModelEndpoint, "before_update")
def _rotate_endpoint_connection_revision(mapper, connection, endpoint):
    state = inspect(endpoint)
    if any(state.attrs[field].history.has_changes() for field in
           ("base_url", "api_key", "provider_auth_id", "endpoint_kind")):
        endpoint.connection_revision = uuid.uuid4().hex


class ProviderAuthSession(TimestampMixin, Base):
    """Encrypted OAuth/session credentials for refresh-aware model providers."""
    __tablename__ = "provider_auth_sessions"

    id = Column(String, primary_key=True, index=True)
    credential_revision = Column(String, nullable=False, default=lambda: uuid.uuid4().hex)
    __mapper_args__ = {
        "version_id_col": credential_revision,
        "version_id_generator": lambda previous: uuid.uuid4().hex,
    }
    provider = Column(String, nullable=False, index=True)
    owner = Column(String, nullable=True, index=True)
    label = Column(String, nullable=True)
    base_url = Column(String, nullable=False)
    access_token = Column(EncryptedText, nullable=True)
    refresh_token = Column(EncryptedText, nullable=True)
    last_refresh = Column(DateTime, nullable=True)
    auth_mode = Column(String, nullable=True)

# These markers are trusted call-site intent, not persisted credentials or a
# request parameter. A refresh exemption applies to one flush and tokens only.
_AUTHORIZED_OAUTH_REFRESH = object()
_EXPLICIT_PROVIDER_REAUTH = object()


def _mark_provider_auth_oauth_refresh(auth):
    auth._connection_refresh_intent = _AUTHORIZED_OAUTH_REFRESH
    flag_dirty(auth)


def _mark_provider_auth_reauthenticated(auth):
    # Force a real versioned UPDATE even when reconnecting identical tokens.
    auth.credential_revision = uuid.uuid4().hex
    auth._connection_reauth_intent = _EXPLICIT_PROVIDER_REAUTH
    flag_dirty(auth)


@event.listens_for(OrmSession, "before_flush")
def _invalidate_linked_endpoint_revisions(session, flush_context, instances):
    for auth in list(session.dirty) + list(session.new):
        if not isinstance(auth, ProviderAuthSession):
            continue
        refresh = auth.__dict__.pop("_connection_refresh_intent", None) is _AUTHORIZED_OAUTH_REFRESH
        reauth = auth.__dict__.pop("_connection_reauth_intent", None) is _EXPLICIT_PROVIDER_REAUTH
        state = inspect(auth)
        if state.pending:
            continue
        semantic_change = any(state.attrs[field].history.has_changes() for field in
                              ("provider", "owner", "base_url", "auth_mode"))
        token_change = any(state.attrs[field].history.has_changes() for field in
                           ("access_token", "refresh_token"))
        if not (reauth or semantic_change or (token_change and not refresh)):
            continue
        # Every linked endpoint shares these credentials, across owners. Use
        # ORM objects so loaded rows and rollback stay consistent with the DB.
        for endpoint in session.query(ModelEndpoint).filter(
                ModelEndpoint.provider_auth_id == auth.id).all():
            endpoint.connection_revision = uuid.uuid4().hex


@event.listens_for(OrmSession, "after_rollback")
def _clear_provider_auth_revision_intents(session):
    for auth in session.identity_map.values():
        if isinstance(auth, ProviderAuthSession):
            auth.__dict__.pop("_connection_refresh_intent", None)
            auth.__dict__.pop("_connection_reauth_intent", None)


class McpServer(TimestampMixin, Base):
    """Admin-configured MCP (Model Context Protocol) tool servers."""
    __tablename__ = "mcp_servers"

    id = Column(String, primary_key=True, index=True)
    name = Column(String, nullable=False)
    transport = Column(String, nullable=False, default="stdio")  # "stdio" or "sse"
    command = Column(String, nullable=True)      # For stdio: executable path
    args = Column(Text, nullable=True)           # JSON array of command args
    env = Column(Text, nullable=True)            # JSON object of env vars
    url = Column(String, nullable=True)          # For SSE: server URL
    is_enabled = Column(Boolean, default=True)
    oauth_config = Column(Text, nullable=True)   # JSON: provider, keys_file, token_file, scopes
    disabled_tools = Column(Text, nullable=True)  # JSON array of tool names to hide from LLM
    oauth_tokens = Column(EncryptedText, nullable=True)  # JSON {tokens, client_info} for generic MCP OAuth, encrypted at rest
    # Whether this stdio server's child process gets the WHOLE app environment
    # (every provider API key and the internal loopback token) or only the
    # structural variables plus its own declared `env` (src/mcp_manager.py).
    #
    # The Python-side default is True and the migration backfills 1, so every
    # server configured before this column existed keeps working exactly as it
    # did — a server that silently loses the variable it was reading is a
    # regression the user cannot debug. New servers are created with False by
    # the code that adds them, driven by `agent_mcp_min_env`.
    inherit_env = Column(Boolean, default=True, nullable=True)
    # SEC-08 / TOOL-04: the permissions the admin DECLARED for this server at
    # install/update time — JSON {"network": bool, "files": bool, "secrets":
    # bool}, the same vocabulary `src/extension_manifest.py` already stores
    # in its own settings-backed manifest table. This column is the row-level
    # copy that lets a caller read a server's current declared permissions
    # straight off the DB row (routes/mcp/mcp_routes.py, list_servers) without
    # a second settings read, and gives `src/security_policy.py::evaluate`/
    # `ConsentStore` a durable, per-server value to key consent checks on.
    # NULL for every server configured before this column existed — read as
    # "nothing declared yet", not as "no permissions" (see
    # `src/mcp_manager.py::server_declared_permissions` — same "row missing
    # the column" caution as `inherit_env` above).
    declared_permissions = Column(Text, nullable=True)


class Comparison(TimestampMixin, Base):
    """Stores A/B model comparison results."""
    __tablename__ = "comparisons"

    id = Column(String, primary_key=True, index=True)
    session_id = Column(String, nullable=True)     # Parent session context (optional)
    owner = Column(String, nullable=True, index=True)  # username
    prompt = Column(Text, nullable=False)
    model_a = Column(String, nullable=False)
    model_b = Column(String, nullable=False)
    endpoint_a = Column(String, nullable=False)
    endpoint_b = Column(String, nullable=False)
    response_a = Column(Text, nullable=True)
    response_b = Column(Text, nullable=True)
    metrics_a = Column(Text, nullable=True)         # JSON string
    metrics_b = Column(Text, nullable=True)         # JSON string
    winner = Column(String, nullable=True)           # "a", "b", "tie", or null
    is_blind = Column(Boolean, default=True)
    blind_mapping = Column(Text, nullable=True)      # JSON: {"left": "a"/"b", "right": "a"/"b"}
    voted_at = Column(DateTime, nullable=True)

    __table_args__ = (
        Index('ix_comparisons_voted_at', 'voted_at'),
    )


class Signature(TimestampMixin, Base):
    """User-saved visual signatures (image stamps).

    Reusable across PDF form filling, email composition, and document editing.
    `data_png` is a base64-encoded PNG (no `data:` prefix). The SVG vector
    column is reserved for future smooth vector storage. Both are stored
    Fernet-encrypted at rest (see EncryptedText / src.secret_storage); a
    handwritten signature is sensitive, so it must never sit plaintext in the
    DB file. Existing rows are migrated automatically on startup.
    """
    __tablename__ = "signatures"

    id = Column(String, primary_key=True, index=True)
    owner = Column(String, nullable=True, index=True)
    name = Column(String, nullable=False, default="Signature")
    data_png = Column(EncryptedText, nullable=False)   # base64 PNG, encrypted at rest
    width = Column(Integer, nullable=True)
    height = Column(Integer, nullable=True)
    svg = Column(EncryptedText, nullable=True)         # vector signature, encrypted at rest


class ApiToken(TimestampMixin, Base):
    """API tokens for external integrations (n8n, Make, etc.)."""
    __tablename__ = "api_tokens"

    id = Column(String, primary_key=True, index=True)
    owner = Column(String, nullable=True, index=True)
    name = Column(String, nullable=False)
    token_hash = Column(String, nullable=False)
    token_prefix = Column(String, nullable=False)  # first 8 chars for display
    scopes = Column(String, nullable=False, default="chat")
    is_active = Column(Boolean, default=True)
    last_used_at = Column(DateTime, nullable=True)


class Webhook(TimestampMixin, Base):
    """Outgoing webhooks fired on events."""
    __tablename__ = "webhooks"

    id = Column(String, primary_key=True, index=True)
    name = Column(String, nullable=False)
    url = Column(String, nullable=False)
    secret = Column(String, nullable=True)  # HMAC-SHA256 signing secret
    events = Column(String, nullable=False)  # comma-separated event types
    is_active = Column(Boolean, default=True)
    last_triggered_at = Column(DateTime, nullable=True)
    last_status_code = Column(Integer, nullable=True)
    last_error = Column(String, nullable=True)


class UserTool(TimestampMixin, Base):
    """User-created sandboxed mini-apps/tools."""
    __tablename__ = "user_tools"

    id            = Column(String, primary_key=True, index=True)
    name          = Column(String, nullable=False)
    description   = Column(Text, nullable=True)
    icon          = Column(String, nullable=True, default="")
    html_content  = Column(Text, nullable=False)
    scope         = Column(String, nullable=False, default="global")  # "global" or session_id
    session_id    = Column(String, ForeignKey("sessions.id", ondelete="SET NULL"), nullable=True)
    owner         = Column(String, nullable=True, index=True)      # username
    is_pinned     = Column(Boolean, default=False)
    is_active     = Column(Boolean, default=True)
    version       = Column(Integer, default=1)
    author        = Column(String, nullable=True, default="ai")

    session = relationship("Session", backref=backref("user_tools", cascade="all, delete-orphan"))

    __table_args__ = (
        Index('ix_user_tools_scope', 'scope'),
        Index('ix_user_tools_active', 'is_active'),
    )


class UserToolData(Base):
    """Key-value storage for user tool persistent data."""
    __tablename__ = "user_tool_data"

    id         = Column(Integer, primary_key=True, autoincrement=True)
    tool_id    = Column(String, ForeignKey("user_tools.id", ondelete="CASCADE"), nullable=False)
    key        = Column(String, nullable=False)
    value      = Column(Text, nullable=True)
    created_at = Column(DateTime, default=utcnow_naive)
    updated_at = Column(DateTime, default=utcnow_naive, onupdate=utcnow_naive)

    tool = relationship("UserTool", backref=backref("data_entries", cascade="all, delete-orphan"))

    __table_args__ = (
        Index('ix_user_tool_data_tool_key', 'tool_id', 'key', unique=True),
    )


class CrewMember(TimestampMixin, Base):
    """A custom AI persona ('crew member') with its own personality, model, tools, and memory scope."""
    __tablename__ = "crew_members"

    id            = Column(String, primary_key=True, index=True)
    owner         = Column(String, nullable=True, index=True)
    name          = Column(String, nullable=False)
    avatar        = Column(String, nullable=True)
    user_name     = Column(String, nullable=True)          # what they call the user
    personality   = Column(Text, nullable=True)             # system prompt
    model         = Column(String, nullable=True)
    endpoint_url  = Column(String, nullable=True)
    greeting      = Column(Text, nullable=True)
    enabled_tools = Column(Text, nullable=True)             # JSON array or "all"
    session_id    = Column(String, ForeignKey("sessions.id", ondelete="SET NULL"), nullable=True)
    is_active     = Column(Boolean, default=True)
    sort_order    = Column(Integer, default=0)
    is_default_assistant = Column(Boolean, default=False)   # singleton per-owner "personal assistant"
    timezone      = Column(String, nullable=True)           # IANA tz name (e.g. "America/New_York") for scheduled check-ins

    session = relationship("Session", foreign_keys=[session_id],
                           backref=backref("crew_member", uselist=False))


class ScheduledTask(TimestampMixin, Base):
    """A recurring or one-off task — LLM-powered or direct action, time or event triggered."""
    __tablename__ = "scheduled_tasks"

    id             = Column(String, primary_key=True, index=True)
    owner          = Column(String, nullable=True, index=True)
    name           = Column(String, nullable=False, default="Untitled Task")
    prompt         = Column(Text, nullable=True)              # LLM prompt (for task_type="llm")
    task_type      = Column(String, default="llm")            # "llm" | "action"
    action         = Column(String, nullable=True)            # builtin action name (for task_type="action")
    schedule       = Column(String, nullable=True)            # "once", "daily", "weekly", "monthly"
    scheduled_time = Column(String, nullable=True)            # wall time in timezone; legacy rows use UTC
    timezone       = Column(String, nullable=True)            # explicit IANA zone; never shifts legacy rows
    scheduled_day  = Column(Integer, nullable=True)           # day-of-week 0=Mon for weekly, day-of-month for monthly
    scheduled_date = Column(DateTime, nullable=True)          # exact datetime for "once"
    trigger_type   = Column(String, default="schedule")       # "schedule" | "event"
    trigger_event  = Column(String, nullable=True)            # e.g. "session_created", "message_sent"
    trigger_count  = Column(Integer, nullable=True)           # fire every N events
    trigger_counter = Column(Integer, default=0)              # current count toward trigger_count
    next_run       = Column(DateTime, nullable=True, index=True)
    last_run       = Column(DateTime, nullable=True)
    status         = Column(String, default="active")         # "active", "paused", "completed"
    output_target  = Column(String, default="session")        # "session" (extensible later)
    session_id     = Column(String, ForeignKey("sessions.id", ondelete="SET NULL"), nullable=True)
    model          = Column(String, nullable=True)
    endpoint_url   = Column(String, nullable=True)
    run_count      = Column(Integer, default=0)

    cron_expression = Column(String, nullable=True)           # cron string e.g. "*/5 * * * *"
    then_task_id   = Column(String, ForeignKey("scheduled_tasks.id", ondelete="SET NULL"), nullable=True)
    webhook_token  = Column(String, nullable=True, unique=True)
    crew_member_id = Column(String, nullable=True)     # optional link to crew_members.id
    # character_id historically referenced an agent_characters table that was
    # never actually created. Keep the column for schema compatibility but
    # drop the ForeignKey so SQLAlchemy table sort doesn't fail on flush.
    character_id   = Column(String, nullable=True)
    max_steps      = Column(Integer, nullable=True)       # max agent loop iterations (null=unlimited)
    email_results  = Column(Boolean, default=True)        # email results to character.email_to
    notifications_enabled = Column(Boolean, default=True) # per-task on/off for completion notifications

    # A dispatch claim that outlives the process holding it. The scheduler's
    # in-memory guard only ever protected one interpreter, so a second worker,
    # a second server window, or a restart landing on a row whose next_run is
    # still in the past could all select the same overdue task and run it
    # twice -- and the task that runs twice is the one that sends the email.
    # The claim is one conditional UPDATE against these columns; the lease
    # expires so a killed worker's work is recoverable rather than stuck; and
    # lease_key is the occurrence's stable idempotency key, retained across a
    # recovered lease so every attempt at the same occurrence carries the same
    # string for a destination to deduplicate on.
    lease_owner    = Column(String, nullable=True)
    lease_expires_at = Column(DateTime, nullable=True)
    lease_heartbeat_at = Column(DateTime, nullable=True)
    lease_attempt  = Column(Integer, default=0)
    lease_key      = Column(String, nullable=True)
    # A06: bumped by every successful claim (_claim_due_task), fresh or
    # taken over from an expired lease; never reset by a clean release. A
    # zombie attempt that lost the lease to a takeover mid-run compares the
    # generation it was handed against this column (TaskScheduler.
    # still_owner) right before producing an external effect or writing its
    # result, and aborts (`fenced`) instead of racing the new owner.
    lease_generation = Column(Integer, nullable=False, default=0)
    # When the task last went from paused back to active (set by the status listener below). Monitoring starts
    # its "two missed runs" clock here, so a task switched on after a long pause is not reported as silent.
    resumed_at     = Column(DateTime, nullable=True)

    session = relationship("Session", backref=backref("scheduled_tasks", cascade="save-update, merge"))
    then_task = relationship("ScheduledTask", remote_side=[id], foreign_keys=[then_task_id])

    __table_args__ = (
        Index('ix_scheduled_tasks_due', 'status', 'next_run'),
        Index('ix_scheduled_tasks_event', 'trigger_type', 'trigger_event', 'status'),
        Index('ix_scheduled_tasks_lease', 'status', 'lease_expires_at'),
    )


@event.listens_for(ScheduledTask.status, "set", active_history=True)
def _stamp_task_resume(target, value, oldvalue, initiator):
    """Every path that switches a task back on (API, agent tool, import) goes through this attribute."""
    if oldvalue == "paused" and value == "active":
        target.resumed_at = utcnow_naive()


class ExternalEvent(TimestampMixin, Base):
    """Stable incoming event receipt, committed together with native jobs."""
    __tablename__ = "external_events"
    id = Column(String, primary_key=True)
    owner = Column(String, nullable=True, index=True)
    source = Column(String, nullable=False)
    event_type = Column(String, nullable=False)
    event_key = Column(String, nullable=False)
    payload = Column(Text, nullable=False)


class ExternalEventJob(TimestampMixin, Base):
    """Links a receipt to ordinary scheduled work and its separate delivery."""
    __tablename__ = "external_event_jobs"
    id = Column(String, primary_key=True)
    event_id = Column(String, ForeignKey("external_events.id"), nullable=False, index=True)
    parent_task_id = Column(String, nullable=False, index=True)
    task_id = Column(String, nullable=False, unique=True)
    delivery = Column(Text, nullable=True)
    delivery_status = Column(String, nullable=False, default="none")
    delivery_error = Column(Text, nullable=True)


class EditorDraft(TimestampMixin, Base):
    """Persisted in-progress gallery-editor session — layered project state
    that the user can close and reopen later. Stores the full layer payload
    as JSON (with base64-encoded PNG dataURLs per layer) plus a small
    thumbnail for the landing-screen list.
    """
    __tablename__ = "editor_drafts"

    id              = Column(String, primary_key=True, index=True)
    owner           = Column(String, nullable=True, index=True)
    name            = Column(String, nullable=False, default="Untitled")
    # If the draft was opened FROM a gallery photo, point back at it so we
    # can show "Resuming edit of <photo>" and so reopening that photo picks
    # up the same draft rather than starting fresh.
    source_image_id = Column(String, nullable=True, index=True)
    width           = Column(Integer, nullable=True)
    height          = Column(Integer, nullable=True)
    # Full draft body — layer pixels (base64 PNG dataURLs), offsets,
    # opacities, visibility, active id, next id, etc. Kept as TEXT/JSON so
    # we don't have to re-shape the model every time the editor adds a
    # new piece of state.
    payload         = Column(Text, nullable=False, default="")
    # Tiny preview (data URL, ~128px wide) for the landing list. Stored
    # inline so the list endpoint can return everything in one shot.
    thumbnail       = Column(Text, nullable=True)
    is_active       = Column(Boolean, default=True)

    __table_args__ = (
        Index('ix_editor_drafts_owner_updated', 'owner', 'is_active', 'updated_at'),
    )


class TaskRun(Base):
    """Record of a single execution of a ScheduledTask."""
    __tablename__ = "task_runs"

    id          = Column(String, primary_key=True, index=True)
    task_id     = Column(String, ForeignKey("scheduled_tasks.id", ondelete="CASCADE"), nullable=False)
    started_at  = Column(DateTime, nullable=False, default=utcnow_naive)
    finished_at = Column(DateTime, nullable=True)
    status      = Column(String, default="running")  # "running", "success", "error"
    result      = Column(Text, nullable=True)
    error       = Column(Text, nullable=True)
    tokens_used = Column(Integer, nullable=True)
    steps       = Column(Text, nullable=True)             # JSON log of agent tool calls
    model       = Column(String, nullable=True)           # model that actually ran (resolved at execution)

    task = relationship("ScheduledTask", backref=backref("runs", cascade="all, delete-orphan",
                        order_by="TaskRun.started_at.desc()"))

    __table_args__ = (
        Index('ix_task_runs_task', 'task_id', 'started_at'),
    )


class Memory(Base):
    """
    SQLAlchemy model for Memory table.
    Represents persistent memory entries with metadata.
    """
    __tablename__ = "memories"
    
    # Primary key
    id = Column(String, primary_key=True, index=True)
    
    # Memory content
    text = Column(Text, nullable=False)
    
    # Categorization
    category = Column(String, default='fact')
    source = Column(String, default='user')

    # Owner (username)
    owner = Column(String, nullable=True, index=True)

    # Reference to session (nullable)
    session_id = Column(String, ForeignKey("sessions.id", ondelete="SET NULL"), nullable=True, index=True)

    # Timestamp as Unix timestamp
    timestamp = Column(Integer, default=lambda: int(utcnow_naive().timestamp()))

    # Relationship to Session
    session = relationship("Session", backref="memories")

    # Indexes - optimized composites
    __table_args__ = (
        Index('ix_memories_lookup', 'category', 'timestamp'),  # Composite for category-based queries
        Index('ix_memories_session', 'session_id', 'timestamp'),  # Composite for session-based queries
    )

def _migrate_add_last_message_at_column():
    """Add last_message_at to sessions + backfill from the latest message
    timestamp per session (fallback to last_accessed / created_at when a
    session has no messages). Idempotent: column-add is guarded, and the
    backfill only touches rows where last_message_at is still NULL so it
    won't clobber live values on later restarts."""
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.execute("PRAGMA table_info(sessions)")
        columns = [row[1] for row in cursor.fetchall()]
        if "last_message_at" not in columns:
            conn.execute("ALTER TABLE sessions ADD COLUMN last_message_at DATETIME")
        # Backfill any NULL rows: newest message timestamp, else last_accessed,
        # else created_at. Only fills NULLs so it's safe on every startup.
        conn.execute(
            """
            UPDATE sessions
               SET last_message_at = COALESCE(
                   (SELECT MAX(timestamp) FROM chat_messages
                     WHERE chat_messages.session_id = sessions.id),
                   last_accessed,
                   created_at
               )
             WHERE last_message_at IS NULL
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS ix_sessions_last_message_at "
            "ON sessions(archived, last_message_at)"
        )
        conn.commit()
        logging.getLogger(__name__).info("Migrated: added + backfilled 'last_message_at' on sessions")
    except Exception as e:
        logging.getLogger(__name__).warning(f"last_message_at migration failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass

def _migrate_add_document_archived_column():
    """Add `archived` to documents (soft-archive flag). Guarded + idempotent."""
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.execute("PRAGMA table_info(documents)")
        columns = [row[1] for row in cursor.fetchall()]
        if "archived" not in columns:
            conn.execute("ALTER TABLE documents ADD COLUMN archived BOOLEAN DEFAULT 0")
            conn.commit()
            logging.getLogger(__name__).info("Migrated: added 'archived' to documents")
    except Exception as e:
        logging.getLogger(__name__).warning(f"documents.archived migration failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _migrate_add_session_project_id_column():
    """Add `project_id` to sessions (stable chat-to-project link). Guarded + idempotent.

    Purely additive: existing rows keep NULL and go on resolving their project
    through `sessions.folder`, so nothing changes for them until something
    backfills the id. No backfill happens here — a mass rewrite at startup
    would guess wrong for every folder claimed by two projects, and startup is
    the worst place to discover that. `project_for_session` backfills lazily,
    one session at a time, only when the folder match is unambiguous.
    """
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.execute("PRAGMA table_info(sessions)")
        columns = [row[1] for row in cursor.fetchall()]
        if "project_id" not in columns:
            conn.execute("ALTER TABLE sessions ADD COLUMN project_id TEXT")
            conn.execute("CREATE INDEX IF NOT EXISTS ix_sessions_project_id ON sessions(project_id)")
            conn.commit()
            logging.getLogger(__name__).info("Migrated: added 'project_id' to sessions")
    except Exception as e:
        logging.getLogger(__name__).warning(f"sessions.project_id migration failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _migrate_add_session_wire_material_columns():
    """Add F2's "material" wire columns to `session_wires` (CONTRATO_CABLES2).

    `session_wires` itself was created by `create_all` when `SessionWire`
    first landed (CONTRATO_EXCURSOS, commit 1237c6e) — on an install that
    predates F2, `create_all` therefore leaves the table exactly as it was
    and does NOT add these new columns to it (`create_all` only creates
    missing TABLES, never alters existing ones). A brand-new install has no
    such gap: its `session_wires` is created fresh from today's model, with
    every column already present, so the `PRAGMA table_info` check below is
    what keeps this idempotent either way — an existing install gets the
    four columns ALTERed in once, a fresh one finds nothing missing and
    no-ops. Guarded on the table existing at all for the (already
    impossible in practice) case of an even older install this migration
    sequence somehow reached before `create_all` ever ran.
    """
    try:
        with engine.connect() as conn:
            cols = [r[1] for r in conn.execute(text("PRAGMA table_info(session_wires)"))]
            if not cols:
                return
            new_cols = {
                "document_id": "TEXT",
                "note_text": "TEXT",
                "quotes": "TEXT",
                "ranges": "TEXT",
            }
            for col_name, col_def in new_cols.items():
                if col_name not in cols:
                    conn.execute(text(f"ALTER TABLE session_wires ADD COLUMN {col_name} {col_def}"))
            conn.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_session_wires_document_id ON session_wires(document_id)"
            ))
            conn.commit()
            logging.getLogger(__name__).info("Migrated: added material columns to session_wires")
    except Exception as e:
        logging.getLogger(__name__).warning(f"session_wires material columns migration: {e}")


def _migrate_add_session_behavior_mode():
    """Add `behavior_mode` to sessions (CONTRATO_MODOS Lote A).

    Same idempotency story as `_migrate_add_session_wire_material_columns`
    right above: `create_all` only creates missing TABLES, so an install
    whose `sessions` table predates this column needs it ALTERed in once;
    a fresh install already has it from today's model and this is a no-op.
    Purely additive — NULL means "no per-session override", which is
    exactly how `get_session_behavior_mode` already reads a session that
    was never given one, so nothing downstream has to distinguish "old
    row" from "row that explicitly cleared its mode".
    """
    try:
        with engine.connect() as conn:
            cols = [r[1] for r in conn.execute(text("PRAGMA table_info(sessions)"))]
            if not cols:
                return
            if "behavior_mode" not in cols:
                conn.execute(text("ALTER TABLE sessions ADD COLUMN behavior_mode TEXT"))
                conn.commit()
                logging.getLogger(__name__).info("Migrated: added 'behavior_mode' to sessions")
    except Exception as e:
        logging.getLogger(__name__).warning(f"sessions.behavior_mode migration failed: {e}")


def _migrate_add_session_connector_ids():
    """Add `connector_ids` to sessions (CONTRATO_CONECTORES Lote F2).

    Same idempotency story as `_migrate_add_session_behavior_mode` right
    above: `create_all` only creates missing TABLES, so an install whose
    `sessions` table predates this column needs it ALTERed in once; a fresh
    install already has it from today's model and this is a no-op. Purely
    additive — NULL means "no per-session connector override", which is
    exactly how `get_session_connector_ids` already reads a session that
    was never given one.
    """
    try:
        with engine.connect() as conn:
            cols = [r[1] for r in conn.execute(text("PRAGMA table_info(sessions)"))]
            if not cols:
                return
            if "connector_ids" not in cols:
                conn.execute(text("ALTER TABLE sessions ADD COLUMN connector_ids TEXT"))
                conn.commit()
                logging.getLogger(__name__).info("Migrated: added 'connector_ids' to sessions")
    except Exception as e:
        logging.getLogger(__name__).warning(f"sessions.connector_ids migration failed: {e}")


def _migrate_add_session_chat_profile():
    """Add `chat_profile` to sessions (lean mode pinned per chat).

    Same idempotency story as `_migrate_add_session_connector_ids` right
    above: a fresh install already has the column from today's model, an
    older `sessions` table gets it ALTERed in once. Purely additive: NULL
    means "this chat never resolved a profile", which `src.chat_mode` reads
    as "resolve and pin at the next turn".
    """
    try:
        with engine.connect() as conn:
            cols = [r[1] for r in conn.execute(text("PRAGMA table_info(sessions)"))]
            if not cols:
                return
            if "chat_profile" not in cols:
                conn.execute(text("ALTER TABLE sessions ADD COLUMN chat_profile TEXT"))
                conn.commit()
                logging.getLogger(__name__).info("Migrated: added 'chat_profile' to sessions")
    except Exception as e:
        logging.getLogger(__name__).warning(f"sessions.chat_profile migration failed: {e}")



def _migrate_add_session_origin():
    """Add the `origin_*` columns to sessions and mark the chats machines had already opened."""
    try:
        with engine.connect() as conn:
            cols = [r[1] for r in conn.execute(text("PRAGMA table_info(sessions)"))]
            if not cols:
                return
            for name, kind in (("origin_kind", "TEXT"), ("origin_name", "TEXT"), ("origin_key", "TEXT"),
                               ("origin_label", "TEXT"), ("origin_turns", "INTEGER DEFAULT 0"),
                               ("origin_useful", "INTEGER DEFAULT 0")):
                if name not in cols:
                    conn.execute(text(f"ALTER TABLE sessions ADD COLUMN {name} {kind}"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_sessions_origin_kind ON sessions (origin_kind)"))
            from src.constants import DATA_DIR
            from src.session_origin import backfill
            marked = backfill(conn, os.path.join(DATA_DIR, "hoard_copilot.db"))
            conn.commit()
            if marked:
                logging.getLogger(__name__).info("Marked %s chats that machines had opened", marked)
    except Exception as e:
        logging.getLogger(__name__).warning(f"sessions.origin migration failed: {e}")


def _migrate_add_session_forked_from():
    """Add `forked_from` to sessions (Agora #233: Studio fork tree).

    Idempotent like the other session ALTERs: fresh installs already have the
    column from the model; older DBs get it once. NULL means created fresh,
    not a fork.
    """
    try:
        with engine.connect() as conn:
            cols = [r[1] for r in conn.execute(text("PRAGMA table_info(sessions)"))]
            if not cols:
                return
            if "forked_from" not in cols:
                conn.execute(text("ALTER TABLE sessions ADD COLUMN forked_from TEXT"))
                conn.execute(text(
                    "CREATE INDEX IF NOT EXISTS ix_sessions_forked_from ON sessions(forked_from)"
                ))
                conn.commit()
                logging.getLogger(__name__).info("Migrated: added 'forked_from' to sessions")
    except Exception as e:
        logging.getLogger(__name__).warning(f"sessions.forked_from migration failed: {e}")


def _migrate_add_owner_column():
    """Add owner column to sessions table if it doesn't exist."""
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.execute("PRAGMA table_info(sessions)")
        columns = [row[1] for row in cursor.fetchall()]
        if "owner" not in columns:
            conn.execute("ALTER TABLE sessions ADD COLUMN owner TEXT")
            conn.execute("CREATE INDEX IF NOT EXISTS ix_sessions_owner ON sessions(owner)")
            conn.commit()
            logging.getLogger(__name__).info("Migrated: added 'owner' column to sessions")
    except Exception as e:
        logging.getLogger(__name__).warning(f"Migration check failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass

def _migrate_model_endpoints():
    """Recreate model_endpoints table if schema changed (url->base_url)."""
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.execute("PRAGMA table_info(model_endpoints)")
        columns = [row[1] for row in cursor.fetchall()]
        if columns and "base_url" not in columns:
            conn.execute("DROP TABLE IF EXISTS model_endpoints")
            conn.commit()
            logging.getLogger(__name__).info("Migrated: dropped old model_endpoints table (schema change)")
    except Exception as e:
        logging.getLogger(__name__).warning(f"model_endpoints migration check failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass

def _migrate_add_hidden_models_column():
    """Add hidden_models column to model_endpoints if it doesn't exist."""
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.execute("PRAGMA table_info(model_endpoints)")
        columns = [row[1] for row in cursor.fetchall()]
        if columns and "hidden_models" not in columns:
            conn.execute("ALTER TABLE model_endpoints ADD COLUMN hidden_models TEXT")
            conn.commit()
            logging.getLogger(__name__).info("Migrated: added 'hidden_models' column to model_endpoints")
    except Exception as e:
        logging.getLogger(__name__).warning(f"hidden_models migration failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass

def _migrate_add_model_endpoint_owner_column():
    """Add owner column to model_endpoints if it doesn't exist.

    Without this column, the per-user model picker query
    `(owner == user) | (owner IS NULL)` fails with `OperationalError:
    no such column: model_endpoints.owner`, leaving non-admin users
    with an empty picker even when `allowed_models` is unrestricted.
    Backfills NULL for existing rows (treated as shared by the filter).
    """
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.execute("PRAGMA table_info(model_endpoints)")
        columns = [row[1] for row in cursor.fetchall()]
        if columns and "owner" not in columns:
            conn.execute("ALTER TABLE model_endpoints ADD COLUMN owner VARCHAR")
            conn.execute("CREATE INDEX IF NOT EXISTS ix_model_endpoints_owner ON model_endpoints(owner)")
            conn.commit()
            logging.getLogger(__name__).info("Migrated: added 'owner' column + index to model_endpoints")
    except Exception as e:
        logging.getLogger(__name__).warning(f"model_endpoints.owner migration failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _migrate_add_provider_auth_id_column():
    """Add provider_auth_id column to model_endpoints if it doesn't exist."""
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.execute("PRAGMA table_info(model_endpoints)")
        columns = [row[1] for row in cursor.fetchall()]
        if columns and "provider_auth_id" not in columns:
            conn.execute("ALTER TABLE model_endpoints ADD COLUMN provider_auth_id VARCHAR")
            conn.execute("CREATE INDEX IF NOT EXISTS ix_model_endpoints_provider_auth_id ON model_endpoints(provider_auth_id)")
            conn.commit()
            logging.getLogger(__name__).info("Migrated: added 'provider_auth_id' column + index to model_endpoints")
    except Exception as e:
        logging.getLogger(__name__).warning(f"model_endpoints.provider_auth_id migration failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _migrate_add_model_type_column():
    """Add model_type column to model_endpoints if it doesn't exist."""
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.execute("PRAGMA table_info(model_endpoints)")
        columns = [row[1] for row in cursor.fetchall()]
        if columns and "model_type" not in columns:
            conn.execute("ALTER TABLE model_endpoints ADD COLUMN model_type TEXT DEFAULT 'llm'")
            conn.commit()
            logging.getLogger(__name__).info("Migrated: added 'model_type' column to model_endpoints")
    except Exception as e:
        logging.getLogger(__name__).warning(f"model_type migration failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass

def _migrate_add_provider_credential_revision():
    """Backfill optimistic credential versions without reading credentials."""
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    with sqlite3.connect(db_path) as conn:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(provider_auth_sessions)")]
        if not columns:
            return
        if "credential_revision" not in columns:
            conn.execute("ALTER TABLE provider_auth_sessions ADD COLUMN credential_revision TEXT")
        rows = conn.execute("SELECT id FROM provider_auth_sessions WHERE credential_revision IS NULL OR credential_revision = ''").fetchall()
        conn.executemany("UPDATE provider_auth_sessions SET credential_revision = ? WHERE id = ?",
                         [(uuid.uuid4().hex, row[0]) for row in rows])


def _migrate_add_endpoint_connection_revision():
    """Assign opaque identities once; do not derive them from credentials."""
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    with sqlite3.connect(db_path) as conn:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(model_endpoints)")]
        if not columns:
            return
        if "connection_revision" not in columns:
            conn.execute("ALTER TABLE model_endpoints ADD COLUMN connection_revision TEXT")
        rows = conn.execute("SELECT id FROM model_endpoints WHERE connection_revision IS NULL OR connection_revision = ''").fetchall()
        conn.executemany("UPDATE model_endpoints SET connection_revision = ? WHERE id = ?",
                         [(uuid.uuid4().hex, row[0]) for row in rows])


# Connection identity is rotated by ORM hooks above. Anything that writes the same
# rows with plain SQL (a script, a bulk UPDATE, another tool opening app.db) bypasses
# them, so the database enforces the same rule itself. An ORM write changes the
# revision in the same statement, which keeps these triggers quiet for it.
_NEW_REVISION_SQL = "lower(hex(randomblob(16)))"

_REVISION_TRIGGERS = (
    # A row inserted without an identity gets one.
    "CREATE TRIGGER IF NOT EXISTS trg_model_endpoints_revision_insert "
    "AFTER INSERT ON model_endpoints "
    "WHEN NEW.connection_revision IS NULL OR NEW.connection_revision = '' "
    "BEGIN UPDATE model_endpoints SET connection_revision = " + _NEW_REVISION_SQL + " WHERE id = NEW.id; END",
    # Where the endpoint points, how it authenticates or what it is: a new identity.
    "CREATE TRIGGER IF NOT EXISTS trg_model_endpoints_revision_update "
    "AFTER UPDATE OF base_url, api_key, provider_auth_id, endpoint_kind ON model_endpoints "
    "WHEN NEW.connection_revision IS OLD.connection_revision AND ("
    "NEW.base_url IS NOT OLD.base_url OR NEW.api_key IS NOT OLD.api_key OR "
    "NEW.provider_auth_id IS NOT OLD.provider_auth_id OR NEW.endpoint_kind IS NOT OLD.endpoint_kind) "
    "BEGIN UPDATE model_endpoints SET connection_revision = " + _NEW_REVISION_SQL + " WHERE id = NEW.id; END",
    # Credentials changed underneath every endpoint that uses them: new credential
    # version, and a new connection identity for each linked endpoint.
    "CREATE TRIGGER IF NOT EXISTS trg_provider_auth_revision_update "
    "AFTER UPDATE OF provider, owner, base_url, auth_mode, access_token, refresh_token ON provider_auth_sessions "
    "WHEN NEW.credential_revision IS OLD.credential_revision AND ("
    "NEW.provider IS NOT OLD.provider OR NEW.owner IS NOT OLD.owner OR NEW.base_url IS NOT OLD.base_url OR "
    "NEW.auth_mode IS NOT OLD.auth_mode OR NEW.access_token IS NOT OLD.access_token OR "
    "NEW.refresh_token IS NOT OLD.refresh_token) "
    "BEGIN "
    "UPDATE provider_auth_sessions SET credential_revision = " + _NEW_REVISION_SQL + " WHERE id = NEW.id; "
    "UPDATE model_endpoints SET connection_revision = " + _NEW_REVISION_SQL + " WHERE provider_auth_id = NEW.id; "
    "END",
)


def install_revision_triggers(conn) -> list:
    """Create the revision triggers on a raw ``sqlite3`` connection; idempotent.

    Each one is only created when its table and revision column exist, so this
    is safe to run on a database that predates them. Returns the trigger names
    that exist afterwards.
    """
    def _has(table, column):
        return any(row[1] == column for row in conn.execute(f"PRAGMA table_info({table})"))

    if _has("model_endpoints", "connection_revision"):
        conn.execute(_REVISION_TRIGGERS[0])
        conn.execute(_REVISION_TRIGGERS[1])
        if _has("provider_auth_sessions", "credential_revision"):
            conn.execute(_REVISION_TRIGGERS[2])
    return [row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'trg%revision%' ORDER BY name")]


def _migrate_add_revision_triggers():
    """Enforce connection identity in the database, not only in the ORM layer."""
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    with sqlite3.connect(db_path) as conn:
        install_revision_triggers(conn)


def _migrate_add_model_endpoint_refresh_columns():
    """Add endpoint classification / refresh policy columns if missing."""
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.execute("PRAGMA table_info(model_endpoints)")
        columns = [row[1] for row in cursor.fetchall()]
        if columns and "endpoint_kind" not in columns:
            conn.execute("ALTER TABLE model_endpoints ADD COLUMN endpoint_kind TEXT DEFAULT 'auto'")
        if columns and "model_refresh_mode" not in columns:
            conn.execute("ALTER TABLE model_endpoints ADD COLUMN model_refresh_mode TEXT DEFAULT 'auto'")
        if columns and "model_refresh_interval" not in columns:
            conn.execute("ALTER TABLE model_endpoints ADD COLUMN model_refresh_interval INTEGER")
        if columns and "model_refresh_timeout" not in columns:
            conn.execute("ALTER TABLE model_endpoints ADD COLUMN model_refresh_timeout INTEGER")
        conn.commit()
    except Exception as e:
        logging.getLogger(__name__).warning(f"model_endpoints refresh-policy migration failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass

def _migrate_add_task_run_model_column():
    """Add model column to task_runs if it doesn't exist (records which model ran)."""
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.execute("PRAGMA table_info(task_runs)")
        columns = [row[1] for row in cursor.fetchall()]
        if columns and "model" not in columns:
            conn.execute("ALTER TABLE task_runs ADD COLUMN model TEXT")
            conn.commit()
            logging.getLogger(__name__).info("Migrated: added 'model' column to task_runs")
    except Exception as e:
        logging.getLogger(__name__).warning(f"task_runs model migration failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass

def _migrate_add_supports_tools_column():
    """Add supports_tools column to model_endpoints if it doesn't exist."""
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.execute("PRAGMA table_info(model_endpoints)")
        columns = [row[1] for row in cursor.fetchall()]
        if columns and "supports_tools" not in columns:
            conn.execute("ALTER TABLE model_endpoints ADD COLUMN supports_tools BOOLEAN")
            conn.commit()
            logging.getLogger(__name__).info("Migrated: added 'supports_tools' column to model_endpoints")
    except Exception as e:
        logging.getLogger(__name__).warning(f"supports_tools migration failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _migrate_add_cached_models_column():
    """Add cached_models column to model_endpoints if it doesn't exist."""
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.execute("PRAGMA table_info(model_endpoints)")
        columns = [row[1] for row in cursor.fetchall()]
        if columns and "cached_models" not in columns:
            conn.execute("ALTER TABLE model_endpoints ADD COLUMN cached_models TEXT")
            conn.commit()
    except Exception as e:
        logging.getLogger(__name__).warning(f"cached_models migration failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass

def _migrate_add_pinned_models_column():
    """Add pinned_models column to model_endpoints if it doesn't exist."""
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.execute("PRAGMA table_info(model_endpoints)")
        columns = [row[1] for row in cursor.fetchall()]
        if columns and "pinned_models" not in columns:
            conn.execute("ALTER TABLE model_endpoints ADD COLUMN pinned_models TEXT")
            conn.commit()
            logging.getLogger(__name__).info("Migrated: added 'pinned_models' column to model_endpoints")
    except Exception as e:
        logging.getLogger(__name__).warning(f"pinned_models migration failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass

def _migrate_add_notes_sort_order():
    """Add sort_order, image_url, repeat columns to notes if they don't exist."""
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.execute("PRAGMA table_info(notes)")
        columns = [row[1] for row in cursor.fetchall()]
        if columns and "sort_order" not in columns:
            conn.execute("ALTER TABLE notes ADD COLUMN sort_order INTEGER DEFAULT 0")
        if columns and "image_url" not in columns:
            conn.execute("ALTER TABLE notes ADD COLUMN image_url TEXT")
        if columns and "repeat" not in columns:
            conn.execute("ALTER TABLE notes ADD COLUMN repeat TEXT DEFAULT 'none'")
        if columns and "ai_classification" not in columns:
            conn.execute("ALTER TABLE notes ADD COLUMN ai_classification TEXT")
        if columns and "ai_content_hash" not in columns:
            conn.execute("ALTER TABLE notes ADD COLUMN ai_content_hash TEXT")
        if columns and "agent_session_id" not in columns:
            conn.execute("ALTER TABLE notes ADD COLUMN agent_session_id TEXT")
        if columns and "agent_run" not in columns:
            conn.execute("ALTER TABLE notes ADD COLUMN agent_run TEXT")
        conn.commit()
    except Exception as e:
        logging.getLogger(__name__).warning(f"notes migration failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass

def _migrate_add_mode_column():
    """Add mode column to sessions table if it doesn't exist."""
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.execute("PRAGMA table_info(sessions)")
        columns = [row[1] for row in cursor.fetchall()]
        if "mode" not in columns:
            conn.execute("ALTER TABLE sessions ADD COLUMN mode TEXT")
            conn.commit()
            logging.getLogger(__name__).info("Migrated: added 'mode' column to sessions")
    except Exception as e:
        logging.getLogger(__name__).warning(f"Migration check for mode failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass

def _migrate_add_folder_column():
    """Add folder column to sessions table if it doesn't exist."""
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.execute("PRAGMA table_info(sessions)")
        columns = [row[1] for row in cursor.fetchall()]
        if "folder" not in columns:
            conn.execute("ALTER TABLE sessions ADD COLUMN folder TEXT")
            conn.commit()
            logging.getLogger(__name__).info("Migrated: added 'folder' column to sessions")
    except Exception as e:
        logging.getLogger(__name__).warning(f"Migration check for folder failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass

def _migrate_add_token_columns():
    """Add cumulative token tracking columns to sessions table."""
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.execute("PRAGMA table_info(sessions)")
        columns = [row[1] for row in cursor.fetchall()]
        if "total_input_tokens" not in columns:
            conn.execute("ALTER TABLE sessions ADD COLUMN total_input_tokens INTEGER DEFAULT 0")
            conn.execute("ALTER TABLE sessions ADD COLUMN total_output_tokens INTEGER DEFAULT 0")
            conn.commit()
            logging.getLogger(__name__).info("Migrated: added token tracking columns to sessions")
    except Exception as e:
        logging.getLogger(__name__).warning(f"Migration check for token columns failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass

def _migrate_add_owner_to_table(table_name: str, index_name: str):
    """Generic helper: add owner TEXT column + index to a table if missing."""
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.execute(f"PRAGMA table_info({table_name})")
        columns = [row[1] for row in cursor.fetchall()]
        if "owner" not in columns:
            conn.execute(f"ALTER TABLE {table_name} ADD COLUMN owner TEXT")
            conn.execute(f"CREATE INDEX IF NOT EXISTS {index_name} ON {table_name}(owner)")
            conn.commit()
            logging.getLogger(__name__).info(f"Migrated: added 'owner' column to {table_name}")
    except Exception as e:
        logging.getLogger(__name__).warning(f"Migration owner column for {table_name} failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass

def _migrate_add_multiuser_owner_columns():
    """Add owner column to memories, gallery_images, user_tools, comparisons."""
    _migrate_add_owner_to_table("memories", "ix_memories_owner")
    _migrate_add_owner_to_table("gallery_images", "ix_gallery_images_owner")
    _migrate_add_owner_to_table("user_tools", "ix_user_tools_owner")
    _migrate_add_owner_to_table("comparisons", "ix_comparisons_owner")
    _migrate_add_owner_to_table("api_tokens", "ix_api_tokens_owner")
    # documents derived ownership from their session join until this column
    # existed; the legacy-owner sweep (below) backfills it on the next boot.
    _migrate_add_owner_to_table("documents", "ix_documents_owner")


def _migrate_add_gallery_caption_column():
    """Add OCR/vision caption storage for gallery images."""
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        columns = [row[1] for row in conn.execute("PRAGMA table_info(gallery_images)").fetchall()]
        if columns and "caption" not in columns:
            conn.execute("ALTER TABLE gallery_images ADD COLUMN caption TEXT DEFAULT ''")
            conn.commit()
            logging.getLogger(__name__).info("Migrated: added caption column to gallery_images")
    except Exception as e:
        logging.getLogger(__name__).warning(f"Migration gallery caption column failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _migrate_add_api_token_scopes_column():
    """Add API token scopes for existing installs.

    Existing tokens get the current only-supported scope (`chat`) so they keep
    working after the schema migration, but route checks no longer treat tokens
    as an unscoped bearer credential.
    """
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        columns = [row[1] for row in conn.execute("PRAGMA table_info(api_tokens)").fetchall()]
        if columns and "scopes" not in columns:
            conn.execute("ALTER TABLE api_tokens ADD COLUMN scopes TEXT NOT NULL DEFAULT 'chat'")
            conn.execute("UPDATE api_tokens SET scopes = 'chat' WHERE scopes IS NULL OR scopes = ''")
            conn.commit()
            logging.getLogger(__name__).info("Migrated: added scopes column to api_tokens")
    except Exception as e:
        logging.getLogger(__name__).warning(f"api_tokens.scopes migration failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass

def _migrate_assign_legacy_owner():
    """Assign all null-owner data to the first (admin) user.

    Runs at boot AND periodically (sweep_null_owners) so that data created
    while auth is disabled / middleware is bypassed via localhost doesn't
    sit in the DB as world-visible. Previously only swept 5 tables; the
    actual set of owner-bearing tables is much larger.
    """
    import sqlite3
    import json as _json

    # Find admin user from auth.json. The auth schema uses `is_admin: True`,
    # not `role: "admin"` — old code looked for the wrong field and silently
    # fell through to "first user" every time.
    auth_path = os.path.join(os.path.dirname(DATABASE_URL.replace("sqlite:///", "")), "auth.json")
    if not os.path.isabs(auth_path):
        auth_path = AUTH_FILE
    admin_user = None
    try:
        with open(auth_path, "r", encoding="utf-8") as f:
            auth_data = _json.load(f)
        users = auth_data.get("users", {})
        if users:
            for uname, udata in users.items():
                if udata.get("is_admin") is True:
                    admin_user = uname
                    break
            if not admin_user:
                admin_user = next(iter(users))
    except Exception:
        pass

    if not admin_user:
        return

    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return

    logger = logging.getLogger(__name__)
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        # Every table with an `owner` column. New tables added later will be
        # picked up automatically because we only UPDATE when the column
        # exists; the explicit list documents intent.
        tables = [
            "sessions", "memories", "gallery_images", "user_tools",
            "comparisons", "documents", "signatures", "notes",
            "calendars", "calendar_events", "integrations",
            "scheduled_tasks", "task_runs", "crew_members",
            "gallery_albums", "gallery_people", "user_tool_data",
            "api_tokens", "webhooks",
        ]
        for table in tables:
            try:
                cursor = conn.execute(f"PRAGMA table_info({table})")
                columns = [row[1] for row in cursor.fetchall()]
                if "owner" in columns:
                    res = conn.execute(f"UPDATE {table} SET owner = ? WHERE owner IS NULL", (admin_user,))
                    if res.rowcount > 0:
                        logger.info(f"Assigned {res.rowcount} legacy rows in {table} to '{admin_user}'")
            except Exception as e:
                logger.warning(f"Legacy owner assignment for {table} failed: {e}")
        conn.commit()
    except Exception as e:
        logger.warning(f"Legacy owner migration failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass

    # Also migrate memory.json
    mem_path = MEMORY_FILE
    try:
        if os.path.exists(mem_path):
            with open(mem_path, "r", encoding="utf-8") as f:
                memories = _json.load(f)
            changed = False
            for m in memories:
                if not m.get("owner"):
                    m["owner"] = admin_user
                    changed = True
            if changed:
                with open(mem_path, "w", encoding="utf-8") as f:
                    _json.dump(memories, f, ensure_ascii=False, indent=2)
                logger.info(f"Assigned {sum(1 for _ in memories)} legacy memories in memory.json to '{admin_user}'")
    except Exception as e:
        logger.warning(f"memory.json legacy migration failed: {e}")

    # Also migrate user_prefs.json to per-user format
    prefs_path = USER_PREFS_FILE
    try:
        if os.path.exists(prefs_path):
            with open(prefs_path, "r", encoding="utf-8") as f:
                prefs = _json.load(f)
            if "_users" not in prefs and prefs:
                # Flat format → nest ordinary preferences under the admin
                # user. Foreground fallback is an explicit per-owner opt-in,
                # so auth-disabled consent must remain inert at the flat root
                # rather than becoming consent for the first named owner.
                foreground_keys = {
                    "foreground_fallback_enabled",
                    "foreground_model_fallbacks",
                }
                named_prefs = {
                    key: value
                    for key, value in prefs.items()
                    if key not in foreground_keys
                }
                new_prefs = {
                    key: prefs[key]
                    for key in foreground_keys
                    if key in prefs
                }
                new_prefs["_users"] = {admin_user: named_prefs}
                with open(prefs_path, "w", encoding="utf-8") as f:
                    _json.dump(new_prefs, f, indent=2)
                logger.info(f"Migrated user_prefs.json to per-user format under '{admin_user}'")
    except Exception as e:
        logger.warning(f"user_prefs.json migration failed: {e}")


def _migrate_backfill_document_owner_from_session():
    """Backfill documents.owner from the owner of the linked chat session.

    Must run AFTER the owner column is added and BEFORE the blanket
    legacy-owner sweep, so session-linked docs get their *true* owner
    while only genuinely orphaned (sessionless) docs fall through to the
    admin assignment. Idempotent — only touches NULL-owner rows."""
    try:
        with engine.connect() as conn:
            cols = [r[1] for r in conn.execute(text("PRAGMA table_info(documents)"))]
            if "owner" not in cols:
                return
            res = conn.execute(text(
                "UPDATE documents SET owner = ("
                "  SELECT s.owner FROM sessions s WHERE s.id = documents.session_id"
                ") WHERE owner IS NULL AND session_id IS NOT NULL "
                "AND EXISTS (SELECT 1 FROM sessions s WHERE s.id = documents.session_id "
                "            AND s.owner IS NOT NULL)"
            ))
            conn.commit()
            if res.rowcount:
                logging.getLogger(__name__).info(
                    f"Backfilled owner on {res.rowcount} session-linked documents")
    except Exception as e:
        logging.getLogger(__name__).warning(f"document owner backfill: {e}")


def _migrate_add_tidy_verdict():
    """Add tidy_verdict column to documents table if missing."""
    try:
        with engine.connect() as conn:
            cols = [r[1] for r in conn.execute(text("PRAGMA table_info(documents)"))]
            if "tidy_verdict" not in cols:
                conn.execute(text("ALTER TABLE documents ADD COLUMN tidy_verdict VARCHAR"))
                conn.commit()
                logging.getLogger(__name__).info("Added tidy_verdict column to documents")
    except Exception as e:
        logging.getLogger(__name__).warning(f"tidy_verdict migration: {e}")


def _migrate_add_doc_source_email_cols():
    """Add source-email provenance columns to documents (for the Sign-and-Reply flow)."""
    cols_to_add = {
        "source_email_uid":        "VARCHAR",
        "source_email_folder":     "VARCHAR",
        "source_email_account_id": "VARCHAR",
        "source_email_message_id": "VARCHAR",
    }
    try:
        with engine.connect() as conn:
            existing = {r[1] for r in conn.execute(text("PRAGMA table_info(documents)"))}
            for col, spec in cols_to_add.items():
                if col not in existing:
                    conn.execute(text(f"ALTER TABLE documents ADD COLUMN {col} {spec}"))
                    logging.getLogger(__name__).info(f"Added {col} column to documents")
            # Index for lookup-by-message-id (the "find existing draft" path)
            conn.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_documents_source_email_message_id "
                "ON documents (source_email_message_id)"
            ))
            conn.commit()
    except Exception as e:
        logging.getLogger(__name__).warning(f"doc source-email migration: {e}")

def _migrate_add_task_automation_columns():
    """Add automation columns to scheduled_tasks table if missing."""
    new_cols = {
        "task_type": "VARCHAR DEFAULT 'llm'",
        "action": "VARCHAR",
        "trigger_type": "VARCHAR DEFAULT 'schedule'",
        "trigger_event": "VARCHAR",
        "trigger_count": "INTEGER",
        "trigger_counter": "INTEGER DEFAULT 0",
    }
    try:
        with engine.connect() as conn:
            cols_info = list(conn.execute(text("PRAGMA table_info(scheduled_tasks)")))
            col_names = [r[1] for r in cols_info]
            for col_name, col_def in new_cols.items():
                if col_name not in col_names:
                    conn.execute(text(f"ALTER TABLE scheduled_tasks ADD COLUMN {col_name} {col_def}"))

            # Check if prompt/schedule/scheduled_time are still NOT NULL — need table rebuild
            notnull_map = {r[1]: r[3] for r in cols_info}
            needs_rebuild = (
                notnull_map.get("prompt", 0) == 1 or
                notnull_map.get("schedule", 0) == 1 or
                notnull_map.get("scheduled_time", 0) == 1
            )
            if needs_rebuild:
                logging.getLogger(__name__).info("Rebuilding scheduled_tasks to make prompt/schedule/scheduled_time nullable")
                conn.execute(text("ALTER TABLE scheduled_tasks RENAME TO _old_scheduled_tasks"))
                conn.execute(text("""
                    CREATE TABLE scheduled_tasks (
                        id VARCHAR PRIMARY KEY,
                        owner VARCHAR,
                        name VARCHAR NOT NULL,
                        prompt TEXT,
                        schedule VARCHAR,
                        scheduled_time VARCHAR,
                        scheduled_day INTEGER,
                        scheduled_date DATETIME,
                        next_run DATETIME,
                        last_run DATETIME,
                        status VARCHAR,
                        output_target VARCHAR,
                        session_id VARCHAR,
                        model VARCHAR,
                        endpoint_url VARCHAR,
                        run_count INTEGER,
                        created_at DATETIME NOT NULL,
                        updated_at DATETIME NOT NULL,
                        task_type VARCHAR DEFAULT 'llm',
                        action VARCHAR,
                        trigger_type VARCHAR DEFAULT 'schedule',
                        trigger_event VARCHAR,
                        trigger_count INTEGER,
                        trigger_counter INTEGER DEFAULT 0
                    )
                """))
                conn.execute(text("""
                    INSERT INTO scheduled_tasks
                    SELECT id, owner, name, prompt, schedule, scheduled_time,
                           scheduled_day, scheduled_date, next_run, last_run,
                           status, output_target, session_id, model, endpoint_url,
                           run_count, created_at, updated_at,
                           task_type, action, trigger_type, trigger_event,
                           trigger_count, trigger_counter
                    FROM _old_scheduled_tasks
                """))
                conn.execute(text("DROP TABLE _old_scheduled_tasks"))

            conn.commit()
            logging.getLogger(__name__).info("Task automation columns migration complete")
    except Exception as e:
        logging.getLogger(__name__).warning(f"task automation migration: {e}")

def _migrate_add_email_oauth_columns():
    """Add Google OAuth and display_name columns to email_accounts if missing."""
    try:
        with engine.connect() as conn:
            cols = [r[1] for r in conn.execute(text("PRAGMA table_info(email_accounts)"))]
            for col, typedef in [
                ("oauth_provider",      "TEXT"),
                ("oauth_access_token",  "TEXT"),
                ("oauth_refresh_token", "TEXT"),
                ("oauth_token_expiry",  "TEXT"),
                ("display_name",        "TEXT"),
            ]:
                if col not in cols:
                    conn.execute(text(f"ALTER TABLE email_accounts ADD COLUMN {col} {typedef}"))
            conn.commit()
    except Exception as e:
        logging.getLogger(__name__).warning(f"email oauth columns migration: {e}")


def _migrate_add_oauth_config():
    """Add oauth_config column to mcp_servers table if missing."""
    try:
        with engine.connect() as conn:
            cols = [r[1] for r in conn.execute(text("PRAGMA table_info(mcp_servers)"))]
            if "oauth_config" not in cols:
                conn.execute(text("ALTER TABLE mcp_servers ADD COLUMN oauth_config TEXT"))
                conn.commit()
                logging.getLogger(__name__).info("Added oauth_config column to mcp_servers")
    except Exception as e:
        logging.getLogger(__name__).warning(f"oauth_config migration: {e}")

def _migrate_add_disabled_tools():
    """Add disabled_tools column to mcp_servers table if missing."""
    try:
        with engine.connect() as conn:
            cols = [r[1] for r in conn.execute(text("PRAGMA table_info(mcp_servers)"))]
            if "disabled_tools" not in cols:
                conn.execute(text("ALTER TABLE mcp_servers ADD COLUMN disabled_tools TEXT"))
                conn.commit()
                logging.getLogger(__name__).info("Added disabled_tools column to mcp_servers")
    except Exception as e:
        logging.getLogger(__name__).warning(f"disabled_tools migration: {e}")

def _migrate_add_mcp_oauth_tokens_column():
    """Add oauth_tokens column to mcp_servers table if missing.

    The model declares this column as EncryptedText, but the SQL type is plain
    TEXT on purpose: EncryptedText is a SQLAlchemy TypeDecorator that encrypts at
    the Python layer and stores the ciphertext as TEXT, so the DB column type is
    TEXT. This matches the existing encrypted columns (see _migrate_encrypt_*)."""
    try:
        with engine.connect() as conn:
            cols = [r[1] for r in conn.execute(text("PRAGMA table_info(mcp_servers)"))]
            if "oauth_tokens" not in cols:
                conn.execute(text("ALTER TABLE mcp_servers ADD COLUMN oauth_tokens TEXT"))
                conn.commit()
                logging.getLogger(__name__).info("Added oauth_tokens column to mcp_servers")
    except Exception as e:
        logging.getLogger(__name__).warning(f"oauth_tokens migration: {e}")

def _migrate_add_mcp_inherit_env_column():
    """Add inherit_env to mcp_servers, defaulting EXISTING rows to inherit.

    The point of the column is to stop handing a third-party subprocess every
    API key in the process, but a migration that flipped working servers to a
    minimal environment would break whichever of them was quietly reading
    something from it — with no error the user could act on, because the server
    would simply misbehave. So the migration is deliberately the no-op
    direction: `DEFAULT 1` for everything already configured, and a backfill for
    any row a partial migration left NULL. Only servers added AFTER this land
    with 0 (see routes/mcp/mcp_routes.py and `agent_mcp_min_env`)."""
    try:
        with engine.connect() as conn:
            cols = [r[1] for r in conn.execute(text("PRAGMA table_info(mcp_servers)"))]
            if not cols:
                return
            if "inherit_env" not in cols:
                conn.execute(text("ALTER TABLE mcp_servers ADD COLUMN inherit_env BOOLEAN DEFAULT 1"))
                conn.commit()
                logging.getLogger(__name__).info(
                    "Added inherit_env column to mcp_servers (existing servers keep the full environment)")
            conn.execute(text("UPDATE mcp_servers SET inherit_env = 1 WHERE inherit_env IS NULL"))
            conn.commit()
    except Exception as e:
        logging.getLogger(__name__).warning(f"inherit_env migration: {e}")


def _migrate_add_mcp_declared_permissions_column():
    """Add declared_permissions to mcp_servers (SEC-08 / TOOL-04).

    NULL for every row that predates this column — `server_declared_permissions()`
    in src/mcp_manager.py reads that as "nothing declared yet" and falls back
    to a heuristic suggestion, exactly the same non-destructive shape
    `_migrate_add_mcp_inherit_env_column` above uses for `inherit_env`: no
    working server changes behaviour because a migration ran."""
    try:
        with engine.connect() as conn:
            cols = [r[1] for r in conn.execute(text("PRAGMA table_info(mcp_servers)"))]
            if not cols:
                return
            if "declared_permissions" not in cols:
                conn.execute(text("ALTER TABLE mcp_servers ADD COLUMN declared_permissions TEXT"))
                conn.commit()
                logging.getLogger(__name__).info(
                    "Added declared_permissions column to mcp_servers")
    except Exception as e:
        logging.getLogger(__name__).warning(f"declared_permissions migration: {e}")


def _migrate_add_task_v2_columns():
    """Add cron_expression, then_task_id, webhook_token to scheduled_tasks."""
    new_cols = {
        "cron_expression": "VARCHAR",
        "timezone": "VARCHAR",
        "then_task_id": "VARCHAR",
        "webhook_token": "VARCHAR",
    }
    try:
        with engine.connect() as conn:
            cols = [r[1] for r in conn.execute(text("PRAGMA table_info(scheduled_tasks)"))]
            for col_name, col_def in new_cols.items():
                if col_name not in cols:
                    conn.execute(text(f"ALTER TABLE scheduled_tasks ADD COLUMN {col_name} {col_def}"))
            if "webhook_token" not in cols:
                conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_scheduled_tasks_webhook ON scheduled_tasks(webhook_token)"))
            conn.commit()
            logging.getLogger(__name__).info("Task v2 columns migration complete")
    except Exception as e:
        logging.getLogger(__name__).warning(f"task v2 migration: {e}")

def _migrate_drop_ping_notes_tasks():
    """One-time cleanup: ping_notes and ping_events used to be seeded as
    user-facing tasks. They're now pure background scanners inside the
    scheduler (no LLM, don't belong in the Tasks UI). Remove existing rows
    + their runs for both. (tidy_sessions/documents/research stay as tasks.)"""
    targets = ("ping_notes", "ping_events")
    try:
        with engine.connect() as conn:
            for action in targets:
                conn.execute(text(
                    "DELETE FROM task_runs WHERE task_id IN "
                    "(SELECT id FROM scheduled_tasks WHERE action=:a)"
                ), {"a": action})
                r = conn.execute(text("DELETE FROM scheduled_tasks WHERE action=:a"), {"a": action})
                if r.rowcount:
                    logging.getLogger(__name__).info(f"Dropped {r.rowcount} {action} task row(s)")
            conn.commit()
    except Exception as e:
        logging.getLogger(__name__).debug(f"drop_ping_notes_tasks: {e}")


def _migrate_add_notifications_enabled():
    """Per-task notification on/off toggle (default ON)."""
    try:
        with engine.connect() as conn:
            cols = [r[1] for r in conn.execute(text("PRAGMA table_info(scheduled_tasks)"))]
            if "notifications_enabled" not in cols:
                conn.execute(text("ALTER TABLE scheduled_tasks ADD COLUMN notifications_enabled BOOLEAN DEFAULT 1"))
                conn.commit()
                logging.getLogger(__name__).info("Added notifications_enabled column to scheduled_tasks")
    except Exception as e:
        logging.getLogger(__name__).warning(f"notifications_enabled migration: {e}")


def _migrate_add_crew_member_id():
    """Add crew_member_id column to sessions and scheduled_tasks tables if missing."""
    try:
        with engine.connect() as conn:
            cols = [r[1] for r in conn.execute(text("PRAGMA table_info(sessions)"))]
            if "crew_member_id" not in cols:
                conn.execute(text("ALTER TABLE sessions ADD COLUMN crew_member_id TEXT"))
                conn.commit()
                logging.getLogger(__name__).info("Added crew_member_id column to sessions")
            cols2 = [r[1] for r in conn.execute(text("PRAGMA table_info(scheduled_tasks)"))]
            if "crew_member_id" not in cols2:
                conn.execute(text("ALTER TABLE scheduled_tasks ADD COLUMN crew_member_id TEXT"))
                conn.commit()
                logging.getLogger(__name__).info("Added crew_member_id column to scheduled_tasks")
    except Exception as e:
        logging.getLogger(__name__).warning(f"crew_member_id migration: {e}")

def _migrate_add_assistant_columns():
    """Add is_default_assistant + timezone columns to crew_members for the personal-assistant feature."""
    try:
        with engine.connect() as conn:
            cols = [r[1] for r in conn.execute(text("PRAGMA table_info(crew_members)"))]
            if "is_default_assistant" not in cols:
                conn.execute(text("ALTER TABLE crew_members ADD COLUMN is_default_assistant BOOLEAN DEFAULT 0"))
                conn.commit()
                logging.getLogger(__name__).info("Added is_default_assistant column to crew_members")
            if "timezone" not in cols:
                conn.execute(text("ALTER TABLE crew_members ADD COLUMN timezone TEXT"))
                conn.commit()
                logging.getLogger(__name__).info("Added timezone column to crew_members")
    except Exception as e:
        logging.getLogger(__name__).warning(f"assistant columns migration: {e}")





class Note(TimestampMixin, Base):
    """A Google Keep-style note or checklist."""
    __tablename__ = "notes"

    id         = Column(String, primary_key=True, index=True)
    owner      = Column(String, nullable=True, index=True)
    title      = Column(String, default="")
    content    = Column(Text, nullable=True)
    items      = Column(Text, nullable=True)       # JSON string of [{text, done}]
    note_type  = Column(String, default="note")     # "note" or "checklist"
    color      = Column(String, nullable=True)
    label      = Column(String, nullable=True)
    pinned     = Column(Boolean, default=False)
    archived   = Column(Boolean, default=False)
    due_date   = Column(String, nullable=True)
    source     = Column(String, default="user")     # "user" or "agent"
    session_id = Column(String, nullable=True)
    sort_order = Column(Integer, default=0)
    image_url  = Column(String, nullable=True)      # uploaded image URL (relative path)
    repeat     = Column(String, default="none")     # none, daily, weekly, monthly, yearly
    # Auto-AI fields — populated by /api/notes/{id}/classify. The classification
    # JSON shape is { kind, solvable, confidence, task_prompt, tools, items?: [...] }.
    # Content hash gates re-classification (avoid LLM spend on every save).
    ai_classification = Column(Text, nullable=True)
    ai_content_hash   = Column(String, nullable=True)
    # Chat session spawned by the note's "Agent" button (solve-this-todo).
    # The note shows a clickable tag that opens this session for review.
    agent_session_id  = Column(String, nullable=True)
    # JSON record of the agent run assigned to this todo (src/todo_agent.py):
    # status running|done|needs_review|failed, session, summary, autonomy.
    agent_run         = Column(Text, nullable=True)


class CalendarCal(TimestampMixin, Base):
    """A calendar (e.g. 'Personal', 'TimeTree')."""
    __tablename__ = "calendars"

    id    = Column(String, primary_key=True, index=True)
    owner = Column(String, nullable=True, index=True)
    name  = Column(String, nullable=False)
    color = Column(String, default="#5b8abf")
    source = Column(String, default="local")  # "local" or "caldav"
    # UUID of the CalDAV account in user prefs that owns this calendar.
    # NULL for local calendars and for CalDAV calendars created before
    # multi-account support was added (treated as "use any configured account").
    account_id = Column(String, nullable=True, index=True)
    caldav_base_url = Column(String, nullable=True)

    events = relationship("CalendarEvent", back_populates="calendar", cascade="all, delete-orphan")


class CalendarEvent(TimestampMixin, Base):
    """A calendar event."""
    __tablename__ = "calendar_events"

    uid         = Column(String, primary_key=True, index=True)
    calendar_id = Column(String, ForeignKey("calendars.id"), nullable=False, index=True)
    summary     = Column(String, nullable=False, default="")
    description = Column(Text, default="")
    location    = Column(String, default="")
    dtstart     = Column(DateTime, nullable=False, index=True)
    dtend       = Column(DateTime, nullable=False)
    all_day     = Column(Boolean, default=False)
    # True when dtstart/dtend are stored as UTC instants (set on import paths
    # that preserve the source TZID). False = legacy naive-local. Drives the
    # `Z`-suffix on serialization so the frontend interprets correctly.
    is_utc      = Column(Boolean, default=False, nullable=False)
    rrule       = Column(String, default="")
    recurrence_exdates = Column(Text, default="")  # JSON list of skipped occurrence starts
    color       = Column(String, nullable=True)  # per-event color override
    status      = Column(String, default="confirmed")  # confirmed, cancelled
    importance  = Column(String, default="normal")    # low | normal | high | critical
    event_type  = Column(String, nullable=True)        # work | personal | health | travel | meal | social | admin | other
    last_pinged = Column(DateTime, nullable=True)      # last time the assistant pinged about this event
    # "caldav" = pulled from a CalDAV server (so the sync may prune it when it
    # vanishes upstream). NULL/local = created locally (agent, email triage, or
    # a UI event whose write-back failed) and must NOT be pruned by the sync.
    origin      = Column(String, nullable=True, index=True)
    remote_href = Column(String, nullable=True)        # CalDAV object URL for updates/deletes
    remote_etag = Column(String, nullable=True)        # Last seen CalDAV ETag, when available
    caldav_sync_pending = Column(String, nullable=True) # create | update | delete retry marker
    # F4.1: caller-supplied idempotency key (e.g. "jobhunter:{job_id}:{message_id}").
    # A POST /events carrying one that already exists for this owner returns the
    # existing event with created=false instead of duplicating it — lets a
    # recipe (or any other automation) re-run safely after a partial failure.
    external_ref = Column(String, nullable=True, index=True)

    calendar = relationship("CalendarCal", back_populates="events")


class CalendarDeletedEvent(TimestampMixin, Base):
    """Hidden CalDAV delete tombstone retained until remote delete succeeds."""
    __tablename__ = "caldav_deleted_events"

    uid = Column(String, primary_key=True, index=True)
    owner = Column(String, nullable=True, index=True)
    calendar_id = Column(String, nullable=True, index=True)
    remote_href = Column(String, nullable=True)
    remote_etag = Column(String, nullable=True)
    caldav_base_url = Column(String, nullable=True)
    summary = Column(String, nullable=True)
    last_error = Column(Text, nullable=True)


class Integration(TimestampMixin, Base):
    """An external service connection (email, RSS, webhook, etc.)."""
    __tablename__ = "integrations"

    id     = Column(String, primary_key=True, index=True)
    owner  = Column(String, nullable=True, index=True)
    name   = Column(String, nullable=False)
    type   = Column(String, nullable=False)  # "email", "rss", "webhook"
    config = Column(JSON, nullable=True)     # type-specific config
    enabled = Column(Boolean, default=True)





def _migrate_email_account_default_invariant():
    """Normalize legacy duplicates and install durable at-most-one enforcement.

    Older databases only had a non-unique ``(owner, is_default)`` lookup index.
    Keep the oldest default deterministically in each normalized owner scope,
    then add the same partial functional unique index used for fresh schemas.
    """
    dialect_name = engine.dialect.name
    index_ddl = _EMAIL_ACCOUNT_DEFAULT_INDEX_DDL.get(dialect_name)
    if index_ddl is None:
        logger.warning(
            "Email-account default uniqueness is not available for database "
            "dialect %s; mutations remain serialized but are not protected by "
            "a database constraint",
            dialect_name,
        )
        return

    try:
        with engine.begin() as conn:
            if not inspect(conn).has_table(EmailAccount.__tablename__):
                return
            default_rows = conn.execute(text("""
                SELECT id, owner
                FROM email_accounts
                WHERE is_default IS TRUE
                ORDER BY
                    COALESCE(owner, ''),
                    CASE WHEN created_at IS NULL THEN 1 ELSE 0 END,
                    created_at,
                    id
            """)).mappings()
            seen_owner_keys = set()
            duplicate_ids = []
            for row in default_rows:
                owner_key = row["owner"] or ""
                if owner_key in seen_owner_keys:
                    duplicate_ids.append(row["id"])
                else:
                    seen_owner_keys.add(owner_key)

            for account_id in duplicate_ids:
                conn.execute(
                    text("UPDATE email_accounts SET is_default = :value WHERE id = :id"),
                    {"value": False, "id": account_id},
                )
            conn.execute(text(index_ddl))

        if duplicate_ids:
            logger.warning(
                "Normalized %d duplicate default email account(s) before "
                "installing %s",
                len(duplicate_ids),
                _EMAIL_ACCOUNT_DEFAULT_INDEX,
            )
    except Exception:
        # Starting without the constraint would silently retain the race this
        # migration is intended to close.  Fail startup so an operator sees and
        # can repair an incompatible schema instead of accepting unsafe writes.
        logger.exception("Failed to enforce the email-account default invariant")
        raise


def _migrate_seed_email_account():
    """Atomically seed one legacy default account when no account exists.

    Reading settings is intentionally done before taking the owner mutex.  The
    decisive emptiness check and insert share one locked transaction, so two
    application workers starting together cannot both seed a default row.
    """
    import json as _json
    import uuid as _uuid
    from sqlalchemy import bindparam

    settings_file = Path(SETTINGS_FILE)
    if not settings_file.exists():
        return
    try:
        s = _json.loads(settings_file.read_text(encoding="utf-8"))
    except Exception:
        return

    imap_host = (s.get("imap_host") or "").strip()
    smtp_host = (s.get("smtp_host") or "").strip()
    if not imap_host and not smtp_host:
        return

    db = None
    try:
        if not inspect(engine).has_table(EmailAccount.__tablename__):
            return
        db = SessionLocal()
        lock_email_account_owner_mutations(db, "")
        existing = db.execute(text("SELECT COUNT(*) FROM email_accounts")).scalar() or 0
        if existing > 0:
            return

        now = utcnow_naive()
        db.execute(text("""
            INSERT INTO email_accounts
              (id, owner, name, is_default, enabled,
               imap_host, imap_port, imap_user, imap_password, imap_starttls,
               smtp_host, smtp_port, smtp_user, smtp_password,
               from_address, created_at, updated_at)
            VALUES
              (:id, :owner, :name, :is_default, :enabled,
               :imap_host, :imap_port, :imap_user, :imap_password, :imap_starttls,
               :smtp_host, :smtp_port, :smtp_user, :smtp_password,
               :from_address, :created_at, :updated_at)
        """).bindparams(bindparam('created_at', type_=DateTime()),
                         bindparam('updated_at', type_=DateTime())), {
            "id": _uuid.uuid4().hex,
            "owner": None,
            "name": "Default",
            "is_default": True,
            "enabled": True,
            "imap_host": imap_host,
            "imap_port": int(s.get("imap_port") or 993),
            "imap_user": s.get("imap_user") or "",
            "imap_password": s.get("imap_password") or "",
            "imap_starttls": bool(s.get("imap_starttls", True)),
            "smtp_host": smtp_host,
            "smtp_port": int(s.get("smtp_port") or 465),
            "smtp_user": s.get("smtp_user") or "",
            "smtp_password": s.get("smtp_password") or "",
            "from_address": s.get("email_from") or "",
            "created_at": now,
            "updated_at": now,
        })
        db.commit()
        logger.info("Seeded email_accounts 'Default' from settings.json")
    except Exception as e:
        if db is not None:
            db.rollback()
        logger.warning("seed email account migration: %s", e)
    finally:
        if db is not None:
            db.close()


_ARTIFACT_EXT_KIND = {
    "png": "image", "jpg": "image", "jpeg": "image", "webp": "image", "gif": "image",
    "mp4": "video", "mov": "video", "webm": "video", "mkv": "video", "m4v": "video",
}


def _migrate_create_artifacts_table():
    """Additive and reversible: one new table, nothing else touched.

    `create_all()` in init_db() already builds it from the model; this function
    exists to backfill the gallery into it and to be the one place the reverse
    is written down (see `rollback_artifacts_table`)."""
    try:
        with engine.connect() as conn:
            exists = conn.execute(text(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='artifacts'"
            )).fetchone()
        if not exists:
            # Nothing to backfill into yet; create_all() runs before this.
            return
        _migrate_add_artifact_provenance_columns()
        _backfill_artifacts_from_gallery()
    except Exception as e:
        logging.getLogger(__name__).warning(f"artifacts migration: {e}")


def _migrate_add_artifact_provenance_columns():
    """Add the provenance columns media renders needed, to a table that
    already exists.

    `create_all()` only creates missing TABLES, never missing columns, so a
    database from before Phase 3 has an `artifacts` table without these and
    every insert would fail on it. Additive and idempotent: each column is
    added only if PRAGMA says it is not there, and every one is nullable, so
    the rows already stored stay valid and simply report these as unknown."""
    added = []
    with engine.connect() as conn:
        have = {row[1] for row in conn.execute(text("PRAGMA table_info(artifacts)"))}
        for column, ddl in (
            ("recipe_fingerprint", "VARCHAR(64)"),
            ("seed", "INTEGER"),
            ("engine", "VARCHAR"),
            ("engine_job_id", "VARCHAR"),
        ):
            if column in have:
                continue
            conn.execute(text(f"ALTER TABLE artifacts ADD COLUMN {column} {ddl}"))
            added.append(column)
        if "engine_job_id" in added:
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_artifacts_engine_job_id "
                              "ON artifacts (engine_job_id)"))
        conn.commit()
    if added:
        logging.getLogger(__name__).info(
            "artifacts: added provenance columns %s", ", ".join(added))


def _backfill_artifacts_from_gallery():
    """Give every existing gallery image an artifact row, once.

    What it deliberately does NOT do: invent the provenance the gallery never
    recorded.  An image from before this table existed has no run, no backend
    and no recipe, so those stay NULL and `contracts.Artifact.provenance_gaps()`
    reports them.  A row that claimed `backend: media_worker` because that is
    where images come from *now* would be a fabrication in an audit table.

    Idempotent through `legacy_gallery_id`'s unique index: a second run imports
    nothing and reports 0 created."""
    log = logging.getLogger(__name__)
    created = skipped = 0
    reasons = {}
    db = SessionLocal()
    try:
        known = {row[0] for row in db.query(ArtifactRow.legacy_gallery_id)
                 .filter(ArtifactRow.legacy_gallery_id.isnot(None)).all()}
        for img in db.query(GalleryImage).all():
            if img.id in known:
                continue
            name = (img.filename or "").strip()
            if not name or "/" in name or "\\" in name:
                skipped += 1
                reasons["filename_is_a_path"] = reasons.get("filename_is_a_path", 0) + 1
                continue
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            kind = _ARTIFACT_EXT_KIND.get(ext)
            if kind is None:
                skipped += 1
                reasons[f"unknown_extension:{ext or 'none'}"] = \
                    reasons.get(f"unknown_extension:{ext or 'none'}", 0) + 1
                continue
            db.add(ArtifactRow(
                id=f"gal_{img.id}",
                kind=kind,
                filename=name,
                sha256=img.file_hash or None,
                byte_size=img.file_size,
                label=(img.caption or "")[:300],
                owner=img.owner,
                session_id=img.session_id,
                model=img.model or None,
                provenance_note="imported from the gallery; run, backend and recipe "
                                "were never recorded for it",
                retention_policy="keep",
                legacy_gallery_id=img.id,
                schema_version=1,
                created_at=img.created_at,
            ))
            created += 1
        db.commit()
    except Exception as e:
        db.rollback()
        log.warning(f"gallery→artifacts backfill failed: {e}")
        return {"created": 0, "skipped": 0, "reasons": {"error": str(e)}}
    finally:
        db.close()
    if created or skipped:
        log.info(f"gallery→artifacts backfill: {created} created, {skipped} skipped {reasons}")
    return {"created": created, "skipped": skipped, "reasons": reasons}


def rollback_artifacts_table():
    """The reverse.  Never called automatically — it is here so that "this
    migration is reversible" is a function somebody can run and a test can
    prove, rather than a sentence in a commit message."""
    with engine.connect() as conn:
        conn.execute(text("DROP TABLE IF EXISTS artifacts"))
        try:
            conn.commit()
        except Exception:
            pass
    logging.getLogger(__name__).info("artifacts table dropped; schema is back to pre-migration")


def _migrate_create_artifact_identity_tables():
    """Create the blob/occurrence/derivative tables (B-017, lot ART-1).

    Strictly additive: identity tables and deletion markers, no column added to `artifacts`, no row
    of any existing table read or rewritten. That is the whole point of running
    it as its own step — the design note in `docs/design/ART-1-artifacts.md`
    splits ART-1 into schema, copy, and the two cutovers, and only the schema
    half is safe to ship without a migration plan for the data.

    `create_all()` in init_db() already builds tables it finds missing, so this
    exists for the database that predates them and for the indexes: it is the
    one place the creation and its reverse are written down together.

    Idempotent: `checkfirst=True` creates nothing that is already there, and
    every index is `IF NOT EXISTS`. Running it on a database that has the
    tables is a no-op, not an error.
    """
    log = logging.getLogger(__name__)
    try:
        tables = [BlobRow.__table__, ArtifactOccurrenceRow.__table__,
                  DerivedArtifactRow.__table__, ArtifactTombstoneRow.__table__]
        before = set(inspect(engine).get_table_names())
        Base.metadata.create_all(bind=engine, tables=tables, checkfirst=True)
        created = sorted({t.name for t in tables} - before)
        with engine.connect() as conn:
            # Named separately from the model's Index() declarations so that a
            # database created before this migration existed still gets them;
            # create_all() only builds indexes for tables it just created.
            for name, ddl in (
                ("ix_occurrences_owner_created",
                 "ON artifact_occurrences (owner, created_at_iso)"),
                ("ix_occurrences_blob_owner",
                 "ON artifact_occurrences (blob_sha256, owner)"),
                ("ix_occurrences_run_kind",
                 "ON artifact_occurrences (run_id, kind)"),
                ("ix_derivatives_source_kind",
                 "ON artifact_derivatives (source_sha256, derived_kind)"),
            ):
                conn.execute(text(f"CREATE INDEX IF NOT EXISTS {name} {ddl}"))
            conn.commit()
        if created:
            log.info("artifact identity tables created: %s", ", ".join(created))
    except Exception as e:
        # Same posture as _migrate_create_artifacts_table: a store that is not
        # wired into any write path yet must never stop the app from booting.
        log.warning(f"artifact identity migration: {e}")


def rollback_artifact_identity_tables():
    """The reverse.  Never called automatically — it exists so that "additive
    and reversible" is a function a test can run rather than a claim in a
    commit message.

    Once occurrences or deletion markers exist, an automatic rollback is no
    longer lossless: new outputs are not stored in the historical table. Refuse
    that rollback; the operator needs a separately verified data export.
    """
    with engine.connect() as conn:
        existing = set(inspect(conn).get_table_names())
        for table in ('artifact_occurrences', 'artifact_tombstones'):
            if table in existing and conn.execute(text(f'SELECT COUNT(*) FROM {table}')).scalar():
                raise RuntimeError('artifact identity rollback would discard recorded outputs or deletions')
        for table in ("artifact_derivatives", "artifact_occurrences", "artifact_blobs", "artifact_tombstones"):
            conn.execute(text(f"DROP TABLE IF EXISTS {table}"))
        try:
            conn.commit()
        except Exception:
            pass
    logging.getLogger(__name__).info(
        "empty artifact identity schema dropped; historical artifacts untouched")



# WARNING: Foreign-key enforcement is enabled globally for all SQLite connections.
# Any future migrations or schema changes that temporarily violate foreign-key
# constraints will fail. To perform such operations, foreign_keys must be
# temporarily disabled around the migration workflow.


def _schema_init_lock_path() -> str:
    """Path for the cross-process lock that serializes first-boot schema creation.

    ``create_all(checkfirst=True)`` still races across processes: both see the
    table missing and both issue ``CREATE TABLE``. Two fresh interpreters that
    import ``core.database`` (or ``app``) against the same empty file-backed DB
    then die with ``table … already exists``. The lock sits next to the SQLite
    file when there is one; otherwise under ``DATA_DIR``.
    """
    db_path = _sqlite_db_path(engine.url)
    if db_path is not None:
        return f"{db_path}.init.lock"
    return str(Path(DATA_DIR) / "db_init.lock")


def _create_all(new_database: bool) -> None:
    """Create the missing tables; a brand-new SQLite file gets them in ONE transaction.

    Python's sqlite3 runs DDL outside any transaction, so ``create_all`` on a
    new file committed (and fsynced) each of its ~240 CREATE TABLE / CREATE
    INDEX statements on its own: 8 s of a 13 s first start in a container, and
    every first start of a fresh install paid it. Wrapping them in an explicit
    BEGIN makes the schema appear atomically with a single commit. Existing
    databases keep the per-statement path (only the odd missing table is made).
    """
    if not (new_database and engine.dialect.name == "sqlite"):
        Base.metadata.create_all(bind=engine)
        return
    with engine.connect() as conn:
        conn.exec_driver_sql("BEGIN")
        try:
            Base.metadata.create_all(bind=conn)
        except BaseException:
            conn.rollback()
            raise
        conn.commit()


def init_db():
    """
    Initialize the database by creating all tables.
    Should be called when starting the application.
    """
    from core.kernel_file_lock import KernelFileLock

    # Hold across create_all + formal migrations so a second process waits for a
    # complete schema instead of racing CREATE TABLE. KernelFileLock keeps a
    # stable path and relies on OS advisory locks (fcntl/msvcrt): the kernel
    # releases them when the holder dies, so we never rename a successor's lock
    # aside to decide ownership (the O_EXCL takeover TOCTOU in FileLock).
    with KernelFileLock(_schema_init_lock_path(), timeout=120.0):
        db_path = _sqlite_db_path(engine.url)
        # Check before the first connection can create the file, under the
        # same lock that protects create_all and the formal migration run.
        new_database = db_path is not None and not os.path.exists(db_path)
        _migrate_model_endpoints()
        _create_all(new_database)
        # Lock the DB file (and any SQLite sidecars) to 0o600 — it holds bearer-token
        # + bcrypt hashes and encrypted provider keys. POSIX only; safe_chmod no-ops
        # on Windows (ACL-restricted profile dir) and the path helper returns None for
        # Postgres / in-memory. Must stay AFTER create_all: the file is born here at
        # the umask default, and nothing below resets the mode.
        if db_path is not None:
            # Fail closed-loud on the main file: this is the only access control on
            # it, so if the chmod genuinely fails (read-only FS, foreign owner) an
            # operator should hear about it. safe_chmod also returns False as a
            # Windows no-op, so guard on IS_WINDOWS to avoid a spurious warning there.
            if not safe_chmod(db_path, 0o600) and not IS_WINDOWS:
                logger.warning(
                    "Could not restrict %s to 0o600; it holds secrets and may be "
                    "world-readable. Check filesystem permissions and ownership.",
                    db_path,
                )
            # Re-lock any sidecars present at startup. New ones inherit the main
            # file's mode (now 0o600, since we set it first), and they're usually
            # absent here, but a stale -wal/-shm/-journal left by an older 0o644
            # install could still expose secret pages. Absent sidecars are the
            # normal case, not an error — only a failed chmod warrants a warning.
            for suffix in _SQLITE_SIDECARS:
                sidecar = db_path + suffix
                if (
                    os.path.exists(sidecar)
                    and not safe_chmod(sidecar, 0o600)
                    and not IS_WINDOWS
                ):
                    logger.warning(
                        "Could not restrict %s to 0o600; it may expose DB pages.",
                        sidecar,
                    )
        _run_formal_migrations(new_database=new_database)
        if db_path is not None:
            _use_write_ahead_log()


# OPS-02 / QA-45: the sequence below used to run as bare calls, each one on
# its own connection/commit, with nothing recording what had been applied and
# nothing to fall back on if one of them raised partway through — a crash or
# a bug in step 23 of 51 left the schema exactly there, forever, with no
# record of it. `src.migrations.run` takes a WAL-safe backup for an existing
# app.db and restores it if a formal step fails. A new app.db still runs the
# steps and records their checksum, so an unchanged app skips the migration
# on subsequent boots.
def _formal_migration_steps() -> "list[tuple[str, object]]":
    return [
        ("add_hidden_models_column", _migrate_add_hidden_models_column),
        ("add_cached_models_column", _migrate_add_cached_models_column),
        ("add_pinned_models_column", _migrate_add_pinned_models_column),
        ("add_notes_sort_order", _migrate_add_notes_sort_order),
        ("add_model_type_column", _migrate_add_model_type_column),
        ("add_model_endpoint_refresh_columns", _migrate_add_model_endpoint_refresh_columns),
        ("add_endpoint_connection_revision", _migrate_add_endpoint_connection_revision),
        ("add_model_endpoint_owner_column", _migrate_add_model_endpoint_owner_column),
        ("add_provider_auth_id_column", _migrate_add_provider_auth_id_column),
        ("add_provider_credential_revision", _migrate_add_provider_credential_revision),
        ("add_supports_tools_column", _migrate_add_supports_tools_column),
        ("add_task_run_model_column", _migrate_add_task_run_model_column),
        ("add_owner_column", _migrate_add_owner_column),
        ("add_document_archived_column", _migrate_add_document_archived_column),
        ("add_last_message_at_column", _migrate_add_last_message_at_column),
        ("add_folder_column", _migrate_add_folder_column),
        ("add_token_columns", _migrate_add_token_columns),
        ("add_mode_column", _migrate_add_mode_column),
        ("add_multiuser_owner_columns", _migrate_add_multiuser_owner_columns),
        ("add_gallery_caption_column", _migrate_add_gallery_caption_column),
        ("add_api_token_scopes_column", _migrate_add_api_token_scopes_column),
        ("backfill_document_owner_from_session", _migrate_backfill_document_owner_from_session),
        ("assign_legacy_owner", _migrate_assign_legacy_owner),
        ("add_tidy_verdict", _migrate_add_tidy_verdict),
        ("add_doc_source_email_cols", _migrate_add_doc_source_email_cols),
        ("add_oauth_config", _migrate_add_oauth_config),
        ("add_email_oauth_columns", _migrate_add_email_oauth_columns),
        ("add_task_automation_columns", _migrate_add_task_automation_columns),
        ("add_disabled_tools", _migrate_add_disabled_tools),
        ("add_mcp_oauth_tokens_column", _migrate_add_mcp_oauth_tokens_column),
        ("add_mcp_inherit_env_column", _migrate_add_mcp_inherit_env_column),
        ("add_mcp_declared_permissions_column", _migrate_add_mcp_declared_permissions_column),
        ("add_task_v2_columns", _migrate_add_task_v2_columns),
        ("add_notifications_enabled", _migrate_add_notifications_enabled),
        ("drop_ping_notes_tasks", _migrate_drop_ping_notes_tasks),
        ("add_crew_member_id", _migrate_add_crew_member_id),
        ("add_assistant_columns", _migrate_add_assistant_columns),
        ("add_email_smtp_security", _migrate_add_email_smtp_security),
        ("email_account_default_invariant", _migrate_email_account_default_invariant),
        ("seed_email_account", _migrate_seed_email_account),
        ("add_calendar_metadata", _migrate_add_calendar_metadata),
        ("add_calendar_is_utc", _migrate_add_calendar_is_utc),
        ("add_calendar_origin", _migrate_add_calendar_origin),
        ("add_calendar_account_id", _migrate_add_calendar_account_id),
        ("add_caldav_sync_columns", _migrate_add_caldav_sync_columns),
        ("add_calendar_recurrence_exdates", _migrate_add_calendar_recurrence_exdates),
        ("add_task_lease_columns", _migrate_add_task_lease_columns),
        ("add_node_run_lease_columns", _migrate_add_node_run_lease_columns),
        ("add_media_run_client_id", _migrate_add_media_run_client_id),
        ("chat_messages_fts", _migrate_chat_messages_fts),
        ("encrypt_email_passwords", _migrate_encrypt_email_passwords),
        ("encrypt_signatures", _migrate_encrypt_signatures),
        ("encrypt_endpoint_keys", _migrate_encrypt_endpoint_keys),
        ("backfill_task_folders", _migrate_backfill_task_folders),
        ("create_artifacts_table", _migrate_create_artifacts_table),
        ("create_artifact_identity_tables", _migrate_create_artifact_identity_tables),
        ("add_session_project_id_column", _migrate_add_session_project_id_column),
        ("add_session_wire_material_columns", _migrate_add_session_wire_material_columns),
        ("add_session_behavior_mode", _migrate_add_session_behavior_mode),
        ("add_session_connector_ids", _migrate_add_session_connector_ids),
        ("add_session_chat_profile", _migrate_add_session_chat_profile),
        ("add_session_forked_from", _migrate_add_session_forked_from),
        ("add_session_origin", _migrate_add_session_origin),
        ("add_calendar_external_ref", _migrate_add_calendar_external_ref),
        ("add_lease_generation_columns", _migrate_add_lease_generation_columns),
        ("add_task_resumed_at", _migrate_add_task_resumed_at),
        ("add_revision_triggers", _migrate_add_revision_triggers),
    ]


def _run_formal_migrations(*, new_database: bool) -> None:
    from src.migrations import MigrationFailed, run as run_migrations  # local: avoid a load-time cycle

    steps = _formal_migration_steps()
    try:
        result = run_migrations(engine, steps, name="app", new_database=new_database)
    except MigrationFailed as e:
        logger.critical("[migrations] app.db migration failed: %s", e)
        raise
    if result.get("applied"):
        logger.info("[migrations] app.db: applied %s step(s), version=%s",
                    result.get("steps"), result.get("version"))


def _migrate_backfill_task_folders():
    """Backfill folder='Tasks' on pre-existing task/research sessions.

    Sessions created by the task scheduler (LLM tasks, action tasks, research
    runs) now set folder='Tasks' at creation time.  This migration tags any
    older sessions that predate that assignment.  Idempotent — only touches
    rows where folder is NULL or empty and the title matches known prefixes.
    """
    try:
        with engine.connect() as conn:
            cols = [r[1] for r in conn.execute(text("PRAGMA table_info(sessions)"))]
            if "folder" not in cols:
                return
            res = conn.execute(text(
                "UPDATE sessions SET folder = 'Tasks' "
                "WHERE (folder IS NULL OR folder = '') "
                "AND (name LIKE '[Task] %' OR name LIKE '[Research] %')"
            ))
            conn.commit()
            if res.rowcount:
                logging.getLogger(__name__).info(
                    f"Backfilled folder='Tasks' on {res.rowcount} task/research sessions")
    except Exception as e:
        logging.getLogger(__name__).warning(f"task folder backfill: {e}")


def _migrate_chat_messages_fts():
    """Create and backfill the session transcript FTS index for SQLite.

    `chat_messages_fts_ids` says which index row holds each message. An FTS5
    table cannot be searched by an UNINDEXED column without reading all of it,
    so finding a row by `message_id` read the whole index: once per message in
    this backfill (hours with a 1.6 GB database) and once per message edited or
    deleted in the triggers.

    One transaction from the first change to the last: if it fails or is cut
    half way, the index and the triggers of before are still there, and the
    messages written from then on are still found.
    """
    if not DATABASE_URL.startswith("sqlite"):
        return

    db_path = DATABASE_URL.replace("sqlite:///", "")
    if db_path == ":memory:":
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path, isolation_level=None)       # the transaction below is ours
        fts_content_expr_new = (
            "CASE WHEN instr(COALESCE(new.content, ''), ';base64,') > 0 "
            "OR instr(COALESCE(new.content, ''), 'data:image/') > 0 "
            "OR instr(COALESCE(new.content, ''), 'data:audio/') > 0 "
            "THEN '[inline media omitted from search index]' "
            "ELSE COALESCE(new.content, '') END"
        )
        fts_content_expr_cm = fts_content_expr_new.replace("new.content", "cm.content")
        try:
            conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS temp._odysseus_fts5_probe USING fts5(content)")
            conn.execute("DROP TABLE IF EXISTS temp._odysseus_fts5_probe")
        except Exception as e:
            logging.getLogger(__name__).warning(f"chat_messages FTS migration skipped; FTS5 unavailable: {e}")
            return

        own_row = "(SELECT rid FROM chat_messages_fts_ids WHERE message_id = {}.id)"
        write_new = f"""
                INSERT OR IGNORE INTO chat_messages_fts_ids(message_id) VALUES (new.id);
                INSERT INTO chat_messages_fts(rowid, content, message_id, session_id, role)
                VALUES ({own_row.format("new")}, {fts_content_expr_new}, new.id, new.session_id, new.role);
        """
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS chat_messages_fts USING fts5(
                content,
                message_id UNINDEXED,
                session_id UNINDEXED,
                role UNINDEXED
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS chat_messages_fts_ids (
                rid INTEGER PRIMARY KEY,
                message_id TEXT NOT NULL UNIQUE
            )
            """
        )
        for name in ("ai", "ad", "au"):
            conn.execute(f"DROP TRIGGER IF EXISTS chat_messages_fts_{name}")
        _index_chat_messages(conn, fts_content_expr_cm)
        _scrub_legacy_chat_message_fts_media(conn)
        conn.execute(
            f"""
            CREATE TRIGGER chat_messages_fts_ai
            AFTER INSERT ON chat_messages BEGIN
                DELETE FROM chat_messages_fts WHERE rowid = {own_row.format("new")};
                {write_new}
            END
            """
        )
        conn.execute(
            f"""
            CREATE TRIGGER chat_messages_fts_ad
            AFTER DELETE ON chat_messages BEGIN
                DELETE FROM chat_messages_fts WHERE rowid = {own_row.format("old")};
                DELETE FROM chat_messages_fts_ids WHERE message_id = old.id;
            END
            """
        )
        conn.execute(
            f"""
            CREATE TRIGGER chat_messages_fts_au
            AFTER UPDATE OF id, content, session_id, role ON chat_messages BEGIN
                DELETE FROM chat_messages_fts WHERE rowid = {own_row.format("old")};
                DELETE FROM chat_messages_fts_ids WHERE message_id = old.id;
                {write_new}
            END
            """
        )
        conn.execute("COMMIT")
    except Exception as e:                      # closing without the COMMIT undoes all of it
        logging.getLogger(__name__).warning(f"chat_messages FTS migration failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _index_chat_messages(conn, content_expr: str) -> None:
    """Bring the index and its row map in step with `chat_messages`, reading the index once."""
    live = {row[0] for row in conn.execute("SELECT id FROM chat_messages")}
    kept, extra = {}, []
    for rowid, message_id in conn.execute("SELECT rowid, message_id FROM chat_messages_fts"):
        if message_id in live and message_id not in kept:
            kept[message_id] = rowid
        else:
            extra.append((rowid,))          # a repeated row, or one of a message that is gone
    conn.executemany("DELETE FROM chat_messages_fts WHERE rowid = ?", extra)
    conn.execute("DELETE FROM chat_messages_fts_ids")
    conn.executemany("INSERT INTO chat_messages_fts_ids(rid, message_id) VALUES (?, ?)",
                     ((rowid, message_id) for message_id, rowid in kept.items()))
    last = max(kept.values(), default=0)
    conn.executemany("INSERT INTO chat_messages_fts_ids(message_id) VALUES (?)",
                     ((message_id,) for message_id in live if message_id not in kept))
    conn.execute(
        f"""
        INSERT INTO chat_messages_fts(rowid, content, message_id, session_id, role)
        SELECT ids.rid, {content_expr}, cm.id, cm.session_id, cm.role
        FROM chat_messages_fts_ids ids JOIN chat_messages cm ON cm.id = ids.message_id
        WHERE ids.rid > ?
        """, (last,))


def _scrub_legacy_chat_message_fts_media(conn) -> None:
    """Replace already-indexed inline media rows with searchable text only."""
    try:
        from src.attachment_refs import search_index_text
    except Exception as e:
        logging.getLogger(__name__).warning(f"chat_messages FTS media scrub skipped: {e}")
        return

    try:
        with_media = conn.execute(
            """
            SELECT id
            FROM chat_messages
            WHERE instr(COALESCE(content, ''), ';base64,') > 0
               OR instr(COALESCE(content, ''), 'data:image/') > 0
               OR instr(COALESCE(content, ''), 'data:audio/') > 0
            """
        ).fetchall()
        for (message_id,) in with_media:        # one at a time: together they are most of a big database
            session_id, role, content = conn.execute(
                "SELECT session_id, role, content FROM chat_messages WHERE id = ?", (message_id,)).fetchone()
            row = conn.execute("SELECT rid FROM chat_messages_fts_ids WHERE message_id = ?", (message_id,)).fetchone()
            if row is None:
                continue
            clean = search_index_text(content)
            now = conn.execute("SELECT content FROM chat_messages_fts WHERE rowid = ?", row).fetchone()
            if now is not None and now[0] == clean:
                continue
            conn.execute("DELETE FROM chat_messages_fts WHERE rowid = ?", row)
            conn.execute(
                """
                INSERT INTO chat_messages_fts(rowid, content, message_id, session_id, role)
                VALUES (?, ?, ?, ?, ?)
                """,
                (row[0], clean, message_id, session_id, role),
            )
    except Exception as e:
        logging.getLogger(__name__).warning(f"chat_messages FTS media scrub failed: {e}")


def _migrate_add_email_smtp_security():
    """Add explicit SMTP security mode for Proton Bridge/custom local SMTP."""
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.execute("PRAGMA table_info(email_accounts)")
        columns = [row[1] for row in cursor.fetchall()]
        if columns and "smtp_security" not in columns:
            conn.execute("ALTER TABLE email_accounts ADD COLUMN smtp_security TEXT DEFAULT 'ssl'")
            conn.execute(
                "UPDATE email_accounts SET smtp_security = CASE "
                "WHEN COALESCE(smtp_port, 465) = 587 THEN 'starttls' "
                "WHEN COALESCE(smtp_port, 465) = 465 THEN 'ssl' "
                "ELSE 'ssl' END "
                "WHERE smtp_security IS NULL OR smtp_security = ''"
            )
            conn.commit()
            logging.getLogger(__name__).info("Migrated: added smtp_security column to email_accounts")
    except Exception as e:
        logging.getLogger(__name__).warning(f"smtp_security migration skipped: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _migrate_encrypt_endpoint_keys():
    """Encrypt any plaintext provider API keys in model_endpoints. Idempotent;
    raw SQL so the EncryptedText decorator isn't applied twice."""
    try:
        from src.secret_storage import encrypt, is_encrypted
    except Exception as e:
        logger.warning(f"secret_storage import failed; skipping endpoint-key migration: {e}")
        return
    try:
        with engine.connect() as conn:
            rows = conn.execute(text("SELECT id, api_key FROM model_endpoints")).fetchall()
            migrated = 0
            for rid, key in rows:
                if key and not is_encrypted(key):
                    conn.execute(text("UPDATE model_endpoints SET api_key = :k WHERE id = :id"),
                                 {"k": encrypt(key), "id": rid})
                    migrated += 1
            if migrated:
                conn.commit()
                logger.info(f"Encrypted plaintext API key on {migrated} endpoint row(s)")
    except Exception as e:
        logger.warning(f"Endpoint-key encryption migration skipped: {e}")


def _migrate_encrypt_signatures():
    """Encrypt any plaintext signature images still in the signatures table.
    Idempotent — rows already prefixed with `enc:` are skipped. Uses raw SQL
    so the EncryptedText type decorator isn't applied twice."""
    try:
        from src.secret_storage import encrypt, is_encrypted
    except Exception as e:
        logger.warning(f"secret_storage import failed; skipping signature migration: {e}")
        return
    try:
        with engine.connect() as conn:
            rows = conn.execute(text(
                "SELECT id, data_png, svg FROM signatures"
            )).fetchall()
            migrated = 0
            for rid, data_png, svg in rows:
                updates = {}
                if data_png and not is_encrypted(data_png):
                    updates["data_png"] = encrypt(data_png)
                if svg and not is_encrypted(svg):
                    updates["svg"] = encrypt(svg)
                if updates:
                    sets = ", ".join(f"{k} = :{k}" for k in updates)
                    conn.execute(text(f"UPDATE signatures SET {sets} WHERE id = :id"), {**updates, "id": rid})
                    migrated += 1
            if migrated:
                conn.commit()
                logger.info(f"Encrypted plaintext signature(s) on {migrated} row(s)")
    except Exception as e:
        logger.warning(f"Signature encryption migration skipped: {e}")


def _migrate_encrypt_email_passwords():
    """Encrypt any plaintext IMAP/SMTP passwords still in the email_accounts
    table. Idempotent — rows already prefixed with `enc:` are skipped.
    Safe to run on every startup."""
    try:
        from src.secret_storage import encrypt, is_encrypted
    except Exception as e:
        logger.warning(f"secret_storage import failed; skipping password migration: {e}")
        return
    try:
        with engine.connect() as conn:
            rows = conn.execute(text(
                "SELECT id, imap_password, smtp_password FROM email_accounts"
            )).fetchall()
            migrated = 0
            for row in rows:
                rid, imap_pw, smtp_pw = row
                updates = {}
                if imap_pw and not is_encrypted(imap_pw):
                    updates["imap_password"] = encrypt(imap_pw)
                if smtp_pw and not is_encrypted(smtp_pw):
                    updates["smtp_password"] = encrypt(smtp_pw)
                if updates:
                    sets = ", ".join(f"{k} = :{k}" for k in updates)
                    params = {**updates, "id": rid}
                    conn.execute(text(f"UPDATE email_accounts SET {sets} WHERE id = :id"), params)
                    migrated += 1
            if migrated:
                conn.commit()
                logger.info(f"Encrypted plaintext passwords on {migrated} email account row(s)")
    except Exception as e:
        logger.warning(f"Password migration failed (will retry next start): {e}")


def _migrate_add_calendar_is_utc():
    """Add is_utc column to calendar_events so imported events can preserve
    their original UTC timestamps (Z-suffix on the wire) without touching
    legacy naive-local rows."""
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.execute("PRAGMA table_info(calendar_events)")
        columns = [row[1] for row in cursor.fetchall()]
        if columns and "is_utc" not in columns:
            conn.execute("ALTER TABLE calendar_events ADD COLUMN is_utc BOOLEAN DEFAULT 0 NOT NULL")
            conn.commit()
            logging.getLogger(__name__).info("Migrated: added 'is_utc' column to calendar_events")
    except Exception as e:
        logging.getLogger(__name__).warning(f"is_utc migration failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _migrate_add_calendar_origin():
    """Add `origin` to calendar_events so the CalDAV sync can tell server-pulled
    rows (prunable when they vanish upstream) from locally-created ones (agent /
    email triage / failed write-back), which must never be pruned. Idempotent."""
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.execute("PRAGMA table_info(calendar_events)")
        columns = [row[1] for row in cursor.fetchall()]
        if columns and "origin" not in columns:
            conn.execute("ALTER TABLE calendar_events ADD COLUMN origin TEXT")
            conn.execute("CREATE INDEX IF NOT EXISTS ix_calendar_events_origin ON calendar_events(origin)")
            conn.commit()
            logging.getLogger(__name__).info("Migrated: added 'origin' column to calendar_events")
    except Exception as e:
        logging.getLogger(__name__).warning(f"calendar_events.origin migration failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _migrate_add_calendar_account_id():
    """Add `account_id` to calendars so each CalDAV-backed calendar knows which
    credential set (from caldav_accounts in user prefs) owns it. Idempotent."""
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.execute("PRAGMA table_info(calendars)")
        columns = [row[1] for row in cursor.fetchall()]
        if columns and "account_id" not in columns:
            conn.execute("ALTER TABLE calendars ADD COLUMN account_id TEXT")
            conn.execute("CREATE INDEX IF NOT EXISTS ix_calendars_account_id ON calendars(account_id)")
            conn.commit()
            logging.getLogger(__name__).info("Migrated: added 'account_id' column to calendars")
    except Exception as e:
        logging.getLogger(__name__).warning(f"calendars.account_id migration failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _migrate_add_caldav_sync_columns():
    """Add remote CalDAV metadata used for bidirectional sync."""
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    try:
        conn = sqlite3.connect(db_path)
        ev_columns = [row[1] for row in conn.execute("PRAGMA table_info(calendar_events)").fetchall()]
        if ev_columns and "remote_href" not in ev_columns:
            conn.execute("ALTER TABLE calendar_events ADD COLUMN remote_href TEXT")
        if ev_columns and "remote_etag" not in ev_columns:
            conn.execute("ALTER TABLE calendar_events ADD COLUMN remote_etag TEXT")
        if ev_columns and "caldav_sync_pending" not in ev_columns:
            conn.execute("ALTER TABLE calendar_events ADD COLUMN caldav_sync_pending TEXT")

        cal_columns = [row[1] for row in conn.execute("PRAGMA table_info(calendars)").fetchall()]
        if cal_columns and "caldav_base_url" not in cal_columns:
            conn.execute("ALTER TABLE calendars ADD COLUMN caldav_base_url TEXT")
        conn.commit()
        conn.close()
    except Exception as e:
        logging.getLogger(__name__).warning(f"CalDAV sync metadata migration failed: {e}")


def _migrate_add_calendar_metadata():
    """Add importance/event_type/last_pinged columns to calendar_events table."""
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.execute("PRAGMA table_info(calendar_events)")
        columns = [row[1] for row in cursor.fetchall()]
        if columns and "importance" not in columns:
            conn.execute("ALTER TABLE calendar_events ADD COLUMN importance TEXT DEFAULT 'normal'")
        if columns and "event_type" not in columns:
            conn.execute("ALTER TABLE calendar_events ADD COLUMN event_type TEXT")
        if columns and "last_pinged" not in columns:
            conn.execute("ALTER TABLE calendar_events ADD COLUMN last_pinged DATETIME")
        conn.commit()
    except Exception as e:
        logging.getLogger(__name__).warning(f"calendar_events migration failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _migrate_add_media_run_client_id():
    """Add the per-run ComfyUI correlation id to media_runs.

    Additive and idempotent. Rows from before this stay NULL, which the
    reconciler reads as "this render cannot be correlated" rather than
    guessing -- a wrong guess here adopts somebody else's job.
    """
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        columns = [row[1] for row in
                   conn.execute("PRAGMA table_info(media_runs)").fetchall()]
        if not columns:
            return
        if "client_id" not in columns:
            conn.execute("ALTER TABLE media_runs ADD COLUMN client_id TEXT")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_media_runs_client_id "
                     "ON media_runs (client_id)")
        conn.commit()
    except Exception as e:
        logging.getLogger(__name__).warning(f"media_runs client_id migration failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _migrate_add_node_run_lease_columns():
    """Add the node lease and the effect state to workflow_node_runs.

    Additive and idempotent. `effect_state` is backfilled to 'none' rather
    than left NULL so the reconciliation query ("which nodes have an effect
    nobody observed?") is a plain equality on every row, old ones included.
    """
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        columns = [row[1] for row in
                   conn.execute("PRAGMA table_info(workflow_node_runs)").fetchall()]
        if not columns:
            return
        if "lease_owner" not in columns:
            conn.execute("ALTER TABLE workflow_node_runs ADD COLUMN lease_owner TEXT")
        if "lease_expires_at" not in columns:
            conn.execute("ALTER TABLE workflow_node_runs ADD COLUMN lease_expires_at TEXT")
        if "lease_heartbeat_at" not in columns:
            conn.execute("ALTER TABLE workflow_node_runs ADD COLUMN lease_heartbeat_at TEXT")
        if "effect_state" not in columns:
            conn.execute("ALTER TABLE workflow_node_runs ADD COLUMN effect_state TEXT "
                         "NOT NULL DEFAULT 'none'")
        conn.execute("UPDATE workflow_node_runs SET effect_state = 'none' "
                     "WHERE effect_state IS NULL")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_node_runs_lease "
                     "ON workflow_node_runs (status, lease_expires_at)")
        conn.commit()
    except Exception as e:
        logging.getLogger(__name__).warning(f"workflow_node_runs lease migration failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _migrate_add_lease_generation_columns():
    """A06: add the fencing generation counter to both lease tables.

    Additive and idempotent, same pattern as `_migrate_add_node_run_lease_
    columns`/`_migrate_add_task_lease_columns` next to it. Backfilled to 0
    (not left NULL) so `still_owner`'s `int(current_generation or 0)` reads
    the same on a freshly migrated row as on one a claim has since bumped —
    and so a row with a NULL lease_owner (never leased) compares generation
    0 against 0 for a caller with no recorded claim, which `_still_owner_or_
    fenced`/`still_owner` never actually calls in that case (a task_id with
    no entry in `TaskScheduler._lease_generation` short-circuits to "nothing
    to fence against" before reading the column at all).
    """
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        for table in ("scheduled_tasks", "workflow_node_runs"):
            columns = [row[1] for row in
                       conn.execute(f"PRAGMA table_info({table})").fetchall()]
            if not columns:
                continue
            if "lease_generation" not in columns:
                conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN lease_generation INTEGER "
                    "NOT NULL DEFAULT 0"
                )
            conn.execute(
                f"UPDATE {table} SET lease_generation = 0 WHERE lease_generation IS NULL"
            )
        conn.commit()
    except Exception as e:
        logging.getLogger(__name__).warning(f"lease_generation migration failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _migrate_add_task_resumed_at():
    """Add scheduled_tasks.resumed_at (additive, idempotent): the last paused -> active moment."""
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        columns = [row[1] for row in conn.execute("PRAGMA table_info(scheduled_tasks)").fetchall()]
        if columns and "resumed_at" not in columns:
            conn.execute("ALTER TABLE scheduled_tasks ADD COLUMN resumed_at DATETIME")
            conn.commit()
    except Exception as e:
        logging.getLogger(__name__).warning(f"scheduled_tasks resumed_at migration failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _migrate_add_task_lease_columns():
    """Add the scheduler's durable dispatch lease to scheduled_tasks.

    Additive and idempotent: an install that already ran this keeps its rows,
    and one that has not gets five NULL columns, which the claim reads as "no
    lease" -- so the first tick after an upgrade claims normally instead of
    finding every task locked by a worker that never existed.
    """
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        columns = [row[1] for row in
                   conn.execute("PRAGMA table_info(scheduled_tasks)").fetchall()]
        if not columns:
            return
        if "lease_owner" not in columns:
            conn.execute("ALTER TABLE scheduled_tasks ADD COLUMN lease_owner TEXT")
        if "lease_expires_at" not in columns:
            conn.execute("ALTER TABLE scheduled_tasks ADD COLUMN lease_expires_at DATETIME")
        if "lease_heartbeat_at" not in columns:
            conn.execute("ALTER TABLE scheduled_tasks ADD COLUMN lease_heartbeat_at DATETIME")
        if "lease_attempt" not in columns:
            conn.execute("ALTER TABLE scheduled_tasks ADD COLUMN lease_attempt INTEGER DEFAULT 0")
        if "lease_key" not in columns:
            conn.execute("ALTER TABLE scheduled_tasks ADD COLUMN lease_key TEXT")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_scheduled_tasks_lease "
                     "ON scheduled_tasks (status, lease_expires_at)")
        conn.commit()
    except Exception as e:
        logging.getLogger(__name__).warning(f"scheduled_tasks lease migration failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _migrate_add_calendar_recurrence_exdates():
    """Add skipped recurrence occurrences for deleting one instance of a series."""
    import sqlite3
    db_path = DATABASE_URL.replace("sqlite:///", "")
    if not os.path.exists(db_path):
        return
    conn = None
    try:
        conn = sqlite3.connect(db_path)
        columns = [row[1] for row in conn.execute("PRAGMA table_info(calendar_events)").fetchall()]
        if columns and "recurrence_exdates" not in columns:
            conn.execute("ALTER TABLE calendar_events ADD COLUMN recurrence_exdates TEXT DEFAULT ''")
        conn.commit()
    except Exception as e:
        logging.getLogger(__name__).warning(f"calendar_events recurrence_exdates migration failed: {e}")
    finally:
        try:
            conn.close()
        except Exception:
            pass

def _migrate_add_calendar_external_ref():
    """Add `external_ref` to calendar_events (F4.1: calendar idempotency).

    Same idempotency story as the other calendar_events ALTERs above:
    `create_all` only creates missing TABLES, so an install whose table
    predates this column needs it ALTERed in once; a fresh install already
    has it from today's model and this is a no-op. Purely additive — NULL
    means "no idempotency key", exactly how a plain calendar-UI event
    should read.
    """
    try:
        with engine.connect() as conn:
            cols = [r[1] for r in conn.execute(text("PRAGMA table_info(calendar_events)"))]
            if not cols:
                return
            if "external_ref" not in cols:
                conn.execute(text("ALTER TABLE calendar_events ADD COLUMN external_ref TEXT"))
                conn.execute(text(
                    "CREATE INDEX IF NOT EXISTS ix_calendar_events_external_ref "
                    "ON calendar_events(external_ref)"
                ))
                conn.commit()
                logging.getLogger(__name__).info("Migrated: added 'external_ref' to calendar_events")
    except Exception as e:
        logging.getLogger(__name__).warning(f"calendar_events.external_ref migration failed: {e}")


def get_db():
    """
    Dependency to get a database session.
    Used in FastAPI routes to inject database sessions.
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

from contextlib import contextmanager
from typing import Generator

@contextmanager
def get_db_session() -> Generator:
    """Context manager for database sessions"""
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()

def bulk_insert_messages(session_id: str, messages: list):
    """Efficiently insert multiple messages"""
    with get_db_session() as db:
        db.bulk_insert_mappings(
            ChatMessage,
            [
                {
                    'session_id': session_id,
                    'role': msg['role'],
                    'content': msg['content'],
                    'timestamp': utcnow_naive()
                }
                for msg in messages
            ]
        )

def cleanup_old_sessions(days: int = 30):
    """Remove sessions older than specified days"""
    from datetime import timedelta
    
    with get_db_session() as db:
        cutoff_date = utcnow_naive() - timedelta(days=days)
        
        deleted_count = db.query(Session).filter(
            Session.archived == True,
            Session.last_accessed < cutoff_date,
            Session.is_important == False
        ).delete()
        
        return deleted_count

def get_session_stats():
    """Get database statistics"""
    with get_db_session() as db:
        stats = {
            'total_sessions': db.query(Session).count(),
            'active_sessions': db.query(Session).filter(Session.archived == False).count(),
            'archived_sessions': db.query(Session).filter(Session.archived == True).count(),
            'total_messages': db.query(ChatMessage).count(),
            'total_memories': db.query(Memory).count()
        }
        return stats

def get_detailed_stats():
    """Get comprehensive database statistics including file size"""
    stats = get_session_stats()  # Use existing function
    
    # Add database file size
    db_size_mb = 0.0
    if "sqlite" in DATABASE_URL:
        db_path = DATABASE_URL.replace("sqlite:///", "")
        if not os.path.isabs(db_path):
            db_path = os.path.abspath(db_path)
        
        if os.path.exists(db_path):
            db_size = os.path.getsize(db_path)
            db_size_mb = round(db_size / (1024 * 1024), 2)
    
    stats['database_size_mb'] = db_size_mb
    return stats

def update_session_last_accessed(session_id: str):
    """Update the last_accessed timestamp for a session"""
    with get_db_session() as db:
        db_session = db.query(Session).filter(Session.id == session_id).first()
        if db_session:
            db_session.last_accessed = utcnow_naive()
            db.commit()
            return True
    return False

def get_session_mode(session_id: str):
    """Return a session's persisted `mode`, or None if unset/unknown.

    Best-effort: never raises (returns None on any DB error) so callers on hot
    request paths needn't guard it. Routed through get_db_session() so the
    connection is always returned to the pool."""
    try:
        with get_db_session() as db:
            return db.query(Session.mode).filter(Session.id == session_id).scalar()
    except Exception:
        logger.warning("Failed to read mode for session %s", session_id)
        return None

def set_session_mode(session_id: str, mode: str) -> bool:
    """Persist a session's `mode`. Best-effort: never raises, returns success.

    Routed through get_db_session() so a failure mid-write (e.g. a SQLite
    'database is locked' under concurrent streams) still returns the connection
    to the pool instead of leaking it — repeated leaks would exhaust it."""
    try:
        with get_db_session() as db:
            db.query(Session).filter(Session.id == session_id).update({"mode": mode})
        return True
    except Exception:
        logger.warning("Failed to persist mode %r for session %s", mode, session_id)
        return False

def get_session_behavior_mode(session_id: str):
    """Return a session's persisted `behavior_mode`, or None if unset/unknown.

    Same best-effort contract as `get_session_mode`: never raises (returns
    None on any DB error), so `behavior_modes.resolve` can call this on the
    hot chat path without a try/except of its own."""
    try:
        with get_db_session() as db:
            return db.query(Session.behavior_mode).filter(Session.id == session_id).scalar()
    except Exception:
        logger.warning("Failed to read behavior_mode for session %s", session_id)
        return None

def set_session_behavior_mode(session_id: str, mode_id) -> bool:
    """Persist a session's `behavior_mode` (or clear it with `None`).

    Best-effort: never raises, returns success — same posture as
    `set_session_mode`, so a write failure degrades to "this turn's request
    override still worked, next turn falls back to the global default"
    rather than a 500."""
    try:
        with get_db_session() as db:
            db.query(Session).filter(Session.id == session_id).update({"behavior_mode": mode_id})
        return True
    except Exception:
        logger.warning("Failed to persist behavior_mode %r for session %s", mode_id, session_id)
        return False

def get_session_connector_ids(session_id: str):
    """Return a session's persisted connector allowlist (CONTRATO_CONECTORES
    F2.2), or None if unset/unknown.

    `None` means "no per-session override" (`src.connector_policy` then
    falls through to the project tier, then to unrestricted — today's
    behavior). An empty list is a real, different answer: "this chat may
    call zero MCP connectors" — returned as `[]`, not upgraded to None.
    Same best-effort contract as `get_session_behavior_mode`: never raises."""
    import json as _json
    try:
        with get_db_session() as db:
            raw = db.query(Session.connector_ids).filter(Session.id == session_id).scalar()
        if raw is None:
            return None
        parsed = _json.loads(raw)
        return [str(x) for x in parsed] if isinstance(parsed, list) else None
    except Exception:
        logger.warning("Failed to read connector_ids for session %s", session_id)
        return None

def set_session_connector_ids(session_id: str, connector_ids) -> bool:
    """Persist a session's connector allowlist (or clear it with `None`).

    `connector_ids=None` clears the override (back to "inherit"); any other
    iterable is stored as a JSON array of strings (`[]` included, and kept
    as `[]` — never coerced to None). Best-effort: never raises, same
    posture as `set_session_behavior_mode`."""
    import json as _json
    try:
        value = None if connector_ids is None else _json.dumps([str(x) for x in connector_ids])
        with get_db_session() as db:
            db.query(Session).filter(Session.id == session_id).update({"connector_ids": value})
        return True
    except Exception:
        logger.warning("Failed to persist connector_ids %r for session %s", connector_ids, session_id)
        return False

def get_session_chat_profile(session_id: str):
    """Return a session's persisted lean-mode profile (a dict), or None.

    None means the chat has not resolved a profile yet (or the id is
    unknown, or the stored text is not a JSON object). Best-effort like
    `get_session_connector_ids`: never raises, so the chat path can call it
    without a guard.
    """
    import json as _json
    try:
        with get_db_session() as db:
            raw = db.query(Session.chat_profile).filter(Session.id == session_id).scalar()
        if not raw:
            return None
        parsed = _json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        logger.warning("Failed to read chat_profile for session %s", session_id)
        return None

def set_session_chat_profile(session_id: str, profile) -> bool:
    """Persist a session's lean-mode profile (or clear it with `None`).

    Returns True only when a row was actually updated, so a caller can tell
    "no such session" (e.g. an incognito wrapper id) from a stored profile.
    Best-effort: never raises.
    """
    import json as _json
    try:
        with get_db_session() as db:
            row = db.query(Session).filter(Session.id == session_id).first()
            if row is None:
                return False
            try:
                current = _json.loads(row.chat_profile) if row.chat_profile else {}
            except (TypeError, ValueError):
                current = {}
            if not isinstance(current, dict):
                current = {}
            effort = current.get("reasoning_effort")
            next_profile = dict(profile) if isinstance(profile, dict) else {}
            if effort is not None:
                next_profile["reasoning_effort"] = effort
            row.chat_profile = _json.dumps(next_profile, sort_keys=True, ensure_ascii=True) if next_profile else None
        return True
    except Exception:
        logger.warning("Failed to persist chat_profile for session %s", session_id)
        return False

def get_session_reasoning_effort(session_id: str, owner: str | None = None):
    """Return this session's stored reasoning preference without exposing profile data."""
    import json as _json
    try:
        with get_db_session() as db:
            q = db.query(Session.chat_profile).filter(Session.id == session_id)
            if owner:
                q = q.filter(Session.owner == owner)
            raw = q.scalar()
        profile = _json.loads(raw) if raw else None
        value = profile.get("reasoning_effort") if isinstance(profile, dict) else None
        return value if isinstance(value, str) else None
    except Exception:
        logger.warning("Failed to read reasoning effort for session %s", session_id)
        return None

def set_session_reasoning_effort(session_id: str, effort, owner: str | None = None) -> bool:
    """Patch only the reasoning field in the existing per-session profile."""
    import json as _json
    try:
        with get_db_session() as db:
            q = db.query(Session).filter(Session.id == session_id)
            if owner:
                q = q.filter(Session.owner == owner)
            row = q.first()
            if row is None:
                return False
            try:
                profile = _json.loads(row.chat_profile) if row.chat_profile else {}
            except (TypeError, ValueError):
                profile = {}
            if not isinstance(profile, dict):
                profile = {}
            if effort is None:
                profile.pop("reasoning_effort", None)
            else:
                profile["reasoning_effort"] = str(effort)
            row.chat_profile = _json.dumps(profile, sort_keys=True, ensure_ascii=True) if profile else None
        return True
    except Exception:
        logger.warning("Failed to write reasoning effort for session %s", session_id)
        return False

def get_session_by_id(session_id: str):
    """Get a session by ID"""
    with get_db_session() as db:
        return db.query(Session).filter(Session.id == session_id).first()

def get_upcoming_events(owner, horizon_days: int = 60, limit: int = 40):
    """Upcoming, non-cancelled events as {uid, title, start} dicts, soonest first.

    owner=None means NO owner scoping (single-user / legacy). Multi-user callers
    MUST pass the owning username — otherwise they read every tenant's events.
    The autonomous email->calendar pass relies on this to avoid disclosing (and
    acting on) other users' calendars."""
    from datetime import timedelta
    now = utcnow_naive()
    with get_db_session() as db:
        q = db.query(CalendarEvent).join(CalendarCal).filter(
            CalendarEvent.dtstart >= now,
            CalendarEvent.dtstart <= now + timedelta(days=horizon_days),
            CalendarEvent.status != "cancelled",
        )
        if owner is not None:
            q = q.filter(CalendarCal.owner == owner)
        return [
            {
                "uid": e.uid,
                "title": e.summary or "",
                "start": e.dtstart.isoformat() if e.dtstart else "",
            }
            for e in q.order_by(CalendarEvent.dtstart).limit(limit).all()
        ]

def archive_session(session_id: str):
    """Archive a session"""
    with get_db_session() as db:
        session = db.query(Session).filter(Session.id == session_id).first()
        if session:
            session.archived = True
            db.commit()
            return True
    return False

# Initialize the database by creating all tables


init_db()
