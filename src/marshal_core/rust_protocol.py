"""Extract a narrow two-resource persistence model from Rust function syntax."""

# These names identify potential storage effects; their implementations and
# whether recovery actually needs a consistent pair remain review questions.
_WRITES = {"write", "save", "persist", "write_atomic"}
_READS = {"read", "load", "open", "read_to_string"}


def _path_params(fn):
    paths = set()
    for param in fn.child_by_field_name("parameters").named_children:
        name = param.child_by_field_name("pattern")
        ty = param.child_by_field_name("type")
        if (not name or name.type != "identifier" or not ty
                or any(c.type == "mutable_specifier" for c in param.named_children)):
            continue
        if ty.type == "reference_type":
            ty = ty.child_by_field_name("type")
        if ty and ty.text in (b"Path", b"PathBuf", b"std::path::Path", b"std::path::PathBuf"):
            paths.add(name.text)
    return paths


def _outer_call(node):
    # Match an effect in a top-level statement, including a match scrutinee.
    # Branch arms, loops, short-circuit expressions and closures stay opaque.
    while node:
        if node.type in {"let_declaration", "match_expression"}:
            node = node.child_by_field_name("value")
        elif node.type in {"expression_statement", "try_expression", "await_expression",
                           "return_expression", "parenthesized_expression"}:
            node = next((c for c in node.named_children if not c.type.endswith("comment")), None)
        else:
            return node if node.type == "call_expression" else None
    return None


def protocol_io(fn):
    paths = _path_params(fn)
    if len(paths) < 2:
        return None
    body = fn.child_by_field_name("body")
    reads, writes = [], []
    for statement in body.named_children:
        if statement.type == "attribute_item":
            # A cfg can make adjacent apparent writes mutually exclusive.
            return None
        if statement.type == "let_declaration":
            # Conservative about shadowing, including destructured names.
            pattern = statement.child_by_field_name("pattern")
            stack = [pattern] if pattern else []
            while stack:
                part = stack.pop()
                if part.text in paths:
                    return None
                stack.extend(part.named_children)
        call = _outer_call(statement)
        if call is None:
            continue
        target = call.child_by_field_name("function")
        if target.type == "field_expression":
            name = target.child_by_field_name("field")
        elif target.type == "scoped_identifier":
            name = target.child_by_field_name("name")
        elif target.type == "identifier":
            name = target
        else:
            continue
        operation = name.text.decode(errors="replace")
        if operation not in _WRITES | _READS:
            continue
        args = call.child_by_field_name("arguments")
        resource = next((c for c in args.named_children if not c.type.endswith("comment")), None)
        if resource and resource.type == "reference_expression":
            resource = resource.child_by_field_name("value")
        if not resource or resource.text not in paths:
            continue
        event = {"operation": operation, "resource": resource.text.decode(),
                 "line": name.start_point.row + 1,
                 "start": call.start_point.row + 1, "end": call.end_point.row + 1}
        (writes if operation in _WRITES else reads).append(event)
    if len({x["resource"] for x in writes}) < 2 and len({x["resource"] for x in reads}) < 2:
        return None
    return {"writes": writes, "reads": reads}
