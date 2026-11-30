"""Replay six historical reviewer questions using local Git objects and a fresh temporary cache."""
import argparse
import json
from pathlib import Path
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter


LINERA_TRAIT = "8fb32bb8a463a3b19e291426f83833027739f868"
QUESTIONS = [
    ("linera", LINERA_TRAIT, "definition", "CloneableView", [], []),
    ("linera", LINERA_TRAIT, "definition", "ClonableView", [], [("linera-views/src/views/mod.rs", 248)]),
    ("linera", "024925dfbeff5daaecdd2cd733cda2825eff1bb7", "callers", "communicate_with_quorum", [],
     [("linera-core/src/client/mod.rs", n) for n in (1098, 1137, 1505, 1667)]),
    ("hyperswitch", "0231de6ae6795ef7fa85e5ab87b6fe46a4955333", "definition", "GooglePayPredecryptData", [], []),
    ("hyperswitch", "5e0fa17a5e9e977daa4b896e1dfc2de61f526113", "field-users", "AuthenticationInfo",
     ["--path", "crates/hyperswitch_domain_models/src/router_request_types/unified_authentication_service.rs"], []),
    ("linera", "3535ddb83de7dfae5db1732a7f1535031d31380a", "callers", "with_received_log_excluding_first_n", [],
     [("linera-core/src/client/mod.rs", 849), ("linera-core/src/unit_tests/worker_tests.rs", 2272)]),
]


def run(cmd):
    start = perf_counter()
    raw = subprocess.check_output(cmd)
    return json.loads(raw), round((perf_counter() - start) * 1000, 2), len(raw)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--linera", required=True, type=Path, help="linera-protocol checkout containing the pinned PR heads")
    parser.add_argument("--hyperswitch", required=True, type=Path, help="hyperswitch checkout containing the pinned PR heads")
    args = parser.parse_args()
    results = []
    seen = set()
    with TemporaryDirectory() as cache:
        for repo, sha, relation, symbol, extra, expected in QUESTIONS:
            cmd = [sys.executable, "-m", "marshal_core.cli", "impact-query", "--repo-root",
                   getattr(args, repo), "--head", sha, "--cache", Path(cache) / "bench.sqlite3",
                   "--relation", relation, "--symbol", symbol, *extra]
            first, first_ms, size = run(cmd)
            times = []
            for _ in range(5):
                answer, duration, _ = run(cmd)
                if answer != first:
                    raise RuntimeError(f"unstable query results for {symbol}")
                times.append(duration)
            actual = sorted((r["path"], r["line"]) for r in first["results"])
            results.append({"symbol": symbol, "sha": sha, "expected": expected, "found": actual,
                            "locations_match": actual == sorted(expected) and not first["truncated"],
                            "first_snapshot_hit": (repo, sha) in seen, "first_ms": first_ms,
                            "warm_median_ms": median(times), "warm_ms": times, "output_bytes": size})
            seen.add((repo, sha))
    print(json.dumps(results, indent=2))
    return 0 if all(r["locations_match"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
