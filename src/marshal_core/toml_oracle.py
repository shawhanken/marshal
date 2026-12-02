"""Standalone helper placed in a generated pytest snapshot, using the standard TOML reader."""
from copy import deepcopy
import math
import tomllib
from collections.abc import MutableMapping, MutableSequence

import pytest


class MarshalTomlMismatch(AssertionError):
    """An accepted edit serialized to incorrect TOML."""


def _equal(a, b):
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_equal(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, float) and math.isnan(a):
        return math.isnan(b)
    return a == b


def _read(text, fragment):
    return tomllib.loads("v = " + text)["v"] if fragment else tomllib.loads(text)


def check(root, path, operation, comment, finish):
    if not isinstance(root, (MutableMapping, MutableSequence)) or not callable(getattr(root, "as_string", None)):
        pytest.skip("seed receiver has no supported TOML renderer")
    initial = root.as_string()
    if not isinstance(initial, str) or len(initial) > 16384:
        pytest.skip("seed render is outside the text budget")
    for fragment in (True, False):
        try:
            expected = _read(initial, fragment)
        except (ValueError, KeyError):
            continue
        if ((isinstance(root, MutableMapping) and type(expected) is dict)
                or (isinstance(root, MutableSequence) and type(expected) is list)):
            break
    else:
        pytest.skip("standard TOML reader could not establish a container before the edit")
    target, model = root, expected
    for key in path:
        target, model = target[key], model[key]
    if not ((isinstance(target, MutableMapping) and type(model) is dict)
            or (isinstance(target, MutableSequence) and type(model) is list)):
        pytest.skip("selected receiver is not a TOML table or array")
    _apply_and_check(root, target, expected, model, fragment, operation, comment, finish)


def _apply_and_check(root, target, expected, model, fragment, operation, comment, finish):
    # Replay starts its changed-line trace here, after establishing the independent precondition.
    if operation == "comment_only":
        target.add_line(comment=comment)
    elif operation != "control":
        if not model:
            pytest.skip("this operation needs a nonempty container")
        sequence = isinstance(model, list)
        middle = len(model) // 2 if sequence else list(model)[len(model) // 2]
        first = 0 if sequence else next(iter(model))
        if operation == "delete":
            del target[middle]
            del model[middle]
        elif operation == "slice_delete":
            if not sequence:
                pytest.skip("slice deletion needs an array")
            del target[middle:middle + 1]
            del model[middle:middle + 1]
        elif operation == "replace":
            target[middle] = deepcopy(model[first])
            model[middle] = deepcopy(model[first])
        elif operation == "insert":
            if sequence:
                target.insert(middle, deepcopy(model[first]))
                model.insert(middle, deepcopy(model[first]))
            else:
                key = "marshal_sibling"
                if key in model:
                    pytest.skip("the example key is already present")
                target[key] = deepcopy(model[first])
                model[key] = deepcopy(model[first])
        else:
            raise ValueError(f"unknown TOML edit {operation}")
    if finish is not None:
        target.add_line(**finish)
    rendered = root.as_string()
    if not isinstance(rendered, str) or len(rendered) > 32768:
        pytest.skip("result exceeds the render budget")
    try:
        actual = _read(rendered, fragment)
    except (tomllib.TOMLDecodeError, KeyError) as exc:
        raise MarshalTomlMismatch(f"{operation}: invalid round trip ({exc}); output={rendered[:240]!r}") from exc
    if not _equal(actual, expected):
        raise MarshalTomlMismatch(f"{operation}: expected {str(expected)[:180]}, read {str(actual)[:180]}")
