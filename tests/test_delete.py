from pathlib import Path

from pyoxigraph import Dataset, RdfFormat, parse
from test_search import SearchCase, person

from gracia.change_events import ChangeEventsWorker
from gracia.ocfl import METADATA_PATH, OcflTarStore, repository_root
from gracia.store import ReferencedError


class DeleteTest(SearchCase):
    def setUp(self):
        super().setUp()
        self.storage = Path(self.tmp) / "storage"
        self.worker = ChangeEventsWorker(
            self.app, self.registry, storage_dir=self.storage
        )

    def tar(self) -> OcflTarStore:
        return OcflTarStore(repository_root(self.storage, "main"), sync_each=False)

    def in_cache(self, cache, rec_uri: str) -> bool:
        record_id = self.store.record_id_of(rec_uri)
        with cache._env.begin() as txn:
            return txn.get(cache._key("main", record_id)) is not None

    def slugs(self, rec_uri: str) -> list[tuple[str, bool]]:
        rows = self.store.con.execute(
            "SELECT slug, is_deleted FROM slugs WHERE record_uri = ? ORDER BY slug",
            [rec_uri],
        ).fetchall()
        return [tuple(row) for row in rows]

    def test_a_deleted_record_is_a_slug_flagged_and_the_worker_takes_it_out_everywhere(
        self,
    ):
        self.add(person(1, "Ada Lovelace", slug="ada"), person(2, "Babbage", slug="cb"))
        self.worker.process_pending("main")
        cache = self.app.cache
        graphs, docs = cache.graph_store, cache.docs
        self.assertTrue(self.in_cache(graphs, "rec:person:2"))
        self.assertTrue(self.in_cache(docs, "rec:person:2"))
        self.assertIsNotNone(self.tar().current_sha512("rec:person:2", METADATA_PATH))
        self.assertEqual(
            self.hits("babbage"), [self.store.record_id_of("rec:person:2")]
        )
        self.assertEqual(self.slugs("rec:person:2"), [("cb", False)])

        self.store.delete(["rec:person:2"])
        # its slug is kept, flagged, and so is its number: both addresses are told from
        # one that was never used
        self.assertEqual(self.slugs("rec:person:2"), [("2", True), ("cb", True)])
        self.worker.process_pending("main")
        self.assertIsNone(self.tar().current_sha512("rec:person:2", METADATA_PATH))
        self.assertFalse(self.in_cache(graphs, "rec:person:2"))
        self.assertFalse(self.in_cache(docs, "rec:person:2"))
        self.assertEqual(self.hits("babbage"), [])
        self.assertEqual(self.count(), 1)
        # the other is as it was
        self.assertIsNotNone(self.tar().current_sha512("rec:person:1", METADATA_PATH))
        self.assertTrue(self.in_cache(graphs, "rec:person:1"))
        self.assertTrue(self.in_cache(docs, "rec:person:1"))

    def test_a_record_that_others_point_at_is_not_deleted_and_the_error_says_who_does(
        self,
    ):
        self.add(person(1, "Ada"), person(2, "Babbage"))
        text = (
            "@prefix g: <https://gracia.pub/ns/> . <rec:person:99> a g:Record ; "
            "g:resource_uri <ark:/1/person/99> ; g:resource [ ] .\n"
        )
        self.add(Dataset(parse(text.encode(), format=RdfFormat.TURTLE)))
        with self.assertRaises(ReferencedError) as caught:
            self.store.delete(["rec:person:99"])
        self.assertEqual(
            caught.exception.references,
            {"rec:person:99": ["rec:person:1", "rec:person:2"]},
        )
        self.assertIn(
            "rec:person:99 is referenced by rec:person:1", str(caught.exception)
        )
        self.assertEqual(self.slugs("rec:person:99"), [])  # nothing was done
        self.assertIsNotNone(self.store.record_id_of("rec:person:99"))
        self.assertTrue(len(self.store.get("rec:person:99")))
        # deleted with the records that point at it, it is allowed
        done = self.store.delete(["rec:person:99", "rec:person:1", "rec:person:2"])
        self.assertEqual(set(done), {"rec:person:99", "rec:person:1", "rec:person:2"})
        # and a record that nothing points at needs no say
        self.assertEqual(self.store.delete(["rec:person:404"]), {})

    def records(self, numbers, knows=None) -> None:
        text = "@prefix g: <https://gracia.pub/ns/> .\n"
        for number in numbers:
            pointing = f"<http://ex/knows> <ark:/1/person/{knows}>" if knows else ""
            text += (
                f"<rec:person:{number}> a g:Record ; "
                f"g:resource_uri <ark:/1/person/{number}> ; g:resource [ {pointing} ] .\n"
            )
        self.add(Dataset(parse(text.encode(), format=RdfFormat.TURTLE)))

    def test_many_records_are_looked_for_at_once_and_the_message_names_some_of_them(
        self,
    ):
        gone = list(range(1000, 1100))  # more than a few: the other way of looking
        self.records(gone)
        self.records(range(2000, 2012), knows=1050)  # 12 that point at one of them
        uris = [f"rec:person:{n}" for n in gone]
        before = len(self.store.get_multi(uris))
        with self.assertRaises(ReferencedError) as caught:
            self.store.delete(uris)
        found = caught.exception.references
        self.assertEqual(list(found), ["rec:person:1050"])
        self.assertEqual(
            sorted(found["rec:person:1050"]),
            sorted(f"rec:person:{n}" for n in range(2000, 2012)),
        )
        self.assertIn("and 2 more", str(caught.exception))  # it names the first ten
        self.assertEqual(len(self.store.get_multi(uris)), before)  # none was deleted
        pointing = [f"rec:person:{n}" for n in range(2000, 2012)]
        self.assertEqual(len(self.store.delete([*uris, *pointing])), 112)

    def test_a_person_an_author_has_to_be_deleted_with_the_work_that_names_the_author(
        self,
    ):
        text = """@prefix g: <https://gracia.pub/ns/> . @prefix schema: <https://schema.org/> .
<rec:person:1> a g:Record ; g:resource_uri <ark:/1/person/1> ;
    g:resource [ a schema:Person ; schema:name "Ada" ] .
<rec:person:2> a g:Record ; g:resource_uri <ark:/1/person/2> ;
    g:resource [ a schema:Person ; schema:name "Charles" ] .
<rec:work:1> a g:Record ; g:resource_uri <ark:/1/work/1> ;
    g:resource [ a schema:Book ; schema:name "Notes" ;
                 schema:author ( <ark:/1/person/1> <ark:/1/person/2> ) ] .
"""
        self.add(Dataset(parse(text.encode(), format=RdfFormat.TURTLE)))

        # the work points at the person (in a list): the person cannot go alone
        with self.assertRaises(ReferencedError) as caught:
            self.store.delete(["rec:person:1"])
        self.assertEqual(caught.exception.references, {"rec:person:1": ["rec:work:1"]})
        self.assertIn("rec:person:1 is referenced by rec:work:1", str(caught.exception))
        for record in ("rec:person:1", "rec:person:2", "rec:work:1"):  # nothing went
            self.assertTrue(len(self.store.get(record)), record)
        self.assertEqual(self.slugs("rec:person:1"), [])

        # nor can both authors, as the work stays
        with self.assertRaises(ReferencedError) as caught:
            self.store.delete(["rec:person:1", "rec:person:2"])
        self.assertEqual(
            caught.exception.references,
            {"rec:person:1": ["rec:work:1"], "rec:person:2": ["rec:work:1"]},
        )

        # the person and the work in one transaction: nothing is left pointing at nothing
        done = self.store.delete(["rec:person:1", "rec:work:1"])
        self.assertEqual(set(done), {"rec:person:1", "rec:work:1"})
        self.assertEqual(len(self.store.get("rec:person:1")), 0)
        self.assertEqual(len(self.store.get("rec:work:1")), 0)
        self.assertTrue(len(self.store.get("rec:person:2")))  # the other stays
        # nothing points at it any more
        self.assertEqual(list(self.store.delete(["rec:person:2"])), ["rec:person:2"])
