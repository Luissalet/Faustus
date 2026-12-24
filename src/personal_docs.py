# src/personal_docs.py
import os
import re
import json
import logging
import hashlib
import threading
from typing import List, Dict, Set, Any, Tuple
from dataclasses import dataclass

from core.kernel_file_lock import KernelFileLock
from src.hoard_link.atomic import write_bytes_atomic, write_json_atomic
from src.index_walk import folded_path, is_indexable_file, personal_registry_paths, prune_index_dirs, prune_personal_dirs

from src.markitdown_runtime import MARKITDOWN_EXTS

logger = logging.getLogger(__name__)


def extract_pdf_text(file_path: str) -> str:
    """Extract text from a PDF file using pypdf (permissive, BSD)."""
    try:
        from pypdf import PdfReader
        reader = PdfReader(file_path)
        text = "".join((page.extract_text() or "") for page in reader.pages)
        return text
    except ImportError:
        logger.warning("pypdf not installed, cannot extract PDF text")
        return ""
    except Exception as e:
        logger.error(f"Failed to extract PDF text from {file_path}: {e}")
        return ""


def extract_pdf_pages(file_path: str) -> List[str]:
    """Extract text from a PDF file, one string per page (1-based index i+1).

    Same pypdf extraction as :func:`extract_pdf_text`, kept per-page so a
    caller (the RAG indexer) can build stable page-accurate locators for
    each chunk instead of losing page boundaries in a single joined string.
    A page with no extractable text yields ``""`` at its position, so the
    list length always equals the PDF's page count.
    """
    try:
        from pypdf import PdfReader
        reader = PdfReader(file_path)
        return [(page.extract_text() or "") for page in reader.pages]
    except ImportError:
        logger.warning("pypdf not installed, cannot extract PDF text")
        return []
    except Exception as e:
        logger.error(f"Failed to extract PDF pages from {file_path}: {e}")
        return []


def extract_office_text(file_path: str) -> str:
    """Extract text from an Office/EPUB doc via the optional markitdown dep.

    Returns "" when markitdown is missing or extraction fails, mirroring
    extract_pdf_text — the indexer then simply skips the file's content.
    """
    from src.markitdown_runtime import convert_to_markdown
    return convert_to_markdown(file_path) or ""


@dataclass
class PersonalDocsConfig:
    """Configuration for personal documents management."""
    CHUNK_SIZE: int = 1000
    CHUNK_OVERLAP: int = 200
    DEFAULT_EXTENSIONS: Tuple[str, ...] = (
        ".txt", ".md", ".json", ".pdf", ".docx", ".pptx", ".xlsx", ".xls", ".epub",
    )
    DEFAULT_K: int = 5
    STOP_WORDS: Set[str] = None
    
    def __post_init__(self):
        if self.STOP_WORDS is None:
            self.STOP_WORDS = set("""
            the a an is are was were be been being to of in for on at by with from 
            and or if then else when while as it this that those these i you he she 
            we they my your our their me him her us them
            """.split())

# Initialize configuration
config = PersonalDocsConfig()

def decode_text(raw: bytes) -> str:
    """The text of a file whoever wrote it: UTF-8, UTF-16 with its mark, or the Windows code page an old program or a
    spreadsheet leaves (its «ñ» and its accents are single bytes that UTF-8 does not read)."""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw.decode("utf-16", errors="replace")
    else:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            # a broken byte in a text that has its accents in UTF-8 is a broken byte, not another alphabet
            text = raw.decode("utf-8", errors="ignore")
            lost = len(raw) - len(text.encode("utf-8"))
            if lost > sum(1 for c in text if ord(c) > 127):
                text = raw.decode("cp1252", errors="replace")
    return text.replace("\r\n", "\n")


def read_text_file(path: str) -> str:
    """Read a text file with error handling."""
    try:
        with open(path, "rb") as f:
            return decode_text(f.read())
    except Exception:
        return ""

def split_chunks(text: str, size: int = config.CHUNK_SIZE, overlap: int = config.CHUNK_OVERLAP) -> List[str]:
    """Split text into overlapping chunks."""
    if not isinstance(text, str):
        return []
    text = text.strip()
    if not text:
        return []
    chunks = []
    i = 0
    n = len(text)
    while i < n:
        j = min(i + size, n)
        chunks.append(text[i:j])
        if j >= n:
            # Reached the end. Without this, the next start (j - overlap) is
            # still > i, so the loop appended one extra chunk duplicating the
            # last `overlap` chars of the text.
            break
        i = j - overlap if j - overlap > i else j
    return chunks

def tokenize(s: str) -> Set[str]:
    """Tokenize string into words, excluding stop words."""
    text = s if isinstance(s, str) else ""
    tokens = re.findall(r"[A-Za-z0-9_\-]+", text.lower())
    return set(t for t in tokens if t not in config.STOP_WORDS and len(t) > 1)

def load_personal_index(
    personal_dir: str,
    extensions: Tuple[str, ...] = config.DEFAULT_EXTENSIONS,
    *, excluded=(), visited=None, metadata_only=False,
) -> List[Dict[str, Any]]:
    """Load and index personal documents.

    Skips hidden and junk directories and hidden files via the shared
    ``index_walk`` policy, so the keyword index matches the vector index and a
    real vault/repo does not sweep in ``.obsidian/`` / ``.git/`` /
    ``node_modules/`` content (#5559).
    """
    files = []
    if visited is None:
        visited = set()
    excluded = set(excluded) | personal_registry_paths()
    for root, dirs, names in os.walk(personal_dir):
        key = os.path.normcase(os.path.abspath(root))
        if key in visited:
            dirs.clear()
            continue
        visited.add(key)
        prune_personal_dirs(root, dirs)
        for name in sorted(names):
            if not is_indexable_file(name):
                continue
            p = os.path.abspath(os.path.join(root, name))
            if os.path.normcase(p) in excluded or os.path.islink(p) or not os.path.isfile(p):
                continue
            if not any(name.lower().endswith(ext) for ext in extensions):
                continue
            try:
                size = os.path.getsize(p)
            except FileNotFoundError:
                continue
            row = {"name": os.path.relpath(p, personal_dir), "path": p, "size": size}
            files.append(row)
            if metadata_only:
                continue
            ext = os.path.splitext(name)[1].lower()
            if ext == ".pdf":
                text = extract_pdf_text(p)
            elif ext in MARKITDOWN_EXTS:
                text = extract_office_text(p)
            else:
                text = read_text_file(p)
            row["chunks"] = split_chunks(text)
    return files

def retrieve_personal_keyword(personal_index: List[Dict], query: str, k: int = 5) -> List[str]:
    """
    Retrieve relevant documents using keyword search.

    Args:
        personal_index: The loaded document index
        query: Search query
        k: Number of results to return

    Returns:
        List of formatted search results
    """
    q = tokenize(query)
    if not q:
        return []

    scored = []
    for f in personal_index:
        if not isinstance(f, dict):
            continue
        for idx, ch in enumerate(f.get("chunks") or []):
            score = len(q & tokenize(ch))
            if score > 0:
                scored.append((score, f.get("name", ""), idx, ch))
    scored.sort(key=lambda x: x[0], reverse=True)

    out = []
    for s, fname, idx, ch in scored[:k]:
        out.append(f"[{fname} :: chunk {idx+1}]\n{ch}")
    return out

def retrieve_personal(personal_index: List[Dict], query: str, k: int = 5,
                     rag_manager=None) -> List[str]:
    """
    Retrieve relevant personal documents using vector search first, falling back to keyword search.

    Args:
        personal_index: The loaded document index
        query: The search query
        k: Number of results to return
        rag_manager: Optional RAGManager instance for vector search

    Returns:
        List of formatted search results
    """
    if not query:
        return []

    # First try vector search if RAGManager is available
    if rag_manager:
        try:
            vector_results = rag_manager.search(query, k)
            if vector_results:
                # Format vector results
                out = []
                for result in vector_results:
                    # Extract filename from path
                    source = result["metadata"].get("source", "")
                    filename = os.path.basename(source)
                    locator = result["metadata"].get("locator")
                    tag = f"{filename} {locator}" if locator else filename

                    # Format the result
                    formatted = f"[{tag} :: vector search]\n{result['document']}"
                    out.append(formatted)
                return out
        except Exception as e:
            logger.warning(f"Vector search failed, falling back to keyword search: {e}")

    # Fall back to keyword search
    return retrieve_personal_keyword(personal_index, query, k)


def _string_list(values) -> list[str]:
    return [value for value in values or [] if isinstance(value, str)]


def _read_registry(path, *, missing=None):
    try:
        with open(path, encoding="utf-8") as file:
            values = json.load(file)
        if not isinstance(values, list) or not all(isinstance(v, str) and v for v in values):
            raise ValueError("Invalid registry")
        return values
    except (OSError, ValueError) as exc:
        if isinstance(exc, FileNotFoundError) and missing is not None:
            return list(missing)
        raise ValueError("Cannot verify indexed folders and exclusions") from exc


def _write_registries(updates):
    """Undo completed replacements on a later write error, under the registry lock."""
    saved = []
    try:
        for path, values in updates.items():
            try:
                with open(path, "rb") as file:
                    before = file.read()
            except FileNotFoundError:
                before = None
            write_json_atomic(path, values)
            saved.append((path, before))
    except Exception:
        for path, before in reversed(saved):
            try:
                if before is None:
                    os.unlink(path)
                else:
                    write_bytes_atomic(path, before)
            except OSError:
                logger.exception("Could not restore registry %s", path)
        raise


class PersonalDocsManager:
    """Manager class for personal document indexing and retrieval."""

    def __init__(self, personal_dir: str, rag_manager=None):
        self.personal_dir = personal_dir
        self.rag_manager = rag_manager
        self.index = []
        self._index_lock = threading.Lock()
        self._pending_scans = {}
        self.indexed_directories = []  # Track additional directories
        self.excluded_files: Set[str] = set()  # Files removed from RAG listing
        self.directories_file = os.path.join(personal_dir, "indexed_directories.json")
        self._excluded_file = os.path.join(personal_dir, "excluded_files.json")
        if os.path.isdir(personal_dir):
            with self._registry_lock():
                self.load_directories()
                self._load_excluded()
        self.refresh_index()

    def load_directories(self):
        """Load the list of indexed directories from persistent storage."""
        try:
            if os.path.exists(self.directories_file):
                with open(self.directories_file, 'r', encoding="utf-8") as f:
                    directories = json.load(f)
                if not isinstance(directories, list):
                    raise ValueError("indexed directories must be a list")
                self.indexed_directories = _string_list(directories)
                logger.info(f"Loaded {len(self.indexed_directories)} indexed directories")
            else:
                self.indexed_directories = []
        except Exception as e:
            logger.error(f"Error loading directories: {e}")
            self.indexed_directories = []

    def save_directories(self, *, strict=False):
        """Save the list of indexed directories to persistent storage."""
        try:
            write_json_atomic(self.directories_file, _string_list(self.indexed_directories))
        except Exception as e:
            logger.error(f"Error saving directories: {e}")
            if strict:
                raise

    def _load_excluded(self):
        """Load the set of excluded file paths from persistent storage."""
        try:
            if os.path.exists(self._excluded_file):
                with open(self._excluded_file, 'r', encoding="utf-8") as f:
                    excluded = json.load(f)
                if not isinstance(excluded, list):
                    raise ValueError("excluded files must be a list")
                self.excluded_files = set(_string_list(excluded))
            else:
                self.excluded_files = set()
        except Exception as e:
            logger.error(f"Error loading excluded files: {e}")
            self.excluded_files = set()

    def _registry_lock(self):
        # The Studio and MCP processes can each hold an older snapshot.
        # Lock only the read/modify/write, never extraction or vector calls.
        return KernelFileLock(os.path.join(self.personal_dir, ".rag-registry.lock"))

    def _read_tracking(self):
        folders = _read_registry(self.directories_file, missing=self.indexed_directories)
        excluded = set(_read_registry(self._excluded_file, missing=self.excluded_files))
        return folders, excluded

    def _owner_file(self, owner: str) -> str:
        # Keep each owner's changes separate and out of document walks.
        key = hashlib.sha256(owner.encode("utf-8")).hexdigest()
        return os.path.join(self.personal_dir, f".rag-excluded-{key}.json")

    def _owner_exclusions(self, owner: str) -> set[str]:
        return set(_read_registry(self._owner_file(owner), missing=[]))

    def files_for_owner(self, owner: str):
        excluded = {os.path.normcase(p) for p in self._owner_exclusions(owner)}
        return [row for row in self.index if os.path.normcase(os.path.abspath(row["path"])) not in excluded]

    def exclude_file(self, filepath: str, *, owner: str = None):
        """Keep legacy global exclusions and user-specific removals separate."""
        path = os.path.abspath(filepath)
        with self._registry_lock():
            if owner is not None:
                paths = self._owner_exclusions(owner)
                paths.add(path)
                write_json_atomic(self._owner_file(owner), sorted(paths))
                return
            excluded = set(_read_registry(self._excluded_file, missing=self.excluded_files))
            excluded.add(path)
            write_json_atomic(self._excluded_file, sorted(excluded))
            self.excluded_files = excluded
            with self._index_lock:
                self._pending_scans.clear()
                blocked = {os.path.normcase(p) for p in excluded}
                self.index[:] = [f for f in self.index if os.path.normcase(f["path"]) not in blocked]

    def add_directory(self, directory: str, *, index: bool = True, owner: str = None,
                      restore_exclusions: bool = True):
        """Track a folder. Only explicit re-imports restore excluded files."""
        directory = os.path.abspath(directory)
        target = os.path.normcase(directory)
        prefix = os.path.join(target, "")

        def outside(path):
            path = os.path.normcase(path)
            return path != target and not path.startswith(prefix)

        with self._registry_lock():
            folders, excluded = self._read_tracking()
            changed_elsewhere = folders != self.indexed_directories or excluded != self.excluded_files
            paths = self._owner_exclusions(owner) if restore_exclusions and owner is not None else set()
            keep = {p for p in paths if outside(p)}
            if restore_exclusions:
                excluded = {p for p in excluded if outside(p)}
            added = directory not in folders
            if added:
                folders.append(directory)
            updates = {}
            if added:
                updates[self.directories_file] = folders
            updates[self._excluded_file] = sorted(excluded)
            if keep != paths:
                updates[self._owner_file(owner)] = sorted(keep)
            _write_registries(updates)
            self.indexed_directories, self.excluded_files = folders, excluded

        if added and index and self.rag_manager:
            try:
                result = self.rag_manager.index_personal_documents(directory, owner=owner)
                logger.info(f"Indexed {result.get('indexed_count', 0)} chunks from {directory}")
            except Exception as e:
                logger.error(f"Failed to index directory {directory}: {e}")
        if changed_elsewhere or (added and restore_exclusions):
            self.refresh_index()
        else:
            # A direct upload only changes its own folder, even on first use.
            self.refresh_index(scope=directory)

    def refresh_directory(self, directory: str, *, owner: str, rag_manager):
        """Refresh only a previously registered folder, retaining user exclusions."""
        directory = os.path.abspath(directory)
        # MCP and HTTP may have loaded their registries at different times.
        # Avoid the startup loaders' empty-list fallback on a failed read.
        with self._registry_lock():
            directories = _read_registry(self.directories_file, missing=[])
            if directory not in directories:
                raise ValueError("Folder is not indexed")
            excluded = set(_read_registry(self._excluded_file))
            owner_excluded = self._owner_exclusions(owner)
            registry_changed = directories != self.indexed_directories or excluded != self.excluded_files
        if not os.path.isdir(directory):
            raise FileNotFoundError("Indexed folder unavailable")
        result = rag_manager.refresh_directory(directory, owner=owner,
                                               excluded=excluded | owner_excluded)
        # A change in another session can affect paths outside this folder.
        if registry_changed:
            previous = self.indexed_directories, self.excluded_files
            self.indexed_directories, self.excluded_files = directories, excluded
            try:
                self.refresh_index()
            except Exception:
                self.indexed_directories, self.excluded_files = previous
                raise
        else:
            self.refresh_index(scope=directory)
        return result

    def remove_directory(self, directory: str, *, index: bool = True):
        """Untrack a folder. Pass index=False after a verified, owner-scoped removal."""
        directory = os.path.abspath(directory)
        target = os.path.normcase(directory)
        if index and self.rag_manager:
            with self._registry_lock():
                folders, _ = self._read_tracking()
            if not any(os.path.normcase(p) == target for p in folders):
                return
            result = self.rag_manager.remove_directory(directory)
            if not result.get("success"):
                raise RuntimeError("Directory removal failed")
        with self._registry_lock():
            folders, excluded = self._read_tracking()
            keep = [path for path in folders if os.path.normcase(path) != target]
            if len(keep) != len(folders):
                write_json_atomic(self.directories_file, keep)
            changed = keep != self.indexed_directories or excluded != self.excluded_files
            self.indexed_directories, self.excluded_files = keep, excluded
        if changed:
            self.refresh_index()

    def rename_directory(self, old_directory: str, new_directory: str, *, path_map: Dict[str, str] = None):
        """Rewrite tracked directory and excluded-file paths after an owner rename."""
        old_directory = os.path.abspath(old_directory)
        new_directory = os.path.abspath(new_directory)
        path_map = {os.path.abspath(k): os.path.abspath(v) for k, v in (path_map or {}).items()}

        def rewrite(path: str) -> str:
            abs_path = os.path.abspath(path)
            mapped = path_map.get(abs_path)
            if mapped:
                return mapped
            if abs_path == old_directory:
                return new_directory
            if abs_path.startswith(old_directory + os.sep):
                return new_directory + abs_path[len(old_directory):]
            return abs_path

        with self._registry_lock():
            folders, excluded = self._read_tracking()
            rewritten_dirs = list(dict.fromkeys(rewrite(p) for p in folders))
            rewritten_excluded = {rewrite(p) for p in excluded}
            updates = {}
            if folders != rewritten_dirs:
                updates[self.directories_file] = rewritten_dirs
            if excluded != rewritten_excluded:
                updates[self._excluded_file] = sorted(rewritten_excluded)
            _write_registries(updates)
            changed = rewritten_dirs != self.indexed_directories or rewritten_excluded != self.excluded_files
            self.indexed_directories, self.excluded_files = rewritten_dirs, rewritten_excluded
        if changed:
            self.refresh_index()

    def rename_owner_exclusions(self, old_owner, new_owner, path_map):
        with self._registry_lock():
            paths = self._owner_exclusions(old_owner)
            if not paths or old_owner == new_owner:
                return
            merged = self._owner_exclusions(new_owner)
            # Windows accepts a different spelling of the same upload path.
            # Compare normalized keys but retain the destination's exact casing.
            mapped = {os.path.normcase(os.path.abspath(p)): dest for p, dest in path_map.items()}
            merged.update(mapped.get(os.path.normcase(os.path.abspath(p)), p) for p in paths)
            _write_registries({self._owner_file(new_owner): sorted(merged),
                               self._owner_file(old_owner): []})

    def get_indexed_directories(self):
        """Get the list of all indexed directories."""
        return self.indexed_directories.copy()

    def refresh_index(self, *, scope=None):
        """Refresh all keyword entries or only those under one registered root."""
        prefix = os.path.join(os.path.normcase(os.path.abspath(scope)), "") if scope is not None else None

        # MCP can refresh two folders in parallel. Track only in-flight
        # scans. A publication invalidates overlapping reads even when an
        # edit was undone or the folder is empty. Never lock extraction.
        for _ in range(3):
            ticket = object()
            with self._index_lock:
                self._pending_scans[ticket] = prefix
            try:
                snapshot = self._scan_index(scope, prefix)
            except BaseException:
                with self._index_lock:
                    self._pending_scans.pop(ticket, None)
                raise
            with self._index_lock:
                if ticket not in self._pending_scans:
                    continue
                for other, root in list(self._pending_scans.items()):
                    if prefix is None or root is None or prefix.startswith(root) or root.startswith(prefix):
                        del self._pending_scans[other]
                if prefix is None:
                    self.index[:] = snapshot
                else:
                    # Merge into the current list, not the pre-scan snapshot.
                    retained = []
                    position = None
                    for row in self.index:
                        if not os.path.normcase(row["path"]).startswith(prefix):
                            retained.append(row)
                        elif position is None:
                            position = len(retained)
                    if position is None:
                        position = len(retained)
                    retained[position:position] = snapshot
                    self.index[:] = retained
                return
        raise RuntimeError("The document inventory changed during refresh. Please retry.")

    def list_inventory(self, owner, query=""):
        """Read current names and sizes even when another process did the upload."""
        if not isinstance(query, str) or len(query) > 512:
            raise ValueError("Invalid inventory filter")
        words = folded_path(query).split()
        with self._registry_lock():
            folders, excluded = self._read_tracking()
            excluded.update(self._owner_exclusions(owner))
        files = self._scan_index(None, None, listing=(folders, excluded))
        if words:
            def matches(value):
                path = folded_path(value)
                return all(word in path for word in words)

            files = [row for row in files if matches(row["path"]) or matches(row["name"])]
            folders = [folder for folder in folders if matches(folder)]
        return files, folders

    def _scan_index(self, scope, prefix, *, listing=None):
        folders, blocked = listing if listing is not None else (self.indexed_directories, self.excluded_files)
        excluded = personal_registry_paths(self.personal_dir)
        excluded.update(os.path.normcase(p) for p in blocked)
        visited = set()
        snapshot = []
        for directory in (self.personal_dir, *folders):
            start = directory
            if scope is not None:
                root = os.path.join(os.path.normcase(os.path.abspath(directory)), "")
                if prefix.startswith(root):
                    # An explicitly registered hidden folder is visible from
                    # its own root, but never through an ancestor that prunes it.
                    segments = prefix[len(root):].rstrip(os.sep).split(os.sep) if prefix != root else []
                    visible = segments.copy()
                    prune_index_dirs(visible)
                    if visible != segments:
                        continue
                    start = scope
                elif not root.startswith(prefix):
                    continue
            if not os.path.isdir(start):
                logger.warning("Directory unavailable: %s", start)
                continue
            files = load_personal_index(start, excluded=excluded, visited=visited, metadata_only=listing is not None)
            for record in files:
                record["source_dir"] = directory
                if start != directory:
                    record["name"] = os.path.relpath(record["path"], directory)
                if directory != self.personal_dir:
                    record["name"] = f"{os.path.basename(directory)}/{record['name']}"
                snapshot.append(record)
        return snapshot

    def retrieve(self, query: str, k: int = 5) -> List[str]:
        """Retrieve relevant documents for a query."""
        return retrieve_personal(self.index, query, k, self.rag_manager)

    def get_file_list(self) -> List[Dict[str, Any]]:
        """Get list of indexed files with metadata."""
        return [{"name": f["name"], "size": f["size"]} for f in self.index]

    def get_stats(self) -> Dict[str, Any]:
        """Get statistics about indexed documents."""
        total_docs = len(self.index)
        total_chunks = sum(len(doc.get('chunks', [])) for doc in self.index)
        total_size = sum(doc.get('size', 0) for doc in self.index)
        
        extensions = {}
        for doc in self.index:
            ext = os.path.splitext(doc['path'])[1]
            extensions[ext] = extensions.get(ext, 0) + 1
        
        return {
            'total_documents': total_docs,
            'total_chunks': total_chunks,
            'total_size_bytes': total_size,
            'total_size_mb': round(total_size / (1024 * 1024), 2),
            'file_types': extensions,
            'directories_count': len(self.indexed_directories) + 1,
            'base_directory': self.personal_dir,
            'additional_directories': self.indexed_directories
        }
        
    def index_all_directories(self):
        """Re-index all tracked directories in the RAG system."""
        if not self.rag_manager:
            logger.warning("No RAG manager available for indexing")
            return
        
        success_count = 0
        failure_count = 0
        
        # Index the base personal directory
        try:
            result = self.rag_manager.index_personal_documents(self.personal_dir)
            if result.get('success'):
                success_count += 1
                logger.info(f"Indexed base directory: {self.personal_dir}")
        except Exception as e:
            failure_count += 1
            logger.error(f"Failed to index base directory {self.personal_dir}: {e}")
        
        # Index additional directories
        for directory in self.indexed_directories:
            if not os.path.exists(directory):
                logger.warning(f"Skipping non-existent directory: {directory}")
                failure_count += 1
                continue
            
            try:
                result = self.rag_manager.index_personal_documents(directory)
                if result.get('success'):
                    success_count += 1
                    logger.info(f"Indexed directory: {directory}")
                else:
                    failure_count += 1
                    logger.error(f"Failed to index directory {directory}: {result.get('message')}")
            except Exception as e:
                failure_count += 1
                logger.error(f"Failed to index directory {directory}: {e}")
        
        logger.info(f"Indexing complete: {success_count} succeeded, {failure_count} failed")
        return {"success": success_count, "failed": failure_count}
