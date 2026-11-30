"""Opt-in pytest plugin recording passing test items and Python functions they executed."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import NamedTemporaryFile
from threading import get_ident

import pytest


def pytest_addoption(parser):
    group = parser.getgroup("marshal test graph")
    group.addoption("--marshal-test-graph", metavar="FILE", help="write a reusable test-to-function graph")
    group.addoption("--marshal-graph-package", help="repo-relative package or Python module")
    group.addoption("--marshal-graph-tests", help="repo-relative test directory")


def pytest_configure(config):
    output = config.getoption("--marshal-test-graph")
    if not output:
        return
    if getattr(config.option, "numprocesses", 0) or hasattr(config, "workerinput"):
        raise pytest.UsageError("test graph capture needs one pytest process per output")
    config.pluginmanager.register(Recorder(config, output))


class Recorder:
    def __init__(self, config, output):
        self.output = Path(output).resolve()
        self.root = Path(subprocess.check_output(["git", "rev-parse", "--show-toplevel"], text=True).strip())
        self.package = config.getoption("--marshal-graph-package")
        self.tests = config.getoption("--marshal-graph-tests")
        for name in (self.package, self.tests):
            if not name or Path(name).is_absolute() or ".." in Path(name).parts or Path(name).as_posix() != name or name == ".":
                raise pytest.UsageError("test graph needs repo-relative package and test paths")
        pkg, tests = self.root / self.package, self.root / self.tests
        if not tests.is_dir() or pkg.is_relative_to(tests):
            raise pytest.UsageError("test graph needs a separate test directory")
        self.revision = self.git("rev-parse", "HEAD").decode().strip()
        self.paths = {}
        self.test_paths = {}
        for path in self.git("ls-files", "-z", "--", ":(literal)" + self.package, ":(literal)" + self.tests).split(b"\0"):
            if not path.endswith(b".py"):
                continue
            name = os.fsdecode(path)
            local = self.root / name
            if local.is_symlink():
                continue
            if local.is_relative_to(tests):
                self.test_paths[local] = name
            elif local.is_relative_to(pkg) and local.name != "conftest.py":
                self.paths[str(local)] = name
        if not self.paths or not self.clean():
            raise pytest.UsageError("test graph requires committed package and test inputs")
        self.edges = {}
        self.passed = 0
        self.phases = {}
        self.active = None
        self.owner = get_ident()
        self.monitor = getattr(sys, "monitoring", None)
        self.tool = None
        if self.monitor is not None:
            self.tool = next((i for i in (3, 4) if self.monitor.get_tool(i) is None), None)
        if self.tool is not None:
            self.monitor.use_tool_id(self.tool, "marshal-test-graph")
            config.add_cleanup(self.stop_monitor)
            events = self.monitor.events
            for event in (events.PY_START, events.PY_RESUME):
                self.monitor.register_callback(self.tool, event, self.enter)
            self.monitor.set_events(self.tool, events.PY_START | events.PY_RESUME)

    def git(self, *args):
        return subprocess.check_output(["git", "-C", self.root, *args])

    def clean(self):
        # Tracked helpers/config anywhere in the checkout and untracked inputs in either scope.
        return not (self.git("diff", "--name-only", self.revision, "--")
                    or self.git("ls-files", "--others", "--exclude-standard", "--exclude=__pycache__/", "--",
                                ":(literal)" + self.package, ":(literal)" + self.tests))

    def function(self, code):
        path = self.paths.get(code.co_filename)
        if path and not code.co_name.startswith("<"):
            return path, code.co_firstlineno

    def enter(self, code, offset):
        function = self.function(code)
        if function is None:
            return self.monitor.DISABLE
        if self.active is not None and self.owner == get_ident():
            self.active.add(function)

    def stop_monitor(self):
        self.monitor.set_events(self.tool, 0)
        for event in (self.monitor.events.PY_START, self.monitor.events.PY_RESUME):
            self.monitor.register_callback(self.tool, event, None)
        self.monitor.free_tool_id(self.tool)

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_protocol(self, item, nextitem):
        self.phases = {}
        self.hits = set()
        yield
        if all(self.phases.get(p) for p in ("setup", "call", "teardown")):
            self.passed += 1
            file = self.test_paths.get(item.path)
            definition = getattr(item, "originalname", None)
            if file and definition and self.hits and "::" in item.nodeid:
                # Keep parameter IDs verbatim, even if they contain brackets or '::'.
                parents = item.listchain()
                classes = [n.name for n in parents if isinstance(n, pytest.Class)]
                selector = "::".join([file, *classes, definition])
                self.edges[file + "::" + item.nodeid.split("::", 1)[1]] = (selector, self.hits)

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_call(self, item):
        if self.tool is not None:
            self.active = self.hits
            try:
                yield
            finally:
                self.active = None
            return
        previous = sys.getprofile()
        if previous is not None and not callable(previous):
            raise pytest.UsageError("active profiler cannot be chained with test graph capture")

        def profile(frame, event, arg):
            if event == "call":
                function = self.function(frame.f_code)
                if function:
                    self.hits.add(function)
            if previous is not None:
                previous(frame, event, arg)
        sys.setprofile(profile)
        try:
            yield
        finally:
            sys.setprofile(previous)

    def pytest_runtest_logreport(self, report):
        self.phases[report.when] = report.passed and not hasattr(report, "wasxfail")

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session):
        complete = (session.exitstatus == 0 and self.git("rev-parse", "HEAD").decode().strip() == self.revision
                    and self.clean())
        pool = sorted({func for _, hits in self.edges.values() for func in hits})
        ids = {func: i for i, func in enumerate(pool)}
        data = {"version": 1, "revision": self.revision, "package": self.package, "tests": self.tests,
                "status": "passed" if complete else "incomplete", "passing_items": self.passed,
                "functions": pool, "items": {node: [selector, sorted(ids[f] for f in hits)]
                                             for node, (selector, hits) in sorted(self.edges.items())}}
        self.output.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", dir=self.output.parent, delete=False) as tmp:
            try:
                json.dump(data, tmp, separators=(",", ":"))
                tmp.close()
                os.replace(tmp.name, self.output)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
