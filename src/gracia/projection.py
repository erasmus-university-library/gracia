"""The files of a record in its resource: the SQL of `gracia:fileProjection`.

A property shape that says `gracia:fileProjection` has a node for each public file of
the record: of the class of the shape of the property, with its properties made of the
file (`gracia:fileTemplate` on the property shapes of that shape: a list of a text and
the properties of a file that the text is made of, as `gracia:propertyTemplate` is). One
of them is made of `gracia:fileURI` alone: the uri of the file, `file:files/<name>` (the
name percent-encoded), which is what finds the node of a file. The files are not
stored in the resource: they are made when the record is written, in SQL, of all the
records of a batch at once, on the rows of `flat` (see `gracia.store`).

The nodes of a record are in `flat` by the path to them: `loc` is the properties and
the labels of the nodes from the record down (`[gracia:resource, _:3, schema:encoding,
_:4]`), the labels are made new on every write, and a node has no row of its own: it is
what the rows below it have in common. So a node is found by the properties of its
path, whatever the labels are, and it is taken away with the rows that have its path in
front.

The statements, for each projection, one after the other:

1. the nodes of files that are not (any more) public, or not there, are taken away,
   with what is below them;
2. the nodes of the path to the property that are left with nothing but their class are
   taken away, the lowest first: a node that was made for the files and has none left;
3. the nodes of the path that are not there are made (each of its class), for the
   records that have a file that is not projected yet. They are one each: the shape
   says so;
4. a node is made for each file that has none: its class and its uri;
5. the other properties of the nodes are made of the files, and replace what they had
   (two statements for all of them). What a node has that no template makes is left
   alone.

What `gracia:appliesTo` can say of the files is what SQL can say of them: sh:property
with a path that is a property of a file, with sh:pattern, sh:in, sh:hasValue,
sh:minCount, and sh:minInclusive and its kin (the number the value is), and sh:and,
sh:or and sh:not.
"""

from gracia import uri
from gracia.database import literal
from gracia.files import FILE_URI_PREFIX
from gracia.shacl import FILE_SOURCES, FileField, FileProjection, Shapes
from gracia.store import IRI_PATTERN, Store
from gracia.uri import SH_NS

PUBLIC = "Public"  # the files that are projected, whatever else a shape says
SH_PATTERN, SH_FLAGS = SH_NS.pattern, SH_NS.flags
SH_IN, SH_HAS_VALUE, SH_MIN_COUNT = SH_NS["in"], SH_NS.hasValue, SH_NS.minCount
COMPARISONS = {
    SH_NS.minInclusive: ">=",
    SH_NS.maxInclusive: "<=",
    SH_NS.minExclusive: ">",
    SH_NS.maxExclusive: "<",
}
IGNORED = {  # what says nothing of which files
    uri.RDF_TYPE,
    SH_NS.name,
    SH_NS.description,
    SH_NS.message,
    SH_NS.order,
    SH_NS.maxCount,
    SH_NS.path,
}


class FileFilter:
    """What a `gracia:appliesTo` shape says, as SQL on the columns of the files (one for
    each property that it, or a template, is about). The rules are those of SHACL: a
    file that has no value for what a constraint is about conforms to it, unless the
    shape says sh:minCount 1."""

    def __init__(self, shapes: Shapes):
        self.shapes = shapes
        self.columns: dict[str, str] = {}

    def column(self, path: str) -> str:
        if path not in self.columns:
            self.columns[path] = f"c{len(self.columns)}"
        return self.columns[path]

    def shape(self, node) -> str:
        shapes, sh = self.shapes, SH_NS
        parts = []
        for quad in shapes.dataset.quads_for_subject(node):
            predicate = quad.predicate.value
            if predicate == sh.property:
                parts.append(self.property(quad.object))
            elif predicate == sh["and"]:
                members = [self.shape(m) for m in shapes.walk_list(quad.object)]
                parts.append("(" + " AND ".join(members) + ")")
            elif predicate == sh["or"]:
                members = [self.shape(m) for m in shapes.walk_list(quad.object)]
                parts.append("(" + " OR ".join(members) + ")")
            elif predicate == sh["not"]:
                parts.append(f"NOT ({self.shape(quad.object)})")
            elif predicate not in IGNORED:
                raise ValueError(
                    f"gracia:appliesTo cannot say {predicate}: it is sh:property, "
                    f"sh:and, sh:or and sh:not"
                )
        return " AND ".join(parts) or "TRUE"

    def property(self, prop) -> str:
        shapes = self.shapes
        paths = shapes.objects(prop, SH_NS.path)
        if len(paths) != 1 or paths[0].value not in FILE_SOURCES:
            raise ValueError("gracia:appliesTo is about a property of a file")
        path = paths[0].value
        if path == uri.FILE_URI:
            raise ValueError("gracia:appliesTo is not about gracia:fileURI")
        column = self.column(path)
        conditions: list[str] = []
        required = False
        for quad in shapes.dataset.quads_for_subject(prop):
            predicate, term = quad.predicate.value, quad.object
            if predicate == SH_PATTERN:
                flags = shapes.objects(prop, SH_FLAGS)
                options = f", {literal(flags[0].value)}" if flags else ""
                conditions.append(
                    f"regexp_matches({column}, {literal(term.value)}{options})"
                )
            elif predicate == SH_IN:
                values = ", ".join(literal(t.value) for t in shapes.walk_list(term))
                conditions.append(f"{column} IN ({values})")
            elif predicate == SH_HAS_VALUE:
                conditions.append(f"{column} = {literal(term.value)}")
                required = True
            elif predicate == SH_MIN_COUNT:
                required = required or int(term.value) > 0
            elif predicate in COMPARISONS:
                conditions.append(
                    f"try_cast({column} AS DOUBLE) {COMPARISONS[predicate]} "
                    f"{float(term.value)!r}"
                )
            elif predicate not in IGNORED:
                raise ValueError(
                    f"gracia:appliesTo cannot say {predicate} of a property of a file"
                )
        said = " AND ".join(conditions) or "TRUE"
        if required:
            return f"({column} IS NOT NULL AND {said})"
        return f"({column} IS NULL OR {said})"


class ProjectionSQL:
    """The statements of one projection (see the module)."""

    def __init__(self, context, shapes: Shapes, projection: FileProjection):
        self.flat, self.of_type = context.flat, context.of_type
        self.projection = projection
        self.filter = FileFilter(shapes)
        # the columns of the files: what the shape of the files, and the templates, use
        self.name = self.filter.column(uri.FILE_NAME)
        self.state = self.filter.column(uri.STATE)
        self.applies = "TRUE"
        if projection.applies is not None:
            self.applies = self.filter.shape(projection.applies)
        for field in projection.fields:
            for source in field.template.sources:
                if source != uri.FILE_URI:
                    self.filter.column(source)
        self.chain = list(projection.chain)  # the properties down to the one with nodes
        self.levels = len(self.chain)
        self.type = literal(uri.RDF_TYPE)

    # ---- the pieces
    # -------------------------------------------------------------------------

    @staticmethod
    def labelless(expression: str) -> str:
        """The properties of a path (`loc`), without the labels of the nodes."""
        return f"list_filter({expression}, lambda x: NOT starts_with(x, '_:'))"

    @staticmethod
    def listed(values) -> str:
        return "[" + ", ".join(literal(value) for value in values) + "]"

    def prefix(self, level: int, expression: str = "loc") -> str:
        """The path to the node of the chain at the level (1: the content)."""
        return f"list_slice({expression}, 1, {2 * level})"

    def files(self) -> str:
        """One row for each file of the records of the type: its columns."""
        columns = ", ".join(
            f"max(lit) FILTER (WHERE p = {literal(path)}) AS {name}"
            for path, name in self.filter.columns.items()
        )
        return f"""files AS (
            SELECT s, loc AS fl, {columns} FROM {self.flat}
            WHERE {self.of_type} AND len(loc) = 2 AND loc[1] = {literal(uri.HAS_FILE)}
              AND lit IS NOT NULL
            GROUP BY s, loc)"""

    def public(self) -> str:
        """The files that are projected: public, with a name, and what `appliesTo` says;
        one for each uri."""
        return f"""pub AS (
            SELECT DISTINCT ON (s, furi) * FROM (
                SELECT *, {literal(FILE_URI_PREFIX)} || url_encode({self.name}) AS furi
                FROM files
                WHERE {self.state} = {literal(PUBLIC)}
                  AND coalesce({self.name}, '') <> '' AND ({self.applies})
            ) ORDER BY s, furi)"""

    def managed(self) -> str:
        """The nodes that are of a file of the record: (record, path to the node, uri).
        Every `file:` uri is: it is a file of the record, or it is none (a node that
        says so of a file that is not there is taken away). A node of another kind (a
        link to somewhere else, `https://`) is not."""
        projection = self.projection
        route = self.listed([*projection.chain, projection.property])
        return f"""managed AS (
            SELECT s, loc AS el, o AS furi FROM {self.flat}
            WHERE {self.of_type} AND p = {literal(projection.key.template.target)}
              AND o IS NOT NULL AND starts_with(o, 'file:')
              AND {self.labelless("loc")} = {route})"""

    def labels(self) -> str:
        """The highest number of a label of each record: the next is free."""
        return f"""mx AS (
            SELECT s, coalesce(max(try_cast(substr(x, 3) AS BIGINT)), 0) AS m FROM (
                SELECT s, unnest(loc) AS x FROM {self.flat} WHERE {self.of_type}
            ) WHERE starts_with(x, '_:') GROUP BY s)"""

    def parent(self, level: int) -> str:
        """The path to the node of the chain at the level, for each record that has it
        (the one that sorts first, if the data has more than the shape allows)."""
        wanted = self.listed(self.chain[:level])
        cut = self.prefix(level)
        return f"""par{level} AS (
            SELECT s, min({cut}) AS pl FROM {self.flat}
            WHERE {self.of_type} AND len(loc) >= {2 * level}
              AND {self.labelless(cut)} = {wanted}
            GROUP BY s)"""

    def with_(self, *names: str) -> str:
        pieces = {
            "files": self.files,
            "pub": self.public,
            "managed": self.managed,
            "mx": self.labels,
        }
        made = []
        for name in names:
            if name.startswith("par"):
                made.append(self.parent(int(name[3:])))
            else:
                made.append(pieces[name]())
        return "WITH " + ", ".join(made)

    def missing(self) -> str:
        """The files that have no node yet."""
        return (
            "NOT EXISTS (SELECT 1 FROM managed m WHERE m.s = p.s AND m.furi = p.furi)"
        )

    # ---- the statements
    # -------------------------------------------------------------------------

    def statements(self) -> list[str]:
        found = [self.take_away_nodes()]
        found += self.take_away_empty()
        found += self.make_path()
        found.append(self.make_nodes())
        found += self.fill()
        return found

    def take_away_nodes(self) -> str:
        """1: the nodes of files that are not projected, and what is below them."""
        return f"""DELETE FROM {self.flat} USING (
            {self.with_("files", "pub", "managed")}
            SELECT m.s, m.el FROM managed m
            WHERE NOT EXISTS (SELECT 1 FROM pub p WHERE p.s = m.s AND p.furi = m.furi)
        ) gone
        WHERE {self.flat}.s = gone.s
          AND list_slice({self.flat}.loc, 1, len(gone.el)) = gone.el"""

    def take_away_empty(self) -> list[str]:
        """2: a node of the path with nothing but its class left, the lowest first (the
        content of the record is not one of them)."""
        found = []
        for level in range(self.levels, 1, -1):
            cut = self.prefix(level)
            wanted = self.listed(self.chain[:level])
            found.append(
                f"""DELETE FROM {self.flat} USING (
                    SELECT s, node FROM (
                        SELECT s, {cut} AS node,
                               bool_and(
                                   len(loc) = {2 * level} AND p = {self.type}
                               ) AS bare
                        FROM {self.flat}
                        WHERE {self.of_type} AND len(loc) >= {2 * level}
                          AND {self.labelless(cut)} = {wanted}
                        GROUP BY s, node
                    ) WHERE bare
                ) empty
                WHERE {self.flat}.s = empty.s
                  AND list_slice({self.flat}.loc, 1, {2 * level}) = empty.node"""
            )
        return found

    def make_path(self) -> list[str]:
        """3: the nodes of the path that are not there, for the records that have a file
        that has no node, each of its class, under the one above it."""
        found = []
        for level in range(2, self.levels + 1):
            above = f"par{level - 1}"
            wanted = self.listed(self.chain[:level])
            cut = self.prefix(level, "x.loc")
            found.append(
                f"""INSERT INTO {self.flat}
                {self.with_("files", "pub", "managed", "mx", above)}
                SELECT n.s,
                       list_concat(a.pl,
                                   [{literal(self.chain[level - 1])},
                                    '_:' || (mx.m + 1)]),
                       {self.type}, {literal(self.projection.classes[level - 2])},
                       NULL, NULL, NULL
                FROM (SELECT DISTINCT p.s FROM pub p WHERE {self.missing()}) n
                JOIN {above} a ON a.s = n.s
                JOIN mx ON mx.s = n.s
                WHERE NOT EXISTS (
                    SELECT 1 FROM {self.flat} x
                    WHERE x.s = n.s AND len(x.loc) >= {2 * level}
                      AND {self.labelless(cut)} = {wanted})"""
            )
        return found

    def make_nodes(self) -> str:
        """4: a node for each file that has none: its class and its uri."""
        projection = self.projection
        above = f"par{self.levels}"
        return f"""INSERT INTO {self.flat}
            {self.with_("files", "pub", "managed", "mx", above)},
            made AS (
                SELECT p.s, p.furi,
                       list_concat(a.pl, [{literal(projection.property)},
                           '_:' || (mx.m + row_number() OVER (
                               PARTITION BY p.s ORDER BY p.furi))]) AS node
                FROM pub p JOIN {above} a ON a.s = p.s JOIN mx ON mx.s = p.s
                WHERE {self.missing()})
            SELECT s, node, {self.type}, {literal(projection.node_class)},
                   NULL, NULL, NULL FROM made
            UNION ALL
            SELECT s, node, {literal(projection.key.template.target)}, furi,
                   NULL, NULL, NULL FROM made"""

    def values(self) -> str:
        """The columns of the files as text of the templates: none where it is empty."""
        columns = ", ".join(
            f"NULLIF(trim({name}), '') AS v{name}"
            for name in self.filter.columns.values()
        )
        return f"vals AS (SELECT s, furi, {columns} FROM pub)"

    def fill(self) -> list[str]:
        """5: the other properties of the nodes, made of the file: one statement that
        takes away what the templates made before and one that makes it again (every
        statement is a round trip to the database, so not one for each property)."""
        fields = [field for field in self.projection.fields if not field.key]
        if not fields:
            return []
        targets = ", ".join(literal(field.template.target) for field in fields)
        made = " UNION ALL ".join(self.made(field) for field in fields)
        return [
            f"""DELETE FROM {self.flat} USING (
                {self.with_("files", "pub", "managed")}
                SELECT s, el FROM managed
            ) m
            WHERE {self.flat}.s = m.s AND {self.flat}.loc = m.el
              AND {self.flat}.p IN ({targets})""",
            f"""INSERT INTO {self.flat}
            {self.with_("files", "pub", "managed")}, {self.values()}
            {made}""",
        ]

    def made(self, field: FileField) -> str:
        """The rows that the template of a property makes of the files."""
        template = field.template
        target = literal(template.target)
        names = [
            "v.furi" if source == uri.FILE_URI else f"v.v{self.filter.columns[source]}"
            for source in template.sources
        ]
        required = [
            f"{names[i]} IS NOT NULL"
            for i in template.sources_in(p for p in template.pieces if p[0] == "source")
        ]
        where = f"WHERE {' AND '.join(required)}" if required else ""
        text = Store.template_expression(template, names)
        usable = (
            f" AND regexp_matches(made.text, {literal(IRI_PATTERN)})"
            if template.iri
            else ""
        )
        o, lit = ("made.text", "NULL") if template.iri else ("NULL", "made.text")
        datatype = literal(field.datatype) if field.datatype else "NULL"
        return f"""SELECT made.s, made.el, {target}, {o}, {lit}, NULL, {datatype} FROM (
                SELECT m.s, m.el, trim({text}) AS text
                FROM managed m JOIN vals v ON v.s = m.s AND v.furi = m.furi
                {where}
            ) made
            WHERE made.text <> ''{usable}"""


def statements(context, shapes: Shapes, projections: list[FileProjection]) -> list[str]:
    """The statements for the projections of a type (see the module)."""
    found: list[str] = []
    for projection in projections:
        found += ProjectionSQL(context, shapes, projection).statements()
    return found
