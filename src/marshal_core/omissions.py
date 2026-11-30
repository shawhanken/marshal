"""Find unchanged peers of a patch from prior co-edits and surviving pre-change code."""
from collections import Counter, defaultdict, deque
from contextlib import closing
from dataclasses import dataclass
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import subprocess

from marshal_core.impact import _changed, _files, _objects, _prefix, _repo_root, git, revision


_LANGUAGES = [
    ("py",), ("rs",), ("go",), ("js", "jsx", "ts", "tsx"), ("java",), ("kt",),
    ("c", "h", "cpp", "hpp"), ("cs",), ("rb",), ("swift",), ("sol",),
]
_LANG = {"." + ext: group for group in _LANGUAGES for ext in group}
_EXCLUDED = {"tests", "test", "fixtures", "vendor", "node_modules", "target", "__tests__", "generated"}
_MAX_TRANSACTION = 40
_MAX_SOURCES = 48
_MAX_EDITS = 32
_MAX_PEERS = 96
_HUNK = re.compile(rb"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.M)


def _source(path):
    p = PurePosixPath(path)
    return (p.suffix in _LANG and not _EXCLUDED.intersection(s.lower() for s in p.parts)
            and p.stem not in {"test", "tests"}
            and not re.search(r"(^test_|_tests?$|\.(test|spec)$|Test$)", p.stem))


def _transactions(root, base, depth, cache):
    records = git(root, "rev-list", "--first-parent", "--parents", f"--max-count={depth}", base, "--")
    path = Path(cache).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    hits = 0
    transactions = []
    with closing(sqlite3.connect(path, timeout=60)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS omission_changes_v1 "
                   "(sha TEXT, parent TEXT, paths TEXT NOT NULL, PRIMARY KEY(sha,parent))")
        for line in records.decode("ascii").splitlines():
            ids = line.split()
            if len(ids) < 2:
                continue  # Root or shallow boundary has no comparable first parent.
            sha, parent = ids[:2]
            cached = db.execute("SELECT paths FROM omission_changes_v1 WHERE sha=? AND parent=?",
                                (sha, parent)).fetchone()
            if cached:
                paths = json.loads(cached[0])
                hits += 1
            else:
                paths = _changed(root, parent, sha)
                paths = paths if len(paths) <= _MAX_TRANSACTION else None
                db.execute("INSERT OR IGNORE INTO omission_changes_v1 VALUES (?,?,?)",
                           (sha, parent, json.dumps(paths)))
            transactions.append((sha, paths))
    return transactions, hits


def _history(transactions, sources, peers):
    counts, pairs = Counter(), Counter()
    examples = defaultdict(list)
    eligible = 0
    for sha, paths in transactions:
        if paths is None:
            continue
        eligible += 1
        counts.update(paths)
        for source in sources.intersection(paths):
            for peer in peers.intersection(paths):
                key = (source, peer)
                pairs[key] += 1
                if len(examples[key]) < 2:
                    examples[key].append(sha)
    result = {}
    for key, together in pairs.items():
        src, peer = key
        confidence = together / counts[src]
        lift = confidence * eligible / counts[peer]
        if together >= 3 and confidence >= 0.4 and lift >= 1.5:
            result[key] = {"together": together, "source_changes": counts[src],
                           "peer_changes": counts[peer], "eligible_commits": eligible,
                           "examples": examples[key]}
    return result, counts


def _texts(root, ids):
    ids = sorted(set(ids))
    if not ids:
        return {}
    sizes = git(root, "cat-file", "--batch-check=%(objectname) %(objectsize)",
                data=("\n".join(ids) + "\n").encode())
    small = [oid for oid, size in (line.split() for line in sizes.decode().splitlines())
             if int(size) <= 1024 * 1024]
    result = {}
    for oid, raw in _objects(root, small):
        if b"\0" not in raw:
            try:
                result[oid] = [s.strip() for s in raw.decode("utf-8").split("\n")]
            except UnicodeDecodeError:
                pass
    return result


def _code(lines):
    return tuple(s for s in lines if s and not s.startswith(("//", "/*", "* ", "# ", "///")))


def _anchor_weight(line):
    if not _code([line]) or line.startswith(("use ", "import ", "from ", "#include", "#[")):
        return 0
    words = set(re.findall(r"[A-Za-z_]\w*", line))
    if len(line) < 16 or len(line) > 240 or len(words) < 2 or not any(len(w) >= 4 for w in words):
        return 0
    return len(words) * 4 + min(len(line), 100) // 8


@dataclass(frozen=True)
class Edit:
    path: str
    line: int
    before: tuple
    after: tuple
    left: str
    right: str
    anchor: str


def _edits(root, base, head, source, old, new):
    diff = git(root, "diff", "--unified=0", "--no-ext-diff", "--no-textconv", "--no-renames",
               "--no-color", base, head, "--", ":(literal)" + source)
    result = []
    for a, an, b, bn in _HUNK.findall(diff):
        n, m = int(an or 1), int(bn or 1)
        if max(n, m) > 8:
            continue
        i, j = int(a) - bool(n), int(b) - bool(m)
        before, after = tuple(old[i:i+n]), tuple(new[j:j+m])
        if _code(before) == _code(after) or any(len(s) > 300 for s in (*before, *after)):
            continue
        # Insertions need an identifiable seam, otherwise every file is a match.
        if n == 0:
            if i == 0 or i >= len(old) or not old[i-1] or not old[i]:
                continue
            before = (old[i-1], old[i])
            after = (before[0], *after, before[1])
            i -= 1
        anchor = max(before, key=_anchor_weight)
        if not _anchor_weight(anchor):
            continue
        result.append(Edit(source, i + 1, before, after, old[i-1] if i else "",
                           old[i+len(before)] if i+len(before) < len(old) else "", anchor))
    return sorted(result, key=lambda e: (-_anchor_weight(e.anchor), e.line))


def _matching_files(root, head, edits, scope):
    if not edits:
        return set()
    needles = "\n".join(sorted({e.anchor for e in edits})) + "\n"
    specs = [":(literal)" + scope] if scope else []
    proc = subprocess.run(["git", "-C", root, "grep", "--threads=2", "-F", "-I", "-l", "-z",
                           "--no-textconv", "-f", "-", head, "--", *specs],
                          input=needles.encode(), capture_output=True)
    if proc.returncode not in (0, 1):
        raise ValueError(proc.stderr.decode(errors="replace").strip())
    prefix = head.encode() + b":"
    return {os.fsdecode(p[len(prefix):]) for p in proc.stdout.split(b"\0") if p.startswith(prefix)}


def _edit_matches(lines, edits):
    positions = defaultdict(list)
    for i, line in enumerate(lines):
        positions[line].append(i)
    for edit in edits:
        offset = edit.before.index(edit.anchor)
        best = None
        for pos in positions[edit.anchor]:
            lo = pos - offset
            hi = lo + len(edit.before)
            if lo < 0 or tuple(lines[lo:hi]) != edit.before:
                continue
            # An insertion or wrapper can retain the entire old expression.
            # Suppress this site if the complete replacement already covers it.
            if edit.after and any(
                tuple(lines[start:start+len(edit.after)]) == edit.after
                for start in range(max(0, hi-len(edit.after)), lo+1)
            ):
                continue
            context = int(bool(_anchor_weight(edit.left) and lo and lines[lo-1] == edit.left))
            context += int(bool(_anchor_weight(edit.right) and hi < len(lines) and lines[hi] == edit.right))
            if best is None or context > best[1]:
                best = (lo + 1, context)
        if best is not None:
            yield edit, *best


def _excerpt(lines):
    excerpt, remaining = [], 420
    for line in lines:
        if len(line) + 1 > remaining:
            break
        excerpt.append(line)
        remaining -= len(line) + 1
    return excerpt


def _history_weight(history):
    if not history:
        return 0
    return history["together"] / (history["source_changes"] + 2)


def _rank(history, evidence, signal, limit):
    keys = set()
    if signal != "edit":
        keys.update(history)
    if signal != "history":
        keys.update(evidence)
    rows = []
    for key in keys:
        h = history.get(key) if signal != "edit" else None
        e = evidence.get(key) if signal != "history" else None
        src, peer = key
        weight = (bool(e), bool(h and e), e["context_lines"] if e else 0,
                  _history_weight(h), e["specificity"] if e else 0, h["together"] if h else 0)
        rows.append((tuple(-w for w in weight), peer, src, h, e))
    selected = {}
    for _, peer, src, h, e in sorted(rows, key=lambda r: r[:3]):
        if peer not in selected:
            selected[peer] = {"path": peer, "source": src, "history": h, "edit": e}
            if len(selected) == limit:
                break
    return list(selected.values())


def analyze_omissions(root, base, head, scope, cache, depth, signal):
    changed = set(_changed(root, base, head))
    scoped = [p for p in changed if not scope or p == scope or p.startswith(scope + "/")]
    sources = {p for p in scoped if _source(p)}
    head_files = _files(root, head, scope)
    peers = {p for p in head_files if _source(p) and p not in changed}
    history, counts, evidence = {}, Counter(), {}
    stats = {"changed_sources": len(sources), "history_commits": 0, "large_commits_skipped": 0,
             "cached_commits": 0, "sources_examined": 0, "eligible_edits": 0, "searched_edits": 0,
             "matching_peer_files": 0, "peer_files_read": 0, "unreadable_source_pairs": 0}
    if sources and signal != "edit":
        transactions, hits = _transactions(root, base, depth, cache)
        history, counts = _history(transactions, sources, peers)
        stats.update(history_commits=len(transactions), cached_commits=hits,
                     large_commits_skipped=sum(paths is None for _, paths in transactions))
    if sources and signal != "history":
        base_files = _files(root, base, scope)
        modified = sorted(p for p in sources if p in head_files and p in base_files)
        paths = modified[:_MAX_SOURCES]
        blobs = _texts(root, (files[p] for files in (base_files, head_files) for p in paths))
        groups = deque()
        for p in paths:
            if base_files[p] not in blobs or head_files[p] not in blobs:
                stats["unreadable_source_pairs"] += 1
                continue
            edits = _edits(root, base, head, p, blobs[base_files[p]], blobs[head_files[p]])
            if edits:
                groups.append(deque(edits))
        stats.update(sources_examined=len(paths), modified_sources=len(modified),
                     eligible_edits=sum(map(len, groups)))
        selected = []
        while groups and len(selected) < _MAX_EDITS:
            group = groups.popleft()
            selected.append(group.popleft())
            if group:
                groups.append(group)
        matching = peers & _matching_files(root, head, selected, scope)
        # Keep the edit search independent of history for a comparable baseline.
        candidates = sorted(matching)[:_MAX_PEERS]
        peer_blobs = _texts(root, (head_files[p] for p in candidates))
        specificity = defaultdict(set)
        matches = []
        for peer in candidates:
            if head_files[peer] not in peer_blobs:
                continue
            group = (e for e in selected if _LANG[PurePosixPath(e.path).suffix] == _LANG[PurePosixPath(peer).suffix])
            for e, line, context in _edit_matches(peer_blobs[head_files[peer]], group):
                specificity[e].add(peer)
                matches.append((e, peer, line, context))
        for e, peer, line, context in matches:
            fanout = len(specificity[e])
            if fanout > 5 or not context and len(_code(e.before)) == 1 and _anchor_weight(e.anchor) < 20:
                continue
            strength = _anchor_weight(e.anchor) / fanout
            key = (e.path, peer)
            old = evidence.get(key)
            if old is None or (context, strength) > (old["context_lines"], old["specificity"]):
                before, after = _excerpt(e.before), _excerpt(e.after)
                evidence[key] = {"source_base_line": e.line, "peer_head_line": line,
                                 "before": before, "after": after, "before_lines": len(e.before),
                                 "excerpt_truncated": len(before) < len(e.before) or len(after) < len(e.after),
                                 "context_lines": context, "matching_peers_examined": fanout,
                                 "specificity": round(strength, 3)}
        stats.update(searched_edits=len(selected), matching_peer_files=len(matching),
                     peer_files_read=sum(head_files[p] in peer_blobs for p in candidates))
    return history, evidence, counts, peers, stats


def review_omissions(args):
    if not 1 <= args.limit <= 10 or not 1 <= args.history <= 2000:
        raise ValueError("--limit must be in 1..10 and --history in 1..2000")
    root, scope = _repo_root(args.repo_root), _prefix(args.scope)
    base, head = revision(root, args.base), revision(root, args.head)
    history, evidence, _, _, stats = analyze_omissions(
        root, base, head, scope, args.cache, args.history, args.signal)
    return {"base": base, "head": head, "scope": scope, "signal": args.signal, "coverage": stats,
            "candidates": _rank(history, evidence, args.signal, args.limit),
            "interpretation": "These unchanged files are review leads. Compare the two paths' "
                              "contracts before treating a missing edit as a defect."}
