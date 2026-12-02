import fcntl
import logging
import os
import threading
import time
from collections import deque
from concurrent import futures
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pyoxigraph as ox
from pyramid.threadlocal import manager

from gracia import files
from gracia.graph import Graph, dataset_rdfxml, serialize_bytes
from gracia.ocfl import IncomingFile, OcflTarStore, repository_root, sync_storage

# the most rows a batch takes off the queue, and so the most records of an event ...
BATCH = 5000
# ... and the most bytes of sources it reads (what the records are made of)
BATCH_BYTES = 20_000_000
# threads that write the tar files of a batch, beside the rest of the work (docs,
# index); more were slower in a measurement: the work is Python, which one lock
# serializes
STORAGE_THREADS = 1
POLL = 1.0  # seconds between looks, when nothing wakes the worker
MAX_PAUSE = 60  # seconds: the longest the worker waits after a failure
KINDS = ("insert", "update", "delete", "ref_update")


log = logging.getLogger("gracia.change_events")


@dataclass(frozen=True)
class ChangeEvent:
    record_id: int
    record: str  # its uri
    kind: str  # one of KINDS; a record that is not there any more is a `delete`


class RecordsChanged:
    def __init__(
        self,
        repository,
        changes: list[ChangeEvent],
        graphs: dict[str, ox.Dataset],
        docs: dict[str, dict] | None = None,
    ):
        self.repository = repository
        self.changes = changes
        self.graphs = graphs
        self.docs = docs or {}

    @property
    def application(self):
        return self.repository.__parent__

    @property
    def repo(self) -> str:
        return self.repository.__name__


class ChangeEventsWorker:
    def __init__(
        self,
        application,
        registry,
        *,
        lock_dir=None,
        storage_dir=None,
        staging_dir=None,
        storage_threads: int = STORAGE_THREADS,
        poll: float = POLL,
        batch: int = BATCH,
        batch_bytes: int | None = BATCH_BYTES,
    ):
        self.application, self.registry, self.batch, self.poll = (
            application,
            registry,
            batch,
            poll,
        )
        self.batch_bytes = batch_bytes
        self.lock_dir = Path(lock_dir) if lock_dir else None
        # where the records are kept as OCFL objects (a root per repository)
        self.storage_dir = Path(storage_dir) if storage_dir else None
        # where uploaded files wait until they are in a tar (`gracia.files`)
        self.staging_dir = Path(staging_dir) if staging_dir else None
        self.storage_pool = futures.ThreadPoolExecutor(
            max_workers=max(1, storage_threads), thread_name_prefix="gracia-storage"
        )
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()
        self._stopped = False
        self._wake = threading.Event()
        self._written: dict[str, object] = {}  # when each was written, then
        self._rework: dict[str, set[int]] = {}  # repo: records to make again
        self._rework_lock = threading.Lock()
        self._first = True
        self._line: deque[str] = (
            deque()
        )  # the repositories that may have something to do
        self._retry: dict[
            str, tuple[float, int]
        ] = {}  # repo: (when to try again, failures so far)

    # ---- the thread
    # -------------------------------------------------------------------------

    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        with self._start_lock:
            if self.alive:
                return
            self._stopped = False
            self._thread = threading.Thread(
                target=self._run, name="gracia-worker", daemon=True
            )
            self._thread.start()

    def ensure_running(self) -> None:
        if not self._stopped and not self.alive:
            self.start()

    def stop(self, timeout: float = 10) -> None:
        self._stopped = True
        self._wake.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)

    def wake(self) -> None:
        self._wake.set()

    def rework(self, repo: str, record_ids) -> None:
        """Asks the worker to make records again, and returns at once: their graphs for
        the graph cache, their docs, and what follows a change (the search index). It is
        asked by a read of records that the cache did not have."""
        with self._rework_lock:
            self._rework.setdefault(repo, set()).update(record_ids)
        self._wake.set()

    def _make_again(self, repo: str, record_ids: list[int]) -> None:
        with self.application.new_store(repo) as store:
            compounds = store.fetch_compound_graphs(record_ids)
            record_uris = {}
            if compounds:
                listed = ", ".join(str(record_id) for record_id in compounds)
                rows = store.con.execute(
                    f"SELECT record_id, record_uri FROM etags WHERE record_id IN "
                    f"({listed})"
                ).fetchall()
                for record_id, record_uri in rows:
                    record_uris[record_id] = record_uri
        entries = []
        for record_id, (etag, text) in compounds.items():
            entries.append((record_id, record_uris[record_id], "update", etag, text))
        if entries:
            self.deliver(repo, entries)

    def _run(self) -> None:
        while not self._stopped:
            try:
                busy = self.turn()
            except (
                Exception
            ):  # whatever it was, the thread goes on: the rows are still queued
                log.exception("the worker could not look at the queues")
                busy = False
            if not busy:  # something was done: the next repository is next at once
                self._wake.wait(self._pause())
                self._wake.clear()

    def status(self, repo: str) -> dict:
        retry = self._retry.get(repo)
        return {
            "running": self.alive,
            "stopped": self._stopped,
            "in_line": repo in self._line,
            "line": len(self._line),
            "failures": retry[1] if retry else 0,
            "retry_in": max(0.0, retry[0] - time.monotonic()) if retry else None,
        }

    def _pause(self) -> float:
        pause = self.poll
        now = time.monotonic()
        for repo in self._line:
            if repo in self._retry:
                pause = min(pause, max(0.05, self._retry[repo][0] - now))
        return pause

    # ---- one turn
    # ---------------------------------------------------------------------------

    def _notice(self) -> None:
        written = self.application.cache.written()
        changed = [r for r, t in written.items() if self._written.get(r) != t]
        self._written = written
        if self._first:
            changed = self.application.list_repositories()
            self._first = False
        for repo in changed:
            if repo not in self._line:
                self._line.append(repo)

    def turn(self) -> bool:
        self._notice()
        with self._rework_lock:
            asked, self._rework = self._rework, {}
        for repo, record_ids in asked.items():
            try:
                self._make_again(repo, sorted(record_ids))
            except Exception:
                log.exception("the records of %s could not be made again", repo)
        if asked:
            return True  # and the queues are next, at once
        for _ in range(len(self._line)):
            repo = self._line.popleft()
            due = self._retry.get(repo)
            if due is not None and due[0] > time.monotonic():
                self._line.append(repo)  # still waiting out a failure
                continue
            with self._lock(repo) as held:
                # another process is handling it: it may leave rows, so it stays in line
                if not held:
                    self._line.append(repo)
                    continue
                try:
                    changes = self.process_batch(
                        repo,
                        self.batch,
                        self.batch_bytes,
                    )
                except Exception:
                    log.exception("the queue of %s could not be handled", repo)
                    failures = (due[1] if due else 0) + 1
                    self._retry[repo] = (
                        time.monotonic() + min(MAX_PAUSE, 2**failures),
                        failures,
                    )
                    self._line.append(repo)
                    continue
            self._retry.pop(repo, None)
            if changes:
                self._line.append(repo)  # and what is left of it waits for the others
                return True
        return False

    def drain(self, repo: str) -> int:
        total = 0
        while not self._stopped:
            done = self.process_batch(repo, self.batch, self.batch_bytes)
            if not done:
                break
            total += len(done)
        return total

    def _lock(self, repo: str):
        return self.repository_lock(self.lock_dir, repo)

    def _notify(self, event: RecordsChanged) -> None:
        manager.push({"self.registry": self.registry, "request": None})
        try:
            self.registry.notify(event)
        finally:
            manager.pop()

    def process_pending(
        self,
        repo: str | None = None,
        batch: int = BATCH,
        max_bytes: int | None = BATCH_BYTES,
    ) -> int:
        total = 0
        for name in [repo] if repo else self.application.list_repositories():
            while changes := self.process_batch(name, batch, max_bytes):
                total += len(changes)
        return total

    def preserve_record(self, storage, repo: str, record: str, own, message: str):
        """Writes a record, and the files it lists (`gracia:hasFile`) that its tar does
        not have yet, as one version. A file is in the tar when the ranges file has its
        path with its digest. A file that is not is added from the staging directory
        (`<staging_dir>/<sha512>/`); one that is in neither is an error in the log, and
        the record is kept without it."""
        data = own.serialize("ntriples").encode()
        incoming = []
        for name, algorithm, digest in files.listed_files(own, record):
            path = files.logical_path(name)
            if algorithm != "sha512":
                log.error(
                    "%s: %s: the file %s has a hash that is not a sha512: %r",
                    repo,
                    record,
                    name,
                    f"{algorithm}:{digest}",
                )
                continue
            if storage.current_sha512(record, path) == digest:
                continue
            staged = files.staged_file(self.staging_dir, digest, name)
            if staged is None:
                log.error(
                    "%s: %s: the file %s (sha512:%s) is not in the tar and not in "
                    "the staging directory",
                    repo,
                    record,
                    name,
                    digest,
                )
                continue
            incoming.append(IncomingFile(path, source_path=staged))
        return storage.write_record(record, data, message, incoming)

    def preserve_records(self, repo: str, changes, graphs) -> list[futures.Future]:
        """Writes each record itself to its OCFL tar file, as sorted N-Triples.

        From the graph of the event, which is the record and the records it is made
        of, only what is the record's own (`Graph.extract_record`). The blank nodes are
        named by the record id, so the text is the same until the record changes, and
        then no new version is made. A `ref_update` is a page that changed, not the
        record. The writes are done by the threads of `storage_pool`, one object each
        (the records of a batch are different objects); they are returned, and
        `deliver` waits for them and syncs the batch once: the rows stay queued if
        one fails.
        """
        if self.storage_dir is None:
            return []
        storage = OcflTarStore(repository_root(self.storage_dir, repo), sync_each=False)
        storage.initialize()
        writing = []
        for change in changes:
            message = f"{change.kind} of {change.record}"
            if change.kind == "delete":
                writing.append(
                    self.storage_pool.submit(
                        storage.delete_metadata, change.record, message
                    )
                )
            elif change.kind != "ref_update":
                own = Graph(graphs[change.record]).extract_record(
                    change.record, change.record_id
                )
                writing.append(
                    self.storage_pool.submit(
                        self.preserve_record, storage, repo, change.record, own, message
                    )
                )
        return writing

    def deliver(self, repo: str, entries) -> list[ChangeEvent]:
        cache = self.application.cache
        changes, graphs, made, gone = [], {}, [], []
        for record_id, record, kind, etag, text in entries:
            if (
                kind == "delete" or text is None
            ):  # gone: deleted, and perhaps made again, since
                changes.append(ChangeEvent(record_id, record, "delete"))
                gone.append(record_id)
                continue
            graph = ox.Dataset(ox.parse(text.encode(), format=ox.RdfFormat.N_TRIPLES))
            graphs[record] = graph
            changes.append(ChangeEvent(record_id, record, kind))
            if cache.keeps_graphs:
                made.append((record_id, etag, dataset_rdfxml(graph)))
        # the tar files are written by the threads while the caches, the docs and the
        # subscribers (the search index) are made
        writing = self.preserve_records(repo, changes, graphs)
        try:
            if made:
                cache.keep(repo, made)  # one write for the batch
            if gone and cache.keeps_graphs:
                cache.forget(repo, gone)
            manager.push(
                {"self.registry": self.registry, "request": None}
            )  # the files of the types are assets of the self.registry
            repository = self.application[repo]
            try:
                docs = (
                    self._make_docs(
                        repository,
                        changes,
                        graphs,
                        {i: etag for i, _, _, etag, _ in entries},
                    )
                    if graphs
                    else {}
                )
                self._notify(RecordsChanged(repository, changes, graphs, docs))
            finally:
                repository.close()
                manager.pop()
        finally:
            # a write is never left running: a retry would meet it
            futures.wait(writing)
        for write in writing:
            write.result()  # the first error
        if writing:
            sync_storage()  # one sync for the batch, before its rows are done
        return changes

    def _make_docs(self, repository, changes, graphs, etags) -> dict[str, dict]:
        cache = repository.__parent__.cache
        if not cache.keeps_docs:
            return {}
        ids = {c.record: c.record_id for c in changes if c.record in graphs}
        merged = ox.Dataset(quad for record in ids for quad in graphs[record])
        try:
            made = cache.docs.bulk_update(
                repository,
                ids,
                serialize_bytes(merged, format=ox.RdfFormat.RDF_XML).decode(),
                etags,
            )
        except Exception:
            log.exception(
                "%s: the docs of %d records could not be made",
                repository.__name__,
                len(ids),
            )
            return {}
        return {record: doc for record, doc in made.items() if "error" not in doc}

    def process_batch(
        self,
        repo: str,
        limit: int = BATCH,
        max_bytes: int | None = BATCH_BYTES,
    ) -> list[ChangeEvent]:
        with self.application.new_store(repo) as store:
            # a write outside the store has not made its etags: they are what is read
            store.catch_up_etags()
            taken, bound = store.take_change_events(limit, max_bytes)
            if not taken:
                return []
            sources = store.fetch_compound_graphs(
                i for i, _, kind in taken if kind != "delete"
            )
            entries = []
            for record_id, record, kind in taken:
                etag, text = sources.get(record_id, (None, None))
                entries.append((record_id, record, kind, etag, text))
            changes = self.deliver(repo, entries)
            store.change_events_done([c.record_id for c in changes], bound)
        return changes

    @staticmethod
    def lock_dir_for(settings: dict) -> Path | None:
        if settings.get("gracia.cache_dir"):
            return Path(settings["gracia.cache_dir"])
        target = settings.get("gracia.db") or os.environ.get("GRACIA_DB", "gracia.db")
        database = settings.get("gracia.db.file") or (
            None if target.startswith("quack:") else target
        )
        return Path(database).parent if database and database != ":memory:" else None

    @staticmethod
    @contextmanager
    def repository_lock(lock_dir, repo: str, wait: bool = False):
        if lock_dir is None:
            yield True
            return
        Path(lock_dir).mkdir(parents=True, exist_ok=True)
        descriptor = os.open(
            Path(lock_dir) / f"change_events-{repo}.lock", os.O_CREAT | os.O_RDWR
        )
        held = False
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
                held = True
            except BlockingIOError:
                pass
            yield held
        finally:
            if held:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)
