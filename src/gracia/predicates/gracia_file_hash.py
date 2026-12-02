import deform.widget

from gracia import uri
from gracia.predicates import Predicate


class FileHashPredicate(Predicate):
    """`gracia:fileHash`: the hash of the file, which the upload of the file makes and a
    person does not type: a hidden field (the field of the name, `FileUploadWidget`,
    says what the file is)."""

    uri = uri.FILE_HASH

    def schema_node(self, record, request, schema_node=None):
        if schema_node is not None:
            schema_node.widget = deform.widget.HiddenWidget()
        return schema_node
