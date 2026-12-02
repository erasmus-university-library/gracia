"""The files of a record in its resource (`gracia:fileProjection`): the SQL hook of
`gracia:fileName`, on the Work type of schema.org, whose `schema:encoding` is one."""

import shutil
import tempfile
from pathlib import Path

import pyoxigraph as ox
from harness import BUNDLED, ConfiguredCase
from test_edit import basic

from gracia import uri
from gracia.types.type import ContentType

PREFIXES = """
@prefix g: <https://gracia.pub/ns/> . @prefix schema: <https://schema.org/> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
"""
SCHEMA = "https://schema.org/"


def file(
    name: str, state: str = "Public", size: int = 23423, kind: str = "application/pdf"
):
    return (
        f'[ a g:File ; g:fileName "{name}" ; g:state "{state}" ; g:fileHash "sha512:ab" ; '
        f'g:fileByteSize "{size}"^^xsd:integer ; g:fileFormat "{kind}" ]'
    )


def work(number: int, files=(), more: str = "", title: str = "A work") -> str:
    has = "".join(f" ;\n    g:hasFile {f}" for f in files)
    return (
        f"<rec:work:{number}> a g:Record ; g:resource_uri <ark:/99999/ir/work/{number}> ;\n"
        f'    g:resource [ a schema:ScholarlyArticle ; schema:name "{title}"{more} ]{has} .\n'
    )


class WorkCase(ConfiguredCase):
    def setUp(self):
        super().setUp()
        self.config.commit()  # the predicates are known when it is committed
        self.application.create_repository(
            "work_repo",
            admin=("admin", "correct horse"),
            content_types=[BUNDLED["work"]],
        )

    def put(self, text: str) -> None:
        """Writes records the way the application does: through the store of the
        repository, which has the hooks of its types."""
        with self.application["work_repo"] as repository:
            repository.store.put_multi(
                ox.Dataset(
                    ox.parse((PREFIXES + text).encode(), format=ox.RdfFormat.TURTLE)
                )
            )

    def graph(self, number: int):
        with self.application["work_repo"] as repository:
            return repository.store.get(f"rec:work:{number}")

    def encodings(self, number: int) -> dict[str, dict]:
        """The nodes of `schema:encoding` of a work, by their content URL: what each
        says."""
        graph = self.graph(number)
        found = {}
        content = graph.value(f"rec:work:{number}", uri.RESOURCE)
        for node in graph.objects(content, SCHEMA + "encoding"):
            said = {}
            for quad in graph.dataset.quads_for_subject(node):
                said.setdefault(quad.predicate.value, []).append(quad.object.value)
            url = said.get(SCHEMA + "contentUrl", ["(none)"])[0]
            found[url] = {
                k.rsplit("/", 1)[-1].rsplit("#", 1)[-1]: v for k, v in said.items()
            }
        return found


class WorkProjectionTest(WorkCase):
    def test_the_public_files_of_a_work_are_its_encodings_and_follow_the_files(self):
        # a public file is an encoding, made of the file; a private one is not there
        self.put(work(1, [file("content.pdf"), file("secret.pdf", "Private")]))
        found = self.encodings(1)
        self.assertEqual(list(found), ["file:files/content.pdf"])
        self.assertEqual(
            found["file:files/content.pdf"],
            {
                "type": [SCHEMA + "MediaObject"],
                "contentUrl": ["file:files/content.pdf"],
                "name": ["content.pdf"],
                "encodingFormat": ["application/pdf"],
                "contentSize": ["23423 B"],
            },
        )

        # the name is percent-encoded in the uri, the file may be another size and type
        self.put(
            work(
                1,
                [file("a b.pdf", size=1500, kind="text/plain"), file("c.pdf", size=7)],
            )
        )
        found = self.encodings(1)
        self.assertEqual(sorted(found), ["file:files/a%20b.pdf", "file:files/c.pdf"])
        self.assertEqual(found["file:files/a%20b.pdf"]["name"], ["a b.pdf"])
        self.assertEqual(found["file:files/a%20b.pdf"]["contentSize"], ["1500 B"])
        self.assertEqual(
            found["file:files/a%20b.pdf"]["encodingFormat"], ["text/plain"]
        )
        self.assertNotIn("file:files/content.pdf", found)  # the file went

        # a file that is not public any more is not there; one that is, is again
        self.put(work(1, [file("a b.pdf", "Restricted"), file("c.pdf")]))
        self.assertEqual(list(self.encodings(1)), ["file:files/c.pdf"])
        self.put(work(1, [file("a b.pdf", "Public"), file("c.pdf")]))
        self.assertEqual(len(self.encodings(1)), 2)

        # no file, no encoding
        self.put(work(1))
        self.assertEqual(self.encodings(1), {})

    def test_what_is_not_the_node_of_a_file_is_left_alone_and_the_rest_is_made_again(
        self,
    ):
        other = (
            ' ; schema:encoding [ a schema:MediaObject ; schema:encodingFormat "text/html" ; '
            "schema:contentUrl <https://example.org/page.html> ; "
            'schema:description "elsewhere" ]'
        )
        self.put(work(1, [file("content.pdf")], more=other))
        found = self.encodings(1)
        self.assertEqual(
            sorted(found),
            ["file:files/content.pdf", "https://example.org/page.html"],
        )
        self.assertEqual(
            found["https://example.org/page.html"]["description"], ["elsewhere"]
        )

        # what the node of a file says that no template makes stays, what one makes is the
        # file's again (a person edited it); a node of a file that is not there goes, the
        # one that is elsewhere does not
        edited = (
            ' ; schema:encoding [ a schema:MediaObject ; schema:name "changed" ; '
            'schema:contentSize "huge" ; schema:description "kept" ; '
            "schema:contentUrl <file:files/content.pdf> ] , "
            "[ a schema:MediaObject ; schema:contentUrl <file:files/gone.pdf> ] , "
            "[ a schema:MediaObject ; schema:contentUrl <file:elsewhere/other.pdf> ] , "
            "[ a schema:MediaObject ; schema:contentUrl <https://example.org/page.html> ]"
        )
        self.put(work(1, [file("content.pdf", size=9)], more=edited))
        found = self.encodings(1)
        self.assertEqual(
            sorted(found),
            ["file:files/content.pdf", "https://example.org/page.html"],
        )
        mine = found["file:files/content.pdf"]
        self.assertEqual(mine["name"], ["content.pdf"])
        self.assertEqual(mine["contentSize"], ["9 B"])
        self.assertEqual(mine["description"], ["kept"])

        # writing it again changes nothing, and the nodes are not made twice
        before = self.encodings(1)
        self.put(work(1, [file("content.pdf", size=9)], more=edited))
        self.assertEqual(self.encodings(1), before)
        self.put(work(1, [file("content.pdf", size=9)], more=edited))
        self.assertEqual(len(self.encodings(1)), 2)

    def test_the_files_of_many_works_are_projected_in_one_write_and_again_by_rederive(
        self,
    ):
        self.put(
            "".join(
                work(n, [file("one.pdf"), file(f"two-{n}.pdf", size=n)])
                for n in range(1, 31)
            )
            + work(31, [file("private.pdf", "Private")])
            + work(32)
        )
        for n in (1, 15, 30):
            self.assertEqual(
                sorted(self.encodings(n)),
                ["file:files/one.pdf", f"file:files/two-{n}.pdf"],
                n,
            )
            self.assertEqual(
                self.encodings(n)[f"file:files/two-{n}.pdf"]["contentSize"],
                [f"{n} B"],
            )
        self.assertEqual(self.encodings(31), {})
        self.assertEqual(self.encodings(32), {})

        # the records of a repository that had no projection (the shape was changed) get it
        # when they are made again: here the nodes are taken away behind the hooks' back
        with self.application["work_repo"] as repository:
            store = repository.store
            store.con.execute(
                "DELETE FROM triples WHERE len(loc) >= 4 AND loc[3] = ?",
                [SCHEMA + "encoding"],
            )
            self.assertEqual(self.encodings(5), {})
            changed = store.rederive("work")
        self.assertEqual(len(changed), 30)  # the works that have a public file
        self.assertEqual(len(self.encodings(5)), 2)
        with self.application["work_repo"] as repository:
            self.assertEqual(
                repository.store.rederive("work"), []
            )  # nothing is left to do


EX = "http://example.org/"
DOC_SHAPES = """
@prefix sh: <http://www.w3.org/ns/shacl#> . @prefix dash: <http://datashapes.org/dash#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> . @prefix g: <https://gracia.pub/ns/> .
@prefix ex: <http://example.org/> .
ex:DocShape a sh:NodeShape ; sh:targetClass ex:Doc ; sh:class ex:Doc ;
  sh:property [ sh:path ex:title ; sh:order 1 ; sh:maxCount 1 ; sh:datatype xsd:string ;
                dash:propertyRole dash:LabelRole ] ,
              [ sh:path ex:hasItem ; sh:order 2 ; sh:maxCount 1 ; sh:node ex:ItemShape ] .
# the files are two levels down: the item is made for the first file, and goes with the last
ex:ItemShape a sh:NodeShape ; sh:class ex:Item ;
  sh:property [ sh:path ex:note ; sh:maxCount 1 ; sh:datatype xsd:string ] ,
    [ sh:path ex:encoding ; sh:order 5 ;
      g:fileProjection [ g:appliesTo [
          sh:not [ sh:property [ sh:path g:fileFormat ; sh:pattern "^image/" ] ] ] ] ;
      sh:node ex:MediaShape ] ,
    [ sh:path ex:image ; sh:order 6 ;
      g:fileProjection [ g:appliesTo [ sh:property [
          sh:path g:fileFormat ; sh:minCount 1 ; sh:pattern "^image/" ] ] ] ;
      sh:node ex:ImageShape ] .
ex:MediaShape a sh:NodeShape ; sh:class ex:Media ;
  sh:property [ sh:path ex:url ; sh:nodeKind sh:IRI ; g:fileTemplate ( "{}" g:fileURI ) ] ,
              [ sh:path ex:label ; sh:datatype xsd:string ;
                g:fileTemplate ( "{} ({})" g:fileName g:fileFormat ) ] ,
              [ sh:path ex:bytes ; sh:datatype xsd:integer ;
                g:fileTemplate ( "{}" g:fileByteSize ) ] .
ex:ImageShape a sh:NodeShape ; sh:class ex:Image ;
  sh:property [ sh:path ex:imageUrl ; sh:nodeKind sh:IRI ; g:fileTemplate ( "{}" g:fileURI ) ] ,
              [ sh:path ex:caption ; sh:datatype xsd:string ;
                g:fileTemplate ( "photo: {}" g:fileName ) ] .
"""


class DeepProjectionCase(ConfiguredCase):
    """A type of its own whose files are projected two levels down, in two places."""

    def setUp(self):
        super().setUp()
        self.config.commit()
        self.assets = Path(tempfile.mkdtemp(prefix="gracia_projection_"))
        self.addCleanup(shutil.rmtree, self.assets, True)
        (self.assets / "shacl").mkdir()
        (self.assets / "shacl" / "doc-proj-01.ttl").write_text(DOC_SHAPES)
        self.application.create_repository(
            "doc_repo",
            admin=("admin", "correct horse"),
            content_types=[
                ContentType(
                    name="Doc",
                    slug="doc",
                    class_uri=EX + "Doc",
                    schema="doc-proj-01.ttl",
                    assets=f"{self.assets}/",
                )
            ],
        )

    def put(self, text: str) -> None:
        with self.application["doc_repo"] as repository:
            repository.store.put_multi(
                ox.Dataset(
                    ox.parse(
                        (
                            PREFIXES + "@prefix ex: <http://example.org/> .\n" + text
                        ).encode(),
                        format=ox.RdfFormat.TURTLE,
                    )
                )
            )

    def doc(self, number: int, item: str = "", files=()) -> str:
        has = "".join(f" ;\n    g:hasFile {f}" for f in files)
        return (
            f"<rec:doc:{number}> a g:Record ; g:resource_uri <ark:/99999/ir/doc/{number}> ;\n"
            f'    g:resource [ a ex:Doc ; ex:title "Doc {number}"{item} ]{has} .\n'
        )

    def tree(self, number: int) -> dict:
        """What the content of a record says, as a tree: a node is a dictionary of the
        properties (by their name) and the lists of what they have."""
        with self.application["doc_repo"] as repository:
            graph = repository.store.get(f"rec:doc:{number}")

        def say(node) -> dict:
            said: dict = {}
            for quad in graph.dataset.quads_for_subject(node):
                name = quad.predicate.value.rsplit("/", 1)[-1].rsplit("#", 1)[-1]
                value = quad.object.value
                if isinstance(quad.object, ox.BlankNode):
                    value = say(quad.object)
                elif isinstance(
                    quad.object, ox.Literal
                ) and quad.object.datatype.value != (
                    "http://www.w3.org/2001/XMLSchema#string"
                ):
                    value = (value, quad.object.datatype.value.rsplit("#", 1)[-1])
                said.setdefault(name, []).append(value)
            return said

        return say(graph.value(f"rec:doc:{number}", uri.RESOURCE))

    def test_files_below_a_node_make_it_and_the_nodes_of_their_kind_and_take_them_away(
        self,
    ):
        files = [
            file("report.pdf", size=1500),
            file("photo.png", kind="image/png", size=77),
            file("secret.pdf", "Private"),
        ]
        self.put(self.doc(1, files=files))
        tree = self.tree(1)
        (item,) = tree["hasItem"]  # the node that was not there is made, once
        self.assertEqual(item["type"], [EX + "Item"])
        # the images are where the shape says, the others are not, and the other way round
        (media,) = item["encoding"]
        self.assertEqual(
            media,
            {
                "type": [EX + "Media"],
                "url": ["file:files/report.pdf"],
                "label": ["report.pdf (application/pdf)"],
                "bytes": [("1500", "integer")],  # the type of the property, not text
            },
        )
        (image,) = item["image"]
        self.assertEqual(
            image,
            {
                "type": [EX + "Image"],
                "imageUrl": ["file:files/photo.png"],
                "caption": ["photo: photo.png"],
            },
        )

        # one file more goes under the node that is there; nothing is made twice
        self.put(self.doc(1, files=[*files, file("two.pdf", size=2)]))
        (item,) = self.tree(1)["hasItem"]
        self.assertEqual(len(item["encoding"]), 2)
        self.assertEqual(len(item["image"]), 1)

        # the last files go: so does the node that was made for them. One that has
        # something of its own is not made for them, and stays
        self.put(self.doc(1))
        self.assertNotIn("hasItem", self.tree(1))
        self.put(
            self.doc(
                1, item=' ; ex:hasItem [ a ex:Item ; ex:note "mine" ]', files=files
            )
        )
        (item,) = self.tree(1)["hasItem"]
        self.assertEqual(item["note"], ["mine"])
        self.assertEqual(len(item["encoding"]), 1)
        self.put(self.doc(1, item=' ; ex:hasItem [ a ex:Item ; ex:note "mine" ]'))
        (item,) = self.tree(1)["hasItem"]
        self.assertEqual(item, {"type": [EX + "Item"], "note": ["mine"]})

    def test_the_nodes_of_many_records_are_made_and_taken_away_together(self):
        self.put(
            "".join(
                self.doc(
                    n, files=[file(f"{n}.pdf"), file(f"{n}.png", kind="image/png")]
                )
                for n in range(1, 21)
            )
            + self.doc(21, files=[file("x.pdf", "Private")])
        )
        for n in (1, 10, 20):
            (item,) = self.tree(n)["hasItem"]
            self.assertEqual(item["encoding"][0]["url"], [f"file:files/{n}.pdf"])
            self.assertEqual(item["image"][0]["imageUrl"], [f"file:files/{n}.png"])
        self.assertNotIn("hasItem", self.tree(21))
        # every record loses its files: no item is left, anywhere
        self.put("".join(self.doc(n) for n in range(1, 22)))
        for n in (1, 10, 20, 21):
            self.assertNotIn("hasItem", self.tree(n))


class ProjectionLdpTest(WorkCase):
    """What is stored of a file (`file:files/a.pdf`) is its address when the record
    is served, and is stored again as what it is when the document is put back."""

    def test_the_uri_of_a_file_is_its_address_when_served_and_is_kept_when_put_back(
        self,
    ):
        author = " ; schema:author ( <ark:/99999/ir/person/1> )"  # the shape wants one
        self.put(work(1, [file("a b.pdf")], more=author))
        web = self.client()
        admin = basic("admin", "correct horse")
        turtle = {**admin, "Accept": "text/turtle"}
        served = web.get("/work_repo/work/a-work/", headers=turtle)
        urls = {
            q.object.value
            for q in ox.parse(
                served.body, format=ox.RdfFormat.TURTLE, base_iri=served.request.url
            )
            if q.predicate.value == SCHEMA + "contentUrl"
        }
        slug = "a-work"
        self.assertEqual(
            urls, {f"http://localhost/work_repo/work/{slug}/files/a%20b.pdf"}
        )
        self.assertNotIn("file:files", served.text)

        # put back as it was served: nothing is made twice, nothing is lost, and what is
        # kept is the uri that does not change with the address of the site
        put = web.put(
            f"/work_repo/work/{slug}/",
            served.body,
            content_type="text/turtle",
            headers=admin,
        )
        self.assertEqual(put.status_int, 204, put.text)
        self.assertEqual(list(self.encodings(1)), ["file:files/a%20b.pdf"])
        # and the address of the file serves the file (which has no bytes here: only
        # the way to it is what is asked)
        self.assertEqual(
            web.get(f"/work_repo/work/{slug}/files/", headers=turtle).status_int, 200
        )


class ProjectionFormTest(WorkCase):
    """The form of a work that has files: saved as it is, nothing changes, and when its
    file is taken away in the form, so is its encoding."""

    AUTHOR = " ; schema:author ( <ark:/99999/ir/person/1> )"

    def test_the_form_saves_the_encodings_as_they_are_and_loses_them_with_the_file(
        self,
    ):
        self.put(work(1, [file("a.pdf"), file("b.pdf")], more=self.AUTHOR))
        web = self.client()
        admin = basic("admin", "correct horse")
        edit = "/work_repo/work/a-work/edit"
        before = self.encodings(1)
        self.assertEqual(len(before), 2)

        # saved as it is: the encodings are the same, and not made twice
        form = web.get(edit, headers=admin).forms[0]
        saved = form.submit("save", headers=admin, expect_errors=True)
        self.assertEqual(saved.status_int, 302, saved.text[:1500])
        self.assertEqual(self.encodings(1), before)

        # what a person typed in the encoding is the file's again, not what was typed
        form = web.get(edit, headers=admin).forms[0]
        pairs = []
        for field, value in form.submit_fields("save"):
            if field == "name" and value == "a.pdf":  # the name of the encoding
                value = "typed by a person"
            pairs.append((field, value))
        saved = web.post(edit, pairs, headers=admin, expect_errors=True)
        self.assertEqual(saved.status_int, 302, saved.text[:1500])
        self.assertEqual(self.encodings(1), before)

        # the first file is taken away in the form (its node is not sent): its encoding goes
        form = web.get(edit, headers=admin).forms[0]
        pairs, inside, node = [], False, []
        for field, value in form.submit_fields("save"):
            if (field, value) == ("__start__", "hasFile:sequence"):
                inside = True
            if (field, value) == ("__end__", "hasFile:sequence"):
                inside = False
                kept = [n for n in node if ("fileName", "a.pdf") not in n]
                for each in kept:
                    pairs += each
            if inside and (field, value) != ("__start__", "hasFile:sequence"):
                if (field, value) == ("__start__", "item:mapping"):
                    node.append([])
                if node:
                    node[-1].append((field, value))
                continue
            pairs.append((field, value))
        saved = web.post(edit, pairs, headers=admin, expect_errors=True)
        self.assertEqual(saved.status_int, 302, saved.text[:1500])
        self.assertEqual(list(self.encodings(1)), ["file:files/b.pdf"])
