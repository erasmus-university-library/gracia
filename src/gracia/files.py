"""The files of a record: how they are received and where they wait for the tar.

A record has `files` below it (`FilesContainer`) and a file of the record is below that
(`File`): `/<repository>/<type>/<record>/files/<name>`.

* A POST to the files of a record adds a file to it at once, a PUT to a file replaces
  its content (up to `gracia.max_request_body_size`). The body is the file: it is read
  from `wsgi.input` in chunks, never as `request.body` or `request.POST`, so a file is
  never in memory. The name of a new file is the `filename` of the Content-Disposition
  header, its format the Content-Type.
* The chunks are written to `<uploads_dir>/<uuid>/<name, percent-encoded>` while the
  SHA-512 is made of them. When the file is whole, `<staging_dir>/<sha512 hex>/` gets a
  hard link to it, and the directory of the upload is removed: the bytes are in the
  staging directory, which is where the change events worker looks for a file that the
  tar of the record does not have yet (`ChangeEventsWorker.preserve_records`).
* The record gets (or changes) a `gracia:hasFile` blank node, which is saved as any
  change of a record is.
* A file that is too big for one request, or that goes into a form, is uploaded with
  tus (`gracia.tus`) to `uploads` of the repository (`UploadsContainer`), and only
  there: an upload (POST with a `Tus-Resumable` header) is a node below it (`Upload`)
  that is asked how far it is (HEAD), given the next chunk (PATCH) and ended (DELETE),
  and tells what the file is (GET) when it is complete. Nothing there touches a record.
  The hash of a file in the form of a record is a field to upload with
  (`predicates.gracia_file_hash`), and the record finds the bytes in the staging
  directory by the hash when the form is saved.
"""

import contextlib
import datetime
import hashlib
import json
import os
import shutil
import unicodedata
import uuid
from dataclasses import dataclass
from email.message import Message
from email.utils import format_datetime
from pathlib import Path, PurePosixPath
from urllib.parse import quote, unquote

import pyoxigraph as ox
from pyramid.authorization import Allow, Authenticated, Deny, Everyone
from pyramid.httpexceptions import (
    HTTPBadRequest,
    HTTPConflict,
    HTTPException,
    HTTPForbidden,
    HTTPLocked,
    HTTPNotFound,
    HTTPPreconditionFailed,
    HTTPRequestEntityTooLarge,
    HTTPUnsupportedMediaType,
)
from pyramid.response import FileIter, FileResponse, Response
from pyramid.security import NO_PERMISSION_REQUIRED
from pyramid.view import view_config
from zope.interface import implementer

from gracia import tus, uri
from gracia.interfaces import (
    IFile,
    IFilesContainer,
    IUpload,
    IUploads,
    Node,
    traversable,
)
from gracia.ocfl import AssetNotFoundError, OcflTarStore, repository_root
from gracia.store import DuplicateValue
from gracia.utils import config as gracia_config

LDP = "http://www.w3.org/ns/ldp#"
UPLOAD_PERMISSIONS = ("edit", "add")  # either lets a person upload (tus)
DEFAULT_UPLOADS_DIR = "data/tmp/uploads"
DEFAULT_STAGING_DIR = "data/tmp/staging"
CHUNK_SIZE = 1024 * 1024
MAX_NAME_BYTES = 255  # what a file system allows of the percent-encoded name
DIGEST_PREFIX = "sha512:"
DEFAULT_FORMAT = "application/octet-stream"
BLOCK_SIZE = 64 * 1024  # what a download reads at a time
# the headers of a request that is not a plain GET of the whole file: it may be answered
# with a part of it, or with nothing
CONDITIONAL_HEADERS = (
    "Range",
    "If-Range",
    "If-None-Match",
    "If-Match",
    "If-Modified-Since",
    "If-Unmodified-Since",
)

# Who may view a file, by its state (`gracia:state`). A file with no state, or a state
# that is not here, is Private. The groups are those of `security.UsersPolicy`.
DEFAULT_STATE = "Private"
EDITORS_ONLY = [(Allow, "group:editor", "view"), (Allow, "group:admin", "view")]
FILE_ACLS = {
    "Public": [(Allow, Everyone, "view")],
    "Restricted": [(Allow, Authenticated, "view")],
    "Embargoed": [(Allow, Authenticated, "view")],
    "Private": EDITORS_ONLY,
    "Expired": EDITORS_ONLY,
}
# what ends the search for who may view: the record and the repository say that everyone
# may view, which is not for a file (what else is asked of a file, like edit, goes on to
# them)
NOT_FURTHER = (Deny, Everyone, "view")


# the characters a name cannot have: controls, format characters (zero width spaces and
# joiners, the byte order mark, the marks that turn the text round), surrogates, private
# use, what is not assigned (the noncharacters) and the line and paragraph separators:
# among them everything that XML does not allow
FORBIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})
CONTAINER_NAME = "files"
# the uri of a file as it is stored: `file:files/<name>`, the name percent-encoded. It
# is the address of the file below the source uri of its record, `<source>files/<name>`,
# and says nothing of the record, so it is the same when the record is exported and
# imported as another
FILE_URI_PREFIX = f"file:{CONTAINER_NAME}/"
XSD_INTEGER = "http://www.w3.org/2001/XMLSchema#integer"


def encoded_name(name: str) -> str:
    """The name of a file on disk, in the uploads and in the staging directory: one
    place, so that the worker finds what the upload wrote."""
    return quote(name, safe="")


def uploads_dir(settings) -> Path:
    return Path(settings.get("gracia.uploads_dir") or DEFAULT_UPLOADS_DIR)


def staging_dir(settings) -> Path:
    return Path(settings.get("gracia.staging_dir") or DEFAULT_STAGING_DIR)


# What a browser may show in a tab, when it is asked to (`?inline`): what cannot run
# as a page of this site. SVG and HTML can (script): they are saved, whatever is asked.
INLINE_TYPES = ("application/pdf", "text/plain")
INLINE_PREFIXES = ("image/", "audio/", "video/")


def shown_inline(content_type: str) -> bool:
    kind = content_type.split(";")[0].strip().lower()
    if kind == "image/svg+xml":
        return False
    return kind in INLINE_TYPES or kind.startswith(INLINE_PREFIXES)


def content_disposition(name: str, inline: bool = False) -> str:
    """The header that makes a browser save the file under its name (RFC 6266), or show
    it (`inline`): an ASCII name for the old ones, and the name itself, percent-encoded
    (RFC 8187)."""
    plain = ""
    for char in name:
        if char.isascii() and char not in '"\\%':
            plain += char
        else:
            plain += "_"
    how = "inline" if inline else "attachment"
    return f"{how}; filename=\"{plain}\"; filename*=UTF-8''{encoded_name(name)}"


def logical_path(name: str) -> str:
    """Where a file of a record is in its OCFL object."""
    return f"{CONTAINER_NAME}/{name}"


def staged_file(staging: Path | None, digest: str, name: str) -> Path | None:
    """The file in the staging directory that has the digest (hex): the one of that
    name, else any: the same bytes were uploaded as another name."""
    if staging is None:
        return None
    folder = staging / digest
    if not folder.is_dir():
        return None
    named = folder / encoded_name(name)
    if named.is_file():
        return named
    for other in sorted(folder.iterdir()):
        if other.is_file():
            return other
    return None


def listed_files(graph, record: str) -> list[tuple[str, str, str]]:
    """The files a graph says the record has: (name, algorithm, hex digest) of each. A
    hash that does not say its algorithm has an empty one."""
    found = []
    for node in graph.objects(record, uri.HAS_FILE):
        name = graph.value(node, uri.FILE_NAME)
        digest = graph.value(node, uri.FILE_HASH)
        if name is None or digest is None:
            continue
        algorithm, _, text = digest.value.partition(":")
        if not text:
            algorithm, text = "", algorithm
        found.append((name.value, algorithm, text))
    return found


@dataclass(frozen=True)
class Received:
    """A file that was received: what is known of it, and what is told of it."""

    name: str
    digest: str  # hex
    size: int
    format: str

    def info(self) -> dict:
        return {
            "fileName": self.name,
            "fileHash": DIGEST_PREFIX + self.digest,
            "fileByteSize": self.size,
            "fileFormat": self.format,
        }


def form_file_problems(data: dict) -> list[str]:
    """What is wrong with the files that the form of a record has (`hasFile`): a name
    that cannot be one, and a name that two files have (a file is its name)."""
    problems = []
    seen = set()
    for item in data.get("hasFile") or []:
        name = (item or {}).get("fileName") or ""
        try:
            cleaned = FileView.clean_name(name)
        except HTTPBadRequest as err:
            problems.append(f"{name or '(no name)'}: {err.detail}")
            continue
        if cleaned != name:
            problems.append(f"{name}: a name of a file has no slash")
        elif name in seen:
            problems.append(f"The record has two files named {name}")
        seen.add(name)
    return problems


XSD_DATETIME = ox.NamedNode("http://www.w3.org/2001/XMLSchema#dateTime")


def now_stamp() -> str:
    """The time as a file says it (UTC, to the second)."""
    return datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_datetime(text: str) -> bool:
    try:
        datetime.datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def stamp_files(graph, record: str) -> None:
    """The times that the server makes of the files of a record: `gracia:createdAt` when
    a file has a hash and no time yet, and `gracia:deletedAt` when what it has is not a
    time (the form says "now": the clock is the server's, and what was said before is
    kept). A file is deleted if it has a `gracia:deletedAt`."""
    for node in graph.objects(record, uri.HAS_FILE):
        has_hash = graph.value(node, uri.FILE_HASH) is not None
        if has_hash and graph.value(node, uri.FILE_CREATED_AT) is None:
            graph.replace(
                node,
                uri.FILE_CREATED_AT,
                ox.Literal(now_stamp(), datatype=XSD_DATETIME),
            )
        deleted = graph.value(node, uri.DELETED_AT)
        if deleted is not None and not is_datetime(deleted.value):
            graph.replace(
                node, uri.DELETED_AT, ox.Literal(now_stamp(), datatype=XSD_DATETIME)
            )


def deleted_at(record, node) -> str | None:
    """When a file was marked deleted: none if it is not."""
    found = record.graph.value(node, uri.DELETED_AT)
    if found is None or not found.value.strip():
        return None
    return found.value


def embargo_ends(record, node) -> datetime.datetime | None:
    """When the embargo of a file ends (the start of the day of `gracia:embargoUntil`,
    UTC), if it is embargoed and that is still to come."""
    state = record.graph.value(node, uri.STATE)
    until = record.graph.value(node, uri.EMBARGO_UNTIL)
    if state is None or state.value != "Embargoed" or until is None:
        return None
    try:
        day = datetime.date.fromisoformat(until.value.strip()[:10])
    except ValueError:
        return None
    ends = datetime.datetime(day.year, day.month, day.day, tzinfo=datetime.UTC)
    if ends <= datetime.datetime.now(datetime.UTC):
        return None
    return ends


def redirect_of(record, node) -> str | None:
    """Where a deleted file went (`gracia:fileRedirectLocation`), as it is stored: the
    uri of a file of the record, or an address."""
    found = record.graph.value(node, uri.FILE_REDIRECT_LOCATION)
    if found is None or not found.value.strip():
        return None
    return found.value.strip()


def file_nodes(record) -> dict:
    """The blank nodes of the files of a record, by name."""
    found = {}
    for node in record.graph.objects(record.uri, uri.HAS_FILE):
        name = record.graph.value(node, uri.FILE_NAME)
        if name is not None:
            found[name.value] = node
    return found


@implementer(IFilesContainer)
class FilesContainer(Node):
    __name__ = CONTAINER_NAME

    def __init__(self, record):
        super().__init__(record.repository, record)
        self.record = record

    def __getitem__(self, name: str) -> "File":
        if name not in file_nodes(self.record):
            raise KeyError(name)
        return File(self, name)


def find_upload(settings, name: str) -> tus.UploadDir | None:
    """The upload with the id, if there is one. The id is what `uuid` makes, so that a
    name is never a path."""
    try:
        found = str(uuid.UUID(name))
    except ValueError:
        return None
    if found != name:
        return None
    directory = tus.UploadDir(uploads_dir(settings) / name)
    if not directory.exists():
        return None
    return directory


@traversable("uploads")
@implementer(IUploads)
class UploadsContainer(Node):
    """The uploads of a repository, at `uploads`: where a file is uploaded (tus) that
    no record has yet, as in the forms that add or change a record. It waits in the
    staging directory under its SHA-512, which is how a record finds it when it is
    saved. Nothing here touches a record. A script that wants a file in a record at
    once posts it to the files of the record (`FilesContainer`), up to a size."""

    __name__ = "uploads"

    def __init__(self, repository):
        super().__init__(repository)

    def __getitem__(self, name: str) -> "Upload":
        directory = find_upload(self.registry.settings, name)
        if directory is None:
            raise KeyError(name)
        return Upload(self, directory)


@implementer(IFile)
class File(Node):
    def __init__(self, container: FilesContainer, name: str):
        super().__init__(container.repository, container)
        self.record = container.record
        self.name = self.__name__ = name

    @property
    def node(self):
        return file_nodes(self.record)[self.name]

    @property
    def __acl__(self):
        state = self.record.graph.value(self.node, uri.STATE)
        rules = FILE_ACLS[DEFAULT_STATE]
        if state is not None and state.value in FILE_ACLS:
            rules = FILE_ACLS[state.value]
        if embargo_ends(self.record, self.node) is not None:
            # everyone gets to the view, which answers 403 and when to come back
            # (`FileView.download`): only editors get the content
            rules = [(Allow, Everyone, "view")]
        return [*rules, NOT_FURTHER]


@implementer(IUpload)
class Upload(Node):
    """A file that is being uploaded with tus, below the uploads of the repository by
    the id of the upload. It is not a file of a record: a record has it when its form
    is saved with the hash."""

    def __init__(self, container, directory: tus.UploadDir):
        super().__init__(container.repository, container)
        self.directory = directory
        self.name = self.__name__ = directory.id

    @property
    def __acl__(self):
        return [*EDITORS_ONLY, NOT_FURTHER]


class BoundedTarSlice:
    """A part of a file, the bytes `offset` to `offset + length`, as a file of its own:
    it begins at 0, ends at `length`, and nothing outside it can be read or seeked to.
    A file of a record is a part of its tar, next to the files of other states (a
    Public one beside a Private one): a server that gets this as its `wsgi.file_wrapper`
    file, or a middleware that reads it, cannot go on past the file, whatever
    Content-Length says. The tar is opened when it is first needed.

    There is no `fileno` on purpose: a server that finds one (gunicorn) sends the file
    from the real file descriptor with sendfile, to the end of the tar. Every server
    reads through `read`, in Python, which is what waitress does anyway. In production
    the files are meant to be served by nginx with X-Accel-Redirect (the part of the
    tar then copied to a file of its own, in the kernel, with `os.copy_file_range`),
    or by a server like granian, or behind Cloudflare."""

    def __init__(self, path: Path, offset: int, length: int):
        self.path, self.offset, self.length = path, offset, length
        self._position = 0  # in the part
        self._stream = None
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def _tar(self):
        """The tar, at the place in the file that the position of the part is: the
        position is the part's own, so it is put again before every read."""
        if self._closed:
            raise ValueError("I/O operation on a closed file")
        if self._stream is None:
            self._stream = open(self.path, "rb")  # noqa: SIM115 (close() closes it)
        self._stream.seek(self.offset + self._position)
        return self._stream

    def seekable(self) -> bool:
        return True

    def readable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._position

    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == 0:
            target = offset
        elif whence == 1:
            target = self._position + offset
        elif whence == 2:
            target = self.length + offset
        else:
            raise ValueError(f"invalid whence: {whence}")
        if target < 0 or target > self.length:
            raise ValueError(f"seek to {target}, outside the file (0 to {self.length})")
        self._position = target
        return target

    def read(self, size: int = -1) -> bytes:
        remaining = self.length - self._position
        if remaining <= 0:
            return b""
        if size is None or size < 0 or size > remaining:
            size = remaining
        data = self._tar().read(size)
        if len(data) < size:
            raise OSError(f"{self.path}: it ends before {self.offset + self.length}")
        self._position += len(data)
        return data

    def close(self) -> None:
        self._closed = True
        if self._stream is not None:
            self._stream.close()
            self._stream = None

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        self.close()


class SliceIter(FileIter):
    """The body of a response from a `BoundedTarSlice`, a block at a time. A Range
    request is answered by a slice of the slice: no byte before it is read."""

    def app_iter_range(self, start: int, stop: int | None):
        whole = self.file
        last = whole.length
        if stop is not None:
            last = min(stop, whole.length)
        first = min(start, last)
        whole.close()
        part = BoundedTarSlice(whole.path, whole.offset + first, last - first)
        return SliceIter(part, self.block_size)


class FileView:
    """The views of the files of a record, and what they need: the body of the
    request is the file, named by the Content-Disposition header."""

    def __init__(self, context, request):
        self.context, self.request = context, request

    # ---- the views
    # -------------------------------------------------------------------------

    @view_config(
        context=IFilesContainer,
        request_method="POST",
        permission="edit",
        renderer="json",
    )
    def add(self):
        """A new file (LDP: a NonRDFSource in the container): the body, named by the
        Content-Disposition header, or by Slug."""
        record = self.context.record
        name = self.upload_name()
        if name in file_nodes(record):
            raise HTTPConflict(f"the record has a file {name} already: PUT replaces it")
        received = self.receive(name)
        node = ox.BlankNode()
        record.graph.add_value(record.uri, uri.HAS_FILE, node)
        record.graph.add_value(node, uri.RDF_TYPE, ox.NamedNode(uri.FILE_CLASS))
        record.graph.add_value(node, uri.FILE_NAME, ox.Literal(name))
        # the state is required: who may read the file is for a person to say, so until
        # then it is not for everyone
        record.graph.add_value(node, uri.STATE, ox.Literal(DEFAULT_STATE))
        self.set_content(node, received)
        self.save()
        response = self.request.response
        response.status_int = 201
        response.headers["Location"] = self.request.resource_url(self.context, name)
        response.etag = received.digest
        self.add_file_links(response)
        return received.info()

    @view_config(context=IFile, request_method="GET", permission="view")
    def download(self):
        """The content of the file: from the tar of the record, where the ranges file
        says it is (a seek in the tar, no more than the length of the file is read), or,
        while the worker has not put it there yet, from the staging directory. What is
        served is the content that the record says the file has now. Ranges and
        conditional requests are answered (the ETag is the SHA-512)."""
        record, name = self.context.record, self.context.name
        gone = self.refuse_download()
        if gone is not None:
            return gone
        digest = ""
        for found, algorithm, text in listed_files(record.graph, record.uri):
            if found == name and algorithm == "sha512":
                digest = text
        if not digest:
            raise HTTPNotFound("the file has no sha512 hash")
        node = file_nodes(record)[name]
        found = record.graph.value(node, uri.FILE_FORMAT)
        content_type = DEFAULT_FORMAT
        if found is not None:
            content_type = found.value
        settings = self.request.registry.settings
        storage = settings.get("gracia.storage_dir")
        entry = None
        if storage:
            tar = OcflTarStore(
                repository_root(storage, self.context.repository.__name__)
            )
            try:
                entry = tar.lookup_range(record.uri, logical_path(name))
            except AssetNotFoundError:
                entry = None
            if entry is not None and entry.sha512 != digest:
                entry = None  # an older content: the new one is not in the tar yet
        if entry is not None:
            response = self.from_tar(tar.tar_path(record.uri), entry, content_type)
        else:
            staged = staged_file(staging_dir(settings), digest, name)
            if staged is None:
                raise HTTPNotFound("the file is neither in the tar nor in staging")
            response = FileResponse(str(staged), content_type=content_type)
        self.add_file_links(response)
        return self.served(response, name, digest, content_type)

    def refuse_download(self) -> Response | None:
        """The answer to a GET of a file that is not to be had, if it is not: 403 and
        `Retry-After` (an HTTP-date) while an embargo lasts, but for editors; for a file
        that is deleted 410 Gone, or 301 Moved Permanently when it says where it went,
        both with a tombstone (`gracia.ldp.tombstone`). What is not to be had is not
        said to who may not view the file: that is for the permission."""
        request, record, name = self.request, self.context.record, self.context.name
        node = file_nodes(record)[name]
        ends = embargo_ends(record, node)
        if ends is not None and not request.has_permission("edit", self.context):
            response = Response(
                json.dumps({"error": "embargoed", "until": ends.date().isoformat()}),
                status=403,
                content_type="application/json",
                charset="utf-8",
            )
            response.headers["Retry-After"] = format_datetime(ends, usegmt=True)
            return response
        deleted = deleted_at(record, node)
        if deleted is None:
            return None
        from gracia import ldp  # (ldp has the files too)

        return ldp.tombstone(request, self.context, deleted, redirect_of(record, node))

    @view_config(
        context=IUpload, name="content", request_method="GET", permission="view"
    )
    def upload_content(self):
        """The file of an upload that is complete, from where it waits (the staging
        directory): to look at it before the record that will have it is saved."""
        info = self.context.directory.info()
        if not info["complete"]:
            raise HTTPConflict("the upload is not complete")
        staged = staged_file(
            staging_dir(self.request.registry.settings), info["hash"], info["name"]
        )
        if staged is None:
            raise HTTPNotFound("the file is not in staging any more")
        response = FileResponse(str(staged), content_type=info["format"])
        return self.served(response, info["name"], info["hash"], info["format"])

    @staticmethod
    def add_file_links(response: Response) -> None:
        """What LDP says of a file: it is a resource that is not RDF."""
        response.headers.add("Link", f'<{LDP}Resource>; rel="type"')
        response.headers.add("Link", f'<{LDP}NonRDFSource>; rel="type"')

    def check_if_match(self) -> None:
        """412 when the request says an ETag that the file has not (the one of the
        content that the record says it has now)."""
        if "If-Match" not in self.request.headers:
            return
        record, name = self.context.record, self.context.name
        digest = None
        for found, algorithm, text in listed_files(record.graph, record.uri):
            if found == name and algorithm == "sha512":
                digest = text
        if digest is None or digest not in self.request.if_match:
            raise HTTPPreconditionFailed("the file is not what If-Match says")

    def served(
        self, response: Response, name: str, digest: str, content_type: str
    ) -> Response:
        """What every answer with a file has: the ETag (the SHA-512, so ranges and
        conditional requests are answered), that it is private, and how a browser takes
        it: saved under its name, or, when `?inline` asks and the type is one that can
        not run as a page of this site, shown in a tab."""
        response.conditional_response = True
        response.etag = digest
        response.cache_control = "private"
        inline = "inline" in self.request.GET and shown_inline(content_type)
        response.headers["Content-Disposition"] = content_disposition(name, inline)
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @view_config(
        context=IFile,
        request_method="PUT",
        permission="edit",
        renderer="json",
    )
    def replace(self):
        """The new content of a file of the record; its name stays. The precondition is
        If-Match (the ETag of the file is its SHA-512)."""
        self.check_if_match()
        received = self.receive(self.context.name)
        self.set_content(self.context.node, received)
        self.save()
        self.request.response.etag = received.digest
        self.add_file_links(self.request.response)
        return received.info()

    def from_tar(self, path: Path, entry, content_type: str) -> Response:
        """The part of the tar that is the file, as a file of its own
        (`BoundedTarSlice`). Where the server has a `wsgi.file_wrapper` (waitress does)
        it is the body of a plain GET, and the server sends it itself. A request for a
        part, or one that may be answered with nothing, gets the iterator
        (`SliceIter`), which knows how to give a part of the file."""
        wrapper = self.request.environ.get("wsgi.file_wrapper")
        plain = self.request.method == "GET"
        for header in CONDITIONAL_HEADERS:
            if header in self.request.headers:
                plain = False
        part = BoundedTarSlice(path, entry.offset, entry.length)
        if wrapper is not None and plain:
            body = wrapper(part, BLOCK_SIZE)
        else:
            body = SliceIter(part, BLOCK_SIZE)
        return Response(
            app_iter=body, content_length=entry.length, content_type=content_type
        )

    # ---- tus: resumable uploads (see `gracia.tus`)
    # -------------------------------------------------------------------------

    @view_config(
        context=IUploads,
        request_method="OPTIONS",
        permission=NO_PERMISSION_REQUIRED,
    )
    @view_config(
        context=IUpload, request_method="OPTIONS", permission=NO_PERMISSION_REQUIRED
    )
    def tus_options(self):
        """What the server can do: the version, the extensions, the checksum
        algorithms and the most that an upload may be."""
        more = {
            "Tus-Version": tus.VERSION,
            "Tus-Extension": tus.EXTENSIONS,
            "Tus-Checksum-Algorithm": tus.CHECKSUM_ALGORITHMS,
        }
        more["Tus-Max-Size"] = str(self.limits().max_upload)
        return self.tus_response(204, **more)

    @view_config(
        context=IUploads,
        request_method="POST",
        header="Tus-Resumable",
        permission=NO_PERMISSION_REQUIRED,  # asked by tus_permit: add or edit
    )
    def tus_create(self):
        """Creation: an upload of the length that is said, of the file whose name and
        type the metadata say. It is a node below the uploads, and not a file of a
        record."""
        self.tus_permit()
        self.tus_check()
        headers = self.request.headers
        if "Upload-Defer-Length" in headers:
            raise HTTPBadRequest("an upload has to say how long it is")
        length_text = headers.get("Upload-Length", "")
        if not length_text.isdigit():
            raise HTTPBadRequest("Upload-Length is needed: the number of bytes")
        length = int(length_text)
        maximum = self.limits().max_upload
        if length > maximum:
            raise HTTPRequestEntityTooLarge(f"an upload may be {maximum} bytes")
        try:
            metadata = tus.parse_metadata(headers.get("Upload-Metadata", ""))
        except ValueError as err:
            raise HTTPBadRequest(str(err)) from None
        name = self.clean_name(metadata.get("filename"))
        upload_id = str(uuid.uuid4())
        settings = self.request.registry.settings
        directory = tus.UploadDir(uploads_dir(settings) / upload_id)
        directory.path.mkdir(parents=True)
        info = {
            "name": name,
            "file": encoded_name(name),
            "format": self.media_type(metadata.get("filetype", "")),
            "length": length,
            "complete": False,
            "hash": "",
        }
        directory.write(info)
        directory.data(info).touch()
        if length == 0:  # there is nothing to send
            self.finish_upload(directory, info, hashlib.sha512().hexdigest())
        return self.tus_response(
            201, Location=self.request.resource_url(self.context, upload_id)
        )

    @view_config(
        context=IUpload,
        request_method="HEAD",
        header="Tus-Resumable",
        permission=NO_PERMISSION_REQUIRED,  # asked by tus_permit: add or edit
    )
    def tus_head(self):
        """How far the upload is, for a client that goes on after a break."""
        self.tus_permit()
        self.tus_check()
        directory = self.upload_dir()
        info = directory.info()
        return self.tus_response(
            200,
            **{
                "Upload-Offset": str(directory.offset(info)),
                "Upload-Length": str(info["length"]),
                "Cache-Control": "no-store",
            },
        )

    @view_config(
        context=IUpload,
        request_method="PATCH",
        header="Tus-Resumable",
        permission=NO_PERMISSION_REQUIRED,  # asked by tus_permit: add or edit
    )
    def tus_patch(self):
        """The next chunk of the upload, which has to go on where the upload is. The
        SHA-512 of the chunk is checked when the client sends one (the checksum
        extension)."""
        self.tus_permit()
        self.tus_check()
        directory = self.upload_dir()
        kind = (
            self.request.headers.get("Content-Type", "").split(";")[0].strip().lower()
        )
        if kind != tus.OFFSET_CONTENT_TYPE:
            raise HTTPUnsupportedMediaType(
                f"the Content-Type is {tus.OFFSET_CONTENT_TYPE}"
            )
        offset_text = self.request.headers.get("Upload-Offset", "")
        if not offset_text.isdigit():
            raise HTTPBadRequest("Upload-Offset is needed: the number of bytes")
        checksum = None
        if "Upload-Checksum" in self.request.headers:
            try:
                checksum = tus.parse_checksum(self.request.headers["Upload-Checksum"])
            except ValueError as err:
                raise HTTPBadRequest(str(err)) from None
        if not tus.LOCKS.acquire(directory.id):
            raise HTTPLocked("the upload is being written by another request")
        try:
            return self.append(directory, int(offset_text), checksum)
        finally:
            tus.LOCKS.release(directory.id)

    @view_config(
        context=IUpload,
        request_method="DELETE",
        header="Tus-Resumable",
        permission=NO_PERMISSION_REQUIRED,  # asked by tus_permit: add or edit
    )
    def tus_delete(self):
        """Termination: what was received of the upload is thrown away."""
        self.tus_permit()
        self.tus_check()
        directory = self.upload_dir()
        if not tus.LOCKS.acquire(directory.id):
            raise HTTPLocked("the upload is being written by another request")
        try:
            shutil.rmtree(directory.path, ignore_errors=True)
            tus.HASHERS.drop(directory.id)
        finally:
            tus.LOCKS.release(directory.id)
        return self.tus_response(204)

    @view_config(context=IUpload, request_method="GET", permission="view")
    def upload_info(self) -> Response:
        """What an upload that is complete is as a file: its name, hash, size and
        format, which is what the fields of the file of a record are made of."""
        info = self.context.directory.info()
        if not info["complete"]:
            raise HTTPConflict("the upload is not complete")
        received = Received(info["name"], info["hash"], info["length"], info["format"])
        return Response(
            json.dumps(received.info()),
            content_type="application/json",
            charset="utf-8",
        )

    # ---- what tus needs
    # -------------------------------------------------------------------------

    def tus_response(self, status: int, **headers) -> Response:
        response = Response(status=status)
        response.headers["Tus-Resumable"] = tus.VERSION
        for name, value in headers.items():
            response.headers[name.replace("_", "-")] = value
        return response

    def tus_permit(self) -> None:
        """Who may upload: those who may edit, and those who may add, because a form
        that adds a record uploads its files before there is a record. (A view has one
        permission, so it is asked here; what is refused is answered as any other
        refusal is: with the challenge for a person who is not known.)"""
        for permission in UPLOAD_PERMISSIONS:
            if self.request.has_permission(permission, self.context):
                return
        raise HTTPForbidden("uploading needs the permission to add or to edit")

    def tus_check(self) -> None:
        """The version of the client has to be the one of the server (412)."""
        if self.request.headers.get("Tus-Resumable") != tus.VERSION:
            raise HTTPPreconditionFailed(
                "this is tus " + tus.VERSION,
                headers={"Tus-Version": tus.VERSION, "Tus-Resumable": tus.VERSION},
            )

    def upload_dir(self) -> tus.UploadDir:
        return self.context.directory

    def limits(self) -> tus.Limits:
        return tus.limits(self.request.registry.settings)

    def append(self, directory: tus.UploadDir, wanted: int, checksum) -> Response:
        """The chunk that is the body of the request, written to the end of the file of
        the upload. The hash of the whole file is made of the chunks as they come."""
        info = directory.info()
        current = directory.offset(info)
        if wanted != current:
            raise HTTPConflict(f"the upload is at {current}, not at {wanted}")
        remaining = info["length"] - current
        limits = self.limits()
        length = self.request.content_length
        if length is not None and length > remaining:
            raise HTTPRequestEntityTooLarge("more than the upload was said to be")
        if length is not None:
            self.check_chunk_size(length, limits, remaining)
        path = directory.data(info)
        hasher = tus.HASHERS.take(directory.id, path, current)
        chunk_hasher = hashlib.sha512()
        written = 0
        try:
            with open(path, "ab") as out:
                for chunk in self.body_chunks():
                    if written + len(chunk) > remaining:
                        raise HTTPRequestEntityTooLarge("more than the upload is")
                    if written + len(chunk) > limits.max_chunk:
                        raise HTTPRequestEntityTooLarge(
                            f"a chunk may be {limits.max_chunk} bytes"
                        )
                    out.write(chunk)
                    hasher.update(chunk)
                    chunk_hasher.update(chunk)
                    written += len(chunk)
                out.flush()
                os.fsync(out.fileno())
        except BaseException:
            # what came before the break stays, and so does its hash
            tus.HASHERS.keep(directory.id, hasher, current + written)
            raise
        if length is None:  # the body had no length to look at before
            try:
                self.check_chunk_size(written, limits, remaining)
            except HTTPException:
                os.truncate(path, current)
                tus.HASHERS.drop(directory.id)
                raise
        if checksum is not None and chunk_hasher.digest() != checksum:
            os.truncate(path, current)  # the chunk is not taken
            tus.HASHERS.drop(directory.id)
            response = self.tus_response(460)
            response.status = tus.CHECKSUM_MISMATCH
            return response
        offset = current + written
        if offset == info["length"]:
            self.finish_upload(directory, info, hasher.hexdigest())
        else:
            tus.HASHERS.keep(directory.id, hasher, offset)
        return self.tus_response(204, **{"Upload-Offset": str(offset)})

    @staticmethod
    def check_chunk_size(size: int, limits: tus.Limits, remaining: int) -> None:
        """A chunk is no more than the most and no less than the least, unless it is the
        last: what is left of the upload."""
        if size > limits.max_chunk:
            raise HTTPRequestEntityTooLarge(f"a chunk may be {limits.max_chunk} bytes")
        if size < limits.min_chunk and size != remaining:
            raise HTTPBadRequest(
                f"a chunk is {limits.min_chunk} bytes at least, unless it is the last"
            )

    def finish_upload(self, directory: tus.UploadDir, info: dict, digest: str) -> None:
        """The last byte is there: the file waits in the staging directory under its
        hash (made while it was received: it is not made again), and the bytes are not
        kept in the upload, which says what the file is."""
        data = directory.data(info)
        self.stage(data, digest)
        data.unlink(missing_ok=True)
        info["complete"] = True
        info["hash"] = digest
        directory.write(info)
        tus.HASHERS.drop(directory.id)

    # ---- what they need
    # -------------------------------------------------------------------------

    @staticmethod
    def clean_name(name: str | None) -> str:
        """The name of a file, if it can be one: the last segment of what was sent (a
        browser may send a whole path, with either slash), which is not empty, `.` or
        `..`, and has no character of `FORBIDDEN_CATEGORIES`."""
        name = PurePosixPath((name or "").replace("\\", "/")).name
        if not name or name in (".", ".."):
            raise HTTPBadRequest("the file has no name")
        for char in name:
            if unicodedata.category(char) in FORBIDDEN_CATEGORIES:
                raise HTTPBadRequest(
                    f"a name of a file cannot have the character U+{ord(char):04X}"
                )
        if len(encoded_name(name).encode()) > MAX_NAME_BYTES:
            raise HTTPBadRequest("the name of the file is too long")
        return name

    def upload_name(self) -> str:
        """The name that the Content-Disposition header of the request gives, or the
        Slug header (what LDP clients send, percent-encoded)."""
        header = self.request.headers.get("Content-Disposition")
        if not header:
            slug = self.request.headers.get("Slug")
            if slug:
                return self.clean_name(unquote(slug))
            raise HTTPBadRequest(
                "a Content-Disposition header with a filename (or a Slug) is needed"
            )
        message = Message()
        message["Content-Disposition"] = header
        name = message.get_filename()
        if name:
            # WSGI has the bytes of a header as latin-1: browsers send UTF-8
            with contextlib.suppress(UnicodeEncodeError, UnicodeDecodeError):
                name = name.encode("latin-1").decode("utf-8")
        return self.clean_name(name)

    @staticmethod
    def media_type(header: str) -> str:
        """The media type of a Content-Type header (or of the filetype of tus)."""
        text = header.split(";")[0].strip().lower()
        if "/" not in text:
            return DEFAULT_FORMAT
        return text

    def upload_format(self) -> str:
        return self.media_type(self.request.headers.get("Content-Type") or "")

    def stage(self, path: Path, digest: str) -> None:
        """Makes the file wait in the staging directory, under its SHA-512 (hex): a hard
        link, the bytes are not copied."""
        folder = staging_dir(self.request.registry.settings) / digest
        folder.mkdir(parents=True, exist_ok=True)
        # the same bytes under the same name are there already
        with contextlib.suppress(FileExistsError):
            os.link(path, folder / path.name)

    def body_chunks(self):
        """The body of the request, a chunk at a time, from `wsgi.input` (nothing here
        touches `request.body` or `request.POST`, which would read it all)."""
        stream = self.request.environ["wsgi.input"]
        remaining = self.request.content_length  # None: until the end of the stream
        while remaining is None or remaining > 0:
            wanted = CHUNK_SIZE
            if remaining is not None:
                wanted = min(CHUNK_SIZE, remaining)
            chunk = stream.read(wanted)
            if not chunk:
                break
            if remaining is not None:
                remaining -= len(chunk)
            yield chunk
        if remaining:
            raise HTTPBadRequest("the body is shorter than its Content-Length")

    def receive(self, name: str) -> Received:
        """Writes the body of the request as a file of that name, and makes it wait in
        the staging directory under its SHA-512."""
        settings = self.request.registry.settings
        limit = gracia_config.parse_size(
            settings.get("gracia.max_request_body_size")
            or gracia_config.MAX_REQUEST_BODY_SIZE
        )
        length = self.request.content_length
        if length is not None and length > limit:
            raise HTTPRequestEntityTooLarge(
                f"a file in one request is {limit} bytes at most: upload it to the "
                "uploads of the repository in chunks (tus), and save the record with it"
            )
        upload = uploads_dir(settings) / str(uuid.uuid4())
        upload.mkdir(parents=True)
        quoted = encoded_name(name)
        path = upload / quoted
        hasher = hashlib.sha512()
        size = 0
        try:
            with open(path, "wb") as out:
                for chunk in self.body_chunks():
                    out.write(chunk)
                    hasher.update(chunk)
                    size += len(chunk)
                out.flush()
                os.fsync(out.fileno())
            digest = hasher.hexdigest()
            self.stage(path, digest)
        finally:
            shutil.rmtree(upload, ignore_errors=True)
        return Received(name, digest, size, self.upload_format())

    def set_content(self, node, received: Received) -> None:
        """What a file is made of: its hash, size and format; the rest of what it has
        (its state, an embargo) stays."""
        graph = self.context.record.graph
        graph.replace(node, uri.FILE_HASH, ox.Literal(DIGEST_PREFIX + received.digest))
        graph.replace(
            node,
            uri.FILE_BYTE_SIZE,
            ox.Literal(str(received.size), datatype=ox.NamedNode(XSD_INTEGER)),
        )
        graph.replace(node, uri.FILE_FORMAT, ox.Literal(received.format))

    def save(self) -> None:
        try:
            self.context.record.save()
        except DuplicateValue as err:
            raise HTTPConflict(str(err)) from None
