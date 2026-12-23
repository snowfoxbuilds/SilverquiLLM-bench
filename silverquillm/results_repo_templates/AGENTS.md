# SilverquiLLM results repo

The results repo is the **private, git-as-truth home for SilverquiLLM benchmark
results**. It is self-contained: an analysis agent needs nothing outside this
repo to read, filter, and aggregate runs. The bench repo
(`snowfoxbuilds/SilverquiLLM-bench`) writes records here through
`silverquillm.results_repo`; nothing else writes records.

This file is the record schema. It stays in the bench repo at
`silverquillm/results_repo_templates/AGENTS.md` and is never copied into the
results repo, whose own `AGENTS.md` is its operator runbook and refers here.

## Layout

```
AGENTS.md                                   the operator runbook (not this schema)
results/<candidate-hash>/candidate/         the vendored Candidate Bundle (ozolith-v1 only)
results/<candidate-hash>/<run-id>/manifest.json
results/<candidate-hash>/<run-id>/scores.json
baselines/<tree-id>.bundle                  a benchmark input's staged workspace, stored once
workspaces/<candidate-hash>/<run-id>/       a record's graded workspace, as a diff from its baseline
exclusions/<candidate-hash>/<run-id>.json   why an analysis leaves a record out
regrades/<digest hex>/<candidate-hash>/<run-id>.json  a published re-grade on those grading inputs
reviews/fra-review/                         the code review benchmark's Review Items, Defect Lists and judgments
cohorts/  campaigns/                        written by operators and the runbook's scripts
karn/                                       the Karn recipes that build the candidates
```

- `<candidate-hash>` is the directory key derived from the run's candidate
  identity (instruction-independent). For the `legacy` identity scheme it is
  the legacy image directory name **unchanged** — legacy names must already be
  safe path segments (`[A-Za-z0-9._-]`, no leading dot), and nothing is ever
  sanitized, so two distinct images can never collide into one key. For
  `ozolith-v1` it is the SHA-256 hex digest of the compact canonical JSON
  (sorted keys, `,`/`:` separators) of the whole identity triple
  `{"adapter": …, "base_digest": "sha256:…", "instruction_hash": …}` — the
  triple, not the instruction hash alone, because TheOzolith's canonical
  identity omits the adapter name. The bench recomputes it from the bundle on
  every run; the first eight characters are the `<slug>--<hash8>` suffix of a
  checked-in candidate in the bench repo's `candidates/`.
- `candidate/` (ozolith-v1 candidates only) is the vendored Candidate Bundle
  exactly as verified — `candidate.json`, `Dockerfile`, and the compiled
  knowledge / baked policy trees when the candidate bakes them. Written once,
  on the candidate's first run, and verified at write time (TheOzolith's
  verifier must recompute the copy to this directory's hash); never edited.
  Later runs re-verify it and skip the write; a copy that no longer recomputes
  to its directory is refused, never repaired. It is never a run: a record
  reader skips the name. Hash = authority; copy = resolution.
- `<run-id>` is the Benchmark Run's id (for migrated legacy runs, the original
  run directory name, e.g. `sos-cc-opus-48-bare-2026-05-30T04-02`; for
  Contract Runs `<benchmark>-<candidate-dir>-<timestamp>`).

## Rules

1. **Records are immutable.** A `<run-id>` directory is written once, atomically,
   and never edited. Corrections are new runs, not edits. The writer refuses to
   overwrite.
2. **There is no index.** Read the records under `results/` directly; the
   tree is the only source. A `runs.jsonl` left from an older layout is stale
   and is never read.
3. **Heavy artifacts never enter git, except graded workspaces as diffs.**
   Transcripts, logs, workspace snapshots and per-card trees live elsewhere;
   `manifest.json` carries *pointers* only. Each record's graded workspace is
   kept under `workspaces/` as a diff from a shared baseline (below).
4. **Identity is never trusted from a recorded value.** An `ozolith-v1`
   identity exists only as the output of recomputation: the bench verified
   the Candidate Bundle through TheOzolith's verifier (`bundle_format_version`
   2 / `identity_spec_version` 2), recomputed the triple from bundle bytes,
   and refused any bundle whose recorded identity disagreed — so it records
   `verified: true`, and an `ozolith-v1` identity with anything else is
   malformed. A `legacy` identity is a label, not a proof, and records
   `verified: false`, always. The bench's reader enforces both, and rejects a
   record whose directory name, `run_id`, `candidate`, and `candidate_hash`
   disagree rather than attributing it to anyone.
5. **`benchmark`, never `workload`.** One benchmark is one whole problem set; a
   run always consumes the entire set. The retired "workload" (card-subset) term
   does not appear in this repo.

## Schemas 2 and 3: Karn observations

New Karn runs use `schema_version: 3`; records written before the regression names were retired (bench ADR-021) use `schema_version: 2` and differ only in naming, described below. Both use a candidate scheme naming the Construct Definition version: `karn-v4` with `definition_version: 4`, or `karn-v5` with `definition_version: 5`.
The candidate object records the scheme, `definition_version`, `definition_id`, `definition_digest`, immutable `image`, and resolved `image_id`; a scheme that does not match its version is malformed.
Its directory key is the SHA-256 hex digest of that whole candidate object's canonical UTF-8 JSON (sorted keys, minimal separators, non-ASCII preserved).
The manifest contains `run_id`, `candidate`, `candidate_hash`, `benchmark`, `budget_seconds`, `run_metadata`, and `artifact_pointers`; it contains no mode, proposal, or leaderboard eligibility field.

`run_metadata` preserves the full selected definition, benchmark input identity, execution outcome, measurement observations, and grading-source provenance.
Measurements retain response/tool components, token usage, versioned API-equivalent pricing, and completeness reasons.
A Claude run's `measurements.usage_wrap_up` says whether Claude Code put usage-limit text into the model's context (its transcript messages carrying a `usageLimitNote`, or a meta message opening with a built-in wrap-up text): `value` is `messages` (the count) and `kinds` (count per note: `near_limit`, `wrap_up`, `release`, or `unknown` for an unshaped note), never the text; it is `missing` when no transcript was read, and `partial` (the counts a lower bound) when part of the transcripts was unread or OTel saw a request or tool call no transcript holds. `diagnostics` names a note whose own label or id was malformed (`note_label_rejected`, `note_identity_rejected`); such a note is still counted, and never makes the measurement or the run's cost partial. It is a flag for analysis, never an exclusion and never a cost reason. Records written before it existed, and runs of other adapters, have no such measurement.
`measurements.executed_code` says what code the run's shell tool calls executed, subagents included: `value` is `commands` (how many commands that execute code its shell calls contained, each counted once as written), `kinds` (count per kind) and `unparsed` (tool calls outside the small grammar the reader accepts, whose known kinds are still counted: an unknown program or wrapper option, a program named by a variable, an array, function, alias or `eval`, a call with no usable tool name, or a Codex script with a shell call whose arguments are not literal or with a regular expression or division), never a command's text. Kinds: `pytest` (its `--help` too, which imports `conftest.py`); `python_file` (`python x.py`); `python_module` (`python -m x`, except modules that only read a file, such as `json.tool`); `python_inline` (`-c`, a heredoc or a pipe into Python, which may only process text); `other_file` (a script given to another interpreter or shell, or a file executed by its path); `other_inline` (`perl -ne`, `node -e`); `task_runner` (`make`, `tox`, `npm`). It is `missing` when no transcript was read and for a model-server run (`tool_commands_not_read`), and `partial` (the counts a lower bound) when a transcript was unread, OTel saw a tool call no transcript holds (a command nested in a Codex script is held by a script of the same thread that launches one, however many times it ran), or `unparsed` is not zero (`shell_call_unparsed`), so a `complete` zero means that every shell call was plainly readable and none ran code. A variable or command substitution is taken as data, never as an option, and code run by a tool other than the shell is not seen. It is a flag for analysis, never an exclusion and never a cost reason. Records written before it existed have no such measurement.
`scores.json` holds one key per graded suite: `target`, `fdn` and `engine` in schema 3, and `card_correctness`, `fdn_regression` and `engine_regression` in schema 2; read the keys by the manifest's `schema_version`. A suite with no grade uses `evaluated: false`, null counts/pass rate, and `missing_reasons`.
Coverage distinguishes the complete reference population from cards with executed audited cases.
Each card under the target and FDN suites' `cards`, and the engine suite itself, also carries `expected_test_functions` (statically collected from the authoritative tests; null when unknown), `not_run` (`{"test_node", "reason"}` for each expected function none of whose nodes ran) and `failure_messages` (failing node → one bounded line).
A card's own counts cover only the nodes that ran; each suite's `tests_passed`, `tests_total` and `pass_rate` also count every `not_run` function as a failed test (except `grading_support_missing`, which leaves the suite unevaluated), so a suite total is the nodes that ran plus the functions that did not. Cards and the engine count reported nodes the same way: a collection-error row (a module's, or a class's `<file>::<Class>::<collection-error>`) is not a node, and a node that failed in setup, call or teardown is one failed node; only a result with no node reporting uses pytest's summary counts. A suite whose pytest session did not run to its end (`pytest_exited: exit status N` among its errors, whatever the status; this includes an interruption such as `KeyboardInterrupt` or `pytest.exit`, and an internal error) is incomplete; such errors come from pytest's short test summary only, never from a test's captured log. A function whose whole module, class or directory was skipped at collection is `skipped`, and expected functions follow pytest's `__test__` as last set (false turns a function, class or module off; exactly `True` turns one on whatever its name). A regrade's `source.scores` keeps the record's own `complete`. Card results from the legacy SOS/FDN compatibility runner carry none of the three fields; its engine result carries them.
Records graded before these fields existed lack them and remain valid; their suite totals count only the nodes that ran.
A benchmark with a Known Defect manifest also records `run_metadata.baseline_comparison` (schema 3): `available`, then per suite (`fdn`, `engine`) the sorted Audited Test ids `fixed` and `broken` relative to the unmodified Workspace's grade, and the `baseline` grade's key; or `available: false` with a `reason`. Schema 2 records carry `run_metadata.combined_regression` instead, which also pooled the two suites' counts against a baseline and a Known-Best score, and listed `regressed` where schema 3 lists `broken`.
A code review run (`benchmark: "fra-review"`) is never graded: `grading_source` is null, every suite's `missing_reasons` is `["review_run"]`, and it has no `test_toolchain`, `grading_isolation`, `grading_inputs` or `git_history`. Its `benchmark_input` adds `review_item`, `change_commit` and `prompt_digest`, its `workspace_digest` covers the baseline and change commits and the test results page rather than the files on disk, and `run_metadata.review` holds what the reviewer reported: `item`, `findings_status` (`valid`, `missing` or `malformed`), `findings_problem` (null when valid; a fixed text when the file was withheld because it may quote a login secret), and `findings` with their `findings_digest` (null unless valid). Such a run is `completed` only with valid Findings; one that exited cleanly without them is `failed` with `failure_stage: "findings"`. A run interrupted, cut by its deadline or failed keeps that status and may still hold Findings; `review` is absent from a recovered run, and when nothing was staged, the container was not confirmed stopped, or the harvest itself was interrupted by the operator or broke off (a `collection_error` at stage `harvest`).
A snapshot fallback names its selected source while retaining the final workspace separately.
Host grading inputs have content fingerprints in `run_metadata.grading_inputs`.
A run served by a local model server (a construct whose definition declares `SILVERQUILLM_MODEL_SERVER`) records `run_metadata.model_server`: the recipe's `engine`, `build`, `model` (`file`, `sha256`), `arguments` and `served_model`, and only when the recipe sets them its `files` (each `file`, `sha256` and optional `flag`), `environment` (the server variables it sets), `ready_timeout_seconds` and `request_timeout_seconds` (the recipe's limits); plus the host's `binary`, `binary_version`, `binary_commit` and `model_path`, `host.environment` (the host config's server variables, empty when it sets none), `host.binary_sha256` (the llama-server binary's digest, recorded and never checked), `host.gpu_slot` (the GPU Slot the server ran on, as its `CUDA_VISIBLE_DEVICES`; null on a host with no `gpu_slots`), `host.cuda_visible_devices` and `host.cuda_device_order` (the server's effective GPU selection, each null when unset: the slot's, or on a host with no `gpu_slots` the runner's own) and `host.gpus` (each of that slot's GPUs, or on a host with no `gpu_slots` every GPU, from `nvidia-smi` when it was claimed: `index`, `uuid`, `name`, `memory_total_mib`, `memory_used_mib`, `power_limit_w`, `driver_version`; null with `host.gpus_reason` `nvidia_smi_unavailable`, `nvidia_smi_failed` or `nvidia_smi_unreadable` when it could not be read), and for a recipe with `files` `file_paths` and `file_bytes` per file; `model_sha256_verified` (every declared file verified; null when the run stopped before verifying), `model_bytes`, `verify_seconds` and `ready_seconds` (how long the server took to become ready); a recovered record carries the values the run recorded before launch. Its measurements come from the bench's relay (`native_telemetry.adapter` `model_server`): request rows on thread `main` that also carry `finish_reason` and the server's `timings`, `subagents` null with `subagents_reason` `threads_not_observable` (the relay cannot tell agent processes apart), `coverage.relayed_requests`, `coverage.failed_requests` (refused or errored by the server, ended before the completion's final choice or stream end marker, cancelled at the end of the run, or unfinished; any of them leaves usage partial), `coverage.unfinished_requests` (started and never settled, counted from the relay's `request_started` event), `coverage.transcript_rows_missing` (requests whose `model-transcript.jsonl` row could not be written) and `coverage.requests_with_parameter_overrides`, and `server_timings` (`requests_with_timings`, `prompt_tokens_processed`, `prompt_cache_tokens`, `generated_tokens`, `prompt_seconds`, `generation_seconds`, `prompt_tokens_per_second`, `generation_tokens_per_second`). Such a run is never priced, whatever name it serves the model under: `estimated_cost` and `cost_breakdown` are unavailable with `model_price_unavailable`, and `price_table.models` is empty.
A later recovery observation can have its own record id while `recovery_of` and `execution_run_id` link it to the original model execution; the prior record remains unchanged, and a reader of the records sees that link in the recovery's own record.

The record reader preserves both schemas without changing historical identities or interpreting new data through historical publication rules.
The remaining schema details below describe schema 1 only.

## Workspace archives

`workspaces/<candidate-hash>/<run-id>/` holds two write-once files for a record
with a graded workspace: `workspace.patch`, a `git diff --binary --full-index`
from the benchmark input's staged baseline to the tree grading used, and
`workspace.json`:

| Field | Meaning |
| --- | --- |
| `format_version` | `1` |
| `run_id`, `candidate_hash` | The record it belongs to |
| `baseline` | `tree` and `commit` ids of the staged workspace, its `bundle` path under `baselines/`, and its `content_digest` (the record's `benchmark_input.workspace_digest`) |
| `graded` | `source` (the record's `grading_source.selected`), the `tree` id grading used, and its `content_digest` (the digest the record's `grading_source` states for that copy) |
| `patch` | `path`, `sha256`, `bytes`, `files_changed` |
| `grading_copy_omits` | What grading's copy of a workspace leaves out: caches, `*.pyc`, symlinks |
| `archived_at` | When it was written |

`baselines/<tree-id>.bundle` holds one commit, `refs/baselines/base`, whose tree
is the baseline. Rebuild a workspace only with the bench (`silverquillm regrade`
does it for you): it applies the patch in a scratch repository with git
plumbing, and refuses the result unless its tree id and content digest match
`workspace.json` and the record. Runs write their own archive; `silverquillm
results archive` backfills records on the host that holds their run artifacts.

## Exclusions

An analysis leaves a record out only through
`exclusions/<candidate-hash>/<run-id>.json`, written once and never by editing
the record:

| Field | Meaning |
| --- | --- |
| `format_version` | `1` |
| `run_id`, `candidate_hash` | The excluded record |
| `reason` | `subagents_used`, `subagents_uncounted`, `never_executed`, `host_failed`, `superseded`, `benchmark_defect`, `pilot` or `other` |
| `note` | Why, checkably |
| `source` | `rule` (written by the bench on an observed fact) or `operator` |
| `superseded_by` | The replacing record's run id, only for `superseded` |
| `excluded_by`, `excluded_at` | Who and when |

Rules exclude a record for `host_failed` (execution status) and `never_executed`
(zero observed agent turns). An unknown measurement never excludes: absent, null or
empty measurements, and a present but unknown turn count, leave the record in.
Subagent use is never a rule: `run_metadata.measurements.subagent_threads` counts
the agent threads beyond the main one, and `subagents` lists each such thread as
`{"thread_id", "models", "requests", "requested_efforts"}` (the models observed on
its requests; `requested_efforts` is the sorted set of reasoning-effort levels the
thread's own telemetry requested, from Codex's conversation start and responses, and
null when none was observed, which is always so for Claude; rows written before it
omit the key), so an analysis judges its own subagent policy. The list
holds at most 1,000 rows of at most 32 models each; `subagents_truncated` counts the
subagent threads not listed, so `subagent_threads` is the rows plus that count. When
the telemetry could not be read into rows, `subagents` is null and
`subagents_reason` says why. For Codex the main thread is a best guess (the first
thread observed, by timestamps the workload writes). Records
written before #230 may carry rule exclusions for `subagents_used` or
`subagents_uncounted`; those files stay, and an operator may still write either
reason by hand. Operators add the rest with `silverquillm results exclude`. To include
a record again, delete its file.

These files are repository-wide: every analysis applies them, aggregates only
records without one, and lists the excluded ones with their reasons beneath the
table (`silverquillm results exclusions`). Beyond them, an analysis may select runs
by their recorded attributes, such as a subagent policy over `subagents`, under
criteria it states and publishes with its own results; that selection belongs to
that analysis alone and is never written as an exclusion file, so two analyses may
decide differently about the same run while an excluded run stays out of both. `silverquillm regrade` does the same:
it grades excluded records too, but leaves them out of its comparison and lists
them under `excluded` in its summary. `silverquillm results check` reports
records a rule excludes that have no file, and files without a record.

## Building candidates and provenance

Every host builds and runs the same way, so a record traces to what ran and
graded it:

1. Try a recipe from any working tree with `karn build --worktree`; the
   candidate hash identifies exactly what ran, and the record keeps Karn's
   dirty marker as its `recipe_revision`.
2. Before a campaign counts a recipe, commit and push it under
   `karn/constructs/<label>` and `karn build <this repo>/karn/constructs/<label>
   --out <dir>` from the committed tree; the image's `karn.config.revision`
   label then names the recipe commit.
3. Run bench code from a pushed `main` commit with no uncommitted tracked
   change and no untracked file under `silverquillm/` or `benchmarks/`.
4. Set `host_label` in each host's configuration (or `SILVERQUILLM_HOST_LABEL`).
5. Use one subscription on one host at a time.

The bench refuses a run that breaks 3 unless the operator passes
`--allow-dirty`; an uncommitted recipe is never refused. Every new Karn record carries `run_metadata.provenance`:
`host_label` and its `host_label_source`, `bench` and `benchmark_root` (each
`commit` and `dirty`), `recipe_revision`, `karn_version` (the image's
`karn.version` label, null when absent or in a record written before it was
recorded), `allow_dirty`, and the
`dirty_reasons` that were overridden. The grader image is in
`grading_isolation.grader_image_id`.

## `manifest.json`

```json
{
  "schema_version": 1,
  "run_id": "sos-cc-opus-48-bare-2026-05-30T04-02",
  "candidate": {
    "scheme": "legacy",
    "base_image_digest": "legacy:cc-opus-48-bare",
    "instruction_hash": "legacy:cc-opus-48-bare",
    "adapter_identity": "legacy:cc-opus-48-bare",
    "verified": false
  },
  "candidate_hash": "cc-opus-48-bare",
  "mode": "legacy",
  "benchmark": "sos",
  "budget_seconds": 360000,
  "leaderboard_valid": true,
  "resumed_from": null,
  "proposal_status": null,
  "run_metadata": { "run_date": "2026-05-30T07:49:12Z", "...": "metadata only" },
  "artifact_pointers": [
    { "kind": "legacy-tree", "location": "docker/cc-opus-48-bare/validated_results/sos-cc-opus-48-bare-2026-05-30T04-02/" }
  ]
}
```

| Field | Type | Meaning |
| --- | --- | --- |
| `schema_version` | int | Always `1` for this schema. |
| `run_id` | string | The Benchmark Run id; equals the directory name. |
| `candidate` | object | Candidate identity: `scheme` (`legacy` or `ozolith-v1`), `base_image_digest`, `instruction_hash`, `adapter_identity`, `verified`. Under `ozolith-v1` they are TheOzolith's identity triple — the base image digest (`sha256:…`), the instruction hash (sha256 over the canonical identity: base, materialized setup, knowledge ref + pin, conditional knowledge target / policy keys) and the adapter name (opaque: claude, codex, or any adapter the substrate maps — the bench keeps no allowlist) — recomputed by the verifier, `verified: true`. Under `legacy` all three hash fields carry `legacy:<image-dir>` — the Docker image was the whole agent configuration, so the tuple does not decompose — and `verified` is `false`. |
| `candidate_hash` | string | The `results/<candidate-hash>/` key; equals the parent directory name. |
| `mode` | string | Benchmark Mode of the run spec (`basic`, `planned`, …). `legacy` for every migrated run: the legacy lineage encoded variants in image names, which is a different concept from the mode registry, so nothing was parsed — the image dir in the identity is the discriminator. |
| `benchmark` | string | Benchmark id (`sos`, `smoke`, `hob-medium`, …). One benchmark = one whole problem set. |
| `budget_seconds` | int | The run's time budget. |
| `leaderboard_valid` | bool | Derived by one rule (below); tooling filters on it mechanically. |
| `resumed_from` | string or null | Prior leg's run id for a Resume Leg; null for a fresh run. |
| `proposal_status` | string or null | What the contract driver recorded about `output/proposal.json` (`applied`, `missing`, `invalid`). Null for legacy runs, which had no proposal. |
| `run_metadata` | object | Metadata only, never identity-bearing: `run_date`, versions, `run_status`, `wall_clock_seconds`, notes. Migrated runs carry `docker_image`, `image_dir`, `harness_version`, `card_filter`, `scored_card_count`, `budget_seconds_source`, `migrated_from`, and a `validity_note` when `leaderboard_valid` is false. Contract Runs carry the whole `contract_run.json` evidence: the candidate's `adapter`, `worker_type`, `model`, `effort`, `product_version`, `exported_at`, `tag`, `path`; the built `image` (`tag`, `id`); the bound/unbound secret slot *names* (`secret_slots`); `phase`, `phases_run`, classified `failure`/`failures`, `warnings`, `container`, `agent_outcome`, the harness-authored `harness_status`, `transcript` summary, `gate`, `proposal_errors`, `commit_sha`, `timing`, the pinned `worker` and `contract_packages` and the three contract version keys. |
| `artifact_pointers` | array | `{"kind", "location"}` references to heavy artifacts. A `legacy-tree` location is canonical and identity-bound: exactly `docker/<image-dir>/validated_results/<run-id>/` for the record's own candidate and run id, relative to the bench repo root — never absolute, never another candidate's path; the bench validates this on write, on read, and again before following the pointer. After the legacy trees are deleted (bench issue #66) these locations resolve only through the bench repo's git history. Contract Runs carry `run-artifacts` (the run directory: job dir, driver repository, `workspace_final/`, trusted input) and `contract-run-evidence` (its `contract_run.json`) on the run host, plus `candidate-bundle` — `results/<candidate-hash>/candidate/`, relative to this repo — when the vendored copy was written or re-verified. |

### `leaderboard_valid`

`false` when any of these holds, otherwise `true`:

1. the benchmark's `config.json` says `leaderboard.eligible: false` (the smoke
   benchmark is never leaderboard-published);
2. `resumed_from` is set (Resume Legs inherit prior-leg workspace state and are
   not head-to-head comparable);
3. a card filter was present and differs from the benchmark's card set after
   integer normalization of collector numbers (`"1"` and `"001"` are the same
   card);
4. the scored card set differs from the benchmark's card set.

When false, migrated records explain why in `run_metadata.validity_note`.

## `scores.json`

Exactly three keys — the graded suites under the benchmark-neutral names records
used before schema 3, each holding the bench's `run_summary.json` block for that
suite unchanged:

```json
{
  "card_correctness": { "audited_pass_rate": 0.8193, "card_pass_rate": 0.3, "cards_completed": 10, "cards_no_output": 0, "cards_timed_out": 0 },
  "fdn_regression":   { "fdn_test_pass_rate": 1.0, "fdn_card_pass_rate": 0.6364 },
  "engine_regression": { "engine_test_pass_rate": 1.0, "engine_churn_lines": 216 }
}
```

`card_correctness` is the target-card suite (SOS card correctness for `sos`,
HOB card correctness for the HOB benchmarks). A migrated SOS record, a smoke
record and a HOB record all have this shape.

## Publishing

No publication path exists for records in this repo.
The bench's historical publish script, which copied schema 1 `manifest.json` and `scores.json` into a public `published/` tree, was removed with Candidate Bundle execution; nothing was ever published through it.
Records here are never edited by any bench command.

## Vocabulary

Terms follow the bench repo's `CONTEXT.md`: **Benchmark Run** (one container
session consuming a benchmark's entire problem set), **Candidate Bundle** (the
self-contained artifact a candidate is exchanged as), **Resume Leg** (a run with
`resumed_from` set), **Audited Eval** (the three graded suites above). "Workload"
is retired.
