# Marshal

A general-purpose quality-engineering platform. Marshal gathers any project's
quality-engineering content into pluggable Domain Packs, then lands it in a
pre-merge gate through a deterministic CLI, a knowledge core, and executors.
Cowboy is the first Domain Pack bundled in this repository, but it is not the
boundary of the platform itself.

This README is the complete guide — how Marshal works, how to install and use it
locally, and how to deploy it (the brain service, the CI action, the reviewer
skill, and the plan-gate MCP server).

## Contents

- [How it works](#how-it-works)
- [Prerequisites](#prerequisites)
- [Install](#install)
- [Command-line usage](#command-line-usage)
- [Concept registry & plan gate](#concept-registry--plan-gate)
- [Deployment](#deployment)
  - [1. The brain service](#1-the-brain-service)
  - [2. The GitHub Action (managed repos)](#2-the-github-action-managed-repos)
  - [3. Reviewer skills (Claude Code + Codex CLI)](#3-reviewer-skills-claude-code--codex-cli)
  - [4. The plan-gate MCP server](#4-the-plan-gate-mcp-server)
  - [5. The dashboard](#5-the-dashboard-review-queue--health--worker)
- [Configuration](#configuration)
- [Repository layout](#repository-layout)
- [Development](#development)

## How it works

- **Risk classification**: judge a change's risk from its repo, diff paths,
  labels, and the full workflow text.
- **Invariant gate**: select, from the Domain Pack, the checks this change must run.
- **Adversarial AI review**: aggregate multi-perspective findings and adjudicate
  them by quorum and skeptic votes.
- **Escape ratchet**: any bug that slips through must be registered as an escape,
  and closing it must produce a permanent check.
- **Knowledge core**: record invariants, escapes, gate runs, audits, and metrics
  in SQLite.
- **Concept registry & plan gate**: model a domain as a tree of weighted,
  code-anchored concepts, and turn a plan into a deterministic, un-gameable
  concept-cost picture before the work starts.

The platform is domain-agnostic; everything project-specific lives in a Domain
Pack. The bundled `marshal_pack_cowboy` provides the rules, invariants, spec
resolution, and concept registry for the Cowboy L1 codebase.

## Prerequisites

- **Python ≥ 3.11**
- **git** (diffs and refs drive classification)
- Optional: **`zizmor`** for `ci-scan` (GitHub Actions security audit) — installed
  via the `ci` extra
- Optional: the **`mcp`** SDK for the plan-gate MCP server — installed via the
  `mcp` extra

## Install

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev,ci]"
pytest -q
```

The optional-dependency extras:

| Extra | Pulls in | Needed for |
|---|---|---|
| `dev` | `pytest`, `pytest-asyncio`, `ruff` | running the test suite and linting |
| `ci` | `zizmor` | the `ci-scan` command (GitHub Actions audit) |
| `mcp` | `mcp` (official SDK) | the plan-gate MCP server |

The core dependencies (`fastapi`, `uvicorn`, `pydantic`, `sqlalchemy`, `httpx`,
`pyyaml`) install with the base package and are what the brain service needs.

## Command-line usage

Every command runs through a thin CLI, with JSON in and JSON out:

```bash
python -m marshal_core.cli <command> [options]
```

| Command | Purpose |
|---|---|
| `classify --repo node --paths ...` | Risk-classify a change, emitting `high` / `mid` / `low` and review dimensions |
| `ci-scan --paths .github/workflows/ci.yml` | Audit GitHub Actions workflows with `zizmor`; degrades to an `escalate` signal when the tool is missing |
| `invariants --repo node --paths ...` | List the invariants that apply to this change, with their runnable commands |
| `review-quorum --findings-json ... [--include-members]` | Aggregate findings across review perspectives. To trace each original finding through aggregation and verification, request `member_keys`. Its entries correspond to the findings in input order. |
| `review-claims --findings-json ... --groups-json ...` | Experimental replay of one vote per failure mechanism. Supply atomic findings with unique string `id` and `claim`, plus a partition such as `[["f2","f1"],["f3"]]`. Put equivalent triggers, failed operations and consequences in the same group. The first ID supplies the wording and ballot key. Reviewers vote once on each `verify` claim with `review-verify`; keep `advisory` claims visible separately. Any member previously routed to verification keeps the representative on the ballot. |
| `review-tiebreak --keys-json ... --ballots-json ...` | Regular three-seat verification. Send every claim to `reachability` and `stale-basis` independently. Pass the ordered keys and both named ballots. Send only the returned `disputed_keys` to `intended-design`. |
| `review-verify --panel-json ...` | Supply `{"claims":[{"key":"f1","severity":"mid"}],"ballots":{"reachability":[{"key":"f1","refuted":true}],"stale-basis":[{"key":"f1","refuted":false}]}}`. Add the `intended-design` ballot for disputed keys when available. A split without its third vote remains `unverified` and escalates the verdict. Use `--run-id` and optional `--findings-json` to record actual votes and reasons. |
| `review-verify --votes-json ...` | Adjudicate per-finding vote lists for a fully dispatched panel, with the same optional trace arguments. |
| `review-run-open --change-ref ... --host ... --model ...` | Open a review-trace run: record who (host/model/skill git rev) reviewed what; returns the `run_id` to pass to `review-verify` |
| `review-run-close --run-id ... --status complete\|degraded --evidence-json ...` | Close a trace with a reproducible evidence manifest. A complete run requires resolved steps, lenses, commands and external scans, along with a decision on every finding sent to verification. |
| `review-run-show --run-id ...` | Read back the run provenance, evidence manifest, and finding-level adjudication chain |
| `finding-verdict --finding-id ... --verdict accepted\|rejected\|modified` | Record the human's final verdict on a traced finding — the ground-truth label |
| `spec-source --ref CIP-3` | Resolve a spec reference to its location in the domain source |
| `spec-requirements --ref CIP-3 --spec-root <repo>` | Extract RFC2119 requirements from the spec text |
| `conformance [--spec-root <repo>]` | Emit the spec-to-invariant coverage matrix; with a spec root, report CIP coverage and gaps |
| `reconcile-invariants [--apply] [--verify]` | Reconcile the demand-driven DB registry against the full pack catalog: report (and, with `--apply`, seed) the invariants no PR has exercised yet, plus per-repo coverage gaps. `--verify` runs each anchor test first and seeds only the green ones. Dry-run by default |
| `ratchet-open --escape-id ... --desc ...` | Register a quality escape |
| `ratchet-close --escape-id ... --spawned-check ... --inv-json ...` | Close an escape and register its permanent check |
| `gate-record --change-ref ... --verdict pass` | Persist a gate result |
| `metrics` | Summarize the quality metrics in the knowledge core |
| `worktree-diff [--repo-root ...] [--base ...]` | Collect one local diff including committed, staged, unstaged, and untracked content; auto-detect the remote default branch or require `--base` rather than silently omit commits |
| `setup [--host claude|codex]` | Install all reviewer skills for Claude Code and/or Codex, then run health checks |
| `concept-tree --concepts-dir ...` | Render the Domain Pack's concept hierarchy (importance, code-anchored vs spec-only) as a tree |
| `concept-list --concepts-dir ...` | List concepts with their metadata (importance, parent, anchors, spec refs) |
| `plan-cost --concepts-dir ... --touches ...` | Compute a neutral, deterministic concept-budget for a plan — weighted cost, blast radius, highest tier touched; never recommends do/don't |
| `onboard-estimate --repo ...` | Dry-run cost gate before onboarding a repo's HEAD into a concept registry |
| `onboard-detect --repo ...` | Deterministically detect concept signals from a repo's structure |
| `onboard-report --concepts-dir ...` | Produce the onboarding snapshot (concept pages + tech-debt) for human acceptance |

Examples:

```bash
python -m marshal_core.cli classify \
  --repo node \
  --paths execution/src/execution/transaction.rs

python -m marshal_core.cli invariants \
  --repo wallet \
  --paths src/lib/cbor.js

python -m marshal_core.cli ratchet-open \
  --escape-id esc-001 \
  --desc "encoding roundtrip missed malformed CBOR" \
  --root-cause determinism-gap
```

### Rust impact index (CBFS pilot)

Warm a local baseline after updating the checkout's refs. The index reads committed
Git blobs, including manifests, without checking out or building the target code.

```sh
python -m marshal_core.cli impact-index --repo-root /path/to/core --scope cbfs --head HEAD
python -m marshal_core.cli impact --repo-root /path/to/core --scope cbfs --repo cbfs \
  --base "$MERGE_BASE_SHA" --head "$PR_HEAD_SHA" --focus erasure --limit 12
```

For interactive review, query a specific symbol at the side of the diff you are
investigating. For example, `impact-query --repo-root /path/to/core --scope cbfs
--head "$PR_HEAD_SHA" --relation callers --symbol encode` returns candidate call
sites and line excerpts. Use `--path` to disambiguate definitions. The relations
are `definition`, `callers`, `callees`, `tests` (direct calls from indexed tests),
`field-users` (pass the producer function to find field reads of its bound return value) and `member` (add
`--member FIELD` to inspect matching fields and variants in a struct or enum).
The response reports the number of matching definitions and whether the result
limit was reached. Trait declarations are indexed. Call sites can follow declared
library modules, grouped or renamed imports, and local Cargo path dependencies.
For a chain like `T::new().finish()`, the index checks that the inherent factory
returns `Self` and finds the inherent method on the same type in that file. Look
up general receiver dispatch, re-exports and macro-generated calls in source.

To inspect state at a write, query the containing function and focus on the actual
operation or variable from the diff. For example:

```sh
python -m marshal_core.cli impact-query --repo-root /path/to/core --scope cowchat-server \
  --head "$PR_HEAD_SHA" --relation state-flow --symbol checkpoint_later --member checkpoint
```

Each candidate shows a call or assignment, the lexical bindings of its inputs,
nearby suspension points or guards, and source locations. For an input derived
from a direct `self` field, the query can also show other methods assigning that
field in inherent implementations in the same file. Resolved direct calls can
link to a callee or return a caller site. Check the cited source for ownership
changes, branch feasibility, later assignments and failure paths. An empty or
truncated result may need a text search. Function evidence is built on first
query and cached by Git blob, qualified symbol, line and analyzer version.

An experimental checker uses the same index to explore two concurrent Rust
writers. Give it the diff endpoints. It follows a changed write expression or a
direct call in a changed function, including calls across declared binary modules.

```sh
python -m marshal_core.cli protocol-check --repo-root /path/to/core --scope cowchat-server \
  --base "$MERGE_BASE_SHA" --head "$PR_HEAD_SHA"
```

The first rule looks for a function with two separate saves on distinct
`Path` or `PathBuf` parameters and another function in the same file and
module that reads both parameter names. It enumerates all six orders in
which two writers can complete these saves. The JSON includes the write and
read locations, changed caller, final values and an interleaving for each
mixed outcome. `observed` records whether this source pattern occurs on the
base, the head or both. Renaming paths, symbols or parameters can change that
classification. Check the persistence operations, shared locks, retry logic
and recovery contract before promoting a hypothesis to a finding.
Branch-dependent writes, aliases and reads through wrappers can escape this
rule. The command runs locally without model calls and is opt-in.

For a standalone CBFS checkout use `--scope .`. Set the exact merge base for a PR.
`--focus` restricts the changed files that seed a query. The index still searches
for callers elsewhere in the component. A new revision reuses parsed Rust blobs
by object ID and relinks the component. Focused queries use SQLite indexes on the
symbol name and incoming or outgoing endpoint. The full graph is stored for diff traversal.
An existing scheduled job can call `impact-index` on the updated integration ref;
`--rebuild` re-extracts that revision from Git. The SQLite cache defaults to
`$XDG_CACHE_HOME/marshal/rust-impact.sqlite3` (under `~/.cache` by default).
Use `--cache PATH` to isolate a benchmark or disposable cache.

To replay the six AACR-Bench navigation questions, run
`python scripts/bench_rust_navigation.py --linera /path/to/linera-protocol --hyperswitch /path/to/hyperswitch`
in the Marshal environment with both checkouts containing the pinned PR heads.
The script checks the exact source locations and measures five warm CLI queries per question.

For a blinded PR experiment, `python scripts/bench_review_evidence.py TRIAL ARM CASE brief`
prints the reviewer's instructions. Supply a local `TRIAL/manifest.json` with one entry per
case (`repo`, `scope`, pinned `base` and `head`, `diff_sha256` and `parts` as described in the
script). Each arm gets the same diff and a budget of six source lookups. The experiment can
vary the question prompt and graph access independently, or require a first graph query.
The per-case JSONL records each returned excerpt, any immediate change of judgment, and
the lookup IDs cited by the frozen findings.

Read each path from its named seed, following the listed edges in either direction.
Each edge includes the source line and an excerpt at that side's SHA.
`call` links a spelled call to a candidate function, `construct` links a struct
literal to its declaration, and `field` links the reader of a local result field
to the function that produced the binding. The last relation is a syntactic
approximation. Resolve important paths against the cited source. Changed symbol
counts, unmapped ranges, unresolved references, parse errors and budget limits
indicate where manual closure building is still needed. Review build features,
macro expansion and dependencies outside the indexed component separately.
Stored snapshots accumulate with the revisions indexed. The cache is disposable.

The current domain pack adds applicable contracts, invariant IDs and candidate test
locations on each revision. Use `--code-only` to omit current pack knowledge during
historical replay. The index supplies review context; gate verdicts still require
the normal checks.

### Recovery properties

An audited repository can keep restart properties in `.marshal/recovery.toml`.
Marshal runs the same property and driver against both revisions. Its own property
checks that a partially written batch of review findings recovers atomically and
that retrying leaves exactly one copy of each finding.

```sh
python -m marshal_core.cli recovery-check --repo-root . \
  --base "$MERGE_BASE_SHA" --head "$PR_HEAD_SHA" --driver .marshal/review_findings.py
```

The default contract comes from the base commit. To try a newly added contract or
replay older code, set `--contract-ref` to the commit containing the property.
Both sides then use that revision's assertions. The JSON identifies the contract
SHA and any change to its path. Each `[[property]]` declares an `id`, expected
scalar observations, and literal paths or directory prefixes to watch. For Rust,
an optional `rust_entry = {scope="crate", path="crate/src/lib.rs", symbol="resume"}`
also triggers on edited functions reached through indexed callers or callees.
The evidence includes the call chain. An ambiguous or missing entry triggers a
component-level check on Rust changes. Include watch paths for dependencies the
syntax index cannot resolve.

Supply a trusted local driver explicitly and run tests of PR code on a disposable
worker. Python drivers use Marshal's interpreter. The driver receives
`MARSHAL_REPO_ROOT`, `MARSHAL_REVISION`, `MARSHAL_PROPERTY` and `MARSHAL_BUILD`.

- `prepare` reads the indicated Git revision and builds the probe in `MARSHAL_BUILD`.
- `exercise 0` runs the uninterrupted workload in a fresh directory, printing one
  JSON string per observed checkpoint. `exercise N` repeats the workload and exits
  immediately with code 86 after printing checkpoint N. Repeated names are allowed.
- `recover` starts in a fresh process in that trial's directory, reopens the
  durable state, performs any retry required by the property and prints its JSON
  observations. The SQLite example uses real commit and insert events.

Marshal validates the uninterrupted control, checks each replayed prefix, and
reports the shortest observed failing prefix. A field already broken by the
uninterrupted retry appears in `control_mismatches`. The same trials still
check fields whose controls passed, and the witness names the failed assertions.
`satisfied_at_tested_cuts` covers only the instrumented process-exit boundaries.
Properties with unmet controls and no crash-specific witness, unsupported
revisions and over-budget traces report `inconclusive`. Read each property's
`comparison` and side results when consuming the JSON. A successful CLI exit
indicates that a report was produced. See the [contract](.marshal/recovery.toml)
and [driver](.marshal/review_findings.py).

To reproduce the CBFS parameter-validation case, use a checkout containing its
original history. Run the second command with `--scope . --focus erasure --code-only`,
head `36917c6cd3fae3142aab1ace37f4d0ff1f512adf` and base
`4b825dc642cb6eb9a060e54bf8d69288fbee4904` (the empty Git tree for this
root commit). The returned paths include the calls from both `encode` and
`decode` into the parameter validator. Compare the original source evidence to
the later fix `92c9f8b19f43b2c76a7af9e03fba50f7e7ceefab` after retrieval.

### Looking for a missing companion edit

`review-omissions` suggests unchanged source files to inspect. It skips
conventional test and fixture paths. It uses a PR's base and head and reads
committed Git objects without building the target.

```sh
python -m marshal_core.cli review-omissions --repo-root /path/to/repo \
  --base "$MERGE_BASE_SHA" --head "$PR_HEAD_SHA" --limit 3
```

The `history` evidence names a changed file, how often the two paths previously
changed together, and example commits. The default window ends at the base and
covers 300 first-parent commits. It skips transactions with over 40 changed
paths. Co-edits need at least three supporting commits, a conditional frequency
of 40% and 1.5 times the peer's baseline frequency. Commit path lists are cached
by commit and parent, so later PRs can reuse history.

The `edit` evidence shows a small patch at the source and the head line where
another file still has the pre-change code. Matching ignores surrounding
whitespace on each line. Added lines need a matching pair of adjacent old
lines. The combined ranking gives matching code priority and uses co-edit
history to order the leads. Compare the responsibilities of both sites before
using a candidate as a finding. Differences in semantics, intentionally
independent implementations and test code embedded in production files can all
produce misleading matches.

Use `--signal history` or `--signal edit` to run either technique alone, and
`--scope` to restrict both seeds and candidates. For text matching the command
examines up to 48 modified regular files, 32 edits and 96 candidate files, with
a 1 MiB size limit per blob. The `coverage` counts and excerpt truncation flags
help interpret an empty or incomplete result. New and deleted files can seed
historical queries; text comparisons require a file on both sides.

### Replaying a behavior learned from another repository

`behavior-replay` checks whether a Python writer preserves named inputs through
an independent standard-library reader. A suite carries JSON mappings, case IDs,
and a reader (`toml` or `json`). The [TOML writer suite](.marshal/toml-writer.json)
includes the original fix for two cases. Other entries explore related inputs.
Use this command on trusted revisions. The subprocess executes the selected
Python sources and any explicit local adapter with the current user's permissions.

```sh
python -m marshal_core.cli behavior-replay --repo-root /path/to/toml \
  --base "$BASE_SHA" --head "$HEAD_SHA" --package toml \
  --suite .marshal/toml-writer.json
```

Each side gets a temporary copy of the selected Git package's Python files and
a fresh interpreter with the standard library. The default entry point is
`dumps(mapping)`. Use `--factory document` when the writer requires its own
mapping type, or supply a trusted `--adapter` file whose `bind(module)` returns
a function from a case mapping to serialized text. Resolve optional entry
points in `bind` so the output can distinguish an unavailable API from a failing
case. Use `--base-package` when a PR moves a package.

Replay runs when the PR touches the bound package. The result distinguishes
new, fixed and pre-existing failures, records executed changed lines and their
call chains, and reports import or binding failures separately. Coverage lists
changed function definitions in which the probe never observed a changed line.
It covers calls made while constructing and serializing the input. A bound package
with external runtime dependencies can yield an inconclusive result. The
evidence covers the specified public entry point, interpreter and inputs.

Add `--learn-bindings` to try public writer calls found in changed Python
tests when the default run misses a changed function. Marshal reads the test
AST from the pinned head. It recognizes equality assertions with simple
fixtures, literal options, exported zero-argument constructors, and a single
pathlib value nested in a fixture. It records the test file, line, arguments
and fixture shape. It executes the bound writer in the existing trusted
revision worker. Test modules are only parsed.

Each binding must first round-trip its original example on the revision being
tested. Marshal then reuses the suite's mappings, or substitutes its string
values at the typed fixture position. The output retains the default result,
the newly reached changed functions and the before/after comparisons. A
failure on a head-only API is marked `head_failure_uncompared`. Marshal retries
the first prioritized failure that reached an uncovered function in a fresh
head process and reports whether it reproduced. A round-trip mismatch still
needs checking against the option's intended semantics.

Discovery examines up to 32 changed test files of at most 256 KiB each and
tries up to four bindings, with up to 64 distinct strings per typed position.
Decorated tests, dynamic setup and unsupported expressions can leave gaps.
Use the explicit `--adapter` for custom binding logic.

#### Reusing calls from an existing pytest job

In a trusted checkout with Marshal available in the test interpreter, add the
recorder to the existing pytest invocation. Keep the JSON output as a CI
artifact. The package path is relative to the repository root.

```sh
python -m pytest -p marshal_core.behavior_record \
  --marshal-package src/mywriter --marshal-writer dumps --marshal-reader toml \
  --marshal-call-bank "$ARTIFACT_DIR/writer-calls.json" tests/test_write.py

python -m marshal_core.cli behavior-replay --repo-root /path/to/repo \
  --base "$BASE_SHA" --head "$HEAD_SHA" --package src/mywriter \
  --suite .marshal/toml-writer.json --call-bank "$ARTIFACT_DIR/writer-calls.json"
```

The recorder observes calls through the selected public export on the main
pytest thread. It saves small test inputs, literal keyword options, and string
tuple options when the independent reader recovers the input and all three
pytest phases pass. A bank holds up to 16 examples. It can preserve one pathlib
value or importable `str` subclass in an input, including at the root. It
records the defining Git blob for a custom class. Replay loads that helper
only when its file matches on the compared side. Dependencies still need to be
available in the isolated interpreter. Treat the artifact as test data and
use trusted sources, including the recorded type's defining module.

Capture uses a single-process pytest session, committed package sources, and
tests whose source matches the capture commit. The plugin only needs pytest,
the Python standard library and the Marshal source on its import path.
References to a writer bound before the recorder starts can escape observation.
The artifact identifies the module, reader, writer and capture commit. Replay
accepts a successful capture from an ancestor of the base or the exact head.
It runs the original examples and applicable suite variations on both sides,
including when the default suite already reached the changed function. Look at
`recorded_calls.bindings[].control_comparison` for original-example regressions
and `fresh_control_reproduced` for their isolated head recheck.

#### Replaying the original pytest assertion

Use `assertion-replay` when a behavior depends on a sequence of calls or on
an exact expectation such as serialized key order. This opt-in command runs
committed tests and conftests as Python code. Use a trusted checkout and an
interpreter with pytest and the project's test dependencies installed.

```sh
python -m marshal_core.cli assertion-replay --repo-root /path/to/repo \
  --base "$BASE_SHA" --head "$HEAD_SHA" --package src/mywriter --tests tests
```

Marshal selects changed test functions and their counterparts, including
deleted tests. Each test revision keeps its original fixtures, input files,
construction steps and assertions while running against both package revisions.
For a code-only change, supply a known expectation with
`--test tests/test_write.py::test_key_order`. Use repeated `--test-file` to
focus automatic selection. Each distinct pairing starts in a fresh temporary
directory built from regular Git blobs. A directional pass/fail result gets a
second run of both sides. Identical pairings within the same pass share a result.

| Reproduced comparison | Review question |
| --- | --- |
| `prior_contract_changed` | An original test passed on base and failed on head while the pair exercised a changed package line. Does the PR intend to break that expectation? |
| `head_contract_distinguishes` | A head test failed on base and passed on head while the pair exercised a changed line. Does this witness the stated fix or an added capability? |
| `unattributed_difference` | The test changed outcome. Which production path accounts for it? |
| `unstable` or `inconclusive` | Inspect the retry, collection, fixture or dependency conditions before drawing a conclusion. |

The JSON gives both commits, comparison counts, session timings and up to eight
examples. Directional examples carry the pytest node ID, test blob and lines,
the original test excerpt, failure message and observed changed lines. Use
`--details` for every parameter case. Default discovery selects up to four
definitions per test revision. Tests referenced only through shared helper or
fixture changes need an explicit selector. The snapshot stages the selected
package, test directory and ancestor test setup. Project-level pytest options,
auto-loaded third-party plugins, external data and symlinks are
outside this execution model. A test-only or setup failure can therefore need
rechecking in the project's CI environment.

A test suite that reads a fixture submodule can pass
`--fixture-submodule tests/fixtures`. Initialize that submodule locally first.
Replay reads its regular files at the gitlink commit pinned by the test revision.

#### Checking a change against a downstream caller

Given a trusted downstream checkout, replay its existing pytest examples
against both revisions of the provider. Pin the revision deployed by the
caller. Include a successful call and a rejected input when both are part of
the public contract. For example, these Starlette headers tests construct an
HTTPX client:

```sh
python -m marshal_core.cli assertion-replay --repo-root /path/to/httpx \
  --package httpx --base "$BASE_SHA" --head "$HEAD_SHA" \
  --consumer-root /path/to/starlette --consumer-rev 0.36.3 --consumer-package starlette \
  --tests tests --test tests/test_testclient.py::test_testclient_headers_behavior
```

The two checkouts are staged separately. Each pytest process verifies the
imported locations of both packages. For a downstream `prior_contract_changed`
example, look for `reproduced: true` and inspect `consumer_calls`. These
records connect a downstream call site to a provider entry and a changed line
reached on the same stack during the test. The base can supply this path when
the head rejects a call before entering its body. Import-time, worker-thread
and subprocess activity can fall outside this evidence. A repeatable failure
establishes the effect on that caller version. Check its supported versions
and any announced migration before classifying the change.

Use repeated `--test` arguments for explicit test functions and
`--consumer-support` for committed downstream fixtures or example directories
outside the package and test tree. Install both projects' test dependencies in
the replay interpreter.

#### Finding old assertions through baseline CI

Enable the recorder on a passing, single-process pytest job in the baseline
checkout. Save the JSON artifact under the base commit SHA. Marshal can reuse
it across PRs compared with that base.

```sh
python -m pytest -p marshal_core.assertion_record \
  --marshal-graph-package src/mywriter --marshal-graph-tests tests \
  --marshal-test-graph "$ARTIFACT_DIR/test-graph.json" tests

python -m marshal_core.cli assertion-replay --repo-root /path/to/repo \
  --base "$BASE_SHA" --head "$HEAD_SHA" --package src/mywriter --tests tests \
  --test-graph "$ARTIFACT_DIR/test-graph.json" --limit 4
```

The graph links an exact passing pytest item, including its parameter ID, to
the Python functions it executed on the pytest thread during its test body.
Capture uses committed sources, tests and tracked configuration. Fixture
setup, subprocesses, background threads and native code are outside its
coverage. Keep the artifact outside the package and test directories.

Graph replay runs original base tests on both code versions. It matches diff
hunks to enclosing functions, including pure insertions within an existing
function. The selection first covers distinct changed functions, then spreads
remaining slots across different assertions and observed sets of calls. The limit counts
individual pytest items. The output identifies the selected nodes, matched
functions and candidate count. The later line traces show which changed lines
actually ran. New functions with no previous callers in the graph and behavior
that the old assertions never checked can still escape detection.

#### Generating TOML serialization checks from old tests

Add `--generate toml` to the graph replay command for a trusted Python TOML
writer. Marshal takes up to four selected base pytest items, keeps their fixture
and parameter bindings, and copies the straight-line setup before the first
assertion or control-flow statement into temporary tests. It looks for a table
or array with an `as_string()` renderer and a receiver reachable through
literal keys or indexes. It tries deleting, replacing or inserting a member,
and deleting an array slice. If the seed supplies a comment on an `add_line`
call, Marshal also tries a comment-only line, preserving a trailing formatting
call when present. There are at most 20 edited cases and four controls.

The independent reader, Python's `tomllib`, first reads the unmodified state.
Marshal applies the proposed edit to that plain Python value, then checks the
writer's new output against the resulting expectation. An unedited control
must pass on both package revisions. An `introduced_oracle_failure` also
requires identical parsed starting states across the controls and edits, a
passing edited base case, a head mismatch, a changed line executed
during the edit or render in either revision, and a fresh repeat of both
controls and both edited runs. Missing setup, unsupported operations and
baseline failures appear separately from findings. Look under
`generated_checks` for counts and the original pytest node and operation for
each finding. Use `--details` for individual controls and observations.
Formatting differences that preserve the parsed value are outside this oracle.

## Concept registry & plan gate

A Domain Pack can carry a **concept registry**: a tree of concept pages
(markdown with frontmatter — `concept_id`, `parent`, `importance`, `status`,
`depends_on`, `anchors`, `spec_refs`) that models the domain's load-bearing
ideas. Constitutional and high-importance concepts are anchored to real code
symbols, so their cost cannot be gamed. The Cowboy pack ships 32 such concepts
under `src/marshal_pack_cowboy/concepts/`.

**Onboard** a repo's HEAD into a registry with the dry-run → detect → report
flow (`onboard-estimate` / `onboard-detect` / `onboard-report`), then have a
human accept the drafted pages.

**Plan gate** — before implementing a plan, map it to concept `touches` and get
a neutral cost picture:

```bash
python -m marshal_core.cli plan-cost \
  --domain-pack cowboy \
  --concepts-dir src/marshal_pack_cowboy/concepts \
  --repo-root node=/path/to/node \
  --touches '[{"concept_id":"gas","op":"redefine"},
              {"concept_id":"cell-rent","op":"add","importance":"high","est_scope":"large"}]'
```

It returns `grounded_cost` (redefine, computed from the real tree — cannot be
gamed), `hinted_cost` (add, from the caller's scope hints — cross-check them),
`blast_radius` (concepts transitively affected), `impacted_repos`, and
`highest_tier_touched`. The verdict is always `cost-only`; the gate never tells
you whether to do the work.

A self-contained, offline visual browser for the tree lives at
`docs/concept-tree.html` (a node-link diagram colored by importance tier, with
each concept's `depends_on` chain and transitive blast radius). The `docs/`
directory is kept local and is not published to the remote — see
[Repository layout](#repository-layout).

## Deployment

Marshal has four deployable pieces. A minimal setup for a team is: run **one
brain service**, wire the **GitHub Action** into each managed repo, and have
reviewers install the **reviewer skills for their agent host** and register the **MCP server**
locally. Everything runs in shadow-safe mode — it records and reports, it never
blocks a merge directly.

### 1. The brain service

The brain is a FastAPI app (`marshal_core.adapters.api:app`). It exposes:

| Endpoint | Caller | Purpose |
|---|---|---|
| `POST /webhook` | GitHub PR webhook | Normalize a PR event and seed the job |
| `POST /plan` | the CI reporter | Return the invariants + run-commands for a change |
| `POST /results` | the CI reporter | Ingest structured results and return a shadow check-run |

Run it with uvicorn (the core install already includes both):

```bash
pip install -e .
MARSHAL_DB="sqlite:///$(pwd)/marshal.db" \
  uvicorn marshal_core.adapters.api:app --host 0.0.0.0 --port 8000
```

The knowledge-core tables are created automatically on startup. For a durable
store, point `MARSHAL_DB` at any SQLAlchemy URL (e.g.
`postgresql://user:pass@host/marshal`). Additive trace-schema migrations are
applied automatically. Run it behind your usual reverse proxy / process manager.

### Review evidence manifests

Review traces are opened before the multi-lens review and closed afterwards. The
close command records references rather than copying logs, so another reviewer
can reproduce the exact scope and distinguish a completed check from a missing
one:

```bash
run=$(python -m marshal_core.cli review-run-open \
  --change-ref <head-sha> --repo node --mode deep --host codex --model <model> \
  --expected-lenses-json '["correctness"]' \
  --expected-commands-json '["invariants"]' \
  --expected-external-scans-json '["almanax"]' \
  | jq -r .run_id)
python -m marshal_core.cli review-run-close --run-id "$run" --status degraded \
  --evidence-json '{
    "head_sha": "<head-sha>", "base_sha": "<base-sha>", "tree_sha": "<tree-sha>",
    "platform": "linux-x86_64", "worktree": "/tmp/review-worktree",
    "toolchain": "python3.12", "context_ref": "node@<head-sha>",
    "steps": {
      "closure": {"status": "complete"},
      "scout": {"status": "degraded", "reason": "agent stalled"},
      "prove": {"status": "complete"},
      "invariant": {"status": "complete"}
    },
    "lenses": {
      "expected": ["correctness"], "returned": [], "missing": ["correctness"]
    },
    "commands": [
      {"name": "invariants", "status": "not_run", "reason": "agent stalled"}
    ],
    "external_scans": [
      {"name": "almanax", "status": "unavailable", "reason": "quota reached"}
    ]
  }'
```

The manifest should include commit/tree identifiers, closure/scout/prove and
invariant statuses, expected/returned/missing lenses, command/test counts with
log references, and external-scan status. An external scan with
`status=complete` must provide an integer `findings` count. For
`unavailable`/`degraded` scans, omit `findings` (or use null): unavailable is
not the same as zero findings. Use `review-run-show` to compare two reports.
A closed run is terminal: its head SHA must match the run change_ref, and its evidence and findings cannot be overwritten afterwards. Complete manifests must contain exactly closure/scout/prove/invariant stages, a partitioned expected/returned/missing lens set, executable command metadata with a zero exit status, and at least one external-scan record.

Planned event context is persisted in the knowledge core, while the in-memory
cache is only a fast path. `/plan` and `/results` can therefore use different
workers or survive a process restart when they share the same database. Use a
transactional shared database for multi-worker deployments; SQLite remains
best suited to a single brain process.

> ⚠️ **Do not expose the brain to the public internet.** The service currently
> has **no authentication**: `/webhook` does not verify GitHub's
> `X-Hub-Signature-256` webhook signature, and `/plan` / `/results` accept any
> caller. Because the CI reporter executes the commands the brain returns,
> anyone who can reach (or impersonate) the brain can run arbitrary commands on
> your CI runners. Deploy it only on a trusted internal network, reachable
> exclusively by your GitHub webhook forwarder and your own CI, until
> authentication lands.

### 2. The GitHub Action (managed repos)

The repository ships a composite action that lets a managed repo pull its
applicable invariants from the brain in CI and report results back. Add it to
the repo's workflow:

```yaml
jobs:
  marshal:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: shawhanken/marshal@main
        with:
          brain-url: https://marshal.example.com   # your brain service
          repo: node                                # this repo's id in the Domain Pack
```

- `base-ref` is optional; when omitted the action derives the diff base from the
  triggering event (`pull_request`: the PR's base SHA, `push`: the `before` SHA,
  `merge_group`: the queue's base SHA) and fetches it if the checkout is
  shallow. If no base can be determined (e.g. the first push of a new branch),
  the action fails loudly instead of reporting an empty diff.
- The action computes the changed paths with a NUL-safe transport, so filenames containing commas are preserved. It also forwards canonical PR labels to the plan request. GitHub's files API is capped at 3,000 entries; a PR whose complete file list cannot be proven is rejected rather than planned with a partial scope. The action then runs the bundled reporter, which
  `POST`s to `{brain-url}/plan` and `{brain-url}/results`. Plans must declare a
  supported `executor_kind`; unknown or missing kinds are reported as `not_run`
  instead of passing on exit code alone. Each command has a 600-second limit and
  each reporter run has a 3600-second total limit. The reporter uses only
  the Python standard library, so the runner needs **Python 3 and network access
  to `brain-url`** — nothing to install.
- It is shadow-safe: the returned check-run is informational and never blocks.

### 3. Reviewer skills (Claude Code + Codex CLI)

Marshal ships three shared reviewer workflows plus a Codex-native PR sweep:

| Workflow | Claude Code | Codex CLI |
|---|---|---|
| Merge gate / ratchet | `/marshal` | `$marshal` |
| Repository onboarding | `/onboard` | `$onboard` |
| Neutral plan cost | `/plan-cost` | `$plan-cost` |
| Cross-repo PR deep-review sweep | Existing user-managed skill remains unchanged | `$marshal-pr-sweep` |

Install every bundled workflow for each host (three Claude workflows and four
Codex workflows):

```bash
python -m marshal_core.cli setup
```

Run `setup` from a Marshal source checkout installed with the editable-install
command in [Install](#install). The repository intentionally does not publish a
wheel/plugin containing these top-level skill assets.

`setup` links the Claude-specific sources under `.claude/skills/` into
`~/.claude/skills/` and the Codex-specific sources under `.agents/skills/` into
`~/.agents/skills/`. Concurrent setup processes are serialized. Each skill
destination is handled independently: a Codex conflict does not block safe Claude
links (or vice versa), and the command returns non-zero with per-destination
`conflicts` while preserving every safe installation. It also checks that the
Python imports and `zizmor` are available.

Existing symlinks to this checkout are reused. Live links to the same bundled skill
in an older recognizable Marshal checkout are migrated atomically. Real
directories/files, broken links, and links owned by another installation are
reported as conflicts and are never overwritten.

To install only one host:

```bash
python -m marshal_core.cli setup --host claude
python -m marshal_core.cli setup --host codex
```

Claude Code continues to use slash-form skill commands. In Codex, type `$` to
mention a skill explicitly, or use `/skills` to browse the installed skills.
When Codex runs a multi-lens review, it uses Codex subagents when that capability
is available; the Claude workflow remains unchanged.

The Codex-only `$marshal-pr-sweep` discovers open Cowboy PRs whose current head
has not received a Marshal deep review, applies CI/draft/CIP-10 filters, and runs
a bounded sequential batch. Its SHA markers are scoped to the authenticated
GitHub user, so an existing Claude sweep using the same account shares progress
without sharing files or logs. The existing `~/.claude/skills/marshal-pr-sweep`
installation is never read, replaced, or migrated by `setup`.

For an interactive run, invoke `$marshal-pr-sweep`. For cron, use the installed
Codex launcher:

```bash
MAX_PER_RUN=auto ~/.agents/skills/marshal-pr-sweep/scripts/run_sweep.sh
```

The launcher uses `codex exec`, `workspace-write`, explicit network access, and
`approval_policy=never`; it never enables `--yolo`. Its default writable workspace
is the dedicated `~/.local/state/marshal-pr-sweep/workspace/`, not the parent that
may contain sibling repositories. PR content is treated as untrusted data, and
Marshal itself remains read-only reference material. Logs go to
`~/.local/state/marshal-pr-sweep/`. If invariant checkouts require writes blocked
by protected Git metadata, the run degrades safely. Only on an isolated trusted
runner, opt in explicitly with `SANDBOX_MODE=danger-full-access`. Codex App
scheduled tasks can instead use: `Use $marshal-pr-sweep to run one scheduled
sweep cycle.`

### 4. The plan-gate MCP server

The plan gate is also exposed as an MCP tool (`marshal_plan_review`) so any agent
can run it. It is a stdio server — no separate service to host; the MCP client
spawns it on demand. The client and server must be on the same host (the tool
reads `concepts_dir` / `repo_roots` from the local filesystem).

Install the extra, then register the server:

```bash
pip install -e ".[mcp]"
```

**Claude Code** (user scope — works from any directory):

```bash
claude mcp add -s user marshal-plan-gate \
  /path/to/marshal/.venv/bin/python -- -m marshal_core.mcp_server
```

Verify with `claude mcp list` (`marshal-plan-gate … ✔ Connected`).

> A project-root `.mcp.json` also works, but it only loads when Claude Code is
> launched from that directory and needs a first-run approval — `claude mcp add
> -s user` avoids both.

**Codex CLI** (user scope, works from any directory):

```bash
codex mcp add marshal-plan-gate -- \
  /path/to/marshal/.venv/bin/python -m marshal_core.mcp_server
```

Verify with `codex mcp list`; inside the Codex TUI, use `/mcp`. The equivalent
manual entry in `~/.codex/config.toml` is:

```toml
[mcp_servers.marshal-plan-gate]
command = "/path/to/marshal/.venv/bin/python"
args = ["-m", "marshal_core.mcp_server"]
```

Opencode can use the same command and args in its `opencode.json` MCP section.

The calling agent maps a plan to concept `touches`; the tool runs the
deterministic `plan-cost` computation and returns the same neutral cost picture
described above (verdict always `cost-only`).

### 5. The dashboard (review queue + health + worker)

The brain service also serves a self-contained web dashboard at `/`:

- **Review Queue** — open PRs across the bound repos (`$MARSHAL_REPOS`, default
  `cowboyinc/{node,cbfs,cbss,cbqs,cowboy-protocol,gateway,cowboy,runner,store-admin,wallet}`
  + `shawhanken/marshal`), newest-first, each tagged eligible / on-hold (merge
  conflict, CI failing or pending, already-reviewed, CIP-10). "Already-reviewed"
  mirrors the `marshal-pr-sweep` marker (`<!-- marshal-deep sha=… -->`). Eligible
  PRs get **re-review** (mechanical) and **deep review** buttons; filter/group by repo.
- **Health** — gate-output metrics, verdicts-over-time, escape ratchet and
  invariant coverage, with plain-language help. The **Invariants** page carries a
  **Catalog reconcile** card: one click checks (and optionally seeds) the catalog
  invariants the demand-driven DB registry is missing, and lists per-repo coverage
  gaps — the same flow as `reconcile-invariants` / `POST /api/reconcile`.
- **Worker status** — a header pill showing whether a job worker is running
  (`down` / `idle` / `busy · <job> · <elapsed>`) and the queue depth.

It adds these endpoints alongside the brain's (`POST/GET /api/jobs` sit behind an
optional token):

| Endpoint | Purpose |
|---|---|
| `GET /` | the single-page app |
| `GET /api/inbox` | the repo-first open-PR queue (needs `GITHUB_TOKEN`) |
| `GET /api/health` | metrics + escape/invariant breakdowns |
| `GET /api/worker` | worker liveness (down/idle/busy) + queue depth |
| `GET /api/runs/{id}`, `GET /api/escapes` | a gate run's evidence / escape breakdown |
| `GET /api/invariants` | the invariant registry, flattened for the Invariants page |
| `POST /api/reconcile` | reconcile the DB registry against the pack catalog (`{apply?}`); returns counts, the missing-id plan, and coverage gaps |

**Start the server** (the same app as the brain service; `GITHUB_TOKEN` powers the
PR queue):

```bash
MARSHAL_DB="sqlite:///$(pwd)/marshal.db" \
  GITHUB_TOKEN="$(gh auth token)" \
  uvicorn marshal_core.adapters.api:app --port 8790
# then open http://127.0.0.1:8790
```

**Start a worker.** The re-review / deep-review buttons enqueue jobs that a worker
must process — without one they stay `pending` (the pill shows **worker down**).
Run a worker in a second process against the same DB:

```bash
# mechanical re-review only:
MARSHAL_DB="sqlite:///$(pwd)/marshal.db" python -m marshal_core.worker

# deep-capable (headless `claude -p` runs a full /marshal review per job):
MARSHAL_DB="sqlite:///$(pwd)/marshal.db" bash scripts/run_deep_worker.sh
```

`run_deep_worker.sh` grants a **scoped `--allowedTools`** list (not
`--dangerously-skip-permissions`) so the headless review can run its tools and
write the verdict, and points `CARGO_TARGET_DIR` at a persistent, **isolated**
shared target so a repo's cargo/proptest invariants build incrementally instead of
cold-compiling in every throwaway worktree — pre-warm it once for a large repo
(`CARGO_TARGET_DIR=~/.marshal/cargo-target cargo test --workspace --no-run`). A
deep review runs `claude` with broad tool access inside a throwaway checkout, so
treat its verdicts as advisory.

Set `MARSHAL_JOB_TOKEN` to require an `X-Marshal-Token` header on `POST /api/jobs`;
the dashboard's own buttons are same-origin and unauthenticated, so keep the server
on localhost / behind auth if you leave the token unset.

## Configuration

| Environment variable | Default | Description |
|---|---|---|
| `MARSHAL_HOME` | The current source-repo root | Where `.claude/skills`, `.agents/skills`, and the default database are located |
| `MARSHAL_DB` | `sqlite:///$MARSHAL_HOME/marshal.db` | The SQLAlchemy database URL — used by both the CLI and the brain service |
| `GITHUB_TOKEN` | _(unset)_ | Powers the dashboard's open-PR queue and the worker's PR-identity backfill |
| `MARSHAL_REPOS` | `cowboyinc/{node,cbfs,cbss,cbqs,cowboy-protocol,gateway,cowboy,runner,store-admin,wallet}`, `shawhanken/marshal` | Comma-separated `org/repo` list the Review Queue watches |
| `MARSHAL_JOB_TOKEN` | _(unset)_ | If set, `POST/GET /api/jobs` and `POST /api/reconcile` require an `X-Marshal-Token` header |
| `MARSHAL_CLAUDE_ALLOWED_TOOLS` | _(unset)_ | Scoped tool allowlist passed to headless `claude -p` for deep reviews |
| `MARSHAL_CLAUDE_PERMISSION_MODE` | _(unset)_ | Optional `--permission-mode` for the deep-review `claude -p` |
| `CARGO_TARGET_DIR` | `~/.marshal/cargo-target` (in `run_deep_worker.sh`) | Shared cargo target so invariant builds are incremental, not cold |
| `MARSHAL_DEEP_TIMEOUT_S` | `1800` (`3600` in `run_deep_worker.sh`) | Hard timeout per deep review |
| `MARSHAL_DEEP_INLINE_DIFF` | `0` | Set to `1` to send a complete UTF-8 PR diff of up to 16 KiB to the dashboard reviewer's stdin. Other jobs use the usual Git lookup. Gate evidence records the delivery method and, for an attached diff, its byte count and SHA-256. |

Completed dashboard deep reviews record elapsed time from worktree preparation through cleanup in
`review_metrics.elapsed_ms`. For each model, `review_metrics.model_tokens` records ordinary input,
cache reads, cache writes and output across the reviewer and its subagents. A null value means the
CLI did not supply complete counters.

`ci-scan` requires `zizmor`. Installing `.[ci]` is recommended; when it is
absent, the command returns non-zero and emits `degraded: true`, pushing the
gate above it into manual judgment so nothing passes falsely.

## Repository layout

| Path | Contents |
|---|---|
| `src/marshal_core/` | Domain-agnostic core: CLI, contracts, knowledge core, review aggregation, GitHub adapter, orchestrator, invariant gate, reporter |
| `src/marshal_core/adapters/api.py` | The brain: FastAPI app (`/webhook`, `/plan`, `/results`) + the dashboard (`/`, `/api/*`) |
| `src/marshal_core/adapters/static/index.html` | The self-contained dashboard single-page app |
| `src/marshal_core/worker.py` | The review-job worker (mechanical re-review + headless-`claude` deep review) |
| `scripts/run_deep_worker.sh` | Launches a deep-capable worker (scoped tool allowlist + shared cargo target) |
| `src/marshal_core/executor/reporter.py` | The CI reporter the GitHub Action runs |
| `src/marshal_core/mcp_server.py` | The plan-gate MCP server exposing the `marshal_plan_review` tool |
| `src/marshal_pack_cowboy/` | The Cowboy Domain Pack: risk-classification rules, invariant catalog, spec resolution, CI-security checks |
| `src/marshal_pack_cowboy/concepts/` | The Cowboy concept registry: 32 concept pages (constitutional/high anchored to code) plus a spec-vs-code drift board |
| `.claude/skills/` | Claude Code workflows: `/marshal`, `/onboard`, and `/plan-cost` |
| `.agents/skills/` | Codex-native workflows: `$marshal`, `$onboard`, and `$plan-cost` |
| `marshal.db` | The default SQLite knowledge core |
| `action.yml` | The GitHub composite action used by managed repos |
| `docs/` | Local-only working docs (methodology, architecture, plans, and the concept-tree browser) — **gitignored, not published to the remote** |
| `tests/` | Tests for the CLI, Domain Pack, knowledge core, gate, reporter, CI security, etc. |

## Development

```bash
pip install -e ".[dev,ci]"
pytest -q
ruff check src tests
```

The `docs/` directory holds fuller methodology, architecture, and
implementation notes; it is kept local (gitignored) rather than published.

## License

Marshal is source-available under the [PolyForm Noncommercial License 1.0.0](LICENSE).
Noncommercial use — personal, research, educational, and nonprofit — is free.

**Any commercial use requires a separate commercial license.** To obtain
commercial authorization, contact <shawhanken@gmail.com>.
