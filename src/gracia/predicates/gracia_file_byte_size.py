import colander
import deform.widget

from gracia import uri
from gracia.predicates import Predicate

UNITS = ("B", "kB", "MB", "GB", "TB", "PB")


def human_size(size: int) -> str:
    """The size as a person reads it: 3.8 MB (powers of 1000, one decimal, none for
    bytes and for whole numbers). `scripts/files.js` does the same."""
    value = float(size)
    unit = 0
    while round(value, 1) >= 1000 and unit < len(UNITS) - 1:  # 999999 is 1 MB
        value /= 1000
        unit += 1
    if unit == 0:
        return f"{int(value)} B"
    text = f"{value:.1f}"
    return text.removesuffix(".0") + " " + UNITS[unit]


class FileSizeWidget(deform.widget.HiddenWidget):
    """The size of a file in bytes: a number that is sent as it is in a hidden field,
    and shown as a person reads it (3.8 MB). It is made by the upload."""

    template = "file_size"
    readonly_template = "file_size"
    hidden = False  # it has a label and is shown

    def serialize(self, field, cstruct, **kw):
        shown = ""
        if cstruct not in (colander.null, None, "") and str(cstruct).isdigit():
            shown = human_size(int(cstruct))
        kw.setdefault("shown", shown)
        return super().serialize(field, cstruct, **kw)


class FileByteSizePredicate(Predicate):
    """`gracia:fileByteSize`: the size of the file (`FileSizeWidget`)."""

    uri = uri.FILE_BYTE_SIZE

    def schema_node(self, record, request, schema_node=None):
        if schema_node is not None:
            schema_node.widget = FileSizeWidget()
        return schema_node
