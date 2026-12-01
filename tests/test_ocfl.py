import shutil
import tarfile
from unittest import mock

import pytest
from harness import open_application
from pyramid.registry import Registry
from test_change_events import QueueCase
from test_etags import record
from test_web import WebCase

from gracia import ocfl
from gracia.change_events import ChangeEventsWorker
from gracia.ocfl import (
    METADATA_PATH,
    FixityMismatchError,
    IncomingFile,
    OcflTarStore,
    remove_repository,
)


def extract(tar_path, directory):
    with tarfile.open(tar_path, mode="r:") as tf:
        tf.extractall(directory, filter="data")
    return directory


def assert_valid_object(directory):
    """The extracted tar is a valid OCFL object, by the validator of `ocfl-py`."""
    validator_module = pytest.importorskip("ocfl.validator")
    validator = validator_module.Validator()
    assert validator.validate_object(str(directory)), validator.log.messages


def test_versions_deduplicate_stream_and_rebuild(tmp_path):
    store = OcflTarStore(tmp_path / "repo")
    store.initialize()
    uri = "rec:person:1234"
    assert store.object_dir(uri).parts[-4:] == (
        "rec",
        "person",
        "234",
        "rec%3Aperson%3A1234",
    )

    store.commit_version(
        uri,
        [
            IncomingFile("a.txt", content_bytes=b"one"),
            IncomingFile("cv.pdf", content_bytes=b"%PDF"),
        ],
    )
    inventory = store.commit_version(
        uri,
        [
            IncomingFile("a.txt", content_bytes=b"two"),
            IncomingFile("d/cv.txt", content_bytes=b"text"),
        ],
    )
    assert inventory["head"] == "v2"
    cv_digest = next(
        k for k, v in inventory["versions"]["v2"]["state"].items() if "cv.pdf" in v
    )
    assert inventory["manifest"][cv_digest] == [
        "v1/content/cv.pdf"
    ]  # not written again

    # the tar extracts to an object directory with the last inventory
    found = extract(store.tar_path(uri), tmp_path / "x")
    assert_valid_object(found)
    assert (found / "0=ocfl_object_1.1").exists()
    assert (found / "v1/content/a.txt").read_bytes() == b"one"
    assert (found / "v2/content/a.txt").read_bytes() == b"two"

    for name, content in (
        ("a.txt", b"two"),
        ("cv.pdf", b"%PDF"),
        ("d/cv.txt", b"text"),
    ):
        entry, chunks = store.prepare_asset_stream(uri, name)
        assert b"".join(chunks) == content
        assert entry.length == len(content)

    # a delete leaves the files of the versions before
    store.commit_version(uri, [], delete=["a.txt"])
    store.commit_version(uri, [IncomingFile("a.txt", content_bytes=b"one")])  # in v1
    assert_valid_object(extract(store.tar_path(uri), tmp_path / "z"))
    store.commit_version(uri, [], delete=["a.txt"])
    assert store.current_sha512(uri, "a.txt") is None
    assert (extract(store.tar_path(uri), tmp_path / "y") / "v2/content/a.txt").exists()

    # the ranges are made again from the tar; a torn write is cut off
    ranges = store.ranges_path(uri)
    before = ranges.read_text()
    ranges.unlink()
    store.rebuild_ranges(uri)
    assert ranges.read_text() == before
    with open(store.tar_path(uri), "ab") as f:
        f.write(b"torn")
    assert (
        store.commit_version(uri, [IncomingFile("n", content_bytes=b"n")])["head"]
        == "v6"
    )

    # a flipped byte is found when it is streamed
    entry, _ = store.prepare_asset_stream(uri, "n")
    with open(store.tar_path(uri), "r+b") as f:
        f.seek(entry.offset)
        f.write(b"X")
    _, chunks = store.prepare_asset_stream(uri, "n")
    with pytest.raises(FixityMismatchError):
        list(chunks)


def test_the_ranges_say_where_the_inventory_is_so_an_update_does_not_scan_the_tar(
    tmp_path, monkeypatch
):
    store = OcflTarStore(tmp_path / "repo")
    uri = "rec:person:7"
    store.commit_version(uri, [IncomingFile("a", content_bytes=b"one")])
    committed = store.ranges_path(uri).read_text()
    assert "__inventory__\t" in committed
    assert "__end__\t" in committed

    def scan(_tar_file):
        raise AssertionError("the tar was scanned")

    monkeypatch.setattr(ocfl, "read_latest_inventory", scan)
    store.commit_version(uri, [IncomingFile("a", content_bytes=b"two")])
    store.commit_version(uri, [IncomingFile("b", content_bytes=b"two")])
    monkeypatch.undo()

    # a file that an earlier version has and the head does not: found by a scan
    store.commit_version(uri, [], delete=["a"])
    store.commit_version(uri, [IncomingFile("c", content_bytes=b"one")])  # v1 bytes
    _, chunks = store.prepare_asset_stream(uri, "c")
    assert b"".join(chunks) == b"one"
    assert_valid_object(extract(store.tar_path(uri), tmp_path / "x"))

    # a version that was written to the tar but not committed to the ranges is cut off
    ranges = store.ranges_path(uri).read_text()
    store.commit_version(uri, [IncomingFile("d", content_bytes=b"lost")])
    store.ranges_path(uri).write_text(ranges)
    inventory = store.commit_version(uri, [IncomingFile("e", content_bytes=b"e")])
    assert inventory["head"] == "v6"
    assert store.current_sha512(uri, "d") is None
    assert_valid_object(extract(store.tar_path(uri), tmp_path / "y"))

    # no ranges: the tar is scanned
    store.ranges_path(uri).unlink()
    assert (
        store.commit_version(uri, [IncomingFile("f", content_bytes=b"f")])["head"]
        == "v7"
    )
    with pytest.raises(ValueError, match="not a name"):
        store.commit_version(uri, [IncomingFile("__end__", content_bytes=b"x")])


def test_a_torn_tail_after_a_crash_is_cut_off_and_a_tar_that_was_never_whole_is_made_again(
    tmp_path,
):
    store = OcflTarStore(tmp_path / "repo", sync_each=False)
    uri = "rec:person:9"
    store.commit_version(uri, [IncomingFile("a", content_bytes=b"one")])
    store.commit_version(uri, [IncomingFile("a", content_bytes=b"two")])
    tar_file = store.tar_path(uri)
    whole = tar_file.stat().st_size

    # a third version, cut short anywhere in it: the first two stay, with or without
    # the ranges (those may have been written before the tar reached the disk)
    store.commit_version(uri, [IncomingFile("a", content_bytes=b"three" * 400)])
    for cut in (whole + 100, whole + 600, whole + 1500, tar_file.stat().st_size - 700):
        data = tar_file.read_bytes()[:cut]
        for keep_ranges in (True, False):
            copy = tmp_path / f"copy{cut}{keep_ranges}"
            copy.mkdir()
            shutil.copytree(tar_file.parent, copy / "o")
            (copy / "o" / "ocfl.tar").write_bytes(data + b"garbage" * 30)
            if not keep_ranges:
                (copy / "o" / "ocfl-ranges.tsv").unlink()
            other = OcflTarStore(copy / "x")
            shutil.move(copy / "o", other.object_dir(uri))
            inventory = other.commit_version(
                uri, [IncomingFile("b", content_bytes=b"b")]
            )
            assert inventory["head"] in ("v3", "v4")
            assert_valid_object(extract(other.tar_path(uri), copy / "check"))

    # nothing was committed: the tar is made again from v1
    tar_file.write_bytes(tar_file.read_bytes()[:700])
    store.ranges_path(uri).unlink()
    assert (
        store.commit_version(uri, [IncomingFile("a", content_bytes=b"z")])["head"]
        == "v1"
    )
    assert_valid_object(extract(tar_file, tmp_path / "again"))


class OcflWorkerTest(QueueCase):
    def test_the_worker_keeps_records_in_tars_and_a_drop_removes_the_repository(self):
        storage = self.tmp / "storage"
        app = open_application(self, self.db)
        worker = ChangeEventsWorker(app, Registry(), storage_dir=storage)
        self.put(record("rec:org:1"), record("rec:org:2"))
        with mock.patch("gracia.change_events.sync_storage") as synced:
            assert len(worker.process_batch("main")) == 2
        assert synced.call_count == 1  # once for the batch, not for each record
        store = OcflTarStore(storage / "main")
        assert (storage / "main" / "0=ocfl_1.1").exists()
        first = b"".join(store.prepare_asset_stream("rec:org:1", METADATA_PATH)[1])
        assert b"rec:org:1" in first

        # what the worker writes is a valid OCFL object, by the validator of `ocfl-py`
        assert_valid_object(extract(store.tar_path("rec:org:2"), self.tmp / "valid2"))
        assert_valid_object(extract(store.tar_path("rec:org:1"), self.tmp / "valid1"))

        # the record itself, as sorted N-Triples with the bnodes named by the record id
        lines = first.decode().splitlines()
        assert lines == sorted(lines)
        assert all(line.startswith("<rec:org:1> ") for line in lines)

        # not the records it points at: a change of org 1 is no change of the person
        self.put(
            record("rec:person:1", refs=["rec:org:1"]),
            record("rec:work:1", refs=["rec:person:1"]),
        )
        worker.process_batch("main")
        work = b"".join(store.prepare_asset_stream("rec:work:1", METADATA_PATH)[1])
        assert b"rec:person:1" not in work.replace(b"ark:/1/person/1", b"")
        assert b"_:b" in work and b"rec:org:1" not in work
        self.put(record("rec:org:1", stamp="2026-06-01T00:00:00.000000Z"))
        worker.process_batch("main")
        extracted = extract(store.tar_path("rec:work:1"), self.tmp / "w1")
        assert not (extracted / "v2").exists()

        # the same record made again is not a new version
        before = store.current_sha512("rec:org:1", METADATA_PATH)
        current = b"".join(store.prepare_asset_stream("rec:org:1", METADATA_PATH)[1])
        worker.deliver(
            "main",
            [
                (
                    self.store.record_id_of("rec:org:1"),
                    "rec:org:1",
                    "update",
                    "etag",
                    current.decode(),
                )
            ],
        )
        assert store.current_sha512("rec:org:1", METADATA_PATH) == before
        extracted = extract(store.tar_path("rec:org:1"), self.tmp / "o1")
        assert not (extracted / "v3").exists()  # v1, and v2 for the new stamp

        # a delete takes it out of the head
        self.store.delete(["rec:org:1"], check_references=False)
        worker.process_batch("main")
        assert store.current_sha512("rec:org:1", METADATA_PATH) is None
        assert store.current_sha512("rec:org:2", METADATA_PATH) is not None
        # a delete is a version too, and the object stays valid
        assert_valid_object(extract(store.tar_path("rec:org:1"), self.tmp / "valid3"))

        assert remove_repository(storage, "main")
        assert not (storage / "main").exists()
        assert not remove_repository(storage, "main")


class DropTestRepositoryTest(WebCase):
    def test_only_a_repository_with_test_in_its_id_can_be_dropped(self):
        application = self.application
        application.create_repository("test_repo")
        application.create_repository("library")
        for repo in ("library", "main", "prod"):
            with pytest.raises(ValueError, match="only a test repository"):
                application.drop_test_repository(repo)
        assert application.has_repository("library")
        assert application.has_repository("test_repo")

        assert application.drop_test_repository("test_repo")
        assert not application.has_repository("test_repo")
        assert not application.drop_test_repository("test_repo")  # nothing left
        assert application.has_repository("library")
