"""Fixed image inputs of an exam, kept by content hash so a revision never changes under an attempt."""
import base64
import binascii
from hashlib import sha256
from pathlib import Path

MAX_BYTES = 8_000_000
FORMATS = (
    (b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"), (b"GIF89a", "image/gif"),
)


class BadImage(ValueError):
    pass


def mime_of(data):
    for prefix, mime in FORMATS:
        if data.startswith(prefix):
            return mime
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    raise BadImage("The image must be a PNG, JPEG, GIF or WebP file")


def _read(source, directory):
    if source["sha256"]:
        return load(directory, source["sha256"])[0]
    if source["data_base64"]:
        try:
            return base64.b64decode(source["data_base64"], validate=True)
        except (binascii.Error, ValueError) as exc:
            raise BadImage("The image data is not valid base64") from exc
    path = Path(source["path"])
    try:
        if path.stat().st_size > MAX_BYTES:
            raise BadImage("The image is larger than 8 MB")
        return path.read_bytes()
    except OSError as exc:
        raise BadImage("The image file cannot be read") from exc


def ingest(source, directory):
    """Validate one image source, keep its bytes under their hash and return the record stored in the exam."""
    data = _read(source, directory)
    if len(data) > MAX_BYTES:
        raise BadImage("The image is larger than 8 MB")
    mime = mime_of(data)
    digest = sha256(data).hexdigest()
    target = Path(directory) / digest
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(digest + ".partial")
        partial.write_bytes(data)
        partial.replace(target)
    return {"sha256": digest, "mime": mime, "bytes": len(data)}


def load(directory, digest):
    """The stored bytes and their type, refusing a file that no longer matches its hash."""
    try:
        data = (Path(directory) / digest).read_bytes()
    except OSError as exc:
        raise BadImage("The exam image is no longer in storage") from exc
    if sha256(data).hexdigest() != digest:
        raise BadImage("The stored exam image no longer matches its fingerprint")
    return data, mime_of(data)


def data_url(directory, record):
    data, mime = load(directory, record["sha256"])
    return f"data:{mime};base64," + base64.b64encode(data).decode()
