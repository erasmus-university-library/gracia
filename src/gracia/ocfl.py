"""File and metadata storage: OCFL 1.1 objects, each kept in one append-only tar file.

Layout: `<storage_dir>/<repository>/` is an OCFL storage root (the `0=ocfl_1.1` file and
`ocfl_layout.json` that tells the layout below). A record `rec:person:234` is the object

    <root>/rec/person/234/rec%3Aperson%3A234/ocfl.tar

(`<ns>/<type>/<id % 1000:03d>/<percent-encoded uri>`, the number only keeps the
directories small). No community layout extension has a tar file as the object, so the
layout is our own.

* A version (`v1`, `v2`, ...) is appended to the tar file with `tarfile`. The
  earlier `inventory.json` and its sidecar stay in the stream; the last one wins, and
  extracting the tar gives a valid OCFL object directory. Before an append, a torn write
  (an interrupted worker) is cut off. There is one writer (the change events worker);
  the readers take no lock.
* `ocfl-ranges.tsv` beside the tar is the index of the files of the head version:
  `logical_path<TAB>offset<TAB>length<TAB>sha512`, sorted by path. A file is read by
  seeking in the tar, without opening it as an archive. It is replaced atomically, and
  `rebuild_ranges` makes it again from the tar.
* The sha512 of a file is made once and used for the manifest, the sidecar, the ranges,
  and the check of the bytes when they are streamed (`prepare_asset_stream`).
"""

import hashlib
import io
import json
import os
import shutil
import tarfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO
from urllib.parse import quote

OCFL_SPEC_VERSION = "1.1"
ROOT_NAMASTE_NAME = f"0=ocfl_{OCFL_SPEC_VERSION}"
ROOT_NAMASTE_BYTES = f"ocfl_{OCFL_SPEC_VERSION}\n".encode()
OBJECT_NAMASTE_NAME = f"0=ocfl_object_{OCFL_SPEC_VERSION}"
OBJECT_NAMASTE_BYTES = f"ocfl_object_{OCFL_SPEC_VERSION}\n".encode()
INVENTORY_TYPE = f"https://ocfl.io/{OCFL_SPEC_VERSION}/spec/#inventory"
LAYOUT_EXTENSION = "local-prefix-mod1000-tar-layout"

TAR_FILENAME = "ocfl.tar"
RANGES_FILENAME = "ocfl-ranges.tsv"
# rows of the ranges file that are not files: where the last `inventory.json` is
# (offset, length, sha512), and where the committed part of the tar ends (offset)
INVENTORY_KEY = "__inventory__"
END_KEY = "__end__"
TAR_BLOCK_SIZE = 512
CHUNK_SIZE = 65536

# the file that holds the metadata of a record (its compound graph, as N-Triples)
METADATA_PATH = "metadata.nt"


class FixityMismatchError(RuntimeError):
    """Streamed bytes do not have the expected SHA-512."""


class AssetNotFoundError(FileNotFoundError):
    """A logical path is not in the ranges of the object."""


@dataclass(frozen=True)
class RangeEntry:
    logical_path: str
    offset: int
    length: int
    sha512: str


@dataclass(frozen=True)
class IncomingFile:
    """A file for a new version: from a path or from bytes."""

    logical_path: str
    source_path: Path | None = None
    content_bytes: bytes | None = None

    def open_stream(self) -> BinaryIO:
        if self.source_path is not None:
            return open(self.source_path, "rb")
        if self.content_bytes is not None:
            return io.BytesIO(self.content_bytes)
        raise ValueError(f"{self.logical_path}: no source_path and no content_bytes")


@dataclass
class VersionMetadata:
    message: str = "Change of the repository"
    user_name: str = "Gracia"
    user_address: str = "https://gracia.pub/"
    created: str = field(
        default_factory=lambda: datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    )


def sha512_and_size(incoming: IncomingFile) -> tuple[str, int]:
    hasher = hashlib.sha512()
    size = 0
    with incoming.open_stream() as stream:
        chunk = stream.read(CHUNK_SIZE)
        while chunk:
            hasher.update(chunk)
            size += len(chunk)
            chunk = stream.read(CHUNK_SIZE)
    return hasher.hexdigest(), size


def next_version_name(head: str) -> str:
    if not head.startswith("v") or not head[1:].isdigit():
        raise ValueError(f"invalid OCFL head version: {head!r}")
    return f"v{int(head[1:]) + 1}"


class NoCommittedVersion(ValueError):
    """The tar has no version that was written whole."""


def read_latest_inventory(
    tar_file: Path,
) -> tuple[dict, dict[str, tuple[int, int]], str, int]:
    """The last version that was written whole, found by reading every header of the
    tar (the ranges file, `load_head`, is the way not to): its inventory, where each
    file is ({name: (offset, size)}), the sha512 of the inventory, and where the
    version ends. A version is whole when its root `inventory.json` is followed by the
    complete `inventory.json.sha512`, the last member of a commit. What follows it (the
    end marker of the tar, a torn write after a crash) is not part of the object."""
    size = tar_file.stat().st_size
    offsets: dict[str, tuple[int, int]] = {}
    inventory_member = None
    committed = None
    end = 0
    with tarfile.open(tar_file, mode="r:") as tf:
        try:
            for member in tf:
                if not member.isfile():
                    continue
                offsets[member.name] = (member.offset_data, member.size)
                if member.name == "inventory.json":
                    inventory_member = member
                elif member.name == "inventory.json.sha512" and inventory_member:
                    padded = -(-member.size // TAR_BLOCK_SIZE) * TAR_BLOCK_SIZE
                    if member.offset_data + padded <= size:  # not cut short
                        committed = inventory_member
                        end = member.offset_data + padded
        except tarfile.ReadError:  # garbage after the last whole member
            pass
        if committed is None:
            raise NoCommittedVersion(f"no committed version in {tar_file}")
        stream = tf.extractfile(committed)
        if stream is None:
            raise NoCommittedVersion(f"no committed version in {tar_file}")
        data = stream.read()
    inventory = json.loads(data.decode())
    return inventory, offsets, hashlib.sha512(data).hexdigest(), end


def digest_offsets(
    inventory: dict, offsets: dict[str, tuple[int, int]]
) -> dict[str, tuple[int, int]]:
    """Where the bytes of each file of the manifest are: {sha512: (offset, length)}."""
    found = {}
    for digest, physical_paths in inventory["manifest"].items():
        if physical_paths[0] in offsets:
            found[digest] = offsets[physical_paths[0]]
    return found


def build_range_entries(
    inventory: dict, by_digest: dict[str, tuple[int, int]]
) -> list[RangeEntry]:
    state = inventory["versions"][inventory["head"]]["state"]
    entries = []
    for sha512, logical_paths in state.items():
        offset, length = by_digest[sha512]
        for logical_path in logical_paths:
            entries.append(RangeEntry(logical_path, offset, length, sha512))
    return entries


def write_ranges(
    ranges_file: Path,
    entries: list[RangeEntry],
    inventory_row: tuple[int, int, str],
    end: int,
) -> None:
    """Replaces the ranges file atomically. It is not synced: it is made again from
    the tar (`OcflTarStore.rebuild_ranges`), which is synced."""
    rows = list(entries)
    rows.append(RangeEntry(INVENTORY_KEY, *inventory_row))
    rows.append(RangeEntry(END_KEY, end, 0, "-"))
    tmp = ranges_file.with_name(ranges_file.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as out:
        for entry in sorted(rows, key=lambda e: e.logical_path):
            out.write(
                f"{entry.logical_path}\t{entry.offset}\t{entry.length}\t{entry.sha512}\n"
            )
    os.replace(tmp, ranges_file)


def load_head(tar_file: Path, ranges_file: Path):
    """What the next version needs, without a scan of the tar: the inventory, where the
    files of the head are ({sha512: (offset, length)}) and where the committed stream
    ends. None when the ranges can not be trusted (missing, or not of this tar)."""
    if not ranges_file.exists():
        return None
    inventory_row = None
    end = None
    by_digest: dict[str, tuple[int, int]] = {}
    for line in ranges_file.read_text(encoding="utf-8").splitlines():
        path, offset, length, digest = line.split("\t")
        if path == INVENTORY_KEY:
            inventory_row = (int(offset), int(length), digest)
        elif path == END_KEY:
            end = int(offset)
        else:
            by_digest[digest] = (int(offset), int(length))
    if inventory_row is None or end is None or tar_file.stat().st_size < end:
        return None
    offset, length, digest = inventory_row
    with open(tar_file, "rb") as f:
        f.seek(offset)
        data = f.read(length)
    if hashlib.sha512(data).hexdigest() != digest:
        return None
    return json.loads(data.decode()), by_digest, end


def add_member(tf: tarfile.TarFile, name: str, stream: BinaryIO, size: int) -> int:
    """Appends a file; returns the offset of its data in the tar."""
    info = tarfile.TarInfo(name=name)
    info.size = size
    tf.addfile(info, stream)
    padded = -(-size // TAR_BLOCK_SIZE) * TAR_BLOCK_SIZE
    return tf.offset - padded


class OcflTarStore:
    """The OCFL storage root of one repository."""

    def __init__(self, root: Path | str, sync_each: bool = True) -> None:
        """With `sync_each` every commit syncs its tar file. A caller that commits a
        batch (the worker) says False and calls `sync_storage` once when it is done."""
        self.root = Path(root)
        self.sync_each = sync_each
        self._ready = False  # the files of the root are there

    def initialize(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        namaste = self.root / ROOT_NAMASTE_NAME
        if not namaste.exists():
            namaste.write_bytes(ROOT_NAMASTE_BYTES)
        layout = self.root / "ocfl_layout.json"
        if not layout.exists():
            doc = {
                "extension": LAYOUT_EXTENSION,
                "description": (
                    "Maps <ns>:<type>:<id> to <ns>/<type>/<id % 1000:03d>/"
                    f"<percent-encoded uri>/ with an OCFL 1.1 object in a tar file "
                    f"({TAR_FILENAME}) and a sorted byte-range index "
                    f"({RANGES_FILENAME})."
                ),
            }
            layout.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
        self._ready = True

    def object_dir(self, uri: str) -> Path:
        parts = uri.split(":", 2)
        if len(parts) != 3:
            raise ValueError(f"expected '<ns>:<type>:<id>', got {uri!r}")
        ns, entity_type, raw_id = parts
        if raw_id.isdigit():
            bucket = int(raw_id) % 1000
        else:
            digest = hashlib.sha256(raw_id.encode()).digest()
            bucket = int.from_bytes(digest[:4], "big") % 1000
        return self.root / ns / entity_type / f"{bucket:03d}" / quote(uri, safe="")

    def tar_path(self, uri: str) -> Path:
        return self.object_dir(uri) / TAR_FILENAME

    def ranges_path(self, uri: str) -> Path:
        return self.object_dir(uri) / RANGES_FILENAME

    def commit_version(
        self,
        uri: str,
        upsert: list[IncomingFile],
        delete: list[str] | None = None,
        metadata: VersionMetadata | None = None,
        replace_all: bool = False,
    ) -> dict:
        """Makes the object or adds the next version to it: the files of the version are
        those of the one before, with `upsert` added or replaced and `delete` removed
        (or `upsert` only, with `replace_all`). A file that is in the manifest already
        is not written again. Returns the new inventory."""
        version = metadata or VersionMetadata()
        deleted = set(delete or [])
        obj_dir = self.object_dir(uri)
        obj_dir.mkdir(parents=True, exist_ok=True)
        tar_file = obj_dir / TAR_FILENAME
        ranges_file = obj_dir / RANGES_FILENAME

        # the committed version, if there is one: the ranges say where it is and where
        # it ends (they are the commit); without ranges that can be trusted the tar
        # is scanned. What follows the commit (the end marker of the tar, a torn write,
        # a version that was not committed) is cut off.
        head = None
        by_digest: dict[str, tuple[int, int]] = {}  # where the bytes of a file are
        if tar_file.exists():
            head = load_head(tar_file, ranges_file)
            if head is None:
                try:
                    inventory, offsets, _, end = read_latest_inventory(tar_file)
                    head = (inventory, digest_offsets(inventory, offsets), end)
                except NoCommittedVersion:
                    head = None  # a tar that was never whole: it is made again
            if head is not None:
                os.truncate(tar_file, head[2])
        is_new = head is None

        state_by_path: dict[str, str] = {}
        if head is None:
            inventory = {
                "id": uri,
                "type": INVENTORY_TYPE,
                "digestAlgorithm": "sha512",
                "head": "v1",
                "contentDirectory": "content",
                "manifest": {},
                "versions": {},
            }
            new_version = "v1"
        else:
            inventory, by_digest, _ = head
            previous = inventory["head"]
            new_version = next_version_name(previous)
            inventory["head"] = new_version
            if not replace_all:
                previous_state = inventory["versions"][previous]["state"]
                for digest, logical_paths in previous_state.items():
                    for logical_path in logical_paths:
                        if logical_path not in deleted:
                            state_by_path[logical_path] = digest

        writes: list[tuple[str, str, int, IncomingFile]] = []  # digest, path, size
        for incoming in upsert:
            logical_path = incoming.logical_path.lstrip("/")
            if logical_path in (INVENTORY_KEY, END_KEY):
                raise ValueError(f"{logical_path!r} is not a name for a file")
            digest, size = sha512_and_size(incoming)
            state_by_path[logical_path] = digest
            if digest not in inventory["manifest"]:
                physical_path = f"{new_version}/content/{logical_path}"
                inventory["manifest"][digest] = [physical_path]
                writes.append((digest, physical_path, size, incoming))

        state: dict[str, list[str]] = {}
        for logical_path, digest in sorted(state_by_path.items()):
            state.setdefault(digest, []).append(logical_path)
        inventory["versions"][new_version] = {
            "created": version.created,
            "message": version.message,
            "user": {"name": version.user_name, "address": version.user_address},
            "state": state,
        }

        inventory_bytes = (json.dumps(inventory, indent=2) + "\n").encode()
        inv_digest = hashlib.sha512(inventory_bytes).hexdigest()
        sidecar_bytes = f"{inv_digest}  inventory.json\n".encode()

        # the digests of the new head that no range says where they are (a file that an
        # earlier version has, and the head did not): found by a scan of the tar
        written = {digest for digest, _, _, _ in writes}
        missing = [d for d in state if d not in by_digest and d not in written]
        if missing:
            scanned, scanned_offsets, _, _ = read_latest_inventory(tar_file)
            by_digest.update(digest_offsets(scanned, scanned_offsets))

        # `tarfile` mode `a` fails on a tar that ends right after its last member, so
        # the file is opened by hand and the stream is continued at its end
        with open(tar_file, "wb" if is_new else "r+b") as raw:
            with tarfile.open(fileobj=raw, mode="w:", format=tarfile.PAX_FORMAT) as tf:
                if not is_new:
                    raw.seek(0, os.SEEK_END)
                    tf.offset = raw.tell()
                if is_new:
                    add_member(
                        tf,
                        OBJECT_NAMASTE_NAME,
                        io.BytesIO(OBJECT_NAMASTE_BYTES),
                        len(OBJECT_NAMASTE_BYTES),
                    )
                for digest, physical_path, size, incoming in writes:
                    with incoming.open_stream() as stream:
                        offset = add_member(tf, physical_path, stream, size)
                    by_digest[digest] = (offset, size)
                # the copy in the version directory (also what makes the directory of
                # a version that has no new files), then the one in the object root
                for prefix in (f"{new_version}/", ""):
                    inventory_offset = add_member(
                        tf,
                        f"{prefix}inventory.json",
                        io.BytesIO(inventory_bytes),
                        len(inventory_bytes),
                    )
                    add_member(
                        tf,
                        f"{prefix}inventory.json.sha512",
                        io.BytesIO(sidecar_bytes),
                        len(sidecar_bytes),
                    )
                end = tf.offset  # what follows is the end marker of the tar
            if self.sync_each:  # else the caller syncs a batch (`sync_storage`)
                raw.flush()
                os.fsync(raw.fileno())

        write_ranges(
            ranges_file,
            build_range_entries(inventory, by_digest),
            (inventory_offset, len(inventory_bytes), inv_digest),
            end,
        )
        return inventory

    def rebuild_ranges(self, uri: str) -> list[RangeEntry]:
        """Makes the ranges again from the tar (the tar is what counts)."""
        tar_file = self.tar_path(uri)
        inventory, offsets, inv_digest, end = read_latest_inventory(tar_file)
        os.truncate(tar_file, end)
        entries = build_range_entries(inventory, digest_offsets(inventory, offsets))
        inventory_offset, inventory_length = offsets["inventory.json"]
        write_ranges(
            self.ranges_path(uri),
            entries,
            (inventory_offset, inventory_length, inv_digest),
            end,
        )
        return entries

    def lookup_range(self, uri: str, logical_path: str) -> RangeEntry:
        clean = logical_path.lstrip("/")
        ranges_file = self.ranges_path(uri)
        if not ranges_file.exists():
            raise AssetNotFoundError(f"no ranges: {ranges_file}")
        prefix = f"{clean}\t"
        for line in ranges_file.read_text(encoding="utf-8").splitlines():
            if line.startswith(prefix):
                _, offset, length, sha512 = line.split("\t")
                return RangeEntry(clean, int(offset), int(length), sha512)
            if line.split("\t", 1)[0] > clean:  # sorted: it is not further on
                break
        raise AssetNotFoundError(f"{clean!r} is not in {ranges_file}")

    def prepare_asset_stream(
        self, uri: str, logical_path: str
    ) -> tuple[RangeEntry, Iterator[bytes]]:
        """The entry of a file and a generator of its bytes, which raises
        `FixityMismatchError` at the end if the bytes are not what the entry says."""
        tar_file = self.tar_path(uri)
        entry = self.lookup_range(uri, logical_path)

        def chunks() -> Iterator[bytes]:
            hasher = hashlib.sha512()
            remaining = entry.length
            with open(tar_file, "rb") as f:
                f.seek(entry.offset)
                while remaining > 0:
                    chunk = f.read(min(CHUNK_SIZE, remaining))
                    if not chunk:
                        raise FixityMismatchError(
                            f"{tar_file}: unexpected end at offset {entry.offset}"
                        )
                    hasher.update(chunk)
                    remaining -= len(chunk)
                    yield chunk
            if hasher.hexdigest() != entry.sha512:
                raise FixityMismatchError(
                    f"{uri}/{entry.logical_path}: expected {entry.sha512}, "
                    f"got {hasher.hexdigest()}"
                )

        return entry, chunks()

    # ---- the metadata of a record: what the worker keeps
    # -------------------------------------------------------------------------

    def current_sha512(self, uri: str, logical_path: str) -> str | None:
        try:
            return self.lookup_range(uri, logical_path).sha512
        except AssetNotFoundError:
            return None

    def write_metadata(self, uri: str, data: bytes, message: str | None = None) -> bool:
        """Keeps `data` as the metadata of the record; False (and no new version) when
        it is that already."""
        return self.write_record(uri, data, message)

    def write_record(
        self,
        uri: str,
        data: bytes,
        message: str | None = None,
        files: list[IncomingFile] | None = None,
    ) -> bool:
        """Keeps `data` as the metadata of the record and `files` with it, as one new
        version; False (and no new version) when the metadata is that already and there
        are no files."""
        digest = hashlib.sha512(data).hexdigest()
        upsert = list(files or [])
        if self.current_sha512(uri, METADATA_PATH) != digest:
            upsert.append(IncomingFile(METADATA_PATH, content_bytes=data))
        if not upsert:
            return False
        if not self._ready:
            self.initialize()
        version = None
        if message:
            version = VersionMetadata(message=message)
        self.commit_version(uri, upsert, metadata=version)
        return True

    def delete_metadata(self, uri: str, message: str | None = None) -> bool:
        """Takes the metadata out of the head of the record (the versions before keep
        it); False when it is not there."""
        if self.current_sha512(uri, METADATA_PATH) is None:
            return False
        version = VersionMetadata(message=message) if message else None
        self.commit_version(uri, [], delete=[METADATA_PATH], metadata=version)
        return True


def sync_storage() -> None:
    """Syncs everything that was written (all file systems: one call for a batch)."""
    os.sync()


def repository_root(storage_dir: Path | str, repo: str) -> Path:
    return Path(storage_dir) / repo


def remove_repository(storage_dir: Path | str, repo: str) -> bool:
    """Removes everything of a repository from the storage; False if there was none."""
    root = repository_root(storage_dir, repo)
    if not root.is_dir():
        return False
    shutil.rmtree(root)
    return True
