from urllib.parse import quote

import colander
import deform.widget

from gracia import projection, static, tus, uri
from gracia.files import listed_files
from gracia.predicates import Predicate


class FileUploadWidget(deform.widget.TextInputWidget):
    """The field of a file: the place to drop the file on (`scripts/files.js`) and, once
    there is a file, its name and the View button.

    The file is uploaded with tus at once, to the uploads of the repository (`url`),
    where it waits under its SHA-512, which is what the record finds it by: it belongs
    to the record when the form is saved. The script fills in the fields of the file
    (the name, the hash, the size and the format) from what the server says of the
    upload. The name is the one the server made of the name of the file (the last
    segment, with nothing in it that cannot be in a name), and is not changed: it is the
    name of the file in the tar of the record (`files/<name>`), and a rename would leave
    the file under its old name as well. A file that is uploaded is shown, with its
    name, but is not offered to be replaced until the record is saved with it: then the
    place to drop a file on replaces it, and keeps the name. A file that is saved can be
    viewed: the button opens it in a tab of its own."""

    template = "file_upload"
    readonly_template = "file_upload"

    def __init__(self, url: str, files: str = "", saved: dict | None = None, **kw):
        super().__init__(**kw)
        self.url = url
        # the files that the record has: the address of them, and the hash of each by
        # its name, to open a file that is saved (a file that was only uploaded is
        # opened where it waits, the script says where)
        self.files = files
        self.saved = saved or {}

    @staticmethod
    def sibling(field, name: str):
        """The field of the same file that is called so, if the form has it."""
        try:
            return field.parent[name]
        except (KeyError, AttributeError, TypeError):
            return None

    def serialize(self, field, cstruct, **kw):
        static.files_js.need()
        static.bootstrap_icons_css.need()
        if cstruct in (colander.null, None):
            cstruct = ""
        digest = self.sibling(field, "fileHash")
        uploaded = digest is not None and digest.cstruct not in (
            colander.null,
            None,
            "",
        )
        kw.setdefault("url", self.url)
        kw.setdefault("chunk_size", tus.CHUNK_SIZE)
        kw.setdefault("uploaded", uploaded)
        # a file that is saved is the one that the record has under this name; one that
        # is only uploaded is not offered to be replaced until the record is saved
        saved = uploaded and self.saved.get(cstruct) == digest.cstruct
        view_url = ""
        if saved:
            view_url = f"{self.files}/{quote(cstruct, safe='')}?inline=1"
        kw.setdefault("saved", saved)
        kw.setdefault("saved_hash", digest.cstruct if saved else "")
        kw.setdefault("view_url", view_url)
        # no file, and the form was sent: the hash is what is missing, which is not
        # shown (it is hidden), so the name says it
        kw.setdefault("missing", digest is not None and bool(digest.error))
        return super().serialize(field, cstruct, **kw)


class FileNamePredicate(Predicate):
    """`gracia:fileName`: the field of a file that is uploaded (`FileUploadWidget`), and
    the place of the hook that puts the files in the resource of the record: it is for
    every type (the record shape has the files), and does what the shapes of the type
    say with `gracia:fileProjection` (`gracia.projection`), which is nothing when they
    say none."""

    uri = uri.FILE_NAME

    def on_write_sql(self, context) -> list[str]:
        shapes, shape = context.type.shacl_shape()
        return projection.statements(context, shapes, shapes.file_projections(shape))

    def schema_node(self, record, request, schema_node=None):
        if schema_node is None or request is None:
            return schema_node
        url = request.resource_url(record.repository, "uploads")
        files, saved = "", {}
        if record.uri:
            files = request.resource_url(record, "files").rstrip("/")
            for name, algorithm, digest in listed_files(record.graph, record.uri):
                saved[name] = f"{algorithm}:{digest}" if algorithm else digest
        schema_node.widget = FileUploadWidget(url, files, saved)
        return schema_node
