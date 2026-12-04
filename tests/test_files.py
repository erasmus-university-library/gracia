import base64
import hashlib
import io
import logging
import shutil
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import pyoxigraph as ox
import requests
import waitress
from pyoxigraph import Literal, NamedNode
from pyramid.httpexceptions import HTTPBadRequest, HTTPForbidden
from pyramid.registry import Registry
from test_edit import EditCase, basic
from tusclient.client import TusClient

from gracia import tus, uri
from gracia.change_events import ChangeEventsWorker
from gracia.files import (
    BoundedTarSlice,
    FileView,
    SliceIter,
    is_datetime,
    logical_path,
    stamp_files,
)
from gracia.main import make_config
from gracia.ocfl import OcflTarStore, repository_root
from gracia.predicates.gracia_file_byte_size import human_size
from gracia.presets.minimal import MinimalPreset
from gracia.shacl import Shapes

PDF = b"%PDF-1.7 not really a pdf " * 50000  # more than one chunk of a megabyte
FILES = "/test_repo/person/1/files"
UPLOADS = "/test_repo/uploads"
XSD = "http://www.w3.org/2001/XMLSchema#"


def disposition(name: str) -> dict:
    return {"Content-Disposition": f'attachment; filename="{name}"'}


class FilesCase(EditCase):
    def setUp(self):
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp(prefix="gracia_files_"))
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)
        self.uploads, self.staging = self.tmp / "uploads", self.tmp / "staging"
        self.storage = self.tmp / "storage"
        self.settings = {
            **self.settings,
            "gracia.uploads_dir": str(self.uploads),
            "gracia.staging_dir": str(self.staging),
            "gracia.storage_dir": str(self.storage),
            "gracia.tus.min_chunk_size": "100K",
        }

    def files_of(self, record="rec:person:1"):
        with self.application.new_store("test_repo") as store:
            graph = store.get(record)
        found = {}
        for node in graph.objects(record, uri.HAS_FILE):
            found[graph.value(node, uri.FILE_NAME).value] = {
                q.predicate.value: q.object
                for q in graph.dataset.quads_for_subject(node)
            }
        return found

    def worker(self) -> ChangeEventsWorker:
        return ChangeEventsWorker(
            self.application,
            Registry(),
            storage_dir=self.storage,
            staging_dir=self.staging,
        )


class FilesTest(FilesCase):
    def test_a_file_is_uploaded_staged_added_to_the_record_replaced_and_put_in_the_tar(
        self,
    ):
        web = self.client()
        headers = {**self.admin, **disposition("content.pdf")}
        digest = hashlib.sha512(PDF).hexdigest()

        # a post: the file is read in chunks, staged under its hash, told, and the
        # record has it
        response = web.post(FILES, PDF, content_type="application/pdf", headers=headers)
        self.assertEqual(response.status_int, 201)
        self.assertEqual(
            response.json,
            {
                "fileName": "content.pdf",
                "fileHash": "sha512:" + digest,
                "fileByteSize": len(PDF),
                "fileFormat": "application/pdf",
            },
        )
        self.assertTrue(response.headers["Location"].endswith("/files/content.pdf"))
        self.assertEqual([p.name for p in self.uploads.iterdir()], [])  # nothing left
        staged = self.staging / digest / "content.pdf"
        self.assertEqual(staged.read_bytes(), PDF)
        stored = self.files_of()["content.pdf"]
        self.assertEqual(stored[uri.FILE_HASH], Literal("sha512:" + digest))
        self.assertEqual(
            stored[uri.FILE_BYTE_SIZE].datatype.value,
            "http://www.w3.org/2001/XMLSchema#integer",
        )
        self.assertEqual(stored[uri.RDF_TYPE], NamedNode(uri.FILE_CLASS))
        # who may read it is for a person to say: until then the file is Private
        self.assertEqual(stored[uri.STATE].value, "Private")

        # a name is a new file once; the name is what the header says, percent-encoded
        # on disk
        again = web.post(
            FILES,
            PDF,
            content_type="application/pdf",
            headers=headers,
            expect_errors=True,
        )
        self.assertEqual(again.status_int, 409)
        self.assertEqual(
            web.post(FILES, b"x", headers=self.admin, expect_errors=True).status_int,
            400,  # no name
        )
        web.post(FILES, b"x", headers={**self.admin, **disposition("a b.txt")})
        self.assertTrue(
            (
                self.staging
                / hashlib.sha512(b"x").hexdigest()
                / quote("a b.txt", safe="")
            ).is_file()
        )
        # no right to edit: no file
        self.assertEqual(
            web.post(
                FILES, b"x", expect_errors=True, headers=disposition("c.txt")
            ).status_int,
            401,
        )

        # the worker puts the file in the tar of the record, next to its metadata
        tar = OcflTarStore(repository_root(self.storage, "test_repo"), sync_each=False)
        self.worker().process_pending("test_repo")
        self.assertEqual(
            tar.current_sha512("rec:person:1", logical_path("content.pdf")), digest
        )
        _entry, chunks = tar.prepare_asset_stream(
            "rec:person:1", logical_path("content.pdf")
        )
        self.assertEqual(b"".join(chunks), PDF)

        # a put replaces the content and keeps the rest of what the file has
        with self.application.new_store("test_repo") as store:
            record = store.get("rec:person:1")
            kept = next(
                n
                for n in record.objects("rec:person:1", uri.HAS_FILE)
                if record.value(n, uri.FILE_NAME).value == "content.pdf"
            )
            record.replace(kept, uri.STATE, Literal("Public"))
            store.put_multi(record)
        newer = PDF + b"more"
        response = web.put(
            FILES + "/content.pdf",
            newer,
            content_type="application/pdf",
            headers=self.admin,
        )
        self.assertEqual(response.status_int, 200)
        self.assertEqual(
            web.put(
                FILES + "/none.pdf", b"x", headers=self.admin, expect_errors=True
            ).status_int,
            404,
        )
        stored = self.files_of()["content.pdf"]
        self.assertEqual(
            stored[uri.FILE_HASH].value, "sha512:" + hashlib.sha512(newer).hexdigest()
        )
        self.assertEqual(stored[uri.FILE_BYTE_SIZE].value, str(len(newer)))
        self.assertEqual(stored["https://gracia.pub/ns/state"].value, "Public")
        self.assertEqual(len(self.files_of()), 2)  # replaced, not added
        self.worker().process_pending("test_repo")
        self.assertEqual(
            tar.current_sha512("rec:person:1", logical_path("content.pdf")),
            hashlib.sha512(newer).hexdigest(),
        )

    def test_a_file_that_is_in_neither_the_tar_nor_staging_is_an_error_in_the_log(self):
        web = self.client()
        web.post(FILES, b"gone", headers={**self.admin, **disposition("gone.txt")})
        digest = hashlib.sha512(b"gone").hexdigest()
        (self.staging / digest / "gone.txt").unlink()
        with self.assertLogs("gracia.change_events", logging.ERROR) as logged:
            self.worker().process_pending("test_repo")
        self.assertIn("gone.txt", logged.output[0])
        self.assertIn(digest, logged.output[0])
        tar = OcflTarStore(repository_root(self.storage, "test_repo"), sync_each=False)
        self.assertIsNone(tar.current_sha512("rec:person:1", logical_path("gone.txt")))
        self.assertIsNotNone(tar.current_sha512("rec:person:1", "metadata.nt"))

    def test_the_name_is_the_last_segment_and_a_body_without_a_length_is_read_to_its_end(
        self,
    ):
        web = self.client()
        # a path in the header is cut to its name: nothing is written outside the
        # directory of the upload
        for sent, name in [
            ("../foo.txt", "foo.txt"),
            ("C:\\docs\\bar.txt", "bar.txt"),
            ("a/b/baz.txt", "baz.txt"),
        ]:
            response = web.post(
                FILES, b"x", headers={**self.admin, **disposition(sent)}
            )
            self.assertEqual(response.json["fileName"], name)
        digest = hashlib.sha512(b"x").hexdigest()
        self.assertEqual(
            sorted(p.name for p in (self.staging / digest).iterdir()),
            ["bar.txt", "baz.txt", "foo.txt"],
        )
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir() if p.is_file()), [])
        for sent in ["..", ".", "a/..", ""]:
            response = web.post(
                FILES,
                b"x",
                headers={**self.admin, **disposition(sent)},
                expect_errors=True,
            )
            self.assertEqual(response.status_int, 400, sent)
        # `filename*=` is decoded before the name is cut
        encoded = {
            "Content-Disposition": "attachment; filename*=UTF-8''..%2Fcaf%C3%A9.txt"
        }
        response = web.post(FILES, b"x", headers={**self.admin, **encoded})
        self.assertEqual(response.json["fileName"], "café.txt")
        # characters that XML does not allow, or that cannot be seen, are refused
        for bad in [
            "a%00b",
            "a%E2%80%8Bb",
            "%EF%BB%BFa",
            "a%E2%80%AEb",
            "a%EF%BF%BEb",
            "a%C2%85b",
        ]:
            header = {"Content-Disposition": f"attachment; filename*=UTF-8''{bad}.txt"}
            response = web.post(
                FILES, b"x", headers={**self.admin, **header}, expect_errors=True
            )
            self.assertEqual(response.status_int, 400, bad)

    def test_a_body_without_a_length_is_read_to_its_end_and_a_short_one_is_refused(
        self,
    ):
        def chunks(body: bytes, length):
            request = SimpleNamespace(
                environ={"wsgi.input": io.BytesIO(body)}, content_length=length
            )
            return b"".join(FileView(None, request).body_chunks())

        self.assertEqual(chunks(PDF, None), PDF)  # chunked: until the end
        self.assertEqual(chunks(PDF, len(PDF)), PDF)
        self.assertEqual(chunks(PDF + b"more", len(PDF)), PDF)  # not past its length
        with self.assertRaises(HTTPBadRequest):
            chunks(PDF, len(PDF) + 1)

    def test_a_file_is_downloaded_from_staging_then_from_a_seek_in_the_tar(self):
        web = self.client()
        up = {**self.admin, **disposition("café ü.pdf")}
        web.post(FILES, PDF, content_type="application/pdf", headers=up)
        web.post(FILES, b"other", headers={**self.admin, **disposition("o.txt")})
        url = FILES + "/" + quote("café ü.pdf", safe="")
        digest = hashlib.sha512(PDF).hexdigest()

        # not in the tar yet: from the staging directory
        response = web.get(url, headers=self.admin)
        self.assertEqual(response.body, PDF)
        self.assertEqual(response.content_type, "application/pdf")
        self.assertEqual(response.etag, digest)
        self.assertIn(
            "filename*=UTF-8''caf%C3%A9%20%C3%BC.pdf",
            response.headers["Content-Disposition"],
        )
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(
            web.get(url, expect_errors=True).status_int, 401
        )  # who may not edit
        self.assertEqual(
            web.get(FILES + "/none", headers=self.admin, expect_errors=True).status_int,
            404,
        )

        # in the tar, among other files (the metadata, another file): a seek and the
        # length of the file, with staging gone to show where it comes from
        self.worker().process_pending("test_repo")
        shutil.rmtree(self.staging)
        response = web.get(url, headers=self.admin)
        self.assertEqual(response.body, PDF)
        self.assertEqual(response.content_length, len(PDF))
        self.assertEqual(web.get(FILES + "/o.txt", headers=self.admin).body, b"other")
        self.assertEqual(len(web.head(url, headers=self.admin).body), 0)

        # a part (Range), and a file that has not changed (ETag)
        part = web.get(url, headers={**self.admin, "Range": "bytes=70-1000069"})
        self.assertEqual(part.status_int, 206)
        self.assertEqual(part.body, PDF[70:1000070])
        self.assertEqual(part.headers["Content-Range"], f"bytes 70-1000069/{len(PDF)}")
        tail = web.get(url, headers={**self.admin, "Range": "bytes=-5"})
        self.assertEqual(tail.body, PDF[-5:])
        same = web.get(
            url, headers={**self.admin, "If-None-Match": f'"{digest}"'}, status=304
        )
        self.assertEqual(same.body, b"")

        # replaced, and the worker has not run: what the record says now, from staging
        newer = b"new content"
        web.put(url, newer, content_type="text/plain", headers=self.admin)
        response = web.get(url, headers=self.admin)
        self.assertEqual(response.body, newer)
        self.assertEqual(response.content_type, "text/plain")
        self.worker().process_pending("test_repo")
        shutil.rmtree(self.staging)
        self.assertEqual(web.get(url, headers=self.admin).body, newer)
        # and with no staging and nothing in the tar: gone
        gone = web.put(url, b"x", headers=self.admin)
        shutil.rmtree(self.staging)
        self.assertEqual(
            web.get(url, headers=self.admin, expect_errors=True).status_int, 404
        )
        self.assertEqual(gone.status_int, 200)

    def set_state(self, state: str) -> None:
        with self.application.new_store("test_repo") as store:
            graph = store.get("rec:person:1")
            node = graph.objects("rec:person:1", uri.HAS_FILE)[0]
            graph.replace(node, uri.STATE, Literal(state))
            store.put_multi(graph)

    def test_who_may_download_a_file_follows_its_state(self):
        with self.application.new_store("test_repo") as store:
            store.put_multi(
                MinimalPreset.user_dataset("rec:user:3", "reader", "reader pw", [])
            )
        web = self.client()
        web.post(FILES, b"abc", headers={**self.admin, **disposition("a.txt")})
        url = FILES + "/a.txt"
        readers = {
            "anonymous": {},
            "reader": basic("reader", "reader pw"),
            "editor": self.editor,
            "admin": self.admin,
        }
        # a file that has no state is Private
        wanted = {
            None: (401, 403, 200, 200),
            "Public": (200, 200, 200, 200),
            "Restricted": (401, 200, 200, 200),
            "Embargoed": (401, 200, 200, 200),
            "Private": (401, 403, 200, 200),
            "Expired": (401, 403, 200, 200),
            "Nonsense": (401, 403, 200, 200),
        }
        for state, statuses in wanted.items():
            if state is not None:
                self.set_state(state)
            found = []
            for headers in readers.values():
                response = web.get(url, headers=headers, expect_errors=True)
                found.append(response.status_int)
            self.assertEqual(tuple(found), statuses, state)
        # whoever may not view may not edit it either, and an editor still may
        self.assertEqual(
            web.put(
                url, b"x", headers=readers["reader"], expect_errors=True
            ).status_int,
            403,
        )
        self.assertEqual(web.put(url, b"x", headers=self.editor).status_int, 200)

    def test_a_file_in_the_tar_is_given_to_the_file_wrapper_of_the_server(self):
        web = self.client()
        web.post(FILES, PDF, headers={**self.admin, **disposition("w.pdf")})
        self.worker().process_pending("test_repo")
        shutil.rmtree(self.staging)
        app = make_config(self.settings).make_wsgi_app()
        bodies = []

        def spy(environ, start_response):
            body = app(environ, start_response)
            bodies.append(type(body).__name__)
            return body

        server = waitress.create_server(spy, host="127.0.0.1", port=0)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.close)
        address = f"http://127.0.0.1:{server.effective_port}{FILES}/w.pdf"

        def get(**headers):
            request = urllib.request.Request(address, headers={**self.admin, **headers})
            return urllib.request.urlopen(request, timeout=10)

        # a plain GET: the seek and the length are the server's, from the tar, which is
        # more than the file
        self.assertGreater(
            (self.storage.rglob("ocfl.tar").__next__()).stat().st_size, len(PDF)
        )
        with get() as response:
            self.assertEqual(response.headers["Content-Length"], str(len(PDF)))
            self.assertEqual(response.read(), PDF)
        self.assertEqual(bodies[-1], "ReadOnlyFileBasedBuffer")
        # a part is the iterator's
        with get(Range="bytes=5-99") as response:
            self.assertEqual(response.status, 206)
            self.assertEqual(response.read(), PDF[5:100])
        self.assertEqual(bodies[-1], "SliceIter")

    def test_a_slice_of_a_file_is_a_file_that_ends_where_the_part_ends(self):
        path = self.tmp / "tar"
        path.write_bytes(b"0123456789" * 10)
        # nothing is opened until it is read
        slice_ = BoundedTarSlice(self.tmp / "none", 20, 30)
        self.assertEqual(
            (slice_.tell(), slice_.seekable(), slice_.readable()), (0, True, True)
        )
        self.assertEqual(slice_.seek(0, 2), 30)
        self.assertEqual(slice_.read(), b"")
        slice_ = BoundedTarSlice(path, 23, 10)  # 3456789012
        self.assertEqual(slice_.read(4), b"3456")
        self.assertEqual(slice_.tell(), 4)
        self.assertEqual(slice_.read(), b"789012")  # not a byte past the end
        self.assertEqual(slice_.read(5), b"")
        self.assertEqual(slice_.seek(-3, 2), 7)
        self.assertEqual(slice_.read(1), b"0")
        self.assertEqual(slice_.seek(-2, 1), 6)
        self.assertEqual(slice_.seek(2), 2)
        self.assertEqual(slice_.read(2), b"56")
        for outside in [(-1, 0), (11, 0), (1, 2), (-11, 2), (-5, 1), (0, 9)]:
            with self.assertRaises(ValueError):
                slice_.seek(*outside)
        self.assertEqual(slice_.tell(), 4)  # a refused seek does not move
        # a position that is the part's own: another reader of the file moves it
        slice_.seek(0)
        slice_._tar().seek(50)
        self.assertEqual(slice_.read(3), b"345")
        # no file descriptor to give away: a server reads it through `read`
        self.assertFalse(hasattr(slice_, "fileno"))
        slice_.close()
        self.assertTrue(slice_.closed)
        with self.assertRaises(ValueError):
            slice_.read(1)
        with BoundedTarSlice(path, 0, 5) as inside:
            self.assertEqual(b"".join(SliceIter(inside, 2)), b"01234")
        # a part of the part, for a Range request
        whole = SliceIter(BoundedTarSlice(path, 23, 10), 4)
        self.assertEqual(b"".join(whole.app_iter_range(2, 7)), b"56789")
        whole = SliceIter(BoundedTarSlice(path, 23, 10), 4)
        self.assertEqual(b"".join(whole.app_iter_range(8, None)), b"12")
        whole = SliceIter(BoundedTarSlice(path, 23, 10), 4)
        self.assertEqual(b"".join(whole.app_iter_range(5, 99)), b"89012")
        whole = SliceIter(BoundedTarSlice(path, 23, 10), 4)
        self.assertEqual(b"".join(whole.app_iter_range(50, 99)), b"")
        # a tar that is cut short is an error, not a short file
        with self.assertRaises(OSError):
            BoundedTarSlice(path, 95, 10).read()


class TusTest(FilesCase):
    """The tus protocol, with the client of tuspy against a server of waitress."""

    def serve(self):
        app = make_config(self.settings).make_wsgi_app()
        server = waitress.create_server(app, host="127.0.0.1", port=0)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.close)
        return f"http://127.0.0.1:{server.effective_port}"

    def test_the_sizes_of_an_upload_and_of_its_chunks_are_limited(self):
        self.settings = {
            **self.settings,
            "gracia.max_upload_size": "2K",
            "gracia.tus.min_chunk_size": "100",
            "gracia.tus.max_chunk_size": "500",
        }
        host = self.serve()
        url = host + UPLOADS
        base = {**self.admin, "Tus-Resumable": "1.0.0"}
        named = {"Upload-Metadata": "filename " + base64.b64encode(b"a.txt").decode()}
        self.assertEqual(requests.options(url).headers["Tus-Max-Size"], str(2 * 1024))
        too_big = requests.post(url, headers={**base, "Upload-Length": "2049"})
        self.assertEqual(too_big.status_code, 413)
        made = requests.post(url, headers={**base, **named, "Upload-Length": "1000"})
        self.assertEqual(made.status_code, 201)
        location = made.headers["Location"]
        patch = {
            **base,
            "Content-Type": "application/offset+octet-stream",
            "Upload-Offset": "0",
        }
        # a chunk of the most is taken, more is not, and less than the least is not
        # unless it is what is left
        big = requests.patch(location, data=b"x" * 501, headers=patch)
        self.assertEqual(big.status_code, 413)
        small = requests.patch(location, data=b"x" * 99, headers=patch)
        self.assertEqual(small.status_code, 400)
        self.assertEqual(
            requests.head(location, headers=base).headers["Upload-Offset"], "0"
        )
        for offset in (0, 500):
            ok = requests.patch(
                location,
                data=b"x" * 500,
                headers={**patch, "Upload-Offset": str(offset)},
            )
            self.assertEqual(ok.status_code, 204)
        last = requests.post(url, headers={**base, **named, "Upload-Length": "550"})
        first = requests.patch(last.headers["Location"], data=b"y" * 500, headers=patch)
        self.assertEqual(first.status_code, 204)
        end = requests.patch(
            last.headers["Location"],
            data=b"y" * 50,  # less than the least, but what is left
            headers={**patch, "Upload-Offset": "500"},
        )
        self.assertEqual(end.status_code, 204)

    def test_chunk_sizes_that_do_not_go_together_stop_the_start(self):
        for bad in (
            {"gracia.tus.min_chunk_size": "10M", "gracia.tus.max_chunk_size": "1M"},
            {"gracia.tus.max_chunk_size": "100M"},  # more than a request is
            {"gracia.max_upload_size": "lots"},
        ):
            with self.assertRaises(ValueError):
                tus.limits(bad)
        self.assertEqual(
            tus.limits({}),
            tus.Limits(2 * 1024**3, 5 * 1024**2, 60 * 1024**2),
        )

    def test_a_file_is_uploaded_in_chunks_resumed_checked_and_ended_with_tus(self):
        self.settings = {**self.settings, "gracia.tus.min_chunk_size": "1"}
        host = self.serve()
        url = host + UPLOADS  # a file that no record has yet: the form that adds one
        client = TusClient(url, headers=self.admin)
        digest = hashlib.sha512(PDF).hexdigest()

        # what the server can do
        options = requests.options(url)
        self.assertEqual(options.status_code, 204)
        self.assertEqual(options.headers["Tus-Version"], "1.0.0")
        self.assertEqual(
            options.headers["Tus-Extension"], "creation,termination,checksum"
        )
        self.assertEqual(options.headers["Tus-Checksum-Algorithm"], "sha512")

        # a client of another version, and a client that may not edit
        old = requests.post(
            url, headers={**self.admin, "Tus-Resumable": "0.2.0", "Upload-Length": "3"}
        )
        self.assertEqual(old.status_code, 412)
        self.assertEqual(old.headers["Tus-Version"], "1.0.0")
        anonymous = requests.post(
            url, headers={"Tus-Resumable": "1.0.0", "Upload-Length": "3"}
        )
        self.assertEqual(anonymous.status_code, 401)

        # an upload in chunks, the first of them and then the rest by a client that
        # takes the upload up again (the url is what it kept)
        uploader = client.uploader(
            file_stream=io.BytesIO(PDF),
            chunk_size=400_000,
            metadata={"filename": "tus café.pdf", "filetype": "application/pdf"},
        )
        uploader.upload_chunk()
        self.assertEqual(uploader.offset, 400_000)
        again = client.uploader(
            file_stream=io.BytesIO(PDF), url=uploader.url, chunk_size=500_000
        )
        self.assertEqual(again.get_offset(), 400_000)  # a HEAD
        while again.offset < len(PDF):
            again.upload_chunk()
        self.assertEqual(again.offset, len(PDF))

        # the upload is complete: its file is staged under the hash that was made of the
        # chunks, and what it says is what the fields of a file are made of
        staged = self.staging / digest / quote("tus café.pdf", safe="")
        self.assertEqual(staged.read_bytes(), PDF)
        upload = next(self.uploads.iterdir())
        self.assertEqual([p.name for p in upload.iterdir()], ["upload.json"])
        info = requests.get(uploader.url, headers=self.admin)
        self.assertEqual(
            info.json(),
            {
                "fileName": "tus café.pdf",
                "fileHash": "sha512:" + digest,
                "fileByteSize": len(PDF),
                "fileFormat": "application/pdf",
            },
        )
        # it is not a file of the record: the form says so, when it is saved
        self.assertEqual(self.files_of(), {})
        head = requests.head(
            uploader.url, headers={**self.admin, "Tus-Resumable": "1.0.0"}
        )
        self.assertEqual(head.headers["Upload-Offset"], str(len(PDF)))
        self.assertEqual(head.headers["Upload-Length"], str(len(PDF)))
        # nobody else's upload, no upload that is none
        other = requests.get(url + "/" + "0" * 32, headers=self.admin)
        self.assertEqual(other.status_code, 404)
        self.assertEqual(
            requests.get(url + "/../../x", headers=self.admin).status_code, 404
        )

        # an upload with a checksum that is wrong is not taken, one that is right is
        base = {**self.admin, "Tus-Resumable": "1.0.0"}
        made = requests.post(
            url,
            headers={
                **base,
                "Upload-Length": "10",
                "Upload-Metadata": "filename " + base64.b64encode(b"sum.txt").decode(),
            },
        )
        self.assertEqual(made.status_code, 201)
        location = made.headers["Location"]
        patch = {
            **base,
            "Content-Type": "application/offset+octet-stream",
            "Upload-Offset": "0",
        }
        wrong = base64.b64encode(hashlib.sha512(b"other").digest()).decode()
        refused = requests.patch(
            location,
            data=b"0123456789"[:4],
            headers={**patch, "Upload-Checksum": "sha512 " + wrong},
        )
        self.assertEqual(refused.status_code, 460)
        self.assertEqual(
            requests.head(location, headers=base).headers["Upload-Offset"], "0"
        )
        self.assertEqual(
            requests.patch(
                location,
                data=b"0123",
                headers={**patch, "Upload-Checksum": "sha1 AAAA"},
            ).status_code,
            400,
        )
        right = base64.b64encode(hashlib.sha512(b"0123").digest()).decode()
        taken = requests.patch(
            location,
            data=b"0123",
            headers={**patch, "Upload-Checksum": "sha512 " + right},
        )
        self.assertEqual(
            (taken.status_code, taken.headers["Upload-Offset"]), (204, "4")
        )
        # the rules of the protocol: the offset, the type, more than there is
        self.assertEqual(
            requests.patch(location, data=b"4567", headers=patch).status_code, 409
        )
        self.assertEqual(
            requests.patch(
                location,
                data=b"4567",
                headers={**patch, "Upload-Offset": "4", "Content-Type": "text/plain"},
            ).status_code,
            415,
        )
        self.assertEqual(
            requests.patch(
                location, data=b"456789ab", headers={**patch, "Upload-Offset": "4"}
            ).status_code,
            413,
        )
        done = requests.patch(
            location, data=b"456789", headers={**patch, "Upload-Offset": "4"}
        )
        self.assertEqual(done.headers["Upload-Offset"], "10")
        whole = hashlib.sha512(b"0123456789").hexdigest()
        self.assertEqual((self.staging / whole / "sum.txt").read_bytes(), b"0123456789")

        # termination, and an empty file
        ended = requests.post(
            url,
            headers={
                **base,
                "Upload-Length": "5",
                "Upload-Metadata": "filename " + base64.b64encode(b"gone.txt").decode(),
            },
        )
        self.assertEqual(
            requests.delete(ended.headers["Location"], headers=base).status_code, 204
        )
        self.assertEqual(
            requests.head(ended.headers["Location"], headers=base).status_code, 404
        )
        empty = requests.post(
            url,
            headers={
                **base,
                "Upload-Length": "0",
                "Upload-Metadata": "filename "
                + base64.b64encode(b"empty.txt").decode(),
            },
        )
        self.assertEqual(empty.status_code, 201)
        self.assertEqual(
            requests.get(empty.headers["Location"], headers=self.admin).json()[
                "fileByteSize"
            ],
            0,
        )
        # no name, a name that cannot be one
        for metadata in [
            "",
            "filename " + base64.b64encode(b"..").decode(),
            "filename !!",
        ]:
            bad = requests.post(
                url, headers={**base, "Upload-Length": "1", "Upload-Metadata": metadata}
            )
            self.assertEqual(bad.status_code, 400, metadata)

        # who may upload: editors, and not those who are not known
        mine = requests.post(
            url,
            headers={
                **{"Tus-Resumable": "1.0.0", "Upload-Length": "1"},
                **self.editor,
                "Upload-Metadata": "filename " + base64.b64encode(b"ed.txt").decode(),
            },
        )
        self.assertEqual(mine.status_code, 201)
        # tus is at the uploads of the repository and only there: the files of a record
        # take a file in one request, and what is posted there is not an upload
        record_url = host + FILES
        for method in (requests.post, requests.options):
            refused = method(
                record_url,
                headers={**base, "Upload-Length": "1"},
            )
            self.assertNotIn("Tus-Version", refused.headers)
            self.assertNotEqual(refused.status_code, 201)
        self.assertEqual(
            requests.post(
                record_url,
                headers={
                    **base,
                    "Upload-Length": "1",
                    "Upload-Metadata": "filename "
                    + base64.b64encode(b"r.txt").decode(),
                },
            ).status_code,
            400,  # a post that has no Content-Disposition
        )
        # and the uploads are not files of a record: a post there is not a file
        plain = requests.post(
            url,
            data=b"x",
            headers={**self.admin, **disposition("p.txt")},
        )
        self.assertEqual(plain.status_code, 404)
        self.assertEqual(self.files_of(), {})


class FileFormTest(FilesCase):
    """The hash of a file in the form of a record is a field to upload the file with:
    the files are uploaded to the repository, wait under their SHA-512, and belong to the
    record when it is saved, whether it is new or not."""

    def upload_by_tus(self, web, body: bytes, name: str) -> str:
        base = {**self.admin, "Tus-Resumable": "1.0.0"}
        metadata = ",".join(
            [
                "filename " + base64.b64encode(name.encode()).decode(),
                "filetype " + base64.b64encode(b"text/plain").decode(),
            ]
        )
        made = web.post(
            UPLOADS,
            headers={
                **base,
                "Upload-Length": str(len(body)),
                "Upload-Metadata": metadata,
            },
        )
        self.assertEqual(made.status_int, 201)
        done = web.patch(
            made.headers["Location"],
            body,
            content_type="application/offset+octet-stream",
            headers={**base, "Upload-Offset": "0"},
        )
        self.assertEqual(done.status_int, 204)
        return made.headers["Location"]

    @staticmethod
    def with_items(pairs: list, items: list) -> list:
        """The fields of a form with these files as the nodes of the sequence (what the
        browser sends when the Add button and the script have made them)."""
        found = []
        for name, value in pairs:
            if (name, value) == ("__end__", "hasFile:sequence"):
                for item in items:
                    found.append(("__start__", "item:mapping"))
                    found.extend(item.items())
                    found.append(("__end__", "item:mapping"))
            found.append((name, value))
        return found

    @staticmethod
    def without_items(pairs: list) -> list:
        """The fields of a form without the nodes of its files that it has (what the
        browser sends when the x of every bar has been pressed)."""
        found = []
        inside = False
        for name, value in pairs:
            if (name, value) == ("__end__", "hasFile:sequence"):
                inside = False
            if not inside:
                found.append((name, value))
            if (name, value) == ("__start__", "hasFile:sequence"):
                inside = True
        return found

    def save(self, web, path: str, page, items: list, empty: bool = False, **fields):
        form = page.forms[0]
        for name, value in fields.items():
            form[name] = value
        fields_sent = form.submit_fields()
        if empty:
            fields_sent = self.without_items(fields_sent)
        pairs = self.with_items(fields_sent, items)
        pairs.append(("save", "save"))
        return web.post(path, pairs, headers=self.admin, expect_errors=True)

    def info_of(self, name: str, body: bytes, format: str = "text/plain") -> dict:
        return {
            "fileName": name,
            "fileHash": "sha512:" + hashlib.sha512(body).hexdigest(),
            "fileByteSize": str(len(body)),
            "fileFormat": format,
            "state": "Public",
        }

    def test_the_hash_is_a_field_to_upload_with_and_the_files_are_saved_with_the_record(
        self,
    ):
        web = self.client()
        # the scripts are on every page of a record, also where no file is yet: a node
        # that is added has the field
        for path in ("/test_repo/person/1/edit", "/test_repo/person/add"):
            page = web.get(path, headers=self.admin)
            scripts = "\n".join(s["src"] for s in page.html.select("script[src]"))
            self.assertIn("vendor/tus-js-client/tus.min.js", scripts)
            self.assertLess(scripts.index("tus.min.js"), scripts.index("files.js"))
            self.assertIsNone(page.html.select_one(".file-dropzone"))  # no tab widget
        self.assertEqual(page.html.select(".file-upload"), [])  # no node yet

        # the node that the Add button asks for has it, also in the form that adds
        for path, where in [
            ("/test_repo/person/add", "/test_repo/person/sequence"),
            ("/test_repo/person/1/edit", "/test_repo/person/1/sequence"),
        ]:
            page = web.get(path, headers=self.admin)
            pairs = page.forms[0].submit_fields()
            pairs += [("sequence", "hasFile"), ("action", "add")]
            added = web.post(where, pairs, headers=self.admin)
            zone = added.html.select_one(".file-upload")
            self.assertTrue(zone["data-upload-url"].endswith(UPLOADS), path)
            self.assertEqual(zone["data-chunk-size"], str(60 * 1024 * 1024))
            # until there is a file only the place to drop one on is shown: the name is
            # there, hidden, and has nothing yet
            self.assertEqual(zone["data-state"], "empty")
            name_input = zone.select_one("input[name=fileName]")
            self.assertEqual((name_input["type"], name_input["value"]), ("hidden", ""))
            self.assertEqual(len(zone.select("input[name=fileName]")), 1)
            self.assertIn("hidden", zone.select_one(".file-upload-named").attrs)
            drop = zone.select_one(".file-upload-drop")  # the whole place is a button
            self.assertEqual((drop["role"], drop["tabindex"]), ("button", "0"))
            self.assertIsNone(zone.select_one(".file-upload-choose"))
            self.assertEqual(drop.text.strip(), "Upload a new file")
            self.assertIsNotNone(zone.select_one("input[type=file][aria-label]"))
            # there is nothing to view yet
            view = zone.select_one("a.file-upload-view")
            self.assertEqual((view.text.strip(), view["target"]), ("View", "_blank"))
            self.assertIn("hidden", view.attrs)
            self.assertNotIn("href", view.attrs)
            # the hash is hidden, the size is shown for people (it is not changed) and
            # sent as the number
            node = zone.find_parent(class_="blank-node")
            self.assertEqual(node.select_one("[name=fileHash]")["type"], "hidden")
            self.assertEqual(node.select_one("[name=fileByteSize]")["type"], "hidden")
            self.assertIn("disabled", node.select_one(".file-size").attrs)
            self.assertNotIn("name", node.select_one(".file-size").attrs)
            # no descriptions on the form of a file, but the one of the state
            self.assertNotIn("with its extension", node.text)
            self.assertNotIn("The size of the file", node.text)
            self.assertNotIn("The digest of the file", node.text)
            self.assertNotIn("The media type", node.text)
            self.assertEqual(len(node.select("p.form-text")), 1)  # the state's
            self.assertIn("Who can read the file", str(node))
            self.assertIsNotNone(node.select_one("[name=fileFormat]"))
            # the state has to be chosen: none is chosen to begin with
            state = node.select_one("select[name=state]")
            self.assertEqual(
                [o["value"] for o in state.select("option")],
                ["Public", "Restricted", "Embargoed", "Private", "Expired"],
            )
            self.assertEqual(state.select_one("option[selected]")["value"], "Public")

        # a record is added with a file: it is uploaded first, it is not a file of
        # anything, and when the form is saved the record finds it by its hash
        body = b"for a record that is not saved"
        self.upload_by_tus(web, body, "new.txt")
        self.assertEqual(self.files_of(), {})
        page = web.get("/test_repo/person/add", headers=self.admin)
        saved = self.save(
            web,
            "/test_repo/person/add",
            page,
            [self.info_of("new.txt", body)],
            name="Grace Hopper",
        )
        self.assertEqual(saved.status_int, 302, saved.text[:2000])
        slug = saved.headers["Location"].split("/person/")[1].split("/")[0]
        number = self.number_of(slug)
        record = f"rec:person:{number}"
        stored = self.files_of(record)["new.txt"]
        digest = hashlib.sha512(body).hexdigest()
        self.assertEqual(stored[uri.FILE_HASH].value, "sha512:" + digest)
        self.assertEqual(stored[uri.FILE_BYTE_SIZE].datatype.value, XSD + "integer")
        # the worker puts it in the tar of the new record, from staging
        self.worker().process_pending("test_repo")
        tar = OcflTarStore(repository_root(self.storage, "test_repo"), sync_each=False)
        self.assertEqual(tar.current_sha512(record, logical_path("new.txt")), digest)
        # and it is there to download
        response = web.get(
            f"/test_repo/person/{slug}/files/new.txt", headers=self.admin
        )
        self.assertEqual(response.body, body)

        # the form of a record that has a file: its name is not changed, the place
        # replaces the file, the size is read as a person reads it, and the tab counts
        page = web.get(f"/test_repo/person/{slug}/edit", headers=self.admin)
        zone = page.html.select_one(".file-upload")
        self.assertEqual(zone["data-state"], "saved")
        self.assertEqual(
            zone["data-saved-hash"], "sha512:" + hashlib.sha512(body).hexdigest()
        )
        self.assertNotIn("hidden", zone.select_one(".file-upload-drop").attrs)
        # with a file its name is shown, disabled (grey, and not to be changed), with the
        # View button; the hidden field sends it, as a browser does not send a disabled one
        named = zone.select_one(".file-upload-named")
        self.assertNotIn("hidden", named.attrs)
        shown = named.select_one("input.file-upload-name")
        self.assertIn("disabled", shown.attrs)
        self.assertNotIn("name", shown.attrs)
        self.assertEqual(shown["value"], "new.txt")
        sent = zone.select("input[name=fileName]")
        self.assertEqual(
            [(i["type"], i["value"]) for i in sent], [("hidden", "new.txt")]
        )
        self.assertEqual(
            zone.select_one(".file-upload-drop").text.strip(),
            "Replace the existing file",
        )
        node = zone.find_parent(class_="blank-node")
        self.assertEqual(node.select_one(".file-size")["value"], "30 B")
        self.assertEqual(node.select_one("[name=fileByteSize]")["value"], "30")
        self.assertEqual(
            node.select_one("select[name=state] option[selected]")["value"], "Public"
        )
        view = zone.select_one("a.file-upload-view")
        self.assertNotIn("hidden", view.attrs)
        self.assertTrue(view["href"].endswith(f"/{slug}/files/new.txt?inline=1"))
        # the x of a file marks it deleted (a hidden deletedAt, an Undelete button over the node
        # and where it refers to, which is shown there and sent once), it does not ask the server
        # to take the node away (that is a button of the scripts)
        delete = node.select_one(":scope > button.file-delete")
        self.assertNotIn("hx-post", delete.attrs)
        self.assertIn("hx-post", node.select_one(":scope > button.file-remove").attrs)
        self.assertEqual(
            [i["type"] for i in node.select("input[name=deletedAt]")], ["hidden"]
        )
        self.assertNotIn("file-deleted", node["class"])
        self.assertIn("hidden", node.select_one(".file-node-overlay").attrs)
        self.assertEqual(node.select_one(".file-undelete").text.strip(), "Undelete")
        self.assertEqual(node.select_one(".file-purge").text.strip(), "Purge File")
        redirect = node.select(
            ".file-node-overlay .file-reference input[name=fileRedirectLocation]"
        )
        self.assertEqual(len(redirect), 1)
        self.assertEqual(len(node.select("input[name=fileRedirectLocation]")), 1)
        count = page.html.select_one(".tab-count")
        self.assertEqual(count.text, "(1)")
        self.assertEqual(count["data-count-of"], "nodes-hasFile")
        self.assertEqual(
            web.get("/test_repo/person/add", headers=self.admin)
            .html.select_one(".tab-count")
            .text,
            "(0)",
        )
        self.assertEqual(
            [t.text for t in page.html.select(".tab-title")],
            ["Person", "Files", "Record"],
        )

        # a file is added to a record that is there, and the same file may be a file of
        # another record: the bytes are the same, so is the hash
        other = b"added to record 1"
        self.upload_by_tus(web, other, "added.txt")
        page = web.get("/test_repo/person/1/edit", headers=self.admin)
        saved = self.save(
            web, "/test_repo/person/1/edit", page, [self.info_of("added.txt", other)]
        )
        self.assertEqual(saved.status_int, 302, saved.text[:2000])
        self.assertIn("added.txt", self.files_of())

        # a state is chosen, and a file that has no file is refused: nothing is saved
        page = web.get("/test_repo/person/1/edit", headers=self.admin)
        item = self.info_of("added.txt", other)
        # a file that is uploaded and not saved yet is shown with its name, and is not
        # offered to be replaced: the form that is sent back (with what is wrong) has it so
        fresh = self.info_of("fresh.txt", b"uploaded, not saved", "text/plain")
        pending = self.save(
            web, "/test_repo/person/1/edit", page, [{**fresh, "state": ""}]
        )
        self.assertEqual(pending.status_int, 200)
        zones = {
            z.select_one(".file-upload-value")["value"]: z
            for z in pending.html.select(".file-upload")
        }
        zone = zones["fresh.txt"]
        self.assertEqual(zone["data-state"], "pending")
        self.assertEqual(zone["data-saved-hash"], "")
        self.assertNotIn("hidden", zone.select_one(".file-upload-named").attrs)
        self.assertIn("hidden", zone.select_one(".file-upload-drop").attrs)
        self.assertEqual(zones["added.txt"]["data-state"], "saved")  # the one saved
        no_state = self.save(
            web, "/test_repo/person/1/edit", page, [{**item, "state": ""}]
        )
        self.assertEqual(no_state.status_int, 200)
        self.assertIn("Required", no_state.text)
        empty = {
            "fileName": "nothing.txt",
            "fileHash": "",
            "fileByteSize": "",
            "fileFormat": "",
        }
        no_file = self.save(
            web, "/test_repo/person/1/edit", page, [{**empty, "state": "Public"}]
        )
        self.assertEqual(no_file.status_int, 200)
        self.assertIn("There is no file yet", no_file.text)
        self.assertNotIn("nothing.txt", self.files_of())

        # a name twice, and a name that is no name, are refused and nothing is saved
        page = web.get("/test_repo/person/1/edit", headers=self.admin)
        item = self.info_of("added.txt", other)
        twice = self.save(web, "/test_repo/person/1/edit", page, [item, item])
        self.assertEqual(twice.status_int, 200)
        self.assertIn("two files named added.txt", twice.text)
        slash = self.save(
            web,
            "/test_repo/person/1/edit",
            page,
            [{**item, "fileName": "a/b.txt"}],
        )
        self.assertEqual(slash.status_int, 200)
        self.assertIn("a/b.txt", slash.text)

    def test_a_file_in_one_request_is_no_bigger_than_the_limit_of_a_request(self):
        self.settings = {
            **self.settings,
            "gracia.max_request_body_size": "1K",
            "gracia.tus.max_chunk_size": "1K",
            "gracia.tus.min_chunk_size": "1K",
        }
        web = self.client()
        small = web.post(
            FILES, b"x" * 1024, headers={**self.admin, **disposition("s.txt")}
        )
        self.assertEqual(small.status_int, 201)
        big = web.post(
            FILES,
            b"x" * 1025,
            headers={**self.admin, **disposition("b.txt")},
            expect_errors=True,
        )
        self.assertEqual(big.status_int, 413)
        self.assertIn("tus", big.text)
        self.assertEqual(
            web.put(
                FILES + "/s.txt", b"y" * 1025, headers=self.admin, expect_errors=True
            ).status_int,
            413,
        )
        self.assertEqual(list(self.files_of()), ["s.txt"])
        self.assertEqual([p.name for p in self.uploads.iterdir()], [])

    def test_tus_may_be_used_by_those_who_may_add_or_edit(self):
        def view(allowed: set):
            request = SimpleNamespace(
                has_permission=lambda name, context: name in allowed
            )
            return FileView(None, request)

        view({"edit"}).tus_permit()
        view({"add"}).tus_permit()  # a form that adds a record uploads first
        view({"add", "edit", "view"}).tus_permit()
        for refused in (set(), {"view"}, {"delete", "manage"}):
            with self.assertRaises(HTTPForbidden):
                view(refused).tus_permit()

    def test_a_size_is_shown_as_a_person_reads_it(self):
        for size, text in [
            (0, "0 B"),
            (999, "999 B"),
            (1000, "1 kB"),
            (1500, "1.5 kB"),
            (3_800_000, "3.8 MB"),
            (3_840_000, "3.8 MB"),
            (999_999, "1 MB"),
            (2_000_000_000, "2 GB"),
            (7 * 10**12, "7 TB"),
        ]:
            self.assertEqual(human_size(size), text, size)

    def test_a_file_is_shown_in_a_tab_only_when_it_cannot_run_as_a_page(self):
        web = self.client()
        kinds = {
            "a.pdf": ("application/pdf", True),
            "b.png": ("image/png", True),
            "c.txt": ("text/plain; charset=utf-8", True),
            "d.mp4": ("video/mp4", True),
            "e.html": ("text/html", False),
            "f.svg": ("image/svg+xml", False),
            "g.js": ("application/javascript", False),
        }
        for name, (kind, _inline) in kinds.items():
            web.post(
                FILES,
                b"x",
                content_type=kind,
                headers={**self.admin, **disposition(name)},
            )
        for name, (_kind, inline) in kinds.items():
            plain = web.get(f"{FILES}/{name}", headers=self.admin)
            self.assertTrue(
                plain.headers["Content-Disposition"].startswith("attachment")
            )
            asked = web.get(f"{FILES}/{name}?inline=1", headers=self.admin)
            how = asked.headers["Content-Disposition"].split(";")[0]
            self.assertEqual(how, "inline" if inline else "attachment", name)
            self.assertEqual(asked.headers["X-Content-Type-Options"], "nosniff")

    def test_an_upload_that_is_complete_can_be_looked_at_before_it_is_saved(self):
        web = self.client()
        body = b"%PDF-1.4 a file that no record has yet"
        base = {**self.admin, "Tus-Resumable": "1.0.0"}
        metadata = ",".join(
            [
                "filename " + base64.b64encode(b"look.pdf").decode(),
                "filetype " + base64.b64encode(b"application/pdf").decode(),
            ]
        )
        made = web.post(
            UPLOADS,
            headers={
                **base,
                "Upload-Length": str(len(body)),
                "Upload-Metadata": metadata,
            },
        )
        location = made.headers["Location"]
        # not yet: it is not complete
        self.assertEqual(
            web.get(
                location + "/content", headers=self.admin, expect_errors=True
            ).status_int,
            409,
        )
        web.patch(
            location,
            body,
            content_type="application/offset+octet-stream",
            headers={**base, "Upload-Offset": "0"},
        )
        shown = web.get(location + "/content?inline=1", headers=self.admin)
        self.assertEqual(shown.body, body)
        self.assertEqual(shown.content_type, "application/pdf")
        self.assertTrue(shown.headers["Content-Disposition"].startswith("inline"))
        saved = web.get(location + "/content", headers=self.admin)
        self.assertTrue(saved.headers["Content-Disposition"].startswith("attachment"))
        # those who may not look at what is private do not
        self.assertEqual(
            web.get(location + "/content", expect_errors=True).status_int, 401
        )

    def test_a_file_is_taken_away_from_a_record_with_nothing_else_to_do(self):
        web = self.client()
        body = b"a file that goes away again"
        self.upload_by_tus(web, body, "gone.txt")
        page = web.get("/test_repo/person/1/edit", headers=self.admin)
        saved = self.save(
            web, "/test_repo/person/1/edit", page, [self.info_of("gone.txt", body)]
        )
        self.assertEqual(saved.status_int, 302)
        self.worker().process_pending("test_repo")
        tar = OcflTarStore(repository_root(self.storage, "test_repo"), sync_each=False)
        digest = hashlib.sha512(body).hexdigest()
        before = tar.current_sha512("rec:person:1", "metadata.nt")
        self.assertEqual(
            tar.current_sha512("rec:person:1", logical_path("gone.txt")), digest
        )

        # the node is taken away (the x of its bar) and the record is saved
        page = web.get("/test_repo/person/1/edit", headers=self.admin)
        saved = self.save(web, "/test_repo/person/1/edit", page, [], empty=True)
        self.assertEqual(saved.status_int, 302)
        self.assertEqual(self.files_of(), {})
        with self.assertNoLogs("gracia.change_events", logging.ERROR):
            self.worker().process_pending("test_repo")
        # the record has no file now: a new version of its metadata, and the version
        # before it, with the file, is still in the tar: its bytes are not lost
        self.assertNotEqual(tar.current_sha512("rec:person:1", "metadata.nt"), before)
        _entry, chunks = tar.prepare_asset_stream("rec:person:1", "metadata.nt")
        self.assertNotIn(b"hasFile", b"".join(chunks))
        self.assertEqual(
            tar.current_sha512("rec:person:1", logical_path("gone.txt")), digest
        )
        # and the name can be a file again, with other content
        again = b"another file under the name of the one that went"
        self.upload_by_tus(web, again, "gone.txt")
        page = web.get("/test_repo/person/1/edit", headers=self.admin)
        saved = self.save(
            web, "/test_repo/person/1/edit", page, [self.info_of("gone.txt", again)]
        )
        self.assertEqual(saved.status_int, 302)
        self.worker().process_pending("test_repo")
        self.assertEqual(
            tar.current_sha512("rec:person:1", logical_path("gone.txt")),
            hashlib.sha512(again).hexdigest(),
        )


LDP = "http://www.w3.org/ns/ldp#"
AS = "https://www.w3.org/ns/activitystreams#"
DCTERMS = "http://purl.org/dc/terms/"


class FilesLdpTest(FilesCase):
    """The files of a record as Linked Data Platform resources: the container is a
    BasicContainer, a file is a non-RDF source at its http address."""

    def triples(self, response) -> set:
        return {
            (q.subject.value, q.predicate.value, q.object.value)
            for q in ox.parse(
                response.body, format=ox.RdfFormat.TURTLE, base_iri=response.request.url
            )
        }

    def make(self, web, name: str, body: bytes, state: str):
        made = web.post(
            FILES,
            body,
            content_type="text/plain",
            headers={**self.admin, "Slug": quote(name, safe="")},
        )
        self.assertEqual(made.status_int, 201)
        with self.application.new_store("test_repo") as store:
            graph = store.get("rec:person:1")
            node = next(
                n
                for n in graph.objects("rec:person:1", uri.HAS_FILE)
                if graph.value(n, uri.FILE_NAME).value == name
            )
            graph.replace(node, uri.STATE, Literal(state))
            store.put_multi(graph)
        return made

    def test_the_files_are_a_basic_container_of_non_rdf_sources(self):
        web = self.client()
        turtle = {"Accept": "text/turtle"}
        made = self.make(web, "a b.txt", b"alpha", "Private")
        self.make(web, "b.txt", b"bravo", "Public")

        files = "/test_repo/person/ada/files"  # the record has its slug now
        # a post with a Slug is a file: where it is, what it is, and its etag
        self.assertEqual(
            made.headers["Location"], "http://localhost" + files + "/a%20b.txt"
        )
        links = made.headers.getall("Link")
        self.assertIn(f'<{LDP}NonRDFSource>; rel="type"', links)
        self.assertEqual(
            made.headers["ETag"], f'"{hashlib.sha512(b"alpha").hexdigest()}"'
        )
        self.assertEqual(
            web.post(
                files, b"x", headers={**self.admin, "Slug": "b.txt"}, expect_errors=True
            ).status_int,
            409,
        )
        self.assertEqual(
            web.post(files, b"x", headers=self.admin, expect_errors=True).status_int,
            400,
        )  # no name

        # the container: a BasicContainer that contains the files by their http uris
        container = "http://localhost" + files + "/"
        listed = web.get(files + "/", headers={**self.admin, **turtle})
        found = self.triples(listed)
        self.assertIn((container, uri.RDF_TYPE, LDP + "BasicContainer"), found)
        contains = {o for s, p, o in found if p == LDP + "contains"}
        self.assertEqual(contains, {container + "a%20b.txt", container + "b.txt"})
        self.assertIn((container + "b.txt", uri.RDF_TYPE, LDP + "NonRDFSource"), found)
        self.assertIn((container + "b.txt", uri.FILE_BYTE_SIZE, "5"), found)
        self.assertIn((container + "b.txt", uri.FILE_FORMAT, "text/plain"), found)
        self.assertIn(
            f'<{LDP}BasicContainer>; rel="type"', listed.headers.getall("Link")
        )
        self.assertEqual(listed.headers["Accept-Post"], "*/*")
        self.assertEqual(listed.headers["Allow"], "GET, HEAD, OPTIONS, POST")
        # what is not for everyone is not listed for who may not view it
        anonymous = web.get(files + "/", headers=turtle)
        contains = {o for s, p, o in self.triples(anonymous) if p == LDP + "contains"}
        self.assertEqual(contains, {container + "b.txt"})
        self.assertEqual(anonymous.headers["Allow"], "GET, HEAD, OPTIONS")
        self.assertNotIn("Accept-Post", anonymous.headers)
        # JSON-LD too, the etag, a cache, HEAD, and what is not a type
        self.assertEqual(
            web.get(
                files + "/", headers={"Accept": "application/ld+json"}
            ).content_type,
            "application/ld+json",
        )
        etag = listed.headers["ETag"]
        self.assertEqual(
            web.get(
                files + "/",
                headers={**self.admin, **turtle, "If-None-Match": etag},
                status=304,
            ).body,
            b"",
        )
        self.assertEqual(
            web.head(files + "/", headers={**self.admin, **turtle}).headers["ETag"],
            etag,
        )
        self.assertEqual(
            web.get(
                files + "/", headers={"Accept": "image/png"}, expect_errors=True
            ).status_int,
            406,
        )
        self.assertEqual(
            web.get(files + "/shacl", headers=turtle, expect_errors=True).status_int,
            404,
        )
        # the container is not written: only a file is added to it
        options = web.options(files + "/", headers=self.admin)
        self.assertEqual(options.status_int, 204)
        self.assertEqual(options.headers["Allow"], "GET, HEAD, OPTIONS, POST")
        for method in (web.put, web.patch, web.delete):
            refused = method(files + "/", headers=self.admin, expect_errors=True)
            self.assertEqual(refused.status_int, 405)
            self.assertEqual(refused.headers["Allow"], "GET, HEAD, OPTIONS, POST")

        # a file: its content, at its http uri, and what LDP says of it
        a = files + "/a%20b.txt"
        got = web.get(a, headers=self.admin)
        self.assertEqual(got.body, b"alpha")
        self.assertEqual(got.headers["ETag"], made.headers["ETag"])
        self.assertIn(f'<{LDP}Resource>; rel="type"', got.headers.getall("Link"))
        self.assertIn(f'<{LDP}NonRDFSource>; rel="type"', got.headers.getall("Link"))
        self.assertEqual(
            web.head(a, headers=self.admin).headers["ETag"], made.headers["ETag"]
        )
        options = web.options(a, headers=self.admin)
        self.assertEqual(options.headers["Allow"], "GET, HEAD, OPTIONS, PUT, DELETE")
        self.assertEqual(options.headers["Accept-Put"], "*/*")
        self.assertIn(
            f'<{LDP}NonRDFSource>; rel="type"', options.headers.getall("Link")
        )
        public = web.options(files + "/b.txt")  # who may only read
        self.assertEqual(public.headers["Allow"], "GET, HEAD, OPTIONS")
        self.assertNotIn("Accept-Put", public.headers)
        # a file is replaced, not patched
        patched = web.patch(a, b"x", headers=self.admin, expect_errors=True)
        self.assertEqual(patched.status_int, 405)
        self.assertIn("PUT", patched.headers["Allow"])
        # PUT replaces the content: If-Match is the ETag that was read
        wrong = web.put(
            a, b"new", headers={**self.admin, "If-Match": '"nope"'}, expect_errors=True
        )
        self.assertEqual(wrong.status_int, 412)
        self.assertEqual(web.get(a, headers=self.admin).body, b"alpha")
        put = web.put(
            a, b"charlie", headers={**self.admin, "If-Match": made.headers["ETag"]}
        )
        self.assertEqual(put.status_int, 200)
        self.assertEqual(
            put.headers["ETag"], f'"{hashlib.sha512(b"charlie").hexdigest()}"'
        )
        self.assertEqual(web.get(a, headers=self.admin).body, b"charlie")
        self.assertEqual(
            web.put(a, b"x", expect_errors=True).status_int, 401
        )  # who may not edit

        # DELETE takes the file away from the record, and there is nothing else to do
        self.assertEqual(web.delete(a, expect_errors=True).status_int, 401)
        stale = web.delete(
            a,
            headers={**self.admin, "If-Match": made.headers["ETag"]},
            expect_errors=True,
        )
        self.assertEqual(stale.status_int, 412)
        self.assertEqual(self.files_of().keys(), {"a b.txt", "b.txt"})
        gone = web.delete(a, headers={**self.admin, "If-Match": put.headers["ETag"]})
        self.assertEqual(gone.status_int, 204)
        self.assertEqual(self.files_of().keys(), {"b.txt"})
        self.assertEqual(
            web.get(a, headers=self.admin, expect_errors=True).status_int, 404
        )
        self.assertEqual(
            web.delete(a, headers=self.admin, expect_errors=True).status_int, 404
        )
        after = web.get(files + "/", headers={**self.admin, **turtle})
        contains = {o for s, p, o in self.triples(after) if p == LDP + "contains"}
        self.assertEqual(contains, {container + "b.txt"})
        with self.assertNoLogs("gracia.change_events", logging.ERROR):
            self.worker().process_pending("test_repo")

    def change(self, name: str, **edits):
        """What the record says of a file, changed directly: a predicate (by its name in
        `uri`) and the term it gets, or None to take it away. The times that the server
        makes are made, as a save does."""
        with self.application.new_store("test_repo") as store:
            graph = store.get("rec:person:1")
            node = next(
                n
                for n in graph.objects("rec:person:1", uri.HAS_FILE)
                if graph.value(n, uri.FILE_NAME).value == name
            )
            for predicate, term in edits.items():
                graph.replace(node, getattr(uri, predicate), term)
            stamp_files(graph, "rec:person:1")
            store.put_multi(graph)

    def test_a_deleted_file_is_gone_or_has_moved_and_an_embargoed_one_is_forbidden(
        self,
    ):
        web = self.client()
        turtle = {"Accept": "text/turtle"}
        self.make(web, "a.txt", b"alpha", "Public")
        self.make(web, "b.txt", b"bravo", "Public")
        web.follow = False  # a 301 is what is asked about
        files = "/test_repo/person/ada/files"
        base = "http://localhost" + files
        # the time that a file was added is made when it has a hash
        stamped = self.files_of()["a.txt"][uri.FILE_CREATED_AT]
        self.assertTrue(is_datetime(stamped.value))
        self.assertEqual(
            stamped.datatype.value, "http://www.w3.org/2001/XMLSchema#dateTime"
        )

        # a file that is deleted: what the form says ("now") becomes the time here, and
        # the file is gone, with a tombstone, and no longer in the container
        self.change("a.txt", DELETED_AT=Literal("now"))
        deleted = self.files_of()["a.txt"][uri.DELETED_AT]
        self.assertTrue(is_datetime(deleted.value))
        self.assertNotEqual(deleted.value, "now")
        gone = web.get(files + "/a.txt", headers=turtle, expect_errors=True)
        self.assertEqual(gone.status_int, 410)
        self.assertTrue(gone.headers["Content-Type"].startswith("text/turtle"))
        found = self.triples(gone)
        tombstone = base + "/a.txt"
        self.assertIn((tombstone, uri.RDF_TYPE, AS + "Tombstone"), found)
        self.assertIn((tombstone, AS + "deleted", deleted.value), found)
        self.assertEqual({p for _s, p, _o in found if "isReplacedBy" in p}, set())
        listed = web.get(files + "/", headers={**self.admin, **turtle})
        contains = {o for s, p, o in self.triples(listed) if p == LDP + "contains"}
        self.assertEqual(contains, {base + "/b.txt"})
        self.assertEqual(
            web.get(files + "/b.txt", headers=self.admin).body, b"bravo"
        )  # the others are as they were

        # a deleted file that says where it went: moved for good, to the address of
        # the source (a file of the record is stored as `file:files/<name>`)
        self.change("a.txt", FILE_REDIRECT_LOCATION=NamedNode("file:files/b.txt"))
        moved = web.get(files + "/a.txt", headers=turtle, expect_errors=True)
        self.assertEqual(moved.status_int, 301)
        self.assertEqual(moved.headers["Location"], base + "/b.txt")
        self.assertIn(
            (tombstone, DCTERMS + "isReplacedBy", base + "/b.txt"), self.triples(moved)
        )
        self.change("a.txt", FILE_REDIRECT_LOCATION=NamedNode("https://example.org/a"))
        elsewhere = web.get(files + "/a.txt", headers=turtle, expect_errors=True)
        self.assertEqual(elsewhere.headers["Location"], "https://example.org/a")
        # what is not for someone to view is not said to them to be gone
        self.change("a.txt", STATE=Literal("Private"))
        self.assertIn(
            web.get(files + "/a.txt", expect_errors=True).status_int, (401, 403)
        )
        self.change("a.txt", STATE=Literal("Public"), DELETED_AT=None)  # taken back
        self.assertEqual(web.get(files + "/a.txt", headers=self.admin).body, b"alpha")

        # an embargo that is still to end: forbidden to all but editors, and when to
        # come back is an HTTP-date; the file stays in the container
        self.change(
            "b.txt",
            STATE=Literal("Embargoed"),
            EMBARGO_UNTIL=Literal(
                "2999-01-01",
                datatype=NamedNode("http://www.w3.org/2001/XMLSchema#date"),
            ),
        )
        refused = web.get(files + "/b.txt", expect_errors=True)
        self.assertEqual(refused.status_int, 403)
        self.assertEqual(
            refused.headers["Retry-After"], "Tue, 01 Jan 2999 00:00:00 GMT"
        )
        self.assertEqual(refused.json["error"], "embargoed")
        self.assertEqual(web.get(files + "/b.txt", headers=self.editor).body, b"bravo")
        listed = web.get(files + "/", headers=turtle)
        contains = {o for s, p, o in self.triples(listed) if p == LDP + "contains"}
        self.assertIn(base + "/b.txt", contains)


class FileEditorShapesTest(unittest.TestCase):
    ASSETS = Path(__file__).parent.parent / "src" / "gracia" / "assets"

    def test_the_shapes_say_which_fields_refer_to_a_file_and_which_are_hidden(self):
        record = Shapes.parse(
            (self.ASSETS / "model" / "record.shacl.ttl").read_text(), "turtle"
        )
        work = Shapes.parse(
            (self.ASSETS / "shacl" / "work-schemaorg-01.ttl").read_text(), "turtle"
        )
        # the files of a record are the nodes that mark a file deleted, and the two new
        # predicates of a file are hidden fields
        shape = NamedNode(uri.RECORD_SHAPE)
        (has_file,) = [
            p for path, p in record.properties(shape) if path == uri.HAS_FILE
        ]
        self.assertTrue(record.wants_file_nodes(has_file))
        hidden = {
            path: record.wants_hidden_input(p)
            for path, p in record.properties(record.nested_shape(has_file))
        }
        self.assertTrue(hidden[uri.DELETED_AT])
        self.assertTrue(hidden[uri.FILE_REDIRECT_LOCATION])
        self.assertFalse(hidden[uri.FILE_NAME])
        # the content URL of a media object refers to a file, its other fields are plain
        media = NamedNode("http://example.org/shapes#MediaObjectShape")
        refers = {
            path: work.wants_file_reference(p) for path, p in work.properties(media)
        }
        self.assertTrue(refers["https://schema.org/contentUrl"])
        self.assertEqual(sum(refers.values()), 1)
