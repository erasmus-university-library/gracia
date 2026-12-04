"""The HTTP API of the Linked Data Platform: what implements `IRDFSource` is RDF.

There are three layers, each with its own uri:

- the record (`record_uri`, `rec:<slug>:<n>`): what is stored,
- the RDFSource (`source_uri`): the document at the http address of the record, which
  is what this module serves, and
- the resource (`resource_uri`): the thing the record describes.

A client of the API only sees the http address, so in what is served the record uri is
replaced by the source uri.

What is here: the RDF renderer (`rdf`), the etag and the preconditions (`If-Match`,
`If-None-Match`), the headers every answer has, the records, the containers (the types,
the repository, the files of a record) and the files, which are non-RDF sources."""

import hashlib
import json
from urllib.parse import quote, unquote

import pyoxigraph as ox
from pyramid.config.views import MultiView
from pyramid.httpexceptions import (
    HTTPBadRequest,
    HTTPConflict,
    HTTPForbidden,
    HTTPMethodNotAllowed,
    HTTPNotAcceptable,
    HTTPNotFound,
    HTTPNotModified,
    HTTPPreconditionFailed,
    HTTPPreconditionRequired,
    HTTPUnsupportedMediaType,
)
from pyramid.view import _find_views, view_config
from zope.interface import providedBy

from gracia import uri
from gracia.files import (
    FILE_URI_PREFIX,
    File,
    deleted_at,
    encoded_name,
    file_nodes,
    listed_files,
)
from gracia.graph import Graph, ParseError
from gracia.interfaces import (
    IBasicContainer,
    IFile,
    IFilesContainer,
    IIndirectContainer,
    IRDFSource,
    IRepository,
)
from gracia.store import DuplicateValue, ReferencedError, page_window
from gracia.types.type import HIDDEN, RecordDeleted, record_class

# what can be asked for, in the order that wins when the request does not care: the
# matcher, the views and the 406 are all made of this
SUPPORTED_RDF_TYPES = ("text/turtle", "application/ld+json", "application/n-triples")
FORMATS = {
    "text/turtle": "turtle",
    "application/ld+json": "jsonld",
    "application/n-triples": "ntriples",
}
SAFE_METHODS = ("GET", "HEAD")
PAGE_SIZE = 100  # the members of a container that a page lists
SETTING_REQUIRE_IF_MATCH = "gracia.ldp_require_if_match"
SCHEMA = "https://schema.org/"
RDFS = "http://www.w3.org/2000/01/rdf-schema#"
MAIN_ENTITY = ox.NamedNode(SCHEMA + "mainEntity")
LDP = "http://www.w3.org/ns/ldp#"
ACTIVITY_STREAMS = "https://www.w3.org/ns/activitystreams#"
DCTERMS = "http://purl.org/dc/terms/"
XSD = "http://www.w3.org/2001/XMLSchema#"
GRACIA = "https://gracia.pub/ns/"
PROBLEM_JSON = "application/problem+json"
REPORT_REFERRERS = 100  # the records that point at a record that the report names
SH = "http://www.w3.org/ns/shacl#"
RDF_NIL = "http://www.w3.org/1999/02/22-rdf-syntax-ns#nil"
XSD_BOOLEAN = "http://www.w3.org/2001/XMLSchema#boolean"


def supported_types(request) -> list[str]:
    """What the views of the context accept, asked of the registry in the way the
    router asks it (the views of the interfaces of the context, the most specific
    first): the media types they are registered for."""
    views = _find_views(
        request.registry,
        request.request_iface,
        providedBy(request.context),
        request.view_name,
    )
    found = []
    for view in views:
        if isinstance(view, MultiView):
            offers = list(view.accepts)
        else:
            offers = [getattr(view, "__accept__", None)]
        for offer in offers:
            if offer is not None and "*" not in str(offer) and str(offer) not in found:
                found.append(str(offer))
    return found


def make_etag(*parts: str) -> str:
    """An etag of the LDP system: a hash of what the parts say. It is its own, not the
    etag of a page (`gracia.utils.etags`, which is also made of what a record points
    at), and it is made of what is at hand, with no query."""
    text = "\n".join(parts).encode("utf-8")
    return hashlib.blake2b(text, digest_size=8).hexdigest()


def record_etag(record_uri: str, modified_at: str) -> str:
    """The etag of a record by itself: it changes when the record does, as
    `gracia:modified_at` is the time of every write."""
    return make_etag("record", record_uri, modified_at)


def not_acceptable(request) -> HTTPNotAcceptable:
    lines = [
        "406 Not Acceptable: Requested media type is not supported.",
        "Supported representations for this resource:",
    ]
    for media_type in supported_types(request):
        lines.append("- " + media_type)
    return HTTPNotAcceptable(
        body=("\n".join(lines) + "\n").encode("utf-8"),
        content_type="text/plain",
        charset="utf-8",
    )


def negotiate(request) -> tuple[str, str]:
    """The media type and the format of the answer, by the Accept header: 406 when
    the request accepts none of them."""
    acceptable = request.accept.acceptable_offers(list(SUPPORTED_RDF_TYPES))
    if not acceptable:
        raise not_acceptable(request)
    media_type = acceptable[0][0]
    return media_type, FORMATS[media_type]


class RDFRenderer:
    """The renderer `rdf`: a view returns a `Graph`, the Accept header of the request
    says how it is written."""

    def __init__(self, info):
        self.info = info

    def __call__(self, value, system):
        request = system["request"]
        media_type, fmt = negotiate(request)
        response = request.response
        response.content_type = media_type
        response.charset = "utf-8"
        prefixes = {"schema": SCHEMA, "ldp": LDP, "rdfs": RDFS}
        repository = getattr(system["context"], "repository", None)
        if repository is not None:
            prefixes.update(repository.prefix_map())
        return value.serialize(fmt, prefixes)


def check_if_match(request, etag: str | None, required: bool = False) -> None:
    """The precondition of a change: 428 when it is required and the request has none,
    412 when the request says an etag (or `*`) that the resource does not have."""
    if "If-Match" not in request.headers:
        if required:
            raise HTTPPreconditionRequired("send If-Match with the etag you have read")
        return
    if etag is None or etag not in request.if_match:
        raise HTTPPreconditionFailed("the resource is not what If-Match says")


def enforced(request) -> bool:
    """Whether a request that changes something must have an If-Match header."""
    setting = request.registry.settings.get(SETTING_REQUIRE_IF_MATCH, "false")
    return str(setting).lower() in ("1", "true", "yes")


def add_headers(request) -> None:
    """`Vary` on every answer of the request, the errors as well (a cache must not
    give what one person may see to another, nor turtle to who asked for JSON-LD)."""

    def vary(_request, response):
        have = response.vary or ()
        for name in ("Authorization", "Accept"):
            if name.lower() not in [each.lower() for each in have]:
                have = (*have, name)
        response.vary = have

    request.add_response_callback(vary)


def inline_resource(
    posted: Graph, sources: list[str], record_uri: str, resource_uris: list
) -> tuple[Graph, ox.NamedNode | ox.BlankNode | None]:
    """What is stored of a document that was sent: the other way round of
    `RDFSourceView.graph`. Only the gracia:Record that is the source (its subject is
    one of the `sources`: the address of the request) counts, and the resource that its
    schema:mainEntity points at, which is stored as the blank node that holds the
    content (gracia:resource). The record is `record_uri`, and the resource uris are
    those it was given, not what a client says. What does not belong to the record or to
    that resource is left out. It is the graph, and the resource the client pointed at
    (None: it pointed at none)."""
    source = None
    for name in sources:
        if ox.NamedNode(name) in posted.subjects():
            source = ox.NamedNode(name)
    if source is None:
        raise HTTPBadRequest(f"there is nothing about {sources[0]}")
    if ox.NamedNode(uri.RECORD_CLASS) not in posted.objects(source, uri.RDF_TYPE):
        raise HTTPBadRequest(f"{source.value} has to be a gracia:Record")
    mains = posted.objects(source, MAIN_ENTITY)
    if len(mains) > 1:
        raise HTTPBadRequest("a record has one schema:mainEntity, not more")
    if mains and not isinstance(mains[0], (ox.NamedNode, ox.BlankNode)):
        raise HTTPBadRequest("schema:mainEntity has to point at a resource")
    entity = mains[0] if mains else None
    by_subject: dict = {}
    for quad in posted:
        by_subject.setdefault(quad.subject, []).append(quad)
    todo = [source]
    if entity is not None:
        todo.append(entity)
    seen = set(todo)
    found = []
    while todo:
        node = todo.pop()
        for quad in by_subject.get(node, []):
            found.append(quad)
            if isinstance(quad.object, ox.BlankNode) and quad.object not in seen:
                seen.add(quad.object)
                todo.append(quad.object)
    record_node = ox.NamedNode(record_uri)
    content = ox.BlankNode()
    names = {source: record_node}
    if entity is not None:
        names[entity] = content
    left_out = {MAIN_ENTITY.value, uri.RESOURCE, uri.RESOURCE_URI, *HIDDEN}
    home = ox.DefaultGraph()
    quads = []
    for quad in found:
        if quad.subject == source and quad.predicate.value in left_out:
            continue
        subject = names.get(quad.subject, quad.subject)
        obj = names.get(quad.object, quad.object)
        if isinstance(obj, ox.NamedNode):
            obj = stored_file_uri(obj, sources)
        quads.append(ox.Quad(subject, quad.predicate, obj, home))
    if entity is not None:
        quads.append(ox.Quad(record_node, ox.NamedNode(uri.RESOURCE), content, home))
    for resource_uri in resource_uris:
        quads.append(
            ox.Quad(record_node, ox.NamedNode(uri.RESOURCE_URI), resource_uri, home)
        )
    return Graph(ox.Dataset(quads)), entity


def stored_file_uri(term, sources: list[str]):
    """What a document says of a file of the record by its address
    (`<source>files/<name>`) is stored as the uri of the file (`file:files/<name>`):
    the address of a site is not what a record keeps."""
    for source in sources:
        start = source.rstrip("/") + "/files/"
        if term.value.startswith(start):
            name = unquote(term.value[len(start) :])
            return ox.NamedNode(FILE_URI_PREFIX + encoded_name(name))
    return term


def source_address(request, record, target: str) -> str:
    """An address that a record keeps, as it is at the source uri of the record: the uri
    of a file of the record (`file:files/<name>`) is the address of the file below the
    source; anything else is an address already."""
    if target.startswith(FILE_URI_PREFIX):
        name = unquote(target[len(FILE_URI_PREFIX) :])
        return request.resource_url(record, "files", name)
    return target


def tombstone(request, file, deleted: str, redirect: str | None = None):
    """The answer to a GET of a file that is deleted: 410 Gone, or, when it says where
    it went (`gracia:fileRedirectLocation`), 301 Moved Permanently with the Location,
    and in both a tombstone of the file: an `as:Tombstone` with the time it was deleted
    and, if it went somewhere, `dcterms:isReplacedBy` (written as the request asks,
    Turtle if it does not care). The addresses are those of the source, not what the
    record keeps."""
    media_type, fmt = negotiate(request)
    home = ox.DefaultGraph()
    subject = ox.NamedNode(request.resource_url(file.__parent__, file.name))
    quads = [
        ox.Quad(
            subject,
            ox.NamedNode(uri.RDF_TYPE),
            ox.NamedNode(ACTIVITY_STREAMS + "Tombstone"),
            home,
        ),
        ox.Quad(
            subject,
            ox.NamedNode(ACTIVITY_STREAMS + "deleted"),
            ox.Literal(deleted, datatype=ox.NamedNode(XSD + "dateTime")),
            home,
        ),
    ]
    response = request.response
    response.status_int = 410
    if redirect:
        target = source_address(request, file.record, redirect)
        quads.append(
            ox.Quad(
                subject,
                ox.NamedNode(DCTERMS + "isReplacedBy"),
                ox.NamedNode(target),
                home,
            )
        )
        response.status_int = 301
        response.headers["Location"] = target
    add_headers(request)
    response.cache_control = "private, no-cache"
    response.content_type = media_type
    response.charset = "utf-8"
    prefixes = {"as": ACTIVITY_STREAMS, "dcterms": DCTERMS, "xsd": XSD}
    response.text = Graph(ox.Dataset(quads)).serialize(fmt, prefixes)
    return response


def validation_report(errors, names: dict[str, str]) -> Graph:
    """The violations as a sh:ValidationReport, of the nodes the client knows: `names`
    says what a node of the record is called by the client (a blank node is written
    `_:label`), not the record uri and the blank node."""
    home = ox.DefaultGraph()
    report = ox.BlankNode()
    rdf_type = ox.NamedNode(uri.RDF_TYPE)
    quads = [
        ox.Quad(report, rdf_type, ox.NamedNode(SH + "ValidationReport"), home),
        ox.Quad(
            report,
            ox.NamedNode(SH + "conforms"),
            ox.Literal("false", datatype=ox.NamedNode(XSD_BOOLEAN)),
            home,
        ),
    ]
    for violation in errors:
        result = ox.BlankNode()
        focus = names.get(violation.focus_node, violation.focus_node)
        if focus.startswith("_:"):
            focus_node = ox.BlankNode(focus[2:])
        else:
            focus_node = ox.NamedNode(focus)
        message = violation.message
        for old, new in names.items():
            message = message.replace(old, new)
        quads.append(ox.Quad(report, ox.NamedNode(SH + "result"), result, home))
        quads.append(
            ox.Quad(result, rdf_type, ox.NamedNode(SH + "ValidationResult"), home)
        )
        quads.append(ox.Quad(result, ox.NamedNode(SH + "focusNode"), focus_node, home))
        if violation.path:
            path = ox.NamedNode(violation.path)
            quads.append(ox.Quad(result, ox.NamedNode(SH + "resultPath"), path, home))
        severity = ox.NamedNode(SH + violation.severity)
        quads.append(
            ox.Quad(result, ox.NamedNode(SH + "resultSeverity"), severity, home)
        )
        if violation.constraint_component:
            component = ox.NamedNode(violation.constraint_component)
            quads.append(
                ox.Quad(
                    result,
                    ox.NamedNode(SH + "sourceConstraintComponent"),
                    component,
                    home,
                )
            )
        quads.append(
            ox.Quad(result, ox.NamedNode(SH + "message"), ox.Literal(message), home)
        )
    return Graph(ox.Dataset(quads))


def record_etag_of(record_uri: str, graph: Graph) -> str | None:
    """The etag of a record by itself, of what it says when it was read (None: it says
    no time of modification)."""
    modified = graph.value(record_uri, uri.MODIFIED_AT)
    if modified is None:
        return None
    return record_etag(record_uri, modified.value)


def compact(iri: str, prefixes: dict[str, str]) -> str:
    """`schema:author` for a uri that a prefix is for, else `<uri>`."""
    for prefix, namespace in sorted(prefixes.items(), key=lambda p: -len(p[1])):
        if namespace and iri.startswith(namespace):
            return f"{prefix}:{iri[len(namespace) :]}"
    return f"<{iri}>"


def pointing_property(graph: Graph, targets: set) -> str | None:
    """The property by which a record points at one of the targets: the predicate of
    the triple that has it, or, when it is an item of a list, of the list."""
    cells = {}
    for quad in graph:
        cells.setdefault(quad.object, []).append(quad)
    todo = [quad for target in targets for quad in cells.get(target, [])]
    seen = set()
    while todo:
        quad = todo.pop()
        if quad.predicate.value not in (uri.RDF_NS.first, uri.RDF_NS.rest):
            return quad.predicate.value
        if quad.subject not in seen:  # up the list to the cell that the property has
            seen.add(quad.subject)
            todo += cells.get(quad.subject, [])
    return None


def reference_report(
    source: str, groups: list[tuple[str | None, list[str], str]]
) -> Graph:
    """The refusal to delete as a sh:ValidationReport: a result for each property by
    which records point at the source, with the records (`sh:value`)."""
    home = ox.DefaultGraph()
    report = ox.BlankNode()
    rdf_type = ox.NamedNode(uri.RDF_TYPE)
    focus = ox.NamedNode(source)
    quads = [
        ox.Quad(report, rdf_type, ox.NamedNode(SH + "ValidationReport"), home),
        ox.Quad(
            report,
            ox.NamedNode(SH + "conforms"),
            ox.Literal("false", datatype=ox.NamedNode(XSD_BOOLEAN)),
            home,
        ),
    ]
    for predicate, pointing, message in groups:
        result = ox.BlankNode()
        quads.append(ox.Quad(report, ox.NamedNode(SH + "result"), result, home))
        quads.append(
            ox.Quad(result, rdf_type, ox.NamedNode(SH + "ValidationResult"), home)
        )
        quads.append(
            ox.Quad(
                result,
                ox.NamedNode(SH + "resultSeverity"),
                ox.NamedNode(SH + "Violation"),
                home,
            )
        )
        quads.append(ox.Quad(result, ox.NamedNode(SH + "focusNode"), focus, home))
        if predicate is not None:
            path = ox.NamedNode(predicate)
            quads.append(ox.Quad(result, ox.NamedNode(SH + "resultPath"), path, home))
        for record in pointing:
            value = ox.NamedNode(record)
            quads.append(ox.Quad(result, ox.NamedNode(SH + "value"), value, home))
        component = ox.NamedNode(GRACIA + "ReferentialIntegrityConstraint")
        quads.append(
            ox.Quad(
                result, ox.NamedNode(SH + "sourceConstraintComponent"), component, home
            )
        )
        text = ox.Literal(message, language="en")
        quads.append(ox.Quad(result, ox.NamedNode(SH + "resultMessage"), text, home))
    return Graph(ox.Dataset(quads))


class RDFSourceView:
    """GET and HEAD of an RDFSource. The views are for the interface, so that what
    implements it has them; one that needs another answer registers a view for its
    class."""

    def __init__(self, request):
        self.request = request
        self.context = request.context
        add_headers(request)

    def source_uri(self) -> str:
        return self.request.resource_url(self.context)

    def etag(self, graph: Graph | None = None) -> str | None:
        """The etag of the record itself, not of the page it is part of (which changes
        when a record it points at does too): made of its uri and the time of its last
        write, which the record has when it is read. The same for every format: a
        client that read turtle may change what it read in JSON-LD."""
        record = self.context
        if record.uri is None:
            return None
        return record_etag_of(record.uri, record.graph if graph is None else graph)

    def graph(self) -> Graph:
        """The record as the document at the source uri, without what is never shown:
        the record uri is replaced by the source uri, and the blank node that holds
        the content is a resource of its own, named by the resource uri of the record,
        which the record has as its schema:mainEntity."""
        record = self.context
        record_node = ox.NamedNode(record.uri)
        source_node = ox.NamedNode(self.source_uri())
        content = record.resource
        names = {record_node: source_node}
        resource_uri = record.graph.value(record_node, uri.RESOURCE_URI)
        if resource_uri is None:  # every record has one: this one is not valid
            raise ValueError(f"{record.uri} has no gracia:resource_uri")
        if content is not None:
            names[content] = resource_uri
        quads = []
        for quad in record.graph:
            if quad.predicate.value in HIDDEN:
                continue
            if quad.predicate.value == uri.RESOURCE_URI:
                continue  # it names the resource: the source does not say it twice
            predicate = quad.predicate
            if quad.subject == record_node and predicate.value == uri.RESOURCE:
                predicate = MAIN_ENTITY
            subject = names.get(quad.subject, quad.subject)
            obj = names.get(quad.object, quad.object)
            if isinstance(obj, ox.NamedNode) and obj.value.startswith(FILE_URI_PREFIX):
                # the uri of a file, as it is stored (`file:files/a.pdf`: it does not
                # change with the address of the site), is its address here
                name = unquote(obj.value[len(FILE_URI_PREFIX) :])
                obj = ox.NamedNode(self.request.resource_url(record, "files", name))
            quads.append(ox.Quad(subject, predicate, obj, ox.DefaultGraph()))
        return Graph(ox.Dataset(quads))

    def read(self):
        request = self.request
        negotiate(request)  # before any work is done
        if self.context.uri is None:
            raise HTTPNotFound()
        etag = self.etag()
        check_if_match(request, etag)  # a read may carry it as well
        request.response.cache_control = "private, no-cache"
        self.add_links(request.response)
        if etag is not None:
            request.response.etag = etag
            if etag in request.if_none_match:
                raise HTTPNotModified(
                    headers={"ETag": request.response.headers["ETag"]}
                )
        return self.graph()

    # a view for each type; and one without `accept`: what asks for something else is
    # told that it cannot have it (406), not that there is nothing (404). The views
    # for html and json come before it
    for media_type in SUPPORTED_RDF_TYPES:
        read = view_config(
            context=IRDFSource,
            request_method=SAFE_METHODS,
            accept=media_type,
            renderer="rdf",
        )(read)
    read = view_config(context=IRDFSource, request_method=SAFE_METHODS, renderer="rdf")(
        read
    )

    # ---- the shapes the source has to conform to: what `constrainedBy` points at
    # ---------------

    def shape_type(self):
        """The type whose shapes the source conforms to."""
        return self.context.type

    def exists(self) -> bool:
        return self.context.uri is not None

    def shacl_graph(self) -> Graph:
        """The shapes that a document of this source is validated with."""
        shapes, _node = self.shape_type().shacl_shape()
        return Graph(ox.Dataset(shapes))

    def shacl(self):
        request = self.request
        negotiate(request)  # before any work is done
        if not self.exists():
            raise HTTPNotFound()
        etag = make_etag("shacl", self.shape_type().assets_version)
        request.response.cache_control = "private, no-cache"
        request.response.etag = etag
        if etag in request.if_none_match:
            raise HTTPNotModified(headers={"ETag": request.response.headers["ETag"]})
        return self.shacl_graph()

    # the same as the views of the source: a view for each type, and the 406
    for media_type in SUPPORTED_RDF_TYPES:
        shacl = view_config(
            context=IRDFSource,
            name="shacl",
            request_method=SAFE_METHODS,
            accept=media_type,
            renderer="rdf",
        )(shacl)
    shacl = view_config(
        context=IRDFSource, name="shacl", request_method=SAFE_METHODS, renderer="rdf"
    )(shacl)

    def change(self):
        """What a view that changes the source calls before it does: the precondition
        is required when the settings say so."""
        check_if_match(self.request, self.etag(), required=enforced(self.request))

    # ---- the links of an answer
    # ---------------------------------------------------------------

    def add_links(self, response) -> None:
        response.headers.add("Link", f'<{LDP}RDFSource>; rel="type"')
        shape = self.request.resource_url(self.context, "shacl")
        response.headers.add("Link", f'<{shape}>; rel="{LDP}constrainedBy"')

    # ---- OPTIONS and DELETE
    # -------------------------------------------------------------------

    def allowed(self) -> list[str]:
        """What this person may do with the source: reading always (the views are for
        who may view it), the rest by what they are allowed."""
        request, record = self.request, self.context
        methods = ["GET", "HEAD", "OPTIONS"]
        may_edit = request.has_permission(record.edit_permission, record)
        if may_edit and record.source_editable:
            methods.append("PUT")
        if request.has_permission("delete", record):
            methods.append("DELETE")
        return methods

    @view_config(context=IRDFSource, request_method="OPTIONS")
    def options(self):
        response = self.request.response
        response.status = 204
        response.content_type = None
        response.headers["Allow"] = ", ".join(self.allowed())
        response.headers["Accept-Put"] = ", ".join(SUPPORTED_RDF_TYPES)
        self.add_links(response)
        return response

    def referrers(self, pointing: list[str]) -> list[tuple[str, str, str | None]]:
        """Where the records are that point at this one: for each its address, its uri
        and the property by which it points (None: it is not told). At most
        `REPORT_REFERRERS` are looked at."""
        request, record = self.request, self.context
        targets = {ox.NamedNode(record.uri)}
        resource_uri = record.graph.value(record.uri, uri.RESOURCE_URI)
        if resource_uri is not None:
            targets.add(resource_uri)
        found = []
        for record_uri in pointing[:REPORT_REFERRERS]:
            parsed = uri.parse_record_uri(record_uri)
            if parsed is None or parsed[0] not in record.repository.types:
                continue
            stored = request.store.get(record_uri)
            slug = stored.value(record_uri, uri.SLUG)
            name = slug.value if slug is not None else str(parsed[1])
            address = request.resource_url(record.repository.types[parsed[0]])
            found.append(
                (
                    address + quote(name, safe="") + "/",
                    record_uri,
                    pointing_property(stored, targets),
                )
            )
        return found

    def conflict(self, error: ReferencedError):
        """409 when records point at this one: a sh:ValidationReport (the same as the
        other refusals) or, for a client that asks for JSON, RFC 9457 problem details.
        What points at it is named by its address."""
        request, record = self.request, self.context
        source = self.source_uri()
        pointing = error.references.get(record.uri, [])
        prefixes = {"sh": SH, "schema": SCHEMA, "ldp": LDP, "gracia": GRACIA}
        prefixes.update(record.repository.prefix_map())
        by_property: dict[str | None, list[str]] = {}
        addresses = []
        for address, _record_uri, predicate in self.referrers(pointing):
            by_property.setdefault(predicate, []).append(address)
            addresses.append(address)
        groups = []
        for predicate, found in by_property.items():
            via = "" if predicate is None else f" via {compact(predicate, prefixes)}"
            more = "+" if len(pointing) > len(addresses) else ""
            message = (
                f"Cannot delete <{source}>: still referenced{via} by "
                f"{len(found)}{more} resource{'s' if len(found) != 1 else ''}."
            )
            groups.append((predicate, found, message))
        response = request.response
        response.status = 409
        offers = [*SUPPORTED_RDF_TYPES, PROBLEM_JSON, "application/json"]
        acceptable = request.accept.acceptable_offers(offers)
        chosen = acceptable[0][0] if acceptable else SUPPORTED_RDF_TYPES[0]
        if chosen in (PROBLEM_JSON, "application/json"):
            response.content_type = chosen
            response.charset = "utf-8"
            response.text = json.dumps(
                {
                    "type": f"{GRACIA}problems/referenced",
                    "title": "The resource is still referenced",
                    "status": 409,
                    "detail": f"Cannot delete <{source}>: still referenced by "
                    f"{len(pointing):,} resources.",
                    "instance": source,
                    "referencedBy": addresses,
                },
                indent=2,
            )
        else:
            response.content_type = chosen
            response.charset = "utf-8"
            response.text = reference_report(source, groups).serialize(
                FORMATS[chosen], prefixes
            )
        self.add_links(response)
        return response

    @view_config(context=IRDFSource, request_method="DELETE")
    def delete(self):
        """Delete the record: 204, or 409 when other records point at it (they have to
        be deleted first: one request deletes one record). The precondition is
        `If-Match`."""
        request, record = self.request, self.context
        if record.uri is None:
            raise HTTPNotFound()
        if not request.has_permission("delete", record):
            raise HTTPForbidden()
        self.change()
        try:
            request.store.delete([record.uri])
        except ReferencedError as error:
            return self.conflict(error)
        response = request.response
        response.status = 204
        response.content_type = None
        return response

    @view_config(context=IRDFSource, name="shacl", request_method="OPTIONS")
    def options_shacl(self):
        """The shapes can be read, nothing else."""
        response = self.request.response
        response.status = 204
        response.content_type = None
        response.headers["Allow"] = "GET, HEAD, OPTIONS"
        response.headers.add("Link", f'<{LDP}RDFSource>; rel="type"')
        return response

    # ---- PUT
    # ---------------------------------------------------------------------------

    def read_document(self) -> Graph:
        """The RDF that was sent, as its Content-Type says (the relative uris are the
        address of the source): 415 when it is none that is known, 400 when it is not
        valid."""
        request = self.request
        fmt = FORMATS.get(request.content_type)
        if fmt is None:
            raise HTTPUnsupportedMediaType(
                "send " + ", ".join(SUPPORTED_RDF_TYPES) + " as Content-Type"
            )
        try:
            text = request.body.decode("utf-8")
        except UnicodeDecodeError:
            raise HTTPBadRequest("the body is not UTF-8") from None
        try:
            return Graph.parse(text, fmt, base=self.source_uri())
        except ParseError as err:
            raise HTTPBadRequest(str(err)) from None

    def unprocessable(self, errors, names: dict[str, str]):
        """422 and the sh:ValidationReport of what does not conform to the shapes."""
        request = self.request
        media_type, fmt = negotiate(request)
        prefixes = {"sh": SH, "schema": SCHEMA, "ldp": LDP, "rdfs": RDFS}
        prefixes.update(self.context.repository.prefix_map())
        response = request.response
        response.status = 422
        response.content_type = media_type
        response.charset = "utf-8"
        response.text = validation_report(errors, names).serialize(fmt, prefixes)
        self.add_links(response)
        return response

    @view_config(context=IRDFSource, request_method="PUT")
    def write(self):
        """Replace the record by the document: 204 with the new etag, 422 and a
        sh:ValidationReport when it does not conform to the shapes of the type."""
        request, record = self.request, self.context
        if record.uri is None:
            raise HTTPNotFound()
        if not request.has_permission(record.edit_permission, record):
            raise HTTPForbidden()
        if not record.source_editable:
            raise HTTPMethodNotAllowed()
        posted = self.read_document()
        self.change()  # the precondition
        resource_uris = record.graph.objects(ox.NamedNode(record.uri), uri.RESOURCE_URI)
        stored, _entity = inline_resource(
            posted, [self.source_uri(), request.path_url], record.uri, resource_uris
        )
        kept = record.with_hidden_kept(stored)
        trial = record.trial(kept, record.uri)
        _shapes, errors = trial.shape_errors()
        if errors:
            names = {
                "<" + trial.uri + ">": "<" + self.source_uri() + ">",
                trial.uri: self.source_uri(),
            }
            resource_uri = trial.graph.value(trial.uri, uri.RESOURCE_URI)
            if trial.resource is not None and resource_uri is not None:
                names["_:" + trial.resource.value] = resource_uri.value
            return self.unprocessable(errors, names)
        record.graph = kept.copy()
        record.save()
        response = request.response
        response.status = 204
        response.content_type = None
        # what was saved has its time from the write: read it again
        response.etag = self.etag(request.store.get(record.uri))
        response.cache_control = "private, no-cache"
        # the slug follows the label: the record may be at another address now
        response.headers["Content-Location"] = self.source_uri()
        self.add_links(response)
        return response


class ContainerView(RDFSourceView):
    """The views of a BasicContainer (a type: its members are its records), and of an
    IndirectContainer, which is one that says more. They are registered for the
    interface, which comes before IRDFSource: what a container does
    not share with a record is here."""

    def exists(self) -> bool:
        return True

    def shape_type(self):
        return self.context

    def indirect(self) -> bool:
        """Whether the members are told by what they say of the resource they are the
        source of (their schema:mainEntity), which is what is a member of the
        container."""
        return bool(IIndirectContainer.providedBy(self.context))

    def may_add(self) -> bool:
        record = record_class(self.context.registry, self.context.class_uri)
        return bool(self.request.has_permission(record.add_permission, self.context))

    def allowed(self) -> list[str]:
        methods = ["GET", "HEAD", "OPTIONS"]
        if self.may_add():
            methods.append("POST")
        return methods

    def add_links(self, response) -> None:
        kind = "IndirectContainer" if self.indirect() else "BasicContainer"
        response.headers.add("Link", f'<{LDP}{kind}>; rel="type"')
        shape = self.request.resource_url(self.context, "shacl")
        response.headers.add("Link", f'<{shape}>; rel="{LDP}constrainedBy"')

    def add_allow(self, response) -> None:
        response.headers["Allow"] = ", ".join(self.allowed())
        if self.may_add():
            response.headers["Accept-Post"] = ", ".join(SUPPORTED_RDF_TYPES)

    def add_pages(self, response, page: int, pages: int) -> None:
        """The links to the other pages of the members (none when there is one)."""
        if pages < 2:
            return
        base = self.source_uri()
        response.headers.add("Link", f'<{LDP}Page>; rel="type"')
        response.headers.add("Link", f'<{base}?page=1>; rel="first"')
        if page > 1:
            response.headers.add("Link", f'<{base}?page={page - 1}>; rel="prev"')
        if page < pages:
            response.headers.add("Link", f'<{base}?page={page + 1}>; rel="next"')
        response.headers.add("Link", f'<{base}?page={pages}>; rel="last"')

    def reachable(self, number: int) -> bool:
        """Whether the record may be seen (not every type record is public)."""
        try:
            record = self.context.find_record(str(number))
        except (KeyError, RecordDeleted):
            return False
        return bool(self.request.has_permission("view", record))

    def members(self, record_uris: list[str]) -> list[tuple[str, str | None, str]]:
        """What is known of the records, in the order of the record uris: the source
        uri, the resource uri (None: the record has none) and the etag. They are told
        by the docs of the records, which are right (they are made now when they are
        not kept): the address of a record is its slug, else its number; the etag is
        made of its uri and its time of modification."""
        context, base = self.context, self.source_uri()
        docs = self.request.store.get_doc_multi(record_uris)
        found = []
        for record_uri in record_uris:
            doc = docs.get(record_uri)
            parsed = uri.parse_record_uri(record_uri)
            if doc is None or parsed is None:  # it was deleted since it was listed
                continue
            number = parsed[1]
            if context.class_uri == uri.TYPE_CLASS and not self.reachable(number):
                continue
            name = doc.get("slug") or str(number)
            found.append(
                (
                    base + quote(name, safe="") + "/",
                    doc.get("resource_uri"),
                    record_etag(record_uri, doc.get("modified", "")),
                )
            )
        return found

    def container_graph(
        self, members: list[tuple[str, str | None, str]], page: int = 1, pages: int = 1
    ) -> Graph:
        home = ox.DefaultGraph()
        source = ox.NamedNode(self.source_uri())
        rdf_type = ox.NamedNode(uri.RDF_TYPE)
        kinds = ("BasicContainer", "Container")
        if self.indirect():
            kinds = ("IndirectContainer", "DirectContainer")
        quads = [ox.Quad(source, rdf_type, ox.NamedNode(LDP + k), home) for k in kinds]
        label = ox.Literal(self.context.name)
        quads.append(ox.Quad(source, ox.NamedNode(uri.LABEL), label, home))
        if self.indirect():  # the members are the resources of the records
            for predicate, value in (
                ("membershipResource", source),
                ("hasMemberRelation", ox.NamedNode(RDFS + "member")),
                ("insertedContentRelation", MAIN_ENTITY),
            ):
                quads.append(
                    ox.Quad(source, ox.NamedNode(LDP + predicate), value, home)
                )
        if pages > 1:  # the page is a resource of its own, of the container
            this = ox.NamedNode(f"{self.source_uri()}?page={page}")
            quads.append(ox.Quad(this, rdf_type, ox.NamedNode(LDP + "Page"), home))
            quads.append(ox.Quad(this, ox.NamedNode(LDP + "pageOf"), source, home))
            following = ox.NamedNode(RDF_NIL)  # the last page has none after it
            if page < pages:
                following = ox.NamedNode(f"{self.source_uri()}?page={page + 1}")
            quads.append(ox.Quad(this, ox.NamedNode(LDP + "nextPage"), following, home))
        contains = ox.NamedNode(LDP + "contains")
        for member, resource, _etag in members:
            quads.append(ox.Quad(source, contains, ox.NamedNode(member), home))
            if self.indirect() and resource is not None:
                member_of = ox.NamedNode(RDFS + "member")
                quads.append(ox.Quad(source, member_of, ox.NamedNode(resource), home))
        return Graph(ox.Dataset(quads))

    def read(self):
        request, context, store = self.request, self.context, self.request.store
        negotiate(request)  # before any work is done
        # what is not published is for who may edit
        everything = bool(request.has_permission("edit", context))
        total = store.count_referencing_records(
            record_type=context.slug, include_non_public=everything
        )
        number = 1
        asked = request.params.get("page")
        if asked is not None:
            try:
                number = int(asked)
            except ValueError:
                raise HTTPBadRequest("a page is a number") from None
            if number < 1:
                raise HTTPBadRequest("the first page is 1")
        try:
            page, pages, offset, _limit = page_window(total, number, PAGE_SIZE)
        except ValueError:  # after the last page (the first of none is there)
            raise HTTPNotFound() from None
        record_uris = store.referencing_records(
            record_type=context.slug,
            offset=offset,
            limit=PAGE_SIZE,
            include_non_public=everything,
        )
        members = self.members(record_uris)
        # what the answer says besides the members: the page, the pages and the label
        etag = make_etag(
            "container",
            self.source_uri(),
            f"{page}/{pages}",
            context.name,
            *[member[2] for member in members],
        )
        response = request.response
        response.cache_control = "private, no-cache"
        response.etag = etag
        self.add_allow(response)
        self.add_links(response)
        self.add_pages(response, page, pages)
        if pages > 1 and asked is None:  # what the address answers is the first page
            response.headers["Content-Location"] = f"{self.source_uri()}?page=1"
        if etag in request.if_none_match:
            raise HTTPNotModified(headers={"ETag": response.headers["ETag"]})
        return self.container_graph(members, page, pages)

    # a view for each type, and the 406 (see `RDFSourceView.read`)
    for media_type in SUPPORTED_RDF_TYPES:
        read = view_config(
            context=IBasicContainer,
            request_method=SAFE_METHODS,
            accept=media_type,
            renderer="rdf",
        )(read)
    read = view_config(
        context=IBasicContainer, request_method=SAFE_METHODS, renderer="rdf"
    )(read)

    # the same shapes as of the records of the type
    def shacl(self):
        return RDFSourceView.shacl(self)

    for media_type in SUPPORTED_RDF_TYPES:
        shacl = view_config(
            context=IBasicContainer,
            name="shacl",
            request_method=SAFE_METHODS,
            accept=media_type,
            renderer="rdf",
        )(shacl)
    shacl = view_config(
        context=IBasicContainer,
        name="shacl",
        request_method=SAFE_METHODS,
        renderer="rdf",
    )(shacl)

    @view_config(context=IBasicContainer, request_method="OPTIONS")
    def options(self):
        response = self.request.response
        response.status = 204
        response.content_type = None
        self.add_allow(response)
        self.add_links(response)
        return response

    @view_config(context=IBasicContainer, request_method="POST")
    def create(self):
        """Make a record of the document, the subject of which is the address of the
        container (the null relative uri `<>`): 201 and where it is, 422 and a
        sh:ValidationReport when it does not conform to the shapes of the type. The
        number and the resource uri are the server's."""
        request, context = self.request, self.context
        if not self.may_add():
            raise HTTPForbidden()
        if not record_class(context.registry, context.class_uri).source_editable:
            raise HTTPMethodNotAllowed(headers={"Allow": ", ".join(self.allowed())})
        posted = self.read_document()
        placeholder = context.placeholder  # the record has no number until it is right
        stored, entity = inline_resource(
            posted, [self.source_uri(), request.path_url], placeholder, []
        )
        record = context.blank_record()
        trial = record.trial(stored, placeholder)
        _shapes, errors = trial.shape_errors()
        if errors:
            names = {
                "<" + placeholder + ">": "<" + self.source_uri() + ">",
                placeholder: self.source_uri(),
            }
            if trial.resource is not None and entity is not None:
                text = entity.value
                if isinstance(entity, ox.BlankNode):
                    text = "_:" + entity.value
                names["_:" + trial.resource.value] = text
            return self.unprocessable(errors, names)
        number = request.store.mint_id(context.slug)
        record.__name__, record.uri = str(number), uri.record_uri(context.slug, number)
        record.graph = stored.remap(placeholder, record.uri)
        record.save()  # the slug may be made of what it says
        response = request.response
        response.status = 201
        response.content_type = None
        response.headers["Location"] = request.resource_url(record)
        response.etag = record_etag_of(record.uri, request.store.get(record.uri))
        response.headers.add("Link", f'<{LDP}RDFSource>; rel="type"')
        shape = request.resource_url(record, "shacl")
        response.headers.add("Link", f'<{shape}>; rel="{LDP}constrainedBy"')
        return response

    @view_config(context=IBasicContainer, request_method=("PUT", "PATCH", "DELETE"))
    def not_allowed(self):
        raise HTTPMethodNotAllowed(headers={"Allow": ", ".join(self.allowed())})


class RepositoryContainerView(RDFSourceView):
    """The views of a repository, a BasicContainer of its types. They are registered for
    `IRepository`, which comes before the interfaces the other views are for (a
    repository has no record, no shapes and cannot be written)."""

    def allowed(self) -> list[str]:
        return ["GET", "HEAD", "OPTIONS"]

    def add_links(self, response) -> None:
        response.headers.add("Link", f'<{LDP}BasicContainer>; rel="type"')

    def members(self) -> list[str]:
        """The addresses of the types that this person may see, by slug."""
        found = []
        for slug in sorted(self.context.types):
            node = self.context.types[slug]
            if self.request.has_permission("view", node):
                found.append(self.request.resource_url(node))
        return found

    def container_graph(self, members: list[str]) -> Graph:
        home = ox.DefaultGraph()
        source = ox.NamedNode(self.source_uri())
        rdf_type = ox.NamedNode(uri.RDF_TYPE)
        quads = [
            ox.Quad(source, rdf_type, ox.NamedNode(LDP + "BasicContainer"), home),
            ox.Quad(source, rdf_type, ox.NamedNode(LDP + "Container"), home),
            ox.Quad(
                source,
                ox.NamedNode(uri.LABEL),
                ox.Literal(self.context.__name__),
                home,
            ),
        ]
        contains = ox.NamedNode(LDP + "contains")
        for member in members:
            quads.append(ox.Quad(source, contains, ox.NamedNode(member), home))
        return Graph(ox.Dataset(quads))

    def read(self):
        request = self.request
        negotiate(request)  # before any work is done
        members = self.members()
        etag = make_etag(
            "repository", self.source_uri(), self.context.__name__, *members
        )
        response = request.response
        response.cache_control = "private, no-cache"
        response.etag = etag
        response.headers["Allow"] = ", ".join(self.allowed())
        self.add_links(response)
        if etag in request.if_none_match:
            raise HTTPNotModified(headers={"ETag": response.headers["ETag"]})
        return self.container_graph(members)

    # a view for each type, and the 406 (see `RDFSourceView.read`)
    for media_type in SUPPORTED_RDF_TYPES:
        read = view_config(
            context=IRepository,
            request_method=SAFE_METHODS,
            accept=media_type,
            renderer="rdf",
        )(read)
    read = view_config(
        context=IRepository, request_method=SAFE_METHODS, renderer="rdf"
    )(read)

    @view_config(context=IRepository, request_method="OPTIONS")
    def options(self):
        response = self.request.response
        response.status = 204
        response.content_type = None
        response.headers["Allow"] = ", ".join(self.allowed())
        self.add_links(response)
        return response

    @view_config(context=IRepository, request_method=("POST", "PUT", "PATCH", "DELETE"))
    def not_allowed(self):
        raise HTTPMethodNotAllowed(headers={"Allow": ", ".join(self.allowed())})

    # it is not a record: there are no shapes of it
    @view_config(
        context=IRepository, name="shacl", request_method=(*SAFE_METHODS, "OPTIONS")
    )
    def no_shacl(self):
        raise HTTPNotFound()


class FilesContainerView(RDFSourceView):
    """The views of the files of a record, a BasicContainer: its members are the files,
    which are non-RDF sources (`FileSourceView`). Registered for `IFilesContainer`,
    which comes before the interfaces the other views are for (it has no record of its
    own to write, and no shapes). A POST adds a file (`gracia.files.FileView.add`)."""

    def exists(self) -> bool:
        return True

    def may_add(self) -> bool:
        return bool(self.request.has_permission("edit", self.context))

    def allowed(self) -> list[str]:
        methods = ["GET", "HEAD", "OPTIONS"]
        if self.may_add():
            methods.append("POST")
        return methods

    def add_links(self, response) -> None:
        response.headers.add("Link", f'<{LDP}BasicContainer>; rel="type"')
        response.headers.add("Link", f'<{LDP}Resource>; rel="type"')

    def add_allow(self, response) -> None:
        response.headers["Allow"] = ", ".join(self.allowed())
        if self.may_add():
            response.headers["Accept-Post"] = "*/*"  # what is posted is a file

    def members(self) -> list[tuple[str, str, str, str, str]]:
        """The files that this person may read, by name: the address, the hash, the
        size and the format of each (what the record says of it) and its name. A file
        that is Private is not for everyone: it is not listed for who may not view
        it. One that is deleted is not listed at all."""
        container, request = self.context, self.request
        graph = container.record.graph
        found = []
        for name, node in sorted(file_nodes(container.record).items()):
            if deleted_at(container.record, node) is not None:
                continue  # a deleted file is not in the container any more (it is gone)
            if not request.has_permission("view", File(container, name)):
                continue
            digest = graph.value(node, uri.FILE_HASH)
            size = graph.value(node, uri.FILE_BYTE_SIZE)
            kind = graph.value(node, uri.FILE_FORMAT)
            found.append(
                (
                    request.resource_url(container, name),
                    digest.value if digest is not None else "",
                    size.value if size is not None else "",
                    kind.value if kind is not None else "",
                    name,
                )
            )
        return found

    def container_graph(self, members: list) -> Graph:
        home = ox.DefaultGraph()
        source = ox.NamedNode(self.source_uri())
        rdf_type = ox.NamedNode(uri.RDF_TYPE)
        quads = [
            ox.Quad(source, rdf_type, ox.NamedNode(LDP + "BasicContainer"), home),
            ox.Quad(source, rdf_type, ox.NamedNode(LDP + "Container"), home),
            ox.Quad(source, ox.NamedNode(uri.LABEL), ox.Literal("files"), home),
        ]
        contains = ox.NamedNode(LDP + "contains")
        for address, _digest, size, kind, _name in members:
            member = ox.NamedNode(address)
            quads.append(ox.Quad(source, contains, member, home))
            quads.append(
                ox.Quad(member, rdf_type, ox.NamedNode(LDP + "NonRDFSource"), home)
            )
            if size:
                integer = ox.NamedNode("http://www.w3.org/2001/XMLSchema#integer")
                number = ox.Literal(size, datatype=integer)
                quads.append(
                    ox.Quad(member, ox.NamedNode(uri.FILE_BYTE_SIZE), number, home)
                )
            if kind:
                quads.append(
                    ox.Quad(
                        member, ox.NamedNode(uri.FILE_FORMAT), ox.Literal(kind), home
                    )
                )
        return Graph(ox.Dataset(quads))

    def read(self):
        request = self.request
        negotiate(request)  # before any work is done
        members = self.members()
        etag = make_etag(
            "files",
            self.source_uri(),
            *[f"{member[0]} {member[1]}" for member in members],
        )
        response = request.response
        response.cache_control = "private, no-cache"
        response.etag = etag
        self.add_allow(response)
        self.add_links(response)
        if etag in request.if_none_match:
            raise HTTPNotModified(headers={"ETag": response.headers["ETag"]})
        return self.container_graph(members)

    # a view for each type, and the 406 (see `RDFSourceView.read`)
    for media_type in SUPPORTED_RDF_TYPES:
        read = view_config(
            context=IFilesContainer,
            request_method=SAFE_METHODS,
            accept=media_type,
            renderer="rdf",
        )(read)
    read = view_config(
        context=IFilesContainer, request_method=SAFE_METHODS, renderer="rdf"
    )(read)

    @view_config(context=IFilesContainer, request_method="OPTIONS")
    def options(self):
        response = self.request.response
        response.status = 204
        response.content_type = None
        self.add_allow(response)
        self.add_links(response)
        return response

    @view_config(context=IFilesContainer, request_method=("PUT", "PATCH", "DELETE"))
    def not_allowed(self):
        raise HTTPMethodNotAllowed(headers={"Allow": ", ".join(self.allowed())})

    # it is not a record: there are no shapes of it
    @view_config(
        context=IFilesContainer,
        name="shacl",
        request_method=(*SAFE_METHODS, "OPTIONS"),
    )
    def no_shacl(self):
        raise HTTPNotFound()


class FileSourceView:
    """The views of a file of a record, a non-RDF source: its source uri is its http
    address. GET and PUT are `gracia.files.FileView.download` and `replace`; here are
    what is LDP besides: OPTIONS, DELETE, which takes the file away from the record (its
    bytes stay in the tar, where every version of the record is), and the PATCH that is
    not supported."""

    def __init__(self, request):
        self.request = request
        self.context = request.context
        add_headers(request)

    def may_change(self) -> bool:
        return bool(self.request.has_permission("edit", self.context))

    def allowed(self) -> list[str]:
        methods = ["GET", "HEAD", "OPTIONS"]
        if self.may_change():
            methods += ["PUT", "DELETE"]
        return methods

    def add_links(self, response) -> None:
        response.headers.add("Link", f'<{LDP}Resource>; rel="type"')
        response.headers.add("Link", f'<{LDP}NonRDFSource>; rel="type"')

    def digest(self) -> str | None:
        """The SHA-512 of the content the record says the file has: its ETag."""
        record = self.context.record
        for name, algorithm, text in listed_files(record.graph, record.uri):
            if name == self.context.name and algorithm == "sha512":
                return text
        return None

    @view_config(context=IFile, request_method="OPTIONS")
    def options(self):
        response = self.request.response
        response.status = 204
        response.content_type = None
        response.headers["Allow"] = ", ".join(self.allowed())
        if self.may_change():
            response.headers["Accept-Put"] = "*/*"  # what is put is the file
        self.add_links(response)
        return response

    @view_config(context=IFile, request_method="DELETE", permission="edit")
    def delete(self):
        """Take the file away from the record: 204. What the record says of its files
        is all that there is to change: the tar has every version of the record, and
        with them the bytes of the file. The precondition is `If-Match`."""
        request, record = self.request, self.context.record
        check_if_match(request, self.digest(), required=enforced(request))
        record.graph.discard_node(record.uri, uri.HAS_FILE, self.context.node)
        try:
            record.save()
        except DuplicateValue as err:
            raise HTTPConflict(str(err)) from None
        response = request.response
        response.status = 204
        response.content_type = None
        return response

    @view_config(context=IFile, request_method="PATCH")
    def patch(self):
        """A file is replaced by PUT: it is not patched."""
        raise HTTPMethodNotAllowed(headers={"Allow": ", ".join(self.allowed())})


def includeme(config):
    config.add_renderer("rdf", RDFRenderer)
    config.scan(__name__)
