"""Extract reusable syntactic facts from a Rust blob, without executing the crate."""
import re

from tree_sitter import Language, Parser, Query, QueryCursor
import tree_sitter_rust


LANGUAGE = Language(tree_sitter_rust.language())
ITEMS = Query(LANGUAGE, "[(function_item) (struct_item) (enum_item) (trait_item)] @item")
USES = Query(LANGUAGE, """
(call_expression) @call
(struct_expression) @construct
(let_declaration) @binding
(field_expression) @field
(macro_invocation) @macro
(use_declaration) @local_import
""")


def field(node, name):
    child = node.child_by_field_name(name)
    return child.text.decode("utf-8", "replace") if child else ""


def _attributes(node):
    sibling = node.prev_named_sibling
    while sibling and sibling.type in ("attribute_item", "line_comment", "block_comment"):
        if sibling.type == "attribute_item":
            yield sibling.text
        sibling = sibling.prev_named_sibling


def _test_attribute(node):
    return any(re.fullmatch(rb"#\[\s*(?:(?:(?:tokio|async_std)::)?test(?:\(.*\))?|cfg\(\s*test\s*\))\s*\]",
                            attr, re.S) for attr in _attributes(node))


def _scope(node):
    names = []
    modules = []
    is_test = False
    parent = node.parent
    while parent:
        if parent.type in ("mod_item", "function_item", "trait_item", "impl_item"):
            name = field(parent, "name") or field(parent, "type")
            names.append(name)
            if parent.type == "mod_item":
                modules.append(name)
            is_test |= name == "tests" or _test_attribute(parent)
        parent = parent.parent
    is_test |= _test_attribute(node)
    return list(reversed(names)), list(reversed(modules)), is_test


def _call_name(call):
    target = call.child_by_field_name("function")
    if target and target.type == "generic_function":
        target = target.child_by_field_name("function")
    if target and target.type in ("identifier", "scoped_identifier"):
        return target.text.decode("utf-8", "replace")
    return ""


def _result_binding(node):
    pattern = node.child_by_field_name("pattern")
    value = node.child_by_field_name("value")
    while value and value.type in ("try_expression", "await_expression", "parenthesized_expression"):
        value = value.named_children[0] if value.named_children else None
    if pattern and pattern.type == "identifier" and value and value.type == "call_expression":
        return _call_name(value)
    return ""


def _imports(node, prefix=""):
    kind = node.type
    if kind == "scoped_use_list":
        yield from _imports(node.child_by_field_name("list"), prefix + field(node, "path") + "::")
    elif kind == "use_list":
        for child in node.named_children:
            yield from _imports(child, prefix)
    elif kind in ("use_as_clause", "identifier", "scoped_identifier", "self", "use_wildcard"):
        target = field(node, "path") if kind == "use_as_clause" else node.text.decode(errors="replace")
        target = prefix.rstrip(":") if target == "self" else prefix + target
        alias = field(node, "alias") or target.rsplit("::", 1)[-1]
        if alias != "_":
            yield alias, target


def _module_items(body, modules, imports, scope=()):
    for node in body.named_children:
        if node.type == "use_declaration":
            public = any(c.type == "visibility_modifier" for c in node.named_children)
            for alias, target in _imports(node.child_by_field_name("argument")):
                imports.append([scope, alias, target, public])
        elif node.type == "mod_item":
            child_scope = (*scope, field(node, "name"))
            child = node.child_by_field_name("body")
            if child is not None:
                _module_items(child, modules, imports, child_scope)
                continue
            override = ""
            test = False
            for attr in _attributes(node):
                raw = attr.decode(errors="replace")
                if re.match(r"#\[\s*(path\b|cfg_attr\b.*\bpath\s*=)", raw, re.S):
                    match = re.fullmatch(r'#\[\s*path\s*=\s*"([^"\\]+)"\s*\]', raw)
                    override = match[1] if match and override == "" else None
                test |= raw == "#[cfg(test)]"
            modules.append([child_scope, override, test])


def rust_facts(data):
    from marshal_core.rust_protocol import protocol_io

    tree = Parser(LANGUAGE).parse(data)
    root = tree.root_node
    modules, imports = [], []
    _module_items(root, modules, imports)
    lines = data.split(b"\n")
    items = []
    for node in sorted(QueryCursor(ITEMS).captures(root).get("item", []),
                       key=lambda n: n.start_byte):
        scope, module, is_test = _scope(node)
        name = field(node, "name")
        enclosing = node.parent.parent if node.parent else None
        inherent = bool(enclosing and enclosing.type == "impl_item"
                        and enclosing.child_by_field_name("trait") is None)
        facts = {"name": name, "scope": scope, "module": module, "kind": node.type, "test": is_test,
                 "returns_self": inherent and field(node, "return_type") == "Self",
                 "line": node.start_point.row + 1, "end": node.end_point.row + 1,
                 "uses": [], "unresolved": 0, "macros": 0}
        items.append(facts)
        if node.type != "function_item":
            continue
        body = node.child_by_field_name("body")
        if body is None:
            continue
        if not is_test and not node.has_error:
            io = protocol_io(node)
            if io:
                facts["protocol_io"] = {**io, "module": module}
        uses = QueryCursor(USES).captures(body)
        # A block import or binding can shadow a module import. Skip those names
        # for cross-module resolution rather than assigning them to the wrong item.
        hidden = {alias for decl in uses.get("local_import", [])
                  for alias, _ in _imports(decl.child_by_field_name("argument"))}
        parameters = node.child_by_field_name("parameters")
        params = parameters.named_children if parameters else ()
        facts["method"] = inherent and any(p.type == "self_parameter" for p in params)
        hidden.update(field(p, "pattern") for p in params)
        # Result-field links are explicitly candidates. Keep only single, preceding
        # let bindings in this body; do not infer types from a field's spelling.
        bindings = {}
        for binding in uses.get("binding", []):
            var = field(binding, "pattern")
            hidden.add(var)
            bindings[var] = (None if var in bindings else
                             (_result_binding(binding), binding.end_byte, binding.parent.end_byte))
        facts["hidden"] = sorted(hidden - {""})
        for kind in ("call", "construct", "field"):
            for use in sorted(uses.get(kind, []), key=lambda n: n.start_byte):
                owner = use.parent
                while owner and owner.type != "function_item":
                    owner = owner.parent
                if owner != node:
                    continue
                detail = ""
                if kind == "field":
                    if use.parent.type == "call_expression" and use.parent.child_by_field_name("function") == use:
                        continue  # v.len() is method dispatch, not a read of a field named len
                    value = bindings.get(field(use, "value"))
                    if not value or not value[0] or not value[1] <= use.start_byte < value[2]:
                        continue
                    target, detail = value[0], field(use, "field")
                elif kind == "construct":
                    target = field(use, "name")
                else:
                    target = _call_name(use)
                    callee = use.child_by_field_name("function")
                    if not target and callee and callee.type == "field_expression":
                        receiver = callee.child_by_field_name("value")
                        if receiver and receiver.type == "call_expression":
                            target = _call_name(receiver)
                            if target:
                                detail = field(callee, "field")
                                row = callee.child_by_field_name("field").start_point.row
                                facts["uses"].append(["method", target, row + 1, detail,
                                                      lines[row].strip()[:200].decode(errors="replace")])
                                continue
                if target:
                    row = use.start_point.row
                    excerpt = lines[row].strip()[:200].decode("utf-8", "replace")
                    facts["uses"].append([kind, target, row + 1, detail, excerpt])
                else:
                    facts["unresolved"] += 1
        facts["macros"] = len(uses.get("macro", []))
    return {"items": items, "modules": modules, "imports": imports, "parse_error": root.has_error}


def member_lines(data, item_line, symbol, member):
    """Named fields/variants in one declaration; retain attributes and variant context."""
    root = Parser(LANGUAGE).parse(data).root_node
    items = QueryCursor(ITEMS).captures(root).get("item", [])
    decl = next((n for n in items if n.start_point.row + 1 == item_line
                 and n.type in ("struct_item", "enum_item") and field(n, "name") == symbol), None)
    if decl is None:
        return
    lines = data.splitlines()
    pending = list(reversed(decl.named_children))
    while pending:
        node = pending.pop()
        if node.type in ("enum_variant", "field_declaration") and field(node, "name") == member:
            first = node.start_point.row
            attr = node.prev_named_sibling
            while attr and attr.type == "attribute_item":
                first = attr.start_point.row
                attr = attr.prev_named_sibling
            parent = node.parent
            while parent != decl and parent.type != "enum_variant":
                parent = parent.parent
            start = max(first, node.start_point.row - 5)
            end = min(node.end_point.row + 1, node.start_point.row + 3)
            yield {"line": node.start_point.row + 1, "variant": field(parent, "name") if parent != decl else "",
                   "excerpt_start": start + 1,
                   "excerpt": "\n".join(s[:220].decode("utf-8", "replace") for s in lines[start:end])}
        pending.extend(reversed(node.named_children))
