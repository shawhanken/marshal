"""Resolve explicit Rust library module paths without running Cargo or build scripts."""
from collections import defaultdict
from pathlib import PurePosixPath


def library_modules(roots, files, facts):
    """Map declared source files to (library root, module path, test-only)."""
    result = {}
    pending = [(path, path, (), False, PurePosixPath(path).parent)
               for path in roots if path in files and files[path] in facts]
    visited, ambiguous = set(), set()
    children = defaultdict(set)
    while pending:
        path, crate, scope, test, directory = pending.pop()
        if path in visited:
            # The same source may be included in multiple cfg/module contexts.
            ambiguous.add(path)
            continue
        visited.add(path)
        result[path] = (crate, scope, test)
        for components, override, is_test in facts[files[path]]["modules"]:
            if override is None:
                continue
            branch = directory.joinpath(*components)
            if override:
                base = branch.parent if len(components) > 1 else PurePosixPath(path).parent
                relative = PurePosixPath(override)
                if relative.is_absolute() or ".." in relative.parts:
                    continue
                options = [base / relative]
            else:
                options = [branch.with_suffix(".rs"), branch / "mod.rs"]
            matches = [candidate for candidate in options if files.get(str(candidate)) in facts]
            if len(matches) == 1:
                child = matches[0]
                child_dir = child.parent if child.name == "mod.rs" else child.with_suffix("")
                children[path].add(str(child))
                pending.append((str(child), crate, scope + tuple(components),
                                test or is_test, child_dir))
    while ambiguous:
        path = ambiguous.pop()
        if result.pop(path, None):
            ambiguous.update(children[path])
    return result


def _absolute(spelling, module):
    parts = spelling.split("::")
    prefix = parts.pop(0)
    if prefix == "crate":
        return tuple(parts)
    if prefix not in ("self", "super"):
        return None
    if prefix == "super":
        parts.insert(0, "super")
    while parts and parts[0] == "super":
        if not module:
            return None
        module = module[:-1]
        parts.pop(0)
    return (*module, *parts)


class ModuleNames:
    def __init__(self, modules, files, facts, dependencies):
        self.modules = modules
        self.dependencies = dependencies
        self.symbols = defaultdict(list)
        self.imports = defaultdict(list)
        self.reexports = defaultdict(set)
        self.known_modules = set()
        for path, (crate, module, _) in modules.items():
            self.known_modules.add((crate, module))
            for scope, alias, target, public in facts[files[path]]["imports"]:
                scope = module + tuple(scope)
                self.imports[crate, scope, alias].append(target)
                if public:
                    self.reexports[crate, scope].add(alias)

    def register(self, path, item, key):
        if path in self.modules:
            crate, module, _ = self.modules[path]
            self.known_modules.add((crate, (*module, *item["module"])))
            self.symbols[crate, (*module, *item["scope"], item["name"])].append(key)

    def _import_path(self, crate, module, spelling):
        path = _absolute(spelling, module)
        if path is not None:
            return crate, path
        name, *tail = spelling.split("::")
        return self.dependencies.get((crate, name)), tuple(tail)

    def resolve(self, path, item, spelling):
        if path not in self.modules:
            return []
        crate, module, _ = self.modules[path]
        module += tuple(item["module"])
        absolute = _absolute(spelling, module)
        if absolute is not None:
            return self.symbols.get((crate, absolute), [])
        name, *tail = spelling.split("::")
        hidden = item.get("hidden", ())
        if name in hidden or "*" in hidden:
            return []
        targets = self.imports.get((crate, module, name))
        if targets:
            if len(targets) != 1:
                return []
            target_crate, absolute = self._import_path(crate, module, targets[0])
            return self.symbols.get((target_crate, (*absolute, *tail)), [])
        local = self.symbols.get((crate, (*module, name, *tail)))
        if local:
            return local
        dependency = self.dependencies.get((crate, name))
        if dependency:
            return self.symbols.get((dependency, tuple(tail)), [])
        owners = set()
        for glob in self.imports.get((crate, module, "*"), ()):
            target_crate, absolute = self._import_path(crate, module, glob)
            target_module = (target_crate, absolute[:-1])
            if target_module not in self.known_modules:
                return []
            if self.reexports[target_module] & {"*", name}:
                return []
            owner = (target_crate, (*absolute[:-1], name))
            if owner in self.symbols:
                owners.add(owner)
        if len(owners) == 1:
            target_crate, owner = owners.pop()
            return self.symbols.get((target_crate, (*owner, *tail)), [])
        return []
