import json
from unittest import mock

import pyoxigraph as ox
from pyramid.httpexceptions import HTTPPreconditionFailed, HTTPPreconditionRequired
from test_html_pages import PagesCase, person

from gracia import ldp, uri
from gracia.graph import Graph

PATH = "/test_repo/person/5"
NO_RESOURCE_URI = "/test_repo/person/1"  # the fixture of EditCase has none
FOAF_NAME = "http://xmlns.com/foaf/0.1/name"
MAIN_ENTITY = "https://schema.org/mainEntity"
RDF_TYPE = "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"


class LdpTest(PagesCase):
    def setUp(self):
        super().setUp()
        self.add(person(5))

    def read(self, accept="text/turtle", path=PATH, headers=None):
        return self.client().get(
            path,
            headers={**self.admin, "Accept": accept, **(headers or {})},
            expect_errors=True,
        )

    def test_it_serves_turtle_json_ld_and_n_triples_with_the_source_uri_for_the_record(
        self,
    ):
        for accept, fmt in (
            ("text/turtle", ox.RdfFormat.TURTLE),
            ("application/ld+json", ox.RdfFormat.JSON_LD),
            ("application/n-triples", ox.RdfFormat.N_TRIPLES),
        ):
            got = self.read(accept)
            self.assertEqual(got.status_int, 200, accept)
            self.assertEqual(got.content_type, accept)
            quads = list(ox.parse(got.body, format=fmt))
            subjects = {q.subject.value for q in quads}
            self.assertIn("http://localhost" + PATH + "/", subjects, accept)
            self.assertNotIn("rec:person:5", subjects, accept)
            names = {q.object.value for q in quads if q.predicate.value == FOAF_NAME}
            self.assertEqual(names, {"Person 5"}, accept)
        json.loads(self.read("application/ld+json").text)

    def test_it_answers_what_it_cannot_write_with_406_and_what_it_can_with_the_best_q(
        self,
    ):
        got = self.read("image/png")
        self.assertEqual(got.status_int, 406)
        self.assertEqual(got.content_type, "text/plain")
        self.assertIn("Accept", got.headers["Vary"])
        # what the registry says the views of a record are for
        other = ("text/html", "application/json", "application/rdf+xml")
        for media_type in (*ldp.SUPPORTED_RDF_TYPES, *other):
            self.assertIn("- " + media_type + "\n", got.text)
        self.assertEqual(self.read("application/xml").status_int, 406)
        got = self.read("text/turtle;q=0.1, application/n-triples;q=0.9")
        self.assertEqual(got.content_type, "application/n-triples")
        self.assertEqual(self.read("text/html").content_type, "text/html")
        self.assertEqual(
            self.read("application/rdf+xml").content_type, "application/rdf+xml"
        )
        self.assertEqual(self.read("application/json").content_type, "application/json")
        self.assertEqual(
            self.read("text/turtle", path="/test_repo/person/99").status_int, 404
        )

    def test_every_answer_varies_on_authorization_and_accept(self):
        for accept in ("text/turtle", "image/png"):
            vary = self.read(accept).headers["Vary"]
            self.assertIn("Authorization", vary)
            self.assertIn("Accept", vary)

    def test_the_etag_is_the_stored_one_and_if_match_and_if_none_match_use_it(self):
        first = self.read()
        etag = first.headers["ETag"]
        self.assertTrue(etag)
        self.assertEqual(self.read("application/ld+json").headers["ETag"], etag)
        self.assertEqual(self.read(headers={"If-None-Match": etag}).status_int, 304)
        self.assertEqual(self.read(headers={"If-Match": etag}).status_int, 200)
        self.assertEqual(self.read(headers={"If-Match": "*"}).status_int, 200)
        self.assertEqual(self.read(headers={"If-Match": '"other"'}).status_int, 412)

    def test_a_change_needs_the_if_match_that_is_right_and_when_enforced_one(self):
        request = mock.Mock(headers={}, if_match=[])
        ldp.check_if_match(request, '"a"')  # not required: no header is fine
        with self.assertRaises(HTTPPreconditionRequired):
            ldp.check_if_match(request, '"a"', required=True)
        request = mock.Mock(headers={"If-Match": '"b"'}, if_match=['"b"'])
        with self.assertRaises(HTTPPreconditionFailed):
            ldp.check_if_match(request, '"a"')
        with self.assertRaises(HTTPPreconditionFailed):
            ldp.check_if_match(request, None)
        ldp.check_if_match(request, '"b"')
        for text, expected in (("true", True), ("false", False), ("", False)):
            request = mock.Mock()
            request.registry.settings = {ldp.SETTING_REQUIRE_IF_MATCH: text}
            self.assertIs(ldp.enforced(request), expected)

    def test_the_record_links_its_resource_by_main_entity_and_the_resource_is_named_by_its_uri(
        self,
    ):
        got = self.read()
        quads = list(ox.parse(got.body, format=ox.RdfFormat.TURTLE))
        source = "http://localhost/test_repo/person/5/"
        ark = "ark:/99999/ir/person/5"
        found = {(q.subject.value, q.predicate.value): q.object.value for q in quads}
        self.assertEqual(found[(source, MAIN_ENTITY)], ark)
        self.assertEqual(found[(ark, FOAF_NAME)], "Person 5")
        self.assertEqual(found[(source, RDF_TYPE)], "https://gracia.pub/ns/Record")
        self.assertEqual(found[(ark, RDF_TYPE)], "http://xmlns.com/foaf/0.1/Person")
        self.assertNotIn((source, "https://gracia.pub/ns/resource"), found)
        self.assertEqual(
            [q for q in quads if isinstance(q.subject, ox.BlankNode)], []
        )  # nothing is left of the node that held the content

    def test_a_record_without_a_resource_uri_is_not_valid(self):
        with self.assertRaises(ValueError):
            self.read(path=NO_RESOURCE_URI)


class PutTest(PagesCase):
    def setUp(self):
        super().setUp()
        self.add(person(5, extra=" ; foaf:knows <ark:/99999/ir/person/6>") + person(6))

    def send(self, body, content_type="text/turtle", headers=None, path=PATH):
        return self.client().put(
            path,
            body,
            headers={
                **self.admin,
                "Content-Type": content_type,
                "Accept": "text/turtle",
                **(headers or {}),
            },
            expect_errors=True,
        )

    def get(self, path=PATH, accept="text/turtle", headers=None):
        return self.client().get(
            path,
            headers={**self.admin, "Accept": accept, **(headers or {})},
            expect_errors=True,
        )

    def test_put_replaces_the_record_and_answers_204_with_the_new_etag(self):
        got = self.get()
        etag = got.headers["ETag"]
        text = got.text.replace("Person 5", "Changed")
        done = self.send(text, headers={"If-Match": etag})
        self.assertEqual(done.status_int, 204, done.text)
        self.assertEqual(done.body, b"")
        self.assertNotEqual(done.headers["ETag"], etag)
        links = done.headers.getall("Link")
        self.assertIn('<http://www.w3.org/ns/ldp#RDFSource>; rel="type"', links)
        constrained = [x for x in links if "ldp#constrainedBy" in x]
        self.assertEqual(len(constrained), 1)
        # the slug follows the label: the record is at another address now
        self.assertIn("<http://localhost/test_repo/person/", constrained[0])
        self.assertIn("/shacl>", constrained[0])
        self.assertIn("Authorization", done.headers["Vary"])
        moved = done.headers["Content-Location"]
        self.assertEqual(moved, "http://localhost/test_repo/person/changed/")
        client = self.client()
        client.follow = False
        old = client.get(PATH, headers=self.admin, expect_errors=True)
        self.assertIn(old.status_int, (301, 308))  # the old address leads to the new
        self.assertTrue(old.headers["Location"].startswith(moved.rstrip("/")))
        again = self.get()
        self.assertEqual(again.headers["ETag"], done.headers["ETag"])
        self.assertIn("Changed", again.text)
        self.assertNotIn("Person 5", again.text)
        stale = self.send(text, headers={"If-Match": etag})
        self.assertEqual(stale.status_int, 412)

    def test_what_is_stored_is_the_record_with_its_content_in_a_blank_node(self):
        text = self.get().text.replace("Person 5", "Changed")
        self.assertEqual(self.send(text).status_int, 204)
        with self.application.new_store("test_repo") as store:
            data = Graph(store.get("rec:person:5"))
        self.assertEqual(
            [o.value for o in data.objects("rec:person:5", uri.RESOURCE_URI)],
            ["ark:/99999/ir/person/5"],
        )
        content = data.value("rec:person:5", uri.RESOURCE)
        self.assertIsInstance(content, ox.BlankNode)
        self.assertEqual(data.value(content, FOAF_NAME).value, "Changed")
        self.assertEqual(data.objects("rec:person:5", MAIN_ENTITY), [])

    def test_only_the_record_and_its_main_entity_count_and_the_resource_uri_is_kept(
        self,
    ):
        text = self.get().text.replace("<ark:/99999/ir/person/5>", "<urn:other:name>")
        text += '\n<urn:else> <http://xmlns.com/foaf/0.1/name> "Else" .\n'
        self.assertEqual(self.send(text).status_int, 204)
        with self.application.new_store("test_repo") as store:
            data = Graph(store.get("rec:person:5"))
        self.assertEqual(
            [o.value for o in data.objects("rec:person:5", uri.RESOURCE_URI)],
            ["ark:/99999/ir/person/5"],
        )
        self.assertNotIn("Else", data.serialize("turtle"))

    def test_a_document_that_does_not_conform_is_a_422_with_a_validation_report(self):
        text = self.get().text
        text = text.replace(' ;\n\tfoaf:name "Person 5" .', " .")
        self.assertNotIn("foaf:name", text)
        got = self.send(text)
        self.assertEqual(got.status_int, 422, got.text)
        self.assertEqual(got.content_type, "text/turtle")
        self.assertIn("ldp#constrainedBy", str(got.headers))
        self.assertIn("Accept", got.headers["Vary"])
        found = {}
        for q in ox.parse(got.body, format=ox.RdfFormat.TURTLE):
            found.setdefault(q.predicate.value, []).append(q.object.value)
        self.assertEqual(found[ldp.SH + "conforms"], ["false"])
        self.assertIn("ark:/99999/ir/person/5", found[ldp.SH + "focusNode"])
        self.assertIn(FOAF_NAME, found[ldp.SH + "resultPath"])
        self.assertIn(ldp.SH + "Violation", found[ldp.SH + "resultSeverity"])
        self.assertNotIn("rec:person", got.text)
        again = self.get()
        self.assertIn("Person 5", again.text)  # nothing was stored

    def test_what_cannot_be_read_as_a_record_is_refused(self):
        self.assertEqual(self.send("<a> <b> <c> .", "text/html").status_int, 415)
        self.assertEqual(self.send("not turtle {").status_int, 400)
        self.assertEqual(self.send("<urn:x> <urn:y> <urn:z> .").status_int, 400)
        two = self.get().text + (
            "<http://localhost/test_repo/person/5/> "
            "<https://schema.org/mainEntity> <urn:second> .\n"
        )
        self.assertEqual(self.send(two).status_int, 400)

    def test_the_etag_is_made_of_the_uri_and_the_time_of_the_last_write_of_the_record(
        self,
    ):
        expected = ldp.record_etag("rec:person:5", "2026-03-01T00:05:00.000000Z")
        self.assertEqual(self.get().headers["ETag"], f'"{expected}"')

    def test_the_etag_is_the_etag_of_the_record_and_not_of_what_it_points_at(self):
        etag = self.get().headers["ETag"]
        text = self.get(path="/test_repo/person/6").text.replace("Person 6", "Six")
        self.assertEqual(self.send(text, path="/test_repo/person/6").status_int, 204)
        self.assertEqual(self.get().headers["ETag"], etag)  # 5 points at 6
        self.assertNotEqual(self.get(path="/test_repo/person/6").headers["ETag"], etag)

    def test_a_change_without_if_match_is_428_when_the_setting_says_so(self):
        text = self.get().text
        self.settings = {**self.settings, ldp.SETTING_REQUIRE_IF_MATCH: "true"}
        got = self.client().put(
            PATH,
            text,
            headers={**self.admin, "Content-Type": "text/turtle"},
            expect_errors=True,
        )
        self.assertEqual(got.status_int, 428)

    def test_the_shacl_of_a_source_is_the_shapes_of_its_type_and_it_is_negotiated(self):
        sh_property = ldp.SH + "property"
        for accept, fmt in (
            ("text/turtle", ox.RdfFormat.TURTLE),
            ("application/ld+json", ox.RdfFormat.JSON_LD),
            ("application/n-triples", ox.RdfFormat.N_TRIPLES),
        ):
            got = self.get(path=PATH + "/shacl", accept=accept)
            self.assertEqual(got.status_int, 200, accept)
            self.assertEqual(got.content_type, accept)
            predicates = {q.predicate.value for q in ox.parse(got.body, format=fmt)}
            self.assertIn(sh_property, predicates, accept)
        got = self.get(path=PATH + "/shacl", accept="image/png")
        self.assertEqual(got.status_int, 406)
        self.assertIn("text/turtle", got.text)
        self.assertIn("Accept", got.headers["Vary"])
        first = self.get(path=PATH + "/shacl")
        again = self.get(
            path=PATH + "/shacl", headers={"If-None-Match": first.headers["ETag"]}
        )
        self.assertEqual(again.status_int, 304)
        self.assertEqual(self.get(path="/test_repo/person/99/shacl").status_int, 404)

    def test_what_is_nested_in_the_main_entity_in_blank_nodes_is_kept_all_the_way(self):
        context = mock.Mock(uri="rec:person:5")
        context.graph = Graph()
        request = mock.Mock(path_url="http://localhost/test_repo/person/5")
        request.resource_url.return_value = "http://localhost/test_repo/person/5/"
        view = ldp.RDFSourceView.__new__(ldp.RDFSourceView)
        view.request, view.context = request, context
        posted = Graph.parse(
            """@prefix gracia: <https://gracia.pub/ns/> .
            @prefix schema: <https://schema.org/> .
            <http://localhost/test_repo/person/5/> a gracia:Record ;
                schema:mainEntity _:p .
            _:p a schema:Person ; schema:address _:a .
            _:a a schema:PostalAddress ; schema:geo _:g .
            _:g schema:latitude "1" .
            <urn:other> schema:name "left out" .""",
            "turtle",
        )
        stored, _entity = ldp.inline_resource(
            posted, ["http://localhost/test_repo/person/5/"], "rec:person:5", []
        )
        content = stored.value("rec:person:5", uri.RESOURCE)
        self.assertIsInstance(content, ox.BlankNode)
        address = stored.value(content, "https://schema.org/address")
        geo = stored.value(address, "https://schema.org/geo")
        self.assertEqual(stored.value(geo, "https://schema.org/latitude").value, "1")
        self.assertEqual(stored.value("rec:person:5", ldp.MAIN_ENTITY), None)
        self.assertNotIn("left out", stored.serialize("ntriples"))

    def test_options_says_what_is_allowed_and_where_the_shapes_are(self):
        got = self.client().options(PATH, headers=self.admin, expect_errors=True)
        self.assertEqual(got.status_int, 204)
        allow = got.headers["Allow"].split(", ")
        self.assertEqual(allow[:4], ["GET", "HEAD", "OPTIONS", "PUT"])
        self.assertEqual(got.headers["Accept-Put"], ", ".join(ldp.SUPPORTED_RDF_TYPES))
        links = got.headers.getall("Link")
        self.assertIn('<http://www.w3.org/ns/ldp#RDFSource>; rel="type"', links)
        shape = f"<http://localhost{PATH}/shacl>"
        self.assertIn(shape + '; rel="http://www.w3.org/ns/ldp#constrainedBy"', links)
        self.assertIn("Authorization", got.headers["Vary"])
        shacl = self.client().options(PATH + "/shacl", headers=self.admin)
        self.assertEqual(shacl.status_int, 204)
        self.assertEqual(shacl.headers["Allow"], "GET, HEAD, OPTIONS")
        self.assertIn('rel="type"', shacl.headers["Link"])

    def test_options_does_not_offer_what_the_person_may_not_do(self):
        got = self.client().options(PATH, headers=self.editor)
        self.assertNotIn("DELETE", got.headers["Allow"])  # nobody is given it yet
        self.assertIn("PUT", got.headers["Allow"])  # the editor may edit


TYPE_PATH = "/test_repo/person"
LDP = ldp.LDP


class ContainerTest(PagesCase):
    def setUp(self):
        super().setUp()
        self.add(person(5) + person(6))

    def get(self, path=TYPE_PATH, accept="text/turtle", headers=None, auth=True):
        sent = {"Accept": accept, **(headers or {})}
        if auth:
            sent.update(self.admin)
        return self.client().get(path, headers=sent, expect_errors=True)

    def members(self, got):
        found = []
        for q in ox.parse(got.body, format=ox.RdfFormat.TURTLE):
            if q.predicate.value == LDP + "contains":
                found.append(q.object.value)
        return found

    def links(self, got):
        found = {}
        for header in got.headers.getall("Link"):
            target, _, rel = header.partition(">; rel=")
            found.setdefault(rel.strip('"'), []).append(target.lstrip("<"))
        return found

    def test_a_type_is_a_basic_container_of_its_records(self):
        got = self.get()
        self.assertEqual(got.status_int, 200, got.text)
        self.assertEqual(got.content_type, "text/turtle")
        quads = list(ox.parse(got.body, format=ox.RdfFormat.TURTLE))
        source = "http://localhost/test_repo/person/"
        types = {q.object.value for q in quads if q.predicate.value == ldp.uri.RDF_TYPE}
        self.assertEqual(types, {LDP + "IndirectContainer", LDP + "DirectContainer"})
        self.assertEqual({q.subject.value for q in quads}, {source})
        labels = [q.object.value for q in quads if q.predicate.value == uri.LABEL]
        self.assertEqual(labels, ["Person"])
        members = self.members(got)
        self.assertIn(source + "5/", members)
        self.assertIn(source + "6/", members)
        self.assertEqual(
            members.index(source + "6/") < members.index(source + "5/"), False
        )
        links = self.links(got)
        self.assertEqual(
            links[f'"{LDP}type"'.strip('"')] if False else links["type"],
            [LDP + "IndirectContainer"],
        )
        self.assertEqual(links[LDP + "constrainedBy"], [source + "shacl"])
        self.assertEqual(got.headers["Allow"], "GET, HEAD, OPTIONS, POST")
        self.assertEqual(got.headers["Accept-Post"], ", ".join(ldp.SUPPORTED_RDF_TYPES))
        self.assertEqual(got.headers["Cache-Control"], "private, no-cache")
        self.assertIn("Authorization", got.headers["Vary"])
        self.assertNotIn("first", links)  # one page: no links to the others
        self.assertNotIn("Content-Location", got.headers)
        self.assertNotIn(LDP + "Page", {q.object.value for q in quads})

    def test_the_container_is_indirect_and_its_members_are_the_resources_of_the_records(
        self,
    ):
        got = self.get()
        source = "http://localhost/test_repo/person/"
        found = {}
        for q in ox.parse(got.body, format=ox.RdfFormat.TURTLE):
            found.setdefault(q.predicate.value, []).append(q.object.value)
        self.assertEqual(found[LDP + "membershipResource"], [source])
        rdfs_member = "http://www.w3.org/2000/01/rdf-schema#member"
        self.assertEqual(found[LDP + "hasMemberRelation"], [rdfs_member])
        self.assertEqual(
            found[LDP + "insertedContentRelation"], [ldp.MAIN_ENTITY.value]
        )
        self.assertIn(source + "5/", found[LDP + "contains"])
        # the members are what the records are about (their gracia:resource_uri);
        # Ada, of the fixture, has none
        self.assertEqual(
            sorted(found[rdfs_member]),
            ["ark:/99999/ir/person/5", "ark:/99999/ir/person/6"],
        )
        self.assertIn("@prefix rdfs:", got.text)

    def test_it_is_negotiated_and_has_an_etag_that_changes_when_the_repository_does(
        self,
    ):
        self.assertEqual(self.get(accept="image/png").status_int, 406)
        self.assertEqual(self.get(accept="application/ld+json").status_int, 200)
        first = self.get()
        etag = first.headers["ETag"]
        self.assertEqual(self.get(headers={"If-None-Match": etag}).status_int, 304)
        self.add(person(7))
        self.assertNotEqual(self.get().headers["ETag"], etag)
        self.assertEqual(len(self.members(self.get())), len(self.members(first)) + 1)

    def test_the_address_of_a_member_is_its_slug_and_the_etag_follows_the_members(self):
        self.add(
            person(8, extra=" ; foaf:mbox <mailto:a@b.c>").replace(
                "gracia:label", 'gracia:slug "eight" ; gracia:label'
            )
        )
        source = "http://localhost/test_repo/person/"
        got = self.get()
        self.assertIn(source + "eight/", self.members(got))
        self.assertNotIn(source + "8/", self.members(got))
        self.assertIn(source + "5/", self.members(got))  # no slug: its number
        etag = got.headers["ETag"]
        self.assertEqual(self.get().headers["ETag"], etag)
        later = person(8).replace("gracia:label", 'gracia:slug "eight" ; gracia:label')
        later = later.replace("2026-03-01T00:08:00", "2026-04-01T00:08:00")
        self.add(later)  # a member that was written again
        self.assertNotEqual(self.get().headers["ETag"], etag)

    def test_the_members_are_paged_a_hundred_at_a_time_with_links_to_the_pages(self):
        self.add(
            "".join(person(n) for n in range(100, 330))
        )  # 233 in all: Ada, 5 and 6 too
        source = "http://localhost/test_repo/person/"
        first = self.get()
        self.assertEqual(len(self.members(first)), 100)
        links = self.links(first)
        self.assertEqual(links["first"], [source + "?page=1"])
        self.assertEqual(links["next"], [source + "?page=2"])
        self.assertEqual(links["last"], [source + "?page=3"])
        self.assertNotIn("prev", links)
        self.assertEqual(links["type"], [LDP + "IndirectContainer", LDP + "Page"])
        self.assertEqual(first.headers["Content-Location"], source + "?page=1")
        explicit = self.get(TYPE_PATH + "?page=1")
        self.assertNotIn("Content-Location", explicit.headers)  # it is what it asked
        second = self.get(TYPE_PATH + "?page=2")
        links = self.links(second)
        self.assertEqual(links["prev"], [source + "?page=1"])
        self.assertEqual(links["next"], [source + "?page=3"])
        third = self.get(TYPE_PATH + "?page=3")
        links = self.links(third)
        self.assertNotIn("next", links)
        self.assertEqual(links["prev"], [source + "?page=2"])
        self.assertEqual(len(self.members(third)), 33)
        for got, number, following in (
            (first, 1, source + "?page=2"),
            (second, 2, source + "?page=3"),
            (third, 3, ldp.RDF_NIL),
        ):
            page = source + f"?page={number}"
            found = {}
            for q in ox.parse(got.body, format=ox.RdfFormat.TURTLE):
                if q.subject.value == page:
                    found.setdefault(q.predicate.value, []).append(q.object.value)
            self.assertEqual(found[ldp.uri.RDF_TYPE], [LDP + "Page"])
            self.assertEqual(found[LDP + "pageOf"], [source])
            self.assertEqual(found[LDP + "nextPage"], [following])
        everything = self.members(first) + self.members(second) + self.members(third)
        self.assertEqual(len(set(everything)), 233)
        etags_of_pages = {p.headers["ETag"] for p in (first, second, third)}
        self.assertEqual(len(etags_of_pages), 3)  # a page of its own
        self.assertEqual(self.get(TYPE_PATH + "?page=4").status_int, 404)
        for bad in ("x", "0", "-1", "1.5", ""):
            self.assertEqual(self.get(TYPE_PATH + "?page=" + bad).status_int, 400, bad)

    def test_an_empty_container_has_a_first_page_and_no_other(self):
        with self.application.new_store("test_repo") as store:
            store.delete(["rec:person:1", "rec:person:5", "rec:person:6"])
        for path in (TYPE_PATH, TYPE_PATH + "?page=1"):
            got = self.get(path)
            self.assertEqual(got.status_int, 200, path)
            self.assertEqual(self.members(got), [])
            self.assertNotIn("first", self.links(got))
        self.assertEqual(self.get(TYPE_PATH + "?page=2").status_int, 404)

    def test_the_shacl_of_a_type_is_the_shacl_of_its_records(self):
        of_type = self.get(TYPE_PATH + "/shacl")
        of_record = self.get(TYPE_PATH + "/5/shacl")
        self.assertEqual(of_type.status_int, 200)
        self.assertEqual(of_type.text, of_record.text)
        self.assertEqual(of_type.headers["ETag"], of_record.headers["ETag"])
        self.assertEqual(
            self.get(TYPE_PATH + "/shacl", accept="image/png").status_int, 406
        )
        for accept in ("application/ld+json", "application/n-triples"):
            self.assertEqual(
                self.get(TYPE_PATH + "/shacl", accept=accept).content_type, accept
            )

    def test_options_put_post_and_delete_of_a_container(self):
        got = self.client().options(TYPE_PATH, headers=self.admin)
        self.assertEqual(got.status_int, 204)
        self.assertEqual(got.headers["Allow"], "GET, HEAD, OPTIONS, POST")
        self.assertEqual(got.headers["Accept-Post"], ", ".join(ldp.SUPPORTED_RDF_TYPES))
        self.assertEqual(self.links(got)["type"], [LDP + "IndirectContainer"])
        for method in ("put", "delete"):
            sent = getattr(self.client(), method)(
                TYPE_PATH, headers=self.admin, expect_errors=True
            )
            self.assertEqual(sent.status_int, 405, method)
            self.assertEqual(sent.headers["Allow"], "GET, HEAD, OPTIONS, POST")

    def document(self, name="Fresh"):
        """What a client sends to make a record: what it got of record 5, said of the
        container (the null relative uri) and with a resource of its own."""
        text = self.get(TYPE_PATH + "/5").text
        text = text.replace("http://localhost/test_repo/person/5/", "")
        text = text.replace("<ark:/99999/ir/person/5>", "_:p").replace("Person 5", name)
        return text.replace("\n<> a", "\n<> a")

    def post(self, body, content_type="text/turtle", path=TYPE_PATH, headers=None):
        return self.client().post(
            path,
            body,
            headers={**self.admin, "Content-Type": content_type, **(headers or {})},
            expect_errors=True,
        )

    def test_a_post_makes_a_record_of_the_document_and_says_where_it_is(self):
        before = len(self.members(self.get()))
        got = self.post(self.document())
        self.assertEqual(got.status_int, 201, got.text)
        place = got.headers["Location"]
        self.assertTrue(place.startswith("http://localhost/test_repo/person/"))
        self.assertTrue(place.endswith("/"))
        self.assertTrue(got.headers["ETag"])
        links = self.links(got)
        self.assertEqual(links["type"], [LDP + "RDFSource"])
        self.assertEqual(links[LDP + "constrainedBy"], [place + "shacl"])
        self.assertIn("Authorization", got.headers["Vary"])
        self.assertEqual(len(self.members(self.get())), before + 1)
        again = self.get(place.removeprefix("http://localhost"))
        self.assertEqual(again.status_int, 200)
        self.assertEqual(again.headers["ETag"], got.headers["ETag"])
        self.assertIn("Fresh", again.text)
        self.assertIn(place, again.text)  # the record is at its own address
        self.assertIn("mainEntity", again.text)

    def test_the_number_and_the_resource_uri_of_a_new_record_are_the_servers(self):
        got = self.post(self.document().replace("_:p", "<urn:mine>"))
        self.assertEqual(got.status_int, 201, got.text)
        self.assertTrue(got.headers["Location"].endswith("/fresh/"))  # from the label
        number = int(self.number_of("fresh"))
        with self.application.new_store("test_repo") as store:
            data = Graph(store.get(f"rec:person:{number}"))
        found = [
            o.value for o in data.objects(f"rec:person:{number}", uri.RESOURCE_URI)
        ]
        self.assertEqual(found, [f"ark:/99999/ir/person/{number}"])
        self.assertIsInstance(
            data.value(f"rec:person:{number}", uri.RESOURCE), ox.BlankNode
        )
        self.assertNotIn("urn:mine", data.serialize("ntriples"))

    def test_the_subject_may_be_the_address_without_the_slash(self):
        text = self.document().replace(
            "\n<> a", "\n<http://localhost/test_repo/person> a"
        )
        self.assertEqual(self.post(text).status_int, 201)

    def test_a_document_that_does_not_conform_is_not_made_and_gets_a_report(self):
        before = len(self.members(self.get()))
        text = self.document().replace(' ;\n\tfoaf:name "Fresh" .', " .")
        self.assertNotIn("foaf:name", text)
        got = self.post(text)
        self.assertEqual(got.status_int, 422, got.text)
        self.assertEqual(got.content_type, "text/turtle")
        found = {}
        for q in ox.parse(got.body, format=ox.RdfFormat.TURTLE):
            found.setdefault(q.predicate.value, []).append(q.object.value)
        self.assertEqual(found[ldp.SH + "conforms"], ["false"])
        self.assertIn(FOAF_NAME, found[ldp.SH + "resultPath"])
        self.assertNotIn("rec:person", got.text)
        self.assertNotIn("Location", got.headers)
        self.assertEqual(len(self.members(self.get())), before)  # nothing was made

    def test_a_post_that_is_not_a_record_is_refused(self):
        self.assertEqual(self.post("<a> <b> <c> .", "text/html").status_int, 415)
        self.assertEqual(self.post("not turtle {").status_int, 400)
        self.assertEqual(self.post("<urn:x> <urn:y> <urn:z> .").status_int, 400)
        anonymous = self.client().post(
            TYPE_PATH,
            self.document(),
            headers={"Content-Type": "text/turtle"},
            expect_errors=True,
        )
        self.assertIn(anonymous.status_int, (401, 403))


REPO_PATH = "/test_repo/"


class RepositoryContainerTest(PagesCase):
    def get(self, accept="text/turtle", headers=None, auth=True, path=REPO_PATH):
        sent = {"Accept": accept, **(headers or {})}
        if auth:
            sent.update(self.admin)
        return self.client().get(path, headers=sent, expect_errors=True)

    def parsed(self, got):
        found = {}
        for q in ox.parse(got.body, format=ox.RdfFormat.TURTLE):
            found.setdefault(q.predicate.value, []).append(q.object.value)
        return found

    def test_a_repository_is_a_basic_container_of_its_types(self):
        got = self.get()
        self.assertEqual(got.status_int, 200, got.text)
        self.assertEqual(got.content_type, "text/turtle")
        found = self.parsed(got)
        source = "http://localhost/test_repo/"
        types = found[ldp.uri.RDF_TYPE]
        self.assertEqual(set(types), {LDP + "BasicContainer", LDP + "Container"})
        self.assertEqual(found[uri.LABEL], ["test_repo"])
        contains = found[LDP + "contains"]
        self.assertIn(source + "person/", contains)
        self.assertIn(source + "type/", contains)
        self.assertEqual(contains, sorted(contains))  # by slug
        self.assertEqual(got.headers["Allow"], "GET, HEAD, OPTIONS")
        self.assertNotIn("Accept-Post", got.headers)
        self.assertEqual(
            got.headers.getall("Link"), [f'<{LDP}BasicContainer>; rel="type"']
        )
        self.assertIn("Authorization", got.headers["Vary"])

    def test_it_is_negotiated_has_an_etag_and_the_page_for_a_browser_stays(self):
        self.assertEqual(self.get(accept="image/png").status_int, 406)
        for accept in ("application/ld+json", "application/n-triples"):
            self.assertEqual(self.get(accept=accept).content_type, accept)
        etag = self.get().headers["ETag"]
        self.assertEqual(self.get(headers={"If-None-Match": etag}).status_int, 304)
        self.assertEqual(self.get(accept="text/html").content_type, "text/html")
        self.assertEqual(
            self.get(accept="application/json").content_type, "application/json"
        )

    def test_a_person_sees_the_types_that_they_may_see(self):
        every = set(self.parsed(self.get())[LDP + "contains"])
        some = set(self.parsed(self.get(auth=False))[LDP + "contains"])
        self.assertIn("http://localhost/test_repo/user/", every)
        self.assertNotIn("http://localhost/test_repo/user/", some)  # a private type
        self.assertIn("http://localhost/test_repo/person/", some)
        self.assertNotEqual(
            self.get().headers["ETag"], self.get(auth=False).headers["ETag"]
        )

    def test_a_repository_cannot_be_written_and_has_no_shapes(self):
        client = self.client()
        for method in ("post", "put", "delete"):
            got = getattr(client, method)(
                REPO_PATH, headers=self.admin, expect_errors=True
            )
            self.assertEqual(got.status_int, 405, method)
            self.assertEqual(got.headers["Allow"], "GET, HEAD, OPTIONS")
        got = client.options(REPO_PATH, headers=self.admin)
        self.assertEqual(got.status_int, 204)
        self.assertEqual(got.headers["Allow"], "GET, HEAD, OPTIONS")
        self.assertEqual(self.get(path=REPO_PATH + "shacl").status_int, 404)


FOAF_KNOWS = "http://xmlns.com/foaf/0.1/knows"


class DeleteTest(PagesCase):
    def setUp(self):
        super().setUp()
        # 5 points at 6 (foaf:knows): 6 cannot go before 5
        self.add(person(5, extra=" ; foaf:knows <ark:/99999/ir/person/6>") + person(6))

    def delete(self, path, accept="text/turtle", headers=None, auth=True):
        sent = {"Accept": accept, **(headers or {})}
        if auth:
            sent.update(self.admin)
        return self.client().delete(path, headers=sent, expect_errors=True)

    def test_a_record_that_others_point_at_is_a_409_with_a_report_that_names_them(self):
        got = self.delete("/test_repo/person/6")
        self.assertEqual(got.status_int, 409, got.text)
        self.assertEqual(got.content_type, "text/turtle")
        found = {}
        for q in ox.parse(got.body, format=ox.RdfFormat.TURTLE):
            found.setdefault(q.predicate.value, []).append(q.object.value)
        gone, pointing = (
            "http://localhost/test_repo/person/6/",
            "http://localhost/test_repo/person/5/",
        )
        self.assertEqual(found[ldp.SH + "conforms"], ["false"])
        self.assertEqual(found[ldp.SH + "focusNode"], [gone])
        self.assertEqual(found[ldp.SH + "resultPath"], [FOAF_KNOWS])
        self.assertEqual(found[ldp.SH + "value"], [pointing])
        self.assertEqual(found[ldp.SH + "resultSeverity"], [ldp.SH + "Violation"])
        self.assertEqual(
            found[ldp.SH + "sourceConstraintComponent"],
            ["https://gracia.pub/ns/ReferentialIntegrityConstraint"],
        )
        self.assertEqual(
            found[ldp.SH + "resultMessage"],
            [f"Cannot delete <{gone}>: still referenced via foaf:knows by 1 resource."],
        )
        links = got.headers.getall("Link")
        self.assertIn(
            f'<{gone}shacl>; rel="http://www.w3.org/ns/ldp#constrainedBy"', links
        )
        self.assertIn("Accept", got.headers["Vary"])
        self.assertNotIn("rec:person", got.text)
        self.assertEqual(self.get_status("/test_repo/person/6"), 200)  # still there

    def get_status(self, path):
        return (
            self.client().get(path, headers=self.admin, expect_errors=True).status_int
        )

    def test_a_client_that_asks_for_json_gets_problem_details(self):
        for accept in ("application/problem+json", "application/json"):
            got = self.delete("/test_repo/person/6", accept=accept)
            self.assertEqual(got.status_int, 409)
            self.assertEqual(got.content_type, accept)
            body = json.loads(got.text)
            self.assertEqual(body["status"], 409)
            self.assertEqual(body["instance"], "http://localhost/test_repo/person/6/")
            self.assertEqual(
                body["referencedBy"], ["http://localhost/test_repo/person/5/"]
            )
            self.assertIn("still referenced", body["detail"])
        got = self.delete("/test_repo/person/6", accept="application/ld+json")
        self.assertEqual(got.content_type, "application/ld+json")
        got = self.delete("/test_repo/person/6", accept="image/png")  # an error is told
        self.assertEqual(got.status_int, 409)
        self.assertEqual(got.content_type, "text/turtle")

    def test_the_one_that_points_goes_first_and_then_the_other_can(self):
        self.assertEqual(self.delete("/test_repo/person/5").status_int, 204)
        self.assertEqual(self.get_status("/test_repo/person/5"), 410)  # gone
        got = self.delete("/test_repo/person/6")
        self.assertEqual(got.status_int, 204, got.text)
        self.assertEqual(got.body, b"")
        self.assertEqual(self.get_status("/test_repo/person/6"), 410)
        members = self.client().get(
            "/test_repo/person", headers={**self.admin, "Accept": "text/turtle"}
        )
        self.assertNotIn("/person/5/", members.text)
        self.assertNotIn("/person/6/", members.text)

    def test_it_asks_for_the_right_to_delete_and_the_etag_when_there_is_one(self):
        editor = self.client().delete(
            "/test_repo/person/5", headers=self.editor, expect_errors=True
        )
        self.assertEqual(editor.status_int, 403)  # an editor edits
        anonymous = self.delete("/test_repo/person/5", auth=False)
        self.assertIn(anonymous.status_int, (401, 403))
        stale = self.delete("/test_repo/person/5", headers={"If-Match": '"nope"'})
        self.assertEqual(stale.status_int, 412)
        self.assertEqual(self.get_status("/test_repo/person/5"), 200)  # none went
        etag = (
            self.client()
            .get("/test_repo/person/5", headers={**self.admin, "Accept": "text/turtle"})
            .headers["ETag"]
        )
        self.assertEqual(
            self.delete("/test_repo/person/5", headers={"If-Match": etag}).status_int,
            204,
        )
        self.assertEqual(self.delete("/test_repo/person/99").status_int, 404)

    def test_the_message_counts_who_points_and_by_which_property(self):
        self.add(
            "".join(
                person(n, extra=" ; foaf:knows <ark:/99999/ir/person/6>")
                for n in (7, 8)
            )
        )
        got = self.delete("/test_repo/person/6")
        text = got.text
        self.assertIn("by 3 resources", text)
        values = [
            q.object.value
            for q in ox.parse(got.body, format=ox.RdfFormat.TURTLE)
            if q.predicate.value == ldp.SH + "value"
        ]
        self.assertEqual(
            sorted(values),
            [f"http://localhost/test_repo/person/{n}/" for n in (5, 7, 8)],
        )
