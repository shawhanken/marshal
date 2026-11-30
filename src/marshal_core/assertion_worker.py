"""Run one immutable test/code pairing. Invoked by assertion_replay in a fresh process."""
import hashlib
import json
import os
import re
import sys
from pathlib import Path

import pytest


class Reports:
    def __init__(self, spans):
        self.root = Path.cwd()
        self.spans = {str(self.root / name): ranges for name, ranges in spans.items() if ranges}
        self.items = {}
        self.errors = []

    def pytest_collection_finish(self, session):
        if len(session.items) > 128:
            pytest.exit("selected functions expanded to more than 128 pytest items", returncode=4)

    def pytest_collectreport(self, report):
        if report.failed:
            self.errors.append(str(report.longrepr).splitlines()[-1][:400])

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_call(self, item):
        hits = set()

        def trace(frame, event, arg):
            filename = frame.f_code.co_filename
            if filename not in self.spans:
                return None
            line = frame.f_lineno
            if event == "line" and len(hits) < 8 and any(lo <= line <= hi for lo, hi in self.spans[filename]):
                hits.add((os.path.relpath(filename, self.root), line))
            return trace

        previous = sys.gettrace()
        try:
            sys.settrace(trace)
            yield
        finally:
            sys.settrace(previous)
            self.items[item.nodeid]["hits"] = sorted(hits)

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_makereport(self, item, call):
        report = (yield).get_result()
        entry = self.items.setdefault(item.nodeid, {"phases": {}, "hits": []})
        outcome = report.outcome
        if hasattr(report, "wasxfail") or (report.failed and str(report.longrepr).startswith("[XPASS(strict)]")):
            outcome = "xfail_or_xpass"
        entry["phases"][report.when] = outcome
        if call.excinfo and report.failed:
            error = call.excinfo
            test_frames = [frame for frame in error.traceback if frame.path == item.path]
            message = str(error.value).replace(str(self.root), ".")
            # Python's default instance repr includes a process-local memory address.
            stable = re.sub(r"(?<= object at )0x[\da-fA-F]+(?=>)", "<address>", message)
            entry["error"] = {
                "phase": report.when, "type": error.typename,
                "message": stable[:400], "message_digest": hashlib.sha256(stable.encode("utf-8", "surrogatepass")).hexdigest(),
                "test_line": test_frames[-1].lineno + 1 if test_frames else None,
            }


def main():
    request = json.load(sys.stdin)
    output = Path(sys.argv[1])
    root = Path.cwd()
    package = root / request["package"]
    origin = package if package.suffix == ".py" else package / "__init__.py"
    sys.path[:0] = [str(package.parent), str(root)]
    plugin = Reports(request["spans"])
    args = ["-c", os.devnull, "--rootdir", str(root), "--confcutdir", str(root),
            "-p", "no:cacheprovider", "-q", "--tb=no", "--", *request["selectors"]]
    status = pytest.main(args, plugins=[plugin])
    module = sys.modules.get(request["module"])
    imported = getattr(module, "__file__", None)
    if not imported or Path(imported).resolve() != origin:
        plugin.errors.append("pytest did not import the selected package from this Git snapshot")
    if status not in (0, 1):
        plugin.errors.append(f"pytest exited with status {int(status)}")
    output.write_text(json.dumps({"items": plugin.items, "errors": plugin.errors}))


if __name__ == "__main__":
    main()
