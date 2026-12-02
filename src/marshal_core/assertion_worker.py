"""Run one immutable test/code pairing. Invoked by assertion_replay in a fresh process."""
import hashlib
import json
import os
import re
import sys
from pathlib import Path

import pytest


class Reports:
    def __init__(self, request, subject_root):
        self.root = Path.cwd()
        self.subject_root = subject_root
        self.spans = {str(subject_root / name): ranges for name, ranges in request["spans"].items() if ranges}
        self.consumers = {str(self.root / p): p for p in request.get("consumer_sources", ())}
        self.providers = {str(subject_root / p): p for p in request.get("provider_sources", ())}
        self.items = {}
        self.errors = []
        self.generated = request.get("generated", False)
        self.helper = str(self.root / "_marshal_generated_toml_oracle.py")

    def pytest_collection_finish(self, session):
        if len(session.items) > 128:
            pytest.exit("selected functions expanded to more than 128 pytest items", returncode=4)

    def pytest_collectreport(self, report):
        if report.failed:
            self.errors.append(str(report.longrepr).splitlines()[-1][:400])

    def _consumer_call(self, callee):
        while (caller := callee.f_back) is not None:
            source = self.consumers.get(caller.f_code.co_filename)
            target = self.providers.get(callee.f_code.co_filename)
            if source and target:
                return source, caller.f_lineno, target, callee.f_code.co_qualname
            callee = caller
        return None

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_call(self, item):
        hits = set()
        calls = set()
        active = not self.generated
        starting_state = None

        def end_probe(frame, event, arg):
            nonlocal active
            if event == "return":
                active = False
            return end_probe

        def trace(frame, event, arg):
            nonlocal active, starting_state
            filename = frame.f_code.co_filename
            if not active and filename == self.helper and event == "call" and frame.f_code.co_name == "_apply_and_check":
                active = True
                # This value comes exclusively from the standard TOML reader.
                # Preserve scalar types and table order (edits can be positional).
                value = repr(frame.f_locals["expected"]).encode("utf-8", "surrogatepass")
                starting_state = hashlib.sha256(value).hexdigest()
                return end_probe
            if not active or filename not in self.spans:
                return None
            check_stack = bool(self.consumers)

            def changed_line(frame, event, arg):
                nonlocal check_stack
                if event != "line" or not (len(hits) < 8 or check_stack):
                    return changed_line
                line = frame.f_lineno
                if any(lo <= line <= hi for lo, hi in self.spans[filename]):
                    changed_path = os.path.relpath(filename, self.subject_root)
                    if len(hits) < 8:
                        hits.add((changed_path, line))
                    if check_stack and len(calls) < 4:
                        edge = self._consumer_call(frame)
                        if edge:
                            calls.add((*edge, changed_path, line))
                    check_stack = False
                return changed_line

            return changed_line

        previous = sys.gettrace()
        try:
            sys.settrace(trace)
            yield
        finally:
            sys.settrace(previous)
            self.items[item.nodeid]["hits"] = sorted(hits)
            if self.consumers:
                self.items[item.nodeid]["consumer_calls"] = [
                    {"consumer_file": path, "call_line": line, "provider_file": target,
                     "provider_function": name, "changed_file": changed, "changed_line": hit}
                    for path, line, target, name, changed, hit in sorted(calls)
                ]
            if starting_state is not None:
                self.items[item.nodeid]["starting_state"] = starting_state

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
            message = str(error.value).replace(str(self.root), ".").replace(str(self.subject_root), "<provider>")
            # Python's default instance repr includes a process-local memory address.
            stable = re.sub(r"(?<= object at )0x[\da-fA-F]+(?=>)", "<address>", message)
            entry["error"] = {
                "phase": report.when, "type": error.typename,
                "message": stable[:400], "message_digest": hashlib.sha256(stable.encode("utf-8", "surrogatepass")).hexdigest(),
                "test_line": test_frames[-1].lineno + 1 if test_frames else None,
            }
            if self.generated and str(error.traceback[-1].path) == self.helper and error.typename == "MarshalTomlMismatch":
                entry["error"]["toml_oracle"] = True


def main():
    request = json.load(sys.stdin)
    output = Path(sys.argv[1])
    root = Path.cwd()
    subject_root = Path(request.get("subject_root", root))
    packages = {request["module"]: subject_root / request["package"]}
    if "consumer_package" in request:
        consumer = root / request["consumer_package"]
        packages[consumer.name.removesuffix(".py")] = consumer
    if request.get("generated"):
        # Pin the independent reader before the target checkout enters sys.path.
        __import__("tomllib")
    sys.path[:0] = [str(p.parent) for p in packages.values()] + [str(root)]
    plugin = Reports(request, subject_root)
    args = ["-c", os.devnull, "--rootdir", str(root), "--confcutdir", str(root),
            "-p", "no:cacheprovider", "-q", "--tb=no", "--", *request["selectors"]]
    status = pytest.main(args, plugins=[plugin])
    for name, package in packages.items():
        origin = package if package.suffix == ".py" else package / "__init__.py"
        imported = getattr(sys.modules.get(name), "__file__", None)
        if not imported or Path(imported).resolve() != origin:
            plugin.errors.append(f"pytest did not import the selected package {name} from its Git snapshot")
    if status not in (0, 1):
        plugin.errors.append(f"pytest exited with status {int(status)}")
    output.write_text(json.dumps({"items": plugin.items, "errors": plugin.errors}))


if __name__ == "__main__":
    main()
