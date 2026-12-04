"""The tus protocol (https://tus.io/protocols/resumable-upload): what is not HTTP.

Version 1.0.0 with the extensions `creation`, `termination` and `checksum` (SHA-512
only). Not `concatenation`, nor `creation-defer-length` or `expiration`. The views are
those of `gracia.files.FileView`.

An upload is a directory, `<uploads_dir>/<uuid>/`, with `upload.json` (what is known of
it) and the bytes received so far, in a file that has the percent-encoded name of the
file. The offset of an upload is the size of that file, so what was written is what
counts, whatever happened to the requests that wrote it. When the last byte is there the
file is hard-linked into the staging directory under its SHA-512, the bytes are not
kept in the directory of the upload, and `upload.json` says it is complete and what the
hash is.

The SHA-512 of the file is made of the chunks as they come. The hasher of an upload that
is not whole lives in this process (`Hashers`) until the next PATCH; where it is not (a
restart, another process, a request that failed) the part that is there is hashed again,
which only happens then.
"""

import base64
import binascii
import hashlib
import json
import os
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

from gracia.utils import config as gracia_config

VERSION = "1.0.0"
EXTENSIONS = "creation,termination,checksum"
CHECKSUM_ALGORITHMS = "sha512"
OFFSET_CONTENT_TYPE = "application/offset+octet-stream"
CHECKSUM_MISMATCH = "460 Checksum Mismatch"
INFO_NAME = "upload.json"
READ_SIZE = 1024 * 1024
HASHERS_KEPT = 256  # the most hashers of unfinished uploads that are kept


def parse_metadata(text: str) -> dict[str, str]:
    """`Upload-Metadata`: pairs of a key and a value in Base64, which is left out when
    there is none, separated by commas. ValueError for what is not that."""
    found: dict[str, str] = {}
    for pair in text.split(","):
        pair = pair.strip()
        if not pair:
            continue
        key, _, value = pair.partition(" ")
        if not key or key in found:
            raise ValueError(f"the metadata key {key!r} is empty or given twice")
        decoded = ""
        if value.strip():
            try:
                decoded = base64.b64decode(value.strip(), validate=True).decode("utf-8")
            except (binascii.Error, UnicodeDecodeError):
                raise ValueError(
                    f"the value of {key!r} is not Base64 of UTF-8"
                ) from None
        found[key] = decoded
    return found


def parse_checksum(text: str) -> bytes:
    """`Upload-Checksum`: the algorithm and the digest in Base64; the digest, when the
    algorithm is one of ours. ValueError for what is not that."""
    algorithm, _, value = text.strip().partition(" ")
    if algorithm.lower() != CHECKSUM_ALGORITHMS:
        raise ValueError(f"the checksum algorithm {algorithm!r} is not supported")
    try:
        return base64.b64decode(value.strip(), validate=True)
    except binascii.Error:
        raise ValueError("the checksum is not Base64") from None


class Hashers:
    """The SHA-512 hashers of the uploads that are not whole, by the id of the upload:
    the one that has hashed what is in the file, to go on with the next chunk."""

    def __init__(self, limit: int = HASHERS_KEPT):
        self.limit = limit
        self._lock = threading.Lock()
        self._items: OrderedDict[str, tuple] = OrderedDict()

    def take(self, key: str, path: Path, offset: int):
        """The hasher of the upload for the chunk that goes on at `offset`: the one that
        was kept if it has hashed that much, else a new one that hashes the file to
        there (the file is the truth). It is not kept until `keep` says so."""
        with self._lock:
            entry = self._items.pop(key, None)
        if entry is not None and entry[1] == offset:
            return entry[0]
        hasher = hashlib.sha512()
        remaining = offset
        if remaining:
            with open(path, "rb") as stream:
                while remaining > 0:
                    chunk = stream.read(min(READ_SIZE, remaining))
                    if not chunk:
                        raise OSError(f"{path}: it is shorter than {offset}")
                    hasher.update(chunk)
                    remaining -= len(chunk)
        return hasher

    def keep(self, key: str, hasher, length: int) -> None:
        with self._lock:
            self._items[key] = (hasher, length)
            self._items.move_to_end(key)
            while len(self._items) > self.limit:
                self._items.popitem(last=False)

    def drop(self, key: str) -> None:
        with self._lock:
            self._items.pop(key, None)


class Locks:
    """One request at a time for an upload: another PATCH of it is refused (423)."""

    def __init__(self):
        self._guard = threading.Lock()
        self._held: set[str] = set()

    def acquire(self, key: str) -> bool:
        with self._guard:
            if key in self._held:
                return False
            self._held.add(key)
            return True

    def release(self, key: str) -> None:
        with self._guard:
            self._held.discard(key)


HASHERS = Hashers()
LOCKS = Locks()


class UploadDir:
    """The directory of an upload, and what it says."""

    def __init__(self, path: Path):
        self.path = path

    @property
    def id(self) -> str:
        return self.path.name

    @property
    def info_path(self) -> Path:
        return self.path / INFO_NAME

    def exists(self) -> bool:
        return self.info_path.is_file()

    def info(self) -> dict:
        return json.loads(self.info_path.read_text(encoding="utf-8"))

    def write(self, info: dict) -> None:
        temporary = self.path / (INFO_NAME + ".tmp")
        temporary.write_text(json.dumps(info), encoding="utf-8")
        os.replace(temporary, self.info_path)

    def data(self, info: dict) -> Path:
        return self.path / info["file"]

    def offset(self, info: dict) -> int:
        """How much of the file is there: all of it when the upload is complete."""
        if info["complete"]:
            return info["length"]
        data = self.data(info)
        if not data.exists():
            return 0
        return data.stat().st_size


@dataclass(frozen=True)
class Limits:
    """What the settings say an upload may be: `gracia.max_upload_size` (all the chunks
    together), `gracia.tus.min_chunk_size` and `gracia.tus.max_chunk_size` (a chunk,
    that
    is the body of one request: the last chunk of an upload may be less than the least).
    A client is told to send chunks of the most."""

    max_upload: int
    min_chunk: int
    max_chunk: int


def limits(settings) -> Limits:
    """The limits of the settings, with the defaults of `gracia.utils.config`.
    ValueError
    for a setting that is not a size, and for sizes that do not go together: the least
    chunk is more than the most, or the most is more than the web server takes."""
    found = {}
    for key, name, default in (
        ("gracia.max_upload_size", "max_upload", gracia_config.MAX_UPLOAD_SIZE),
        ("gracia.tus.min_chunk_size", "min_chunk", gracia_config.TUS_MIN_CHUNK_SIZE),
        ("gracia.tus.max_chunk_size", "max_chunk", gracia_config.TUS_MAX_CHUNK_SIZE),
    ):
        try:
            found[name] = gracia_config.parse_size(settings.get(key) or default)
        except ValueError as err:
            raise ValueError(f"{key}: {err}") from None
    if found["min_chunk"] > found["max_chunk"]:
        raise ValueError(
            "gracia.tus.min_chunk_size is more than gracia.tus.max_chunk_size"
        )
    body = gracia_config.parse_size(
        settings.get("gracia.max_request_body_size")
        or gracia_config.MAX_REQUEST_BODY_SIZE
    )
    if found["max_chunk"] > body:
        raise ValueError(
            "gracia.tus.max_chunk_size is more than gracia.max_request_body_size: "
            "the web server would not take a chunk"
        )
    return Limits(**found)
