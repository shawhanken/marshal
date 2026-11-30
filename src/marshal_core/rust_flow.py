"""Lexical evidence for Rust state passed to calls or assigned to a place."""

from collections import defaultdict

from tree_sitter import Parser, Query, QueryCursor

from marshal_core.rust_index import ITEMS, LANGUAGE, _scope, field

WRITES = Query(LANGUAGE, "[(assignment_expression) (compound_assignment_expr)] @write")


def _text(node, limit=160):
    return " ".join(node.text.decode(errors="replace").split())[:limit] if node else ""


def _walk(node):
    pending = [node]
    while pending:
        n = pending.pop()
        yield n
        if n.type not in ("function_item", "macro_invocation", "token_tree"):
            pending.extend(reversed(n.named_children))


def _ancestors(node):
    while node:
        yield node
        if node.type == "function_item":
            return
        node = node.parent


def _names(pattern):
    if not pattern:
        return
    if pattern.type in ("identifier", "shorthand_field_identifier", "self"):
        yield _text(pattern)
        return
    if pattern.type == "field_pattern":
        yield from _names(
            pattern.child_by_field_name("pattern") or pattern.child_by_field_name("name")
        )
        return
    for child in pattern.named_children:
        if child != pattern.child_by_field_name("type"):
            yield from _names(child)


def _binding(decl, fn):
    get = decl.child_by_field_name
    if decl.type == "let_declaration":
        return get("pattern"), decl.end_byte, decl.parent.end_byte, get("value"), "let"
    if decl.type in ("parameter", "self_parameter") and decl.parent == fn.child_by_field_name(
        "parameters"
    ):
        return get("pattern") or decl, fn.start_byte, fn.end_byte, decl, "parameter"
    # Shadow outer bindings even where destructuring/type inference is unsupported.
    if decl.type == "closure_expression":
        body = get("body")
        if body:
            return get("parameters"), body.start_byte, body.end_byte, get("parameters"), "closure"
    if decl.type in ("match_arm", "for_expression"):
        body = get("value") if decl.type == "match_arm" else get("body")
        if body:
            return get("pattern"), body.start_byte, body.end_byte, get("pattern"), "pattern"
    if decl.type == "let_condition":
        control = next(
            (n for n in _ancestors(decl) if n.type in ("if_expression", "while_expression")), None
        )
        body = control and (
            control.child_by_field_name("consequence") or control.child_by_field_name("body")
        )
        if body:
            return get("pattern"), body.start_byte, body.end_byte, get("value"), "pattern"
    return None


def _place(node):
    while node and node.type in (
        "reference_expression",
        "parenthesized_expression",
        "unary_expression",
        "try_expression",
    ):
        node = node.named_children[-1] if node.named_children else None
    if node and node.type in ("identifier", "self"):
        return _text(node)
    if node and node.type in ("field_expression", "index_expression"):
        return _place(node.named_children[0])
    return None


def _site(node):
    if node.type in ("assignment_expression", "compound_assignment_expr"):
        left = node.child_by_field_name("left")
        return "assign", _text(left), [left, node.child_by_field_name("right")]
    if node.type == "call_expression":
        target = node.child_by_field_name("function")
        if target.type == "generic_function":
            target = target.child_by_field_name("function")
        args = node.child_by_field_name("arguments").named_children
        if target.type == "field_expression":
            return (
                "method",
                _text(target.child_by_field_name("field")),
                [target.child_by_field_name("value"), *args],
            )
        if target.type in ("identifier", "scoped_identifier"):
            return "call", _text(target), args
    return None


def _self_fields(expression):
    if not expression:
        return set()
    return {
        _text(n.child_by_field_name("field"))
        for n in _walk(expression)
        if n.type == "field_expression"
        and n.child_by_field_name("value").type == "self"
        and not (
            n.parent.type == "call_expression" and n.parent.child_by_field_name("function") == n
        )
    }


def _receiver(fn):
    # An inherent impl in the same module/file. Do not infer receiver types from a leaf name.
    owner = fn.parent.parent if fn.parent else None
    if owner and owner.type == "impl_item" and not owner.child_by_field_name("trait"):
        return owner.parent, owner.child_by_field_name("type").text
    return None


def _writer_lines(root, fn):
    writes = defaultdict(list)
    owner = _receiver(fn)
    if owner:
        for n in sorted(
            QueryCursor(WRITES).captures(root).get("write", []), key=lambda n: n.start_byte
        ):
            left = n.child_by_field_name("left")
            other = next((a for a in _ancestors(n.parent) if a.type == "function_item"), None)
            if (
                other
                and left.type == "field_expression"
                and left.child_by_field_name("value").type == "self"
            ):
                if _receiver(other) == owner:
                    name = _text(left.child_by_field_name("field"))
                    writes[name].append(
                        {
                            "field": name,
                            "function": _text(other.child_by_field_name("name")),
                            "line": n.start_point.row + 1,
                            "text": _text(n),
                        }
                    )
    return writes


def _context(node):
    events = []
    for n in _walk(node):
        if n.type == "await_expression":
            event = n
            position = n.end_byte
            kind = "await"
        elif n.type == "if_expression":
            consequence = n.child_by_field_name("consequence")
            if not consequence:
                continue
            statements = [
                c
                for c in consequence.named_children
                if c.type not in ("line_comment", "block_comment")
            ]
            last = statements[-1] if statements else None
            if last and last.type == "expression_statement" and last.named_children:
                last = last.named_children[0]
            if not last or last.type not in (
                "return_expression",
                "continue_expression",
                "break_expression",
            ):
                continue
            event = n.child_by_field_name("condition")
            position = n.end_byte
            kind = "exit_guard"
        else:
            continue
        scope = next(
            (
                a
                for a in _ancestors(n.parent)
                if a.type in ("block", "closure_expression", "match_arm")
            ),
            None,
        )
        if scope and event:
            events.append(
                (
                    scope,
                    position,
                    {"kind": kind, "line": event.start_point.row + 1, "text": _text(event)},
                )
            )
    return events


def _input_bindings(n, args, decls):
    bindings = []
    earliest = n.start_byte
    fields = set()
    terms = set()
    for arg in args:
        name = _place(arg)
        if not name:
            producer = arg
            while producer and producer.type in (
                "try_expression",
                "await_expression",
                "reference_expression",
                "parenthesized_expression",
            ):
                producer = producer.named_children[-1] if producer.named_children else None
            if producer and producer.type == "call_expression":
                op = _text(producer.child_by_field_name("function"))
                bindings.append(
                    {
                        "name": op,
                        "kind": "argument_call",
                        "line": producer.start_point.row + 1,
                        "text": _text(producer),
                    }
                )
                terms.add(op)
                fields.update(_self_fields(producer))
            continue
        terms.add(name)
        if arg.type == "field_expression":
            terms.add(_text(arg.child_by_field_name("field")))
        visible = [d for d in decls[name] if d[0] <= n.start_byte < d[1]]
        if visible:
            start, _, b, origin_fields = max(visible, key=lambda d: d[0])
            earliest = min(earliest, start)
            fields.update(origin_fields)
            fields.update(_self_fields(arg))
            if b not in bindings:
                bindings.append(b)
    return bindings, fields, terms, earliest


def _boundaries(n, context, earliest):
    scopes = set(_ancestors(n.parent))
    prior = [e for scope, pos, e in context if scope in scopes and earliest <= pos <= n.start_byte]
    # Include an enclosing if-condition only for its then arm.
    for a in reversed(list(_ancestors(n.parent))):
        if a.type == "if_expression" and a.child_by_field_name("consequence") in scopes:
            cond = a.child_by_field_name("condition")
            prior.append(
                {"kind": "condition", "line": cond.start_point.row + 1, "text": _text(cond)}
            )
    deferred = next(
        (a for a in _ancestors(n.parent) if a.type in ("closure_expression", "async_block")), None
    )
    marks = [
        next(e for e in reversed(prior) if e["kind"] == k)
        for k in ("await", "exit_guard", "condition")
        if any(e["kind"] == k for e in prior)
    ]
    if deferred:
        marks.append({"kind": "deferred_body", "line": deferred.start_point.row + 1})
    return marks


def function_sites(data, line, symbol):
    """Record lexical binding sites, possible intervening waits and written/call argument places."""
    tree = Parser(LANGUAGE).parse(data)
    # Several impls can put identically named methods on the same line.
    fn = next(
        (
            n
            for n in QueryCursor(ITEMS).captures(tree.root_node).get("item", [])
            if n.type == "function_item"
            and n.start_point.row + 1 == line
            and "::".join([*_scope(n)[0], field(n, "name")]) == symbol
        ),
        None,
    )
    if not fn or not fn.child_by_field_name("body"):
        return []
    body = fn.child_by_field_name("body")
    writes = _writer_lines(tree.root_node, fn)
    decls = defaultdict(list)
    for n in [*fn.child_by_field_name("parameters").named_children, *_walk(body)]:
        binding = _binding(n, fn)
        if binding:
            pat, start, end, source, kind = binding
            for name in _names(pat):
                decls[name].append(
                    (
                        start,
                        end,
                        {
                            "name": name,
                            "kind": kind,
                            "line": n.start_point.row + 1,
                            "text": _text(source),
                        },
                        _self_fields(source),
                    )
                )
    context = _context(body)
    rows = []
    for n in _walk(body):
        site = _site(n)
        if not site:
            continue
        kind, target, args = site
        bindings, fields, terms, earliest = _input_bindings(n, args, decls)
        terms.update((target, target.rsplit("::", 1)[-1]))
        marks = _boundaries(n, context, earliest)
        writer_sites = [w for name in sorted(fields) for w in writes[name]]
        bound_callable = kind == "call" and any(
            start <= n.start_byte < end for start, end, *_ in decls[target]
        )
        rows.append(
            {
                "bound_callable": bound_callable,
                "kind": kind,
                "target": target,
                "line": n.start_point.row + 1,
                "text": _text(n),
                "bindings": bindings[:6],
                "bindings_omitted": max(0, len(bindings) - 6),
                "context": marks,
                "terms": sorted(terms | fields),
                "field_writes": writer_sites[:3],
                "field_writes_omitted": max(0, len(writer_sites) - 3),
            }
        )
    return rows
