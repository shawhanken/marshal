"""Explicit pytest plugin for capturing serializable calls without rerunning tests."""
from collections import Counter
from functools import lru_cache, wraps
import importlib
import inspect
import json
import os
from pathlib import Path, PurePath
import subprocess
import sys
from threading import get_ident
from tempfile import NamedTemporaryFile
import tomllib

import pytest

from marshal_core.behavior_bank import MAX_BINDINGS, MAX_BYTES, compact, valid_value
from marshal_core.behavior_worker import _same


def _shape(value, depth=0):
    if type(value) not in (dict, list) or depth == 2:
        return type(value).__name__
    children = value.values() if type(value) is dict else value
    return [type(value).__name__, sorted({compact(_shape(v, depth + 1)) for v in children})]


def pytest_addoption(parser):
    group = parser.getgroup("marshal")
    group.addoption("--marshal-call-bank", metavar="FILE", help="write successful test calls to a JSON artifact")
    group.addoption("--marshal-package", help="repo-relative Python package path")
    group.addoption("--marshal-writer", default="dumps")
    group.addoption("--marshal-reader", choices=("toml", "json"), default="json")


def pytest_configure(config):
    filename = config.getoption("--marshal-call-bank")
    if not filename:
        return
    if getattr(config.option, "numprocesses", 0) or hasattr(config, "workerinput"):
        raise pytest.UsageError("call-bank capture currently requires a single pytest process per output")
    if not config.getoption("--marshal-package"):
        raise pytest.UsageError("--marshal-call-bank needs --marshal-package")
    try:
        recorder = _Recorder(config, filename)
    except (AttributeError, ImportError, OSError, subprocess.CalledProcessError, TypeError, ValueError) as exc:
        raise pytest.UsageError(f"could not bind the selected writer for capture: {exc}") from exc
    config.pluginmanager.register(recorder)


class _Recorder:
    def __init__(self, config, filename):
        self.output = Path(filename).resolve()
        self.root = Path(subprocess.check_output(["git", "rev-parse", "--show-toplevel"], text=True).strip())
        self.package = config.getoption("--marshal-package")
        local = (self.root / self.package).resolve()
        if (not local.is_relative_to(self.root) or Path(self.package).is_absolute()
                or ".." in Path(self.package).parts):
            raise pytest.UsageError("--marshal-package must be inside the checkout")
        self.module = importlib.import_module(local.stem if local.is_file() else local.name)
        expected = local if local.is_file() else local / "__init__.py"
        if Path(self.module.__file__).resolve() != expected:
            raise pytest.UsageError("writer was imported from outside the selected checkout")
        self.name = config.getoption("--marshal-writer")
        self.writer = getattr(self.module, self.name)
        self.first = next(iter(inspect.signature(self.writer).parameters))
        self.reader = config.getoption("--marshal-reader")
        self.loads = {"json": json.loads, "toml": tomllib.loads}[self.reader]
        self.revision = self._git("rev-parse", "HEAD")
        if not self._clean():
            raise pytest.UsageError("capture needs committed Python sources for the selected package")
        self.counts = Counter()
        self.bank = {}
        self.pending = None
        self.wrapper = None
        self.sources = set()

    def _git(self, *args):
        return subprocess.check_output(["git", "-C", self.root, *args], text=True, stderr=subprocess.DEVNULL).strip()

    def _clean(self):
        pkg = (self.root / self.package)
        spec = [self.package] if pkg.is_file() else [f":(glob){self.package}/**/*.py"]
        return not self._git("status", "--porcelain", "--untracked-files=all", "--", *spec)

    def _pin_source(self, path):
        name = Path(path).resolve().relative_to(self.root).as_posix()
        blob = self._git("rev-parse", "--verify", f"{self.revision}:{name}")
        if self._git("hash-object", "--path", name, "--", name) != blob:
            raise ValueError("source differs from the capture revision")
        self.sources.add(name)
        return name, blob

    @lru_cache(maxsize=128)
    def _text_type(self, cls):
        module, qualname = cls.__module__, cls.__qualname__
        if not all(p.isidentifier() for p in (module+"."+qualname).split(".")):
            raise ValueError("local type")
        source, blob = self._pin_source(inspect.getfile(cls))
        if not source.endswith(".py"):
            raise ValueError("type source unavailable")
        return dict(type="str_subclass", module=module, qualname=qualname, file=source, blob=blob)

    def _recipe(self, data, kwargs):
        options = {}
        for key, val in kwargs.items():
            if not key.isidentifier() or key.startswith("_"):
                raise ValueError("keyword")
            if type(val) in (str, bool, int, float, type(None)) and valid_value(val):
                options[key] = {"literal": val}
            elif type(val) is tuple and len(val) <= 8 and all(type(k) is str for k in val):
                options[key] = {"tuple": list(val)}
            else:
                raise ValueError("stateful keyword")
        slots = []
        remaining = 192

        def plain(value, path):
            nonlocal remaining
            remaining -= 1
            if remaining < 0 or len(path) > 12:
                raise ValueError("fixture size")
            if type(value) in (dict, list) and len(value) > remaining:
                raise ValueError("container size")
            if type(value) is dict and all(type(k) is str and len(k) <= MAX_BYTES for k in value):
                return {k: plain(v, [*path, k]) for k, v in value.items()}
            if type(value) is list:
                return [plain(v, [*path, i]) for i, v in enumerate(value)]
            if type(value) in (str, bool, int, float, type(None)) and valid_value(value):
                if type(value) is str and len(value) > MAX_BYTES:
                    raise ValueError("text size")
                return value
            if not slots and isinstance(value, str):
                slots.append({**self._text_type(type(value)), "path": path})
                return str.__str__(value)
            if not slots and isinstance(value, PurePath) and type(value).__module__ == "pathlib":
                slots.append(dict(type=type(value).__name__, path=path))
                return str(value)
            raise ValueError("unsupported input")

        fixture = plain(data, [])
        recipe = dict(fixture=fixture, options=options, slot=next(iter(slots), None), test=self.nodeid)
        if len(compact(recipe)) > MAX_BYTES:
            raise ValueError("record size")
        return recipe

    def _store(self, dest, key, row):
        if key in dest:
            examples = dest[key]
            if len(examples) < 2 and compact(row["fixture"]) != compact(examples[0]["fixture"]):
                examples.append(row)
            return
        dest[key] = [row]
        if len(dest) > MAX_BINDINGS:
            # Prefer observed options and typed values over the plain default.
            del dest[max(dest, key=lambda k: (not (dest[k][0]["slot"] or dest[k][0]["options"]), k))]

    @pytest.hookimpl(tryfirst=True)
    def pytest_sessionstart(self, session):
        @wraps(self.writer)
        def record(*args, **kwargs):
            if self.pending is None or get_ident() != self.owner:
                return self.writer(*args, **kwargs)
            self.counts["observed_calls"] += 1
            recipe = None
            try:
                if len(args) > 1:
                    raise ValueError("unbound positional options")
                opts = dict(kwargs)
                data = args[0] if args else opts.pop(self.first)
                recipe = self._recipe(data, opts)
            except Exception:
                self.counts["unsupported_calls"] += 1
            result = self.writer(*args, **kwargs)
            if recipe is not None:
                try:
                    if type(result) in (str, bytes) and len(result) <= 2 * MAX_BYTES and _same(self.loads(result), recipe["fixture"]):
                        key = compact([recipe["options"], recipe["slot"], _shape(recipe["fixture"])])
                        self._store(self.pending, key, recipe)
                    else:
                        self.counts["unverified_outputs"] += 1
                except Exception:
                    self.counts["unverified_outputs"] += 1
            return result
        self.wrapper = record
        setattr(self.module, self.name, record)

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_protocol(self, item, nextitem):
        try:
            name = Path(item.path).resolve().relative_to(self.root).as_posix()
            if name not in self.sources:
                self._pin_source(item.path)
        except (ValueError, OSError, subprocess.CalledProcessError):
            self.counts["tests_without_pinned_source"] += 1
            yield
            return
        self.pending = {}
        self.owner = get_ident()
        self.nodeid = item.nodeid[:400]
        self.phases = {}
        try:
            yield
            if all(self.phases.get(phase) for phase in ("setup", "call", "teardown")):
                self.counts["passing_tests"] += 1
                for key, rows in self.pending.items():
                    for row in rows:
                        self._store(self.bank, key, row)
        finally:
            self.pending = None

    def pytest_runtest_logreport(self, report):
        if self.pending is not None:
            self.phases[report.when] = report.passed and not hasattr(report, "wasxfail")

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session):
        if self.wrapper is not None and getattr(self.module, self.name) is self.wrapper:
            setattr(self.module, self.name, self.writer)
        clean_sources = not self.sources or not self._git("diff", "--name-only", self.revision, "--", *sorted(self.sources))
        complete = (session.exitstatus == 0 and self._git("rev-parse", "HEAD") == self.revision
                    and self._clean() and clean_sources)
        bindings = [self.bank[k][i] for i in (0, 1) for k in sorted(self.bank) if i < len(self.bank[k])]
        bank = dict(version=1, revision=self.revision, module=self.module.__name__, writer=self.name,
                    reader=self.reader, status="passed" if complete else "incomplete",
                    python=sys.version.split()[0], counts=dict(self.counts),
                    bindings=bindings[:MAX_BINDINGS])
        self.output.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", dir=self.output.parent, delete=False) as tmp:
            try:
                json.dump(bank, tmp, ensure_ascii=True, indent=2, allow_nan=False)
                tmp.write("\n")
                tmp.close()
                os.replace(tmp.name, self.output)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
