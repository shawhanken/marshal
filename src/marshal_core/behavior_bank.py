"""Portable, data-only records of successful writer calls in a pinned pytest run."""
import hashlib
import json
import math
from pathlib import Path, PurePosixPath
import re
import subprocess

MAX_BINDINGS = 16
MAX_BYTES = 8192
_PATH_TYPES = {"Path", "PurePath", "PurePosixPath", "PureWindowsPath", "PosixPath", "WindowsPath"}


def compact(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def valid_value(value):
    if type(value) is dict:
        return all(type(k) is str and valid_value(v) for k, v in value.items())
    if type(value) is list:
        return all(valid_value(v) for v in value)
    return (value is None or type(value) in (str, bool)
            or type(value) is int and -(2**63) <= value < 2**63
            or type(value) is float and math.isfinite(value))


def _source_path(name):
    if not isinstance(name, str) or not name.endswith(".py"):
        return False
    path = PurePosixPath(name)
    return not path.is_absolute() and ".." not in path.parts and name == str(path)


def _qualified(name):
    return isinstance(name, str) and all(p.isidentifier() for p in name.split("."))


def validate_recipe(r, root, origin):
    if not isinstance(r, dict) or not {"fixture", "slot", "options", "test"} <= r.keys():
        raise ValueError("incomplete call record")
    if not valid_value(r["fixture"]) or len(compact(r["fixture"])) > MAX_BYTES:
        raise ValueError("unsupported recorded fixture")
    if not isinstance(r["test"], str) or not isinstance(r["options"], dict):
        raise ValueError("invalid call provenance or options")
    for k, opt in r["options"].items():
        if not k.isidentifier() or k.startswith("_") or not isinstance(opt, dict):
            raise ValueError("invalid recorded keyword")
        if set(opt) == {"literal"} and type(opt["literal"]) not in (dict, list) and valid_value(opt["literal"]):
            continue
        if set(opt) == {"tuple"} and isinstance(opt["tuple"], list) and all(type(s) is str for s in opt["tuple"]):
            continue
        raise ValueError("unsupported recorded option")
    slot = r["slot"]
    if slot is None:
        return
    if not isinstance(slot, dict) or not isinstance(slot.get("path"), list):
        raise ValueError("invalid typed position")
    value = r["fixture"]
    for p in slot["path"]:
        if type(p) is str and type(value) is dict and p in value:
            value = value[p]
        elif type(p) is int and type(value) is list and 0 <= p < len(value):
            value = value[p]
        else:
            raise ValueError("typed position is outside the recorded fixture")
    if type(value) is not str:
        raise ValueError("typed position must hold text")
    if slot.get("type") in _PATH_TYPES:
        return
    if (slot.get("type") != "str_subclass" or not _source_path(slot.get("file"))
            or not _qualified(slot.get("module")) or not _qualified(slot.get("qualname"))):
        raise ValueError("unsupported recorded input type")
    from marshal_core.impact import git

    blob = git(root, "rev-parse", "--verify", f"{origin}:{slot['file']}").decode().strip()
    if slot.get("blob") != blob or git(root, "cat-file", "-t", blob).strip() != b"blob":
        raise ValueError("recorded type does not match its capture revision")


def load_bank(filename, root, base, head, module, writer, reader):
    # The recording plugin uses the schema constants without loading replay dependencies.
    from marshal_core.impact import revision

    path = Path(filename)
    if path.stat().st_size > 1024 * 1024:
        raise ValueError("call bank exceeds 1 MiB")
    raw = path.read_bytes()
    data = json.loads(raw)
    if (not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1
            or data.get("status") != "passed"):
        raise ValueError("expected a completed version 1 pytest call bank")
    if (data.get("module"), data.get("writer"), data.get("reader")) != (module, writer, reader):
        raise ValueError("call bank targets a different module, writer or reader")
    origin = data.get("revision")
    if not isinstance(origin, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", origin) or revision(root, origin) != origin:
        raise ValueError("invalid call bank revision")
    if origin != head and subprocess.run(
        ["git", "-C", root, "merge-base", "--is-ancestor", origin, base], capture_output=True
    ).returncode:
        raise ValueError("capture must be from the comparison head or an ancestor of its base")
    if not isinstance(data.get("bindings"), list) or len(data["bindings"]) > MAX_BINDINGS:
        raise ValueError("invalid number of call bindings")
    for recipe in data["bindings"]:
        validate_recipe(recipe, root, origin)
    return data["bindings"], {"revision": origin, "sha256": hashlib.sha256(raw).hexdigest()}
