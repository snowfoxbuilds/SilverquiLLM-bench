# Karn benchmarking

Build once, select a local subscription login, and collect benchmark data with the `silverquillm` commands.
The installed benchmark package needs Docker and its own Python dependencies; Karn is used separately to build the candidate, and no Ozolith package is involved.
Run `silverquillm` from a Python 3.13 environment: the stock login plugin's wheel closure needs CPython 3.13, and the plugin is installed with the interpreter `silverquillm` itself runs on (or a `python3.13` on `PATH`).

```bash
uv venv --python 3.13 .venv
uv pip install --python .venv/bin/python -e .
source .venv/bin/activate
```

## Host configuration

The operator runbook lives in the results repository's `AGENTS.md`; operational agents work from that checkout.

Every command finds the results repository, the batch queue, the run directory, the state root and the bench checkout the same way: its flag (`--results-repo`, `--batches-dir`, `--results-dir`, `--state-root`, `--bench-root`), else its environment variable (only `SILVERQUILLM_RESULTS_REPO` has one), else the host configuration file.
The state root defaults to `~/.local/state/silverquillm` and the bench root to the working directory; any other location left unset is an error naming all three sources, never a path relative to the working directory.
`silverquillm results-init PATH` lays out an empty results repository and, if the host has no configuration file yet, writes a minimal one. It publishes the configuration whole or not at all and never replaces an existing one; if either step fails, neither the skeleton nor a configuration it wrote is left behind, so rerunning it after fixing the cause succeeds.
Relative paths in the file resolve from the file's own directory.

```toml
# ~/.config/silverquillm/config.toml ($XDG_CONFIG_HOME/silverquillm/config.toml when set)
results_repo = "~/bench-results"
bench_root = "~/SilverquiLLM-bench"          # this host's bench checkout
batches_dir = "~/raw-bench-results/batches"
runs_dir = "~/raw-bench-results/runs"
host_label = "dota-pc"                        # else SILVERQUILLM_HOST_LABEL, else the hostname
# state_root = "~/.local/state/silverquillm"   # the default
# monitor_snapshot = "~/raw-bench-results/status/top.json"  # an open `top` keeps the `top --json` document here (mode 0644 less umask; a chmod you give it is kept)
# max_live_runs = 6                           # cap on the host's live runs; unset: no cap
```

## Build and enroll

The candidate recipes live in the results repository, beside the records they produce: `karn/constructs/<label>` in bench-results is a Karn Config Repo, so any host with that repository can rebuild the same candidates.
Build a campaign's candidates from the committed tree, without `--worktree`, so their images' `karn.config.revision` label names the recipe commit behind their records; a trial build may use `--worktree` (step 1 below):

```bash
karn build ~/bench-results/karn --out ~/bench-builds/roster-1
silverquillm login --build-output ~/bench-builds/roster-1 --construct bare-codex
```

Every host builds and runs candidates the same way, so any record can be traced to committed sources:

1. Try a recipe from any working tree: `karn build --worktree ~/bench-results/karn/constructs/<label> --out <dir>` builds uncommitted changes, and the run records Karn's dirty marker as its recipe revision. The candidate hash still identifies exactly what ran.
2. Before a campaign counts a recipe, commit and push it to bench-results and build from the committed tree, `karn build ~/bench-results/karn/constructs/<label> --out <dir>`, so its record names the recipe commit; pull before building someone else's.
3. Run bench code from a pushed `main` commit, with no uncommitted change to a tracked file and no untracked file under `silverquillm/` or `benchmarks/`; a detached worktree per batch keeps runs off the checkout you edit. The imported `silverquillm` must be that worktree's own, since the grader mounts it: install it there (`uv pip install -e .` in the worktree's environment) or set `PYTHONPATH` to the worktree; an environment linked from another checkout grades with that checkout's code.
4. Set `host_label` in the host configuration, or `SILVERQUILLM_HOST_LABEL`, to a short name for the host (otherwise its hostname is recorded).
5. Use a subscription on one host at a time; enroll each host's slots with its own logins where you can.

`run` and `scheduler` refuse a run that breaks step 3 before creating anything, with `dirty_source_refused:` and each reason: `bench_checkout_dirty` or `benchmark_root_dirty` (or `_not_a_git_checkout`). A recipe that is not committed is never refused; the record shows it as `recipe_revision` without a commit.
`--allow-dirty` runs anyway, for development only; the record's `run_metadata.provenance` keeps the overridden reasons beside the host label, both checkouts' commits and the recipe revision.
`run`, `scheduler`, `regrade` and recovery also refuse, with `package_source_mismatch:`, when the imported package is not `<bench-root>/silverquillm`; `--allow-dirty` does not override it. The refusal comes before anything is created or locked: the scheduler leaves its queue state as it was, and recovery settles, publishes, cleans up and grades nothing, so rerunning from the right environment resumes the same entries. The provenance's `bench` commit is that package's checkout, the code the grader mounted.

The current batch (2026-09-28) runs every model at effort `medium` with subagents disabled. The bench does not enforce either, so candidates stay generic.

| Construct | Model | CLI |
|---|---|---|
| `bare-codex` | `gpt-6-astra` | Codex 0.157.1 |
| `bare-codex-luna` | `gpt-6-luna` | Codex 0.157.1 |
| `bare-codex-sol` | `gpt-6-sol` | Codex 0.157.1 |
| `bare-claude-opus` | `claude-opus-5-5` | Claude Code 2.1.284 |
| `bare-claude-sonnet` | `claude-sonnet-5-5` | Claude Code 2.1.284 |
| `bare-claude-fable` | `claude-fable-5-1` | Claude Code 2.1.284 |
| `bare-claude-haiku` | `claude-haiku-4-5`, no effort setting | Claude Code 2.1.284 |

Claude recipes bake a managed-settings file that denies `Agent` and `Workflow`.
Codex recipes bake `/etc/codex/config.toml` with `[agents] enabled = false` (and `multi_agent = false`). The `[agents]` switch is needed on Codex 0.157.1, where the GPT-6 model catalog keeps the collaboration tools whatever the `multi_agent` feature says.
The Codex recipes request no service tier: the ChatGPT subscription backend refuses the Flex tier, so every Codex request records `requested_service_tier` as none.
Each record's `subagent_threads` measurement counts the agent threads beyond the main one (Claude sidechain transcripts, Codex threads other than the first one observed), so a batch meant to run without subagents should show `0`.
`subagents` lists each such thread with the models observed on its requests, its request count and `requested_efforts`, the reasoning-effort levels its own telemetry requested (Codex reports them on the thread's conversation start and responses; null when none was observed, always for Claude), up to 1,000 rows (`subagents_truncated` counts the rest); for Codex the main thread is a best guess.
Both are observations, not incompleteness reasons, and neither excludes a run: whether subagent use disqualifies a run is the analysis's call (#230).
The Codex recipes pin their CLI with their own `[image.native_cli]`; 0.157.1 needs a Karn that accepts that release's extra resource files (snowfoxbuilds/ozolith#515).
The `gpt-6.1-sol` recipes (`bare-codex-sol61-<effort>`, `low` to `max`) pin Codex 0.159.0. That release's bundled catalog predates the model, so Codex takes its entry from the server's model list at sign-in.
Each construct carries no custom skills or polling controller.

Build output and the exact local image must remain available; queued execution never rebuilds or pulls an image.
Enrollment uses the host's Codex CLI in an isolated home, through Karn's existing plugin.
Logins are pooled per login plugin in `<state-root>/logins/<plugin-id>/<slot>`: any construct with that plugin can use any slot, so a new construct needs no new login.
Manage a pool by provider name; a slot is named `3` or `slot-3`:

```bash
silverquillm login ls                  # every slot, in number order, with its state
silverquillm login add codex           # sign a new slot in: slot-1, slot-2, …
silverquillm login refresh claude 3    # sign slot-3 in again, as after its login expired
silverquillm login remove codex 10     # delete slot-10 and its stored login (asks first; --yes skips)
silverquillm login unblock claude 3    # lift a Login Block without signing in
```

These find the login plugin among those runs have installed on this host (`<state-root>/plugins`). On a host where no run has installed it yet, they refuse with `login_plugin_not_cached:<plugin-id>`; enroll the first slot through a construct instead, with `silverquillm login --build-output BUILD --construct CONSTRUCT` (`--slot NAME` re-enrolls a named slot that way).
`login remove` refuses a slot a run or enrollment holds (`login_in_use`) or one holding an interrupted run's login (`login_slot_pending`) until `silverquillm recover` settles it.
In `top`'s LOGINS pane, `a` adds a slot to the focused pool, `R` signs the selected slot in again, and `D` removes it after a `y`/`n` confirmation; a sign-in suspends `top` and runs in the plain terminal, so the URL and the pasted code work as in the CLI.
A slot serves one run at a time, so enroll as many slots per provider as runs you want at once, and use the same state root for direct runs and batches.
A run takes any free eligible slot. When every usable slot is busy, a direct run waits (`waiting for a login slot`) before creating anything; the scheduler leaves the entry pending and tries other batches. A batch entry counts as started only once it holds a slot, so a scheduler stopped before claiming one leaves it pending.
With no slot enrolled a run refuses with `login_pool_empty:<plugin-id>`. The scheduler then leaves that batch's entries pending, warns once per pass, and goes on with other batches; `serve` retries on its next pass, and `--once` exits with the error only if nothing else ran.
Each slot records the plugin it was enrolled through and serves only that plugin's pool.
Before a settled slot is taken, its stored login is checked, without being copied, refreshed or changed, to be a readable file of that plugin's own shape; a damaged slot is skipped with a warning naming only the reason (such as `login_secret_malformed`), and the run takes another.
When every slot's stored login is damaged, runs refuse with `login_pool_unusable:<plugin-id>`, and the scheduler defers the batch as for an empty pool; re-enroll a slot with `login refresh`.
When a run's login plugin reports that the login must be signed in again (an expired or revoked login, `relogin needed` in the run's `login_state`), the host puts the slot under a Login Block and prints `blocked login slot <plugin-id>/<slot>`. A blocked slot counts as busy, like a cooling-down one, but stays blocked until `login refresh` signs it in successfully or `login unblock` lifts it; `login ls` and `top` show it as `blocked`. When no other slot is free, a direct run waits (`… blocked until re-enrolled`) and the scheduler defers the batch.
Slots that are logins to the same subscription share its rate limits, so concurrent runs on one account can slow each other; each run input and record names its slot (`login_profile`, such as `karn-claude-login/slot-1`).
A login enrolled before pools existed, at `<state-root>/logins/<construct>`, joins a pool only by an explicit command, with no new login:

```bash
silverquillm login --build-output BUILD --construct CONSTRUCT --adopt LEGACY
```

It becomes a slot named `LEGACY` in the pool of `CONSTRUCT`'s login plugin, after checking that its stored login has that plugin's own shape (`legacy_login_belongs_to_other_plugin` otherwise). A legacy login with a pending run is refused (`legacy_login_pending`) until `silverquillm recover` settles it. Runs never adopt a legacy login by themselves.

To keep slots out of new runs for a while, such as when a subscription nears its weekly limit or to keep it free for other use at a known time, give them a Cooldown: a window, now or later, in which they take no new run.

```bash
silverquillm login cooldown --agent codex --duration 5h --slots slot-1 slot-2
silverquillm login cooldown --agent claude --duration 2d --all
silverquillm login cooldown --agent claude --from "Fri 09:00" --until "Fri 18:00" --note "review day" slot-2
silverquillm login cooldown --agent claude --from 14:00 --duration 3h --fable-only slot-1
silverquillm login cooldown --agent codex --clear --slots slot-1
```

`--agent` picks the pool (`codex` or `claude`); name its slots with `--slots` or as arguments, or take every enrolled slot with `--all`.
`--from` (default now) and `--until` take the host's local time: `14:00` (its next occurrence), `Fri 09:00`, `2026-11-20 09:00`, or an offset such as `+3h` or `1d`, which for `--until` counts from `--from`.
Give exactly one of `--until` or `--duration` (`30m`, `5h`, `2d`, `1h30m`, counted from `--from`); no Cooldown may end more than a year ahead.
`--fable-only` holds back only Fable runs (`claude-fable-*`), leaving the slot free for other models; `--note` says why.
A slot may hold Cooldowns that overlap or not; each new one is added beside the others, and `--clear` removes every Cooldown of the named slots, in force or still to come.
A slot's schedule holds at most 256 Cooldowns in 64 KiB; a write that would go beyond either, after dropping the Cooldowns that have ended, is refused with `cooldown_schedule_full` and leaves the schedule as it was.
A slot not enrolled in that pool is refused with the enrolled ones listed.
`--state-root` works before or after `cooldown` (`login --state-root X cooldown …` or `login cooldown --state-root X …`); given in both places, the one after `cooldown` wins, and with neither the configuration file or default applies.
A slot with a Cooldown in force counts as busy for the runs it holds back: they pass over it. When no other slot is free, a direct run waits (`waiting for a login slot: … cooling down`) and the scheduler defers that batch; a run already holding the slot carries on, whatever the window.
A Cooldown ends by itself at its time, and a slot cooled down from before Cooldown Schedules keeps its hold until the first new write converts it.
`silverquillm login ls` and `top`'s dashboard show a summary of each slot's schedule: when the hold on every run ends, otherwise when the Fable-only hold ends, otherwise when the next Cooldown starts; `silverquillm top --json` lists every Cooldown in each profile's `cooldowns`.
In `top`'s LOGINS pane, select a slot and press `t` to hold it one more hour per press (the Cooldown in force that ends last, whatever its scope, ends an hour later, or, with none in force, one on every run starts now), or `c` to end every Cooldown in force ten seconds from now, leaving those still to come.
`top`'s capacity view (`4`) lists every Login Profile and GPU Slot with its Cooldown Schedule and Usage Limit: select a row, then `n` adds a Cooldown and `e` changes the selected one in a form taking the times `login cooldown` takes, `x` removes one after a `y`/`n`, and `L` sets or clears a profile's Usage Limit, checking it at once against the usage `top` shows; a new GPU Slot Cooldown's form has an extend box, checked by default (unchecked is `--no-extend`), an edited GPU Cooldown never extends again, and the schedule list shows `busy +N` and `ends on time`; `a`, `R` and `D` add, re-enroll and remove slots as in the LOGINS pane.

To reserve part of a subscription for use outside the bench, give its slots a Usage Limit: a ceiling on the Estimated Weekly Usage, and for Claude optionally one on the Fable limit.

```bash
silverquillm login limit --agent claude --weekly 80 slot-1
silverquillm login limit --agent claude --weekly 80 --fable 90 --all
silverquillm login limit --agent codex --clear --slots slot-2
```

When a run or a review judge releases a slot, or a recovery settles its login, the host checks the slot's estimate, the one `top` shows; at or above the weekly ceiling it adds a `usage-limit` Cooldown until the weekly window's next reset (seven days when no reading tells when that is), and at or above the Fable ceiling one that holds back only Fable runs until the Fable limit's reset.
Setting or lowering a limit checks it at once.
A limit only keeps new runs off the slot: a run in flight is never stopped, so set the ceiling with room for what one run spends.
A failed check is reported on stderr (`usage_limit_check_failed`) and never fails the run, and a line ending in `_unreadable` names a slot whose usage file is damaged and counts as absent; without a `[usage_rates]` rate for the provider there is no estimate, and the limit never trips.
`login ls` shows each slot's limit, and `top --json` reports it as `usage_limit`.
A `usage-limit` Cooldown can be removed like any other; the slot's next run checks again when it ends.

Slots signed in to the same subscription account spend one allowance, so their readings and spend count together and each check covers all of them; give each slot its own limit.
`login ls` names the slots a slot shares its account with (`same account as slot-2`), and `top --json` lists them as `account_slots`, null for a login whose account cannot be told, which counts alone.
The slots are compared at a sign-in and at each limit check, and lend each other only what they read and spend from the first comparison on.

When the provider resets the weekly usage early, the last reading would keep closing the slots.
Tell the host, naming any one slot of the account:

```bash
silverquillm login usage-reset codex slot-1
```

That drops every reading and all spend up to now for all slots of the account and removes their `usage-limit` Cooldowns, even one you have lengthened, naming each with its end; Cooldowns of your own stay.
A Claude run in flight at that moment may still report a reading from before the reset when it ends, since Claude's readings carry no time; run the command again if that closes the slots.

On a host that lists `[model_server] gpu_slots`, a GPU Slot takes Cooldowns the same way, to keep its GPUs free for other work at set times; it is named by its `gpu_slots` value:

```bash
silverquillm gpu ls
silverquillm gpu cooldown 1 --from "Fri 09:00" --until "Fri 18:00" --note "training job"
silverquillm gpu cooldown --all --duration 3h
silverquillm gpu cooldown 0,1 --clear
```

`gpu ls` lists each GPU Slot with its state (`held`, `unusable`, `cooldown`, `busy`, `unknown` or `free`) and every Cooldown it holds, then any orphaned schedule: one kept for a value `gpu_slots` no longer lists, which holds back nothing.
`gpu cooldown` takes the times, `--duration` and `--note` of `login cooldown`, every Cooldown holding back every run.
While a slot's GPUs are still used outside the bench as its Cooldown ends (another user's job; never the bench's own run), the scheduler or the next claim extends it 30 minutes at a time, shown as `busy +N`, until the GPU is free or the extension reaches the slot's next Cooldown, which it joins; `--no-extend` makes a Cooldown end on time, and removing or editing one stops it.
For `gpu cooldown`, a value `gpu_slots` does not list is refused, except that `--clear` removes an orphaned schedule.
A model-server run passes over a GPU Slot with a Cooldown in force, and with none other free it defers like `model_server_busy`; a run already holding the slot keeps it to its end.
A host without `gpu_slots` has no GPU Slot to hold; list them, one is enough.

### Claude constructs

The Claude constructs run Claude Code 2.1.284 through `claude@1` on a Claude subscription, with the stock `karn-claude-login` plugin.
Their egress allows `api.anthropic.com` for inference and `platform.claude.com`, where Claude Code refreshes its subscription token, and they set `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC`.

```bash
silverquillm login --build-output ~/bench-builds/roster-1 --construct bare-claude-haiku
```

Enrollment runs the host's `claude auth login` in an isolated config directory, so the login is separate from your own Claude Code session and your `~/.claude` is never copied.
Sign in with the subscription account; on a host without a browser, open the printed URL elsewhere and paste the code back.
The host runs exactly one of `karn-codex-login` or `karn-claude-login` per candidate and refuses any other plugin; `login` refuses a construct without one (`candidate_requires_login_plugin`).

A run interrupted while its login was mounted leaves its slot with a pending refresh that only the plugin artifact which mounted it may settle.
Other runs skip that slot; a run bringing the same plugin artifact takes it only when no settled slot is free, and settles it first.
Settle it with `silverquillm recover RUN_ID`, naming the run in the slot's `active.json`; recovery uses that run's retained plugin artifact.
`login refresh` on that slot, or `R` in `top`, settles it the same way before signing in, with the plugin artifact that mounted it: it stops the run's container, copies the run's native sessions into its evidence, and refuses with `login_native_state_not_preserved:<reason>` when that copy failed in a way a retry could fix, so retry once the cause (such as a full disk) is fixed.
When every slot is pending, runs refuse with `login_pool_pending:<plugin-id>` until one is recovered.

Candidates need no test tooling of their own.
Every candidate container gets the bench's pinned pytest and pytest-timeout read-only at `/run/silverquillm/test-toolchain`, first on `PYTHONPATH`, so `python3 -m pytest` works on the image's own Python.
The vendored wheels in `silverquillm/karn/candidate_toolchain/` are checked against their hashes before each run and unpacked once under `<state-root>/toolchains/`; a mismatch refuses the run with `test_toolchain_integrity_mismatch`.

## Build the grader

```bash
silverquillm grader build
```

Grading imports and runs the agent's engine and cards, so it happens only in this bench-owned image: pinned base image and hashed pytest requirements, no network, your UID, a read-only root, dropped capabilities, memory and process limits, and read-only mounts of only the selected workspace, SilverquiLLM, and the grading inputs.

Grading runs on the candidate's own Python minor version.
`grader build` builds one image per pinned version, tagged `silverquillm-grader:py3.13` and `silverquillm-grader:py3.14`; `--python 3.14` builds just one.
Before launch, `run` and each batch entry read the version of `python3` in the candidate image, in a sandboxed container with no network or mounts, and select the grader built for that version.
A candidate without `python3` or older than 3.13 is refused with `candidate_python_unsupported`, and a version with no built grader with `grader_image_unavailable`; neither creates a run.
Runs never build or pull a grader.
`recover` grades on the version recorded when the run launched and never runs the candidate image; a run launched before versions were recorded is graded on the 3.13 grader.

`--grader-image` (or `SILVERQUILLM_GRADER_IMAGE`) names another local grader; it must still be one `grader build` made for the candidate's version, or the run is refused with `grader_python_mismatch`.
Every grader, including the 3.13 grader that legacy recovery and the `--image` lineage use, must carry the version label `grader build` sets; an older unlabeled `silverquillm-grader:local` is refused until you rebuild.
`--grading-timeout` (default 3600 seconds) bounds a grading pass.
A timed-out or failed grading pass records absent scores with `grading_container_failed:<reason>`, never zero.
Each record's `grading_isolation` names the grader image ID, the candidate's `candidate_python`, and the `grader_python` it was graded on.
Isolation protects the host, not score integrity: candidate code shares the pytest process that counts its results.

## Run and inspect

```bash
silverquillm run --build-output ~/bench-builds/roster-1 --construct bare-codex --benchmark smoke
silverquillm run --build-output ~/bench-builds/roster-1 --construct bare-codex --benchmark hob-medium
```

Outside the benchmark checkout, set `bench_root` in the host configuration or pass `--bench-root`.
`--budget-seconds` defaults to 86400; the supplied definition must allow at least that much time.
The budget begins at container start, including initialization.
There is no `basic`/`planned` option: benchmark files supply task and planning guidance.
The selected cards and any engine changes are the requested implementation.
`--native-telemetry codex` requires native Codex journals and the OTel relay, and refuses a definition without `CODEX_HOME`; `claude` does the same for Claude Code and `CLAUDE_CONFIG_DIR`; `none` disables the relay.
The default `auto` enables them for whichever of `CODEX_HOME` or `CLAUDE_CONFIG_DIR` the definition declares, because the Construct Definition has no telemetry field; batch entries accept the same `native_telemetry` key.
For Claude Code the relay is configured through the environment (`CLAUDE_CODE_ENABLE_TELEMETRY` and the `OTEL_*` exporter variables, prompts and tool details never logged), since Claude Code reads its exporter nowhere else; the host sets only those variables, and records them.
A `restricted` network runs its egress proxy with the candidate image's own `python3`; an image without it is refused before launch with `restricted_network_requires_python3`.

Each run retains its workspace, snapshots, stopped final workspace, grading-source decision, selected definition and plugin artifacts, sanitized observations, and independent grades under `<runs_dir>/<run-id>/`.
The immutable schema 3 record lives under `<results_repo>/results/<candidate-hash>/<run-id>/`.
Cost is API-equivalent USD, not the subscription bill.
A run's cost, recorded as `run_cost` with its `source`, is its `reported_cost`, the native CLI's own figure, whenever the CLI gave one; otherwise it is `estimated_cost`, the bench's price-table estimate (ADR-023).
Claude Code reports a figure for every request (its OTel `cost_usd`, the same total as its final `result` line), listed per request in `request_reported_costs` beside the table's `request_prices`; Codex reports none, so a Codex run's `reported_cost` is missing with `native_cost_not_reported` and its cost is the estimate.
The estimate checks each request the price table prices fully against the CLI's figure for it, and `cost_verification` counts the requests checked, unchecked and disagreeing. A disagreement, or a complete estimate whose total differs, adds `reported_cost_disagrees_with_estimate` to `cost_warnings`, and a `reported_cost` none of whose requests could be checked adds `reported_cost_unverified`; neither demotes the `reported_cost`. Haiku 5.5 has no price-table entry on purpose, so its runs rely on the CLI's figure alone.

A Claude run's `usage_wrap_up` measurement counts the usage-limit messages Claude Code put into the model's context (`near_limit`, `wrap_up`, `release`), read from the harvested transcripts. A run with any is still a counting run; analyses decide whether such runs differ. Its counts are a lower bound (`partial`) when a transcript went unread or OTel saw a request or tool call no transcript holds; a malformed note is counted as `unknown` and named in its `diagnostics`, never in a cost reason.

Every run's `executed_code` measurement counts the commands its shell tool calls ran that execute code, by kind (`pytest`, `python_file`, `python_module`, `python_inline`, `other_file`, `other_inline`, `task_runner`), never their text. Programs known to only read count nothing, and a call the reader does not plainly understand is unparsed, never assumed harmless. It is `partial`, a lower bound, when a transcript went unread or a call was not plainly readable, such as a Codex script that computes its command (`shell_call_unparsed`, counted in `unparsed`), and missing for a model-server run, whose relay does not read commands.
`cost_breakdown` beside it tallies tokens and USD by type: uncached input, cache reads, cache writes, 1-hour cache writes (Anthropic prices them above the 5-minute ones), and output.
Every cost is a standard-tier equivalent, whatever tier served the request: each priced request carries `rate_basis: "standard"`, Claude requests keep their transcript `speed` and `service_tier`, and Codex requests keep `requested_service_tier`, the tier Codex put in its request (`mixed` when a thread used several). Codex never reports the tier the server applied.
Agent turns count model responses plus tool calls; missing measurements remain null with an explanation.
Any Codex version counts: a run is never marked partial for its version, only `native_version_unknown` when no stream names one. Qualification is an optional offline check of a new version's journal and telemetry against scripted ground truth, without credentials: `silverquillm qualify codex-telemetry --image IMAGE --native-version VERSION --output DIR`; 0.153.4, 0.157.1 and 0.159.0 have committed proofs. Records written before 2026-11-29 carry `native_version_not_qualified` for other versions.
Claude Code runs are read from its session transcripts, subagents included, with the OTel stream as a cross-check; a compaction's own request appears only in OTel.
Each OTel request is reconciled with its transcript response on uncached, cache-read, cache-write, and output tokens and on the model; a disagreement or a missing field keeps the transcript's values and marks the measurements partial (`otel_usage_conflicts_with_native`, `otel_model_conflicts_with_native`, or a `…_comparison_unavailable` reason); two transcript responses claiming one request id are flagged `native_request_identity_reused`, and repeated OTel reports of one request count once, flagged `otel_request_observations_conflict` if they disagree in tokens, model, speed, query source, or cost.
Any Claude Code version counts: a run is never marked partial for its version, only `native_version_unknown` when no stream names one. Qualification is an optional check of a new version; 2.1.284 (smoke run 93ffaa74 on `bare-claude-haiku`) and 2.1.293 (fra-hard-v2 run 713711cb on `bare-claude-haiku55-medium`) have committed proofs.
Qualify a version from a real run whose relay was on: `silverquillm qualify claude-telemetry <runs_dir>/RUN_ID --out proof.json` checks that both streams agree request by request, and rejects every disagreement the runtime reconciliation flags; it exits nonzero unless the run qualifies; a qualifying proof committed with that run's `observations.events.jsonl` under `tests/fixtures/karn_observations_claude_<version>/` is replayed by the tests.
FDN coverage lists tested and uncovered cards explicitly.
Run metadata fingerprints the actual host grading suites, test helpers, and replay identity maps; unavailable hashes remain explicit observations.

After the host confirms that workspace writers stopped, successful collection preserves the final workspace.
A missing or incomplete collection is recorded with its reason.
`git-history.bundle` preserves the trusted staging commit and available agent commits through a fresh host-owned repository; candidate hooks, remote credential configuration, and object alternates are excluded.
`git-history.json` explains a missing or incomplete history artifact.
If its engine cannot load, grading can use a retained usable snapshot; `grading-source.json` records the reason and chosen source.
Symlinks, files over 32 MB, and non-regular files are never copied; they are listed as `omissions` and do not disqualify a workspace.
Only an unreadable `engine/`, `cards/`, or `test_utils.py` source is an `error` that sends grading to an earlier snapshot.
A failed process, deadline, or interruption still permits grading after the host confirms that workspace writers stopped.

Telemetry normally reaches the host through the run's restricted Docker relay.
`--collector-host` can select the local bind address reachable from Docker when automatic hostname/bridge detection does not fit the host's topology.
Only the relay's fixed telemetry POST route is available in addition to the definition's allowed HTTPS hosts.

### Review runs

A run of `fra-review` reviews one Review Item instead of implementing cards, so it names the item (see [the code review benchmark](specs/CODE-REVIEW-BENCHMARK.md)):

```bash
silverquillm run --build-output ~/bench-builds/roster-1 --construct bare-codex --benchmark fra-review --review-item r01
```

In a batch the entry carries `review_item = "r01"` beside `benchmark = "fra-review"`.
Either is refused without an item, and an item is refused on any other benchmark; the Results Repo must hold the item and its test results.
Before it takes a login, the run stages the item once and discards it, so an item that is not ready is refused with no run directory.
The construct needs a Workspace mount and exactly one writable output mount, where it leaves `findings.json` (a file the definition may not declare as its own result), and no mount, declared file or `CODEX_HOME` inside its Workspace, which is mounted read-only.
Nothing is graded, so no grader image and no grader's Python probe is needed. The record holds the Findings in `run_metadata.review`; a run whose Findings are missing or malformed is `failed` at stage `findings`.
A Findings file that quotes a secret of the run's login is recorded as malformed and none of it is kept.
`recover` works as for any run but keeps no Findings. `regrade` and `grading-inputs` refuse the benchmark, and `results archive` skips its records.

## Batches

Write `batches/hob-learning.toml`:

```toml
format = "karn-v5"

[[runs]]
build_output = "/tmp/bench-codex-build"
construct = "bare-codex"
benchmark = "hob-medium"
budget_seconds = 86400
```

```bash
silverquillm scheduler --once --replay-without-state hob-learning
silverquillm queue ls
silverquillm top   # needs the monitor extra: pip install -e '.[monitor]'
```

In `top`, every action has a key and `?` lists them; `--no-mouse` leaves the mouse to the terminal for selecting text.
Without a terminal (an agent's shell, cron), `silverquillm top --json` prints one snapshot of the same facts: each live run's stage, needs-recover reasons and Batch, the queue, every Login Profile's state and Cooldown Schedule, the dispatch mode and the queue ledger's status. It reuses the Monitor Cache under the state root, so once the cache is written a call reads only the records whose files changed; before the first write, each call reads every record. `--rebuild-cache` builds the cache again from nothing, as opening `top` does: the rebuild itself reads every record, and it exits 1 naming the lock when another writer holds it. An open `top` takes up a rebuild another call wrote at its next poll. Rebuild to clear a cache error the dashboard keeps showing; a record is never edited, so a changed record is a reason to stop and report, never to rebuild. The monitor polls, caches and reports each location as given, anchored to the working directory and never normalised, so the kernel resolves `..` and links on every open: for those, a path such as `missing/../state` or `locked/../state` whose component before the `..` is missing or cannot be searched names nothing, never the sibling `state`. Live output is redacted with the Login Profile the runner uses, and is withheld while that profile's stored login cannot be read; a Net Card Score is shown only while the bench checkout is reachable as given. The slot actions and GPU Slot schedules resolve their paths themselves, which is tracked in #313.

On a host whose batch directory already has a queue ledger (`queue.json`), a new batch needs no flag: the scheduler, running or not, records it and starts it after every batch queued before it.
The flag is needed only the first time a scheduler serves a directory (with no ledger yet, the scheduler cannot tell a new batch from one whose state was lost) and to restart a batch whose state file was lost from entry zero. The scheduler warns about each batch it skips and why.
Subsequent invocations resume from the recorded cursor; omit the acknowledgement flag.
Keep backups and drafts of batch files outside the batch directory: every `*.toml` file in it is a submission, and a renamed file is a new batch.
The scheduler automatically fills every free eligible Login Pool slot, including multiple runs from the same batch, with no concurrency flag.
The host configuration's `max_live_runs` caps the host's live runs across every pool, counting each live run once, whether the scheduler's own live runs or a run container running on the host shows it (so a direct `silverquillm run`, a run whose worker died and another scheduler's runs count too; when Docker cannot be read, the scheduler's own count stands and the scheduler logs it): while they reach it no entry starts, in any Batch, and the scheduler rereads it every pass, so editing it needs no restart; lowering it never stops a run, and a configuration it cannot read starts nothing until it is fixed.
It starts entries in file order and rereads later entries before starting them. Among batches whose next entry can claim a slot, queue order takes priority: the order the scheduler first recorded each batch, not the file names.
A batch whose next unstarted entry cannot claim a slot stays pending while other batches can start; later entries in that same batch wait their turn.
Released slots can take another entry while an earlier run is still grading, so runs can finish out of order.
Candidates without a login plugin run at most one at a time within the scheduler.
An optional timezone-aware `not_before` applies to a whole batch.
An optional `slots = [6, 7, 8]` applies to a whole batch too: each of its runs takes only those slots of its own login pool (`slot-6`, `slot-7`, `slot-8`), the lowest free one as usual, and waits for one of them rather than taking another. Slot numbers run from 1 to 10^59 − 1, so that `slot-N` fits a slot name's 64 characters; a larger one makes the batch invalid. A waiting restricted batch holds back later batches only from the slots it names. Editing `slots` reaches an entry that is waiting for a slot: the scheduler re-reads the restriction on every pass and tries the entry again, in queue order, as soon as it changes, reporting an edit that makes the batch invalid once in its log. A run already starting keeps the restriction it started with: its worker takes the batch's `slots` when the scheduler starts it, a few seconds before it acquires a login, and an edit in that window does not reach it (the run's record names the slot it used, in `login_profile`). `top --json` does not show a starting entry, so for a cutover that must reach every run, drain the scheduler (`silverquillm queue drain`), wait for it to exit, edit the batch, then `silverquillm queue resume` and start the scheduler again. Queue order between restricted batches holds while entries wait: an entry whose slot frees keeps its place until the scheduler tries it again, so a later batch's entry that is already starting cannot take that slot first. An edit is the exception: when a waiting entry's `slots` is edited to a slot that a later batch's entry or launch group is already starting on, or an entry already freed for its retry is edited, the later one may take that slot first. The earlier entry then waits for the next free slot, which shows in the start order. A named slot that is not enrolled is skipped with a warning; a batch naming none that is enrolled, on an empty pool too, stays pending as unavailable (`login_slots_not_enrolled`) until one is. Runs without a login pool ignore it.
Entries may form a launch group with the same `launch_group = "pair-3"` label on contiguous `[[runs]]`: they start together only once each holds a login, in entry order, and never one without the others, so paired runs share the host and the moment. A group waits until each member could take a different slot under its own model's Cooldowns, and later entries of that pool wait behind it. Editing the batch's `slots` applies to a waiting group as to any waiting entry. A group that can never start, because it needs more slots than its pool has enrolled (of the batch's `slots`) or more live runs than `max_live_runs`, is recorded failed with a warning instead, the queue goes on, and `scheduler --once` fails. If a member fails before the launch, every member is recorded failed with the batch continuing; if one fails without running after the others launched, the others continue and every member's state row carries `launch_group_broken: true` (`queue ls --json`; `top --json` lists the batch's `broken_launch_groups` by label, and `broken_launch_group_starts` with each one's recorded first entry, so a reused label stays two groups).
A group waits for its slots without holding the host: when it fits `max_live_runs` but not the places left, later batches start in the places that remain, and the group is tried again once a capacity poll finds places for all its members. Meanwhile it keeps its claim on the slots its members could take only if the scheduler can read its pool from the build's `constructs/<construct>/definition.json`. The scheduler reads that file as metadata only, at the path the run's own loader would use (a valid construct name, inside the build, no symlinked directory on the way): a regular file of bounded size, read without blocking and checked field by field. Any failure means the pool is unknown, and later entries of its pool may take those slots first. A group's claim counts each member's model: the model its worker reported, else the one its definition names in `CONSTRUCT_MODEL`. A member whose model is known by neither, including one whose definition names no model, claims no slot, though it still takes part in the group's attempt once there is room, so a slot closed to every known member's model by a model-scoped Cooldown stays free for other work. If `max_live_runs` is lowered below a waiting group's size, the group is refused only once the batch is edited or the scheduler restarts; until then it, and the rest of its batch, wait. A later single entry of the same pool also waits behind a waiting group whenever its lowest free slot is one the group could take, even if another slot it may use is free: give overlapping batches disjoint `slots` to avoid this. A group whose members turn out to need a resource other than one login pool (a busy GPU, relay or second pool shows it as much as a selected login does), or whose member's worker exits before the launch, is recorded failed and the batch goes on.

Editing a batch while it has a pending launch group is unsupported. The scheduler re-reads a waiting group's batch before trying it again, but once the group's members are starting (acquiring logins one after another, a few seconds per member), the group launches, or is recorded failed, on the slots and entries it started with, whatever the batch says by then. Such a launch shows in the members' state rows (`login`, `spec`) and their records' `login_profile`. To change a pending group: `silverquillm queue drain`, wait for the scheduler to exit, edit the batch, `silverquillm queue resume`, and start the scheduler again. If a group did launch on superseded slots or entries, compare its rows with the batch and exclude the runs that do not belong in the comparison. Reusing a label for a later group is safe: each group's rows carry `launch_group_start`, the entry index of its first member, and a broken group marks only its own rows. Never relabel an entry that has already started: a group that includes one would start only part of itself, so its unstarted entries stay pending, the scheduler warns `launch_group <label> includes entries before entry N, which already started`, and `scheduler --once` fails with `launch_group_spans_started_entries`. To recover, edit the batch so no launch group includes a started entry (remove the label from the started entries, or give the pending entries a label of their own, at least two of them); the next pass starts them. Started entries' state rows are never changed.
Failed entries retain their data and the scheduler continues.

`--once` fills currently eligible slots and waits for the runs it starts, refilling available slots as it goes.
Once none of its own workers remain, it returns if the remaining entries are blocked, including by externally busy slots, cooldowns, or a future `not_before`.
Omit `--once` to keep serving the queue and retry those entries on later passes. A direct `run` still waits for a busy slot.

On restart, the scheduler checks every run left active by a crashed scheduler for recovery. A run still owned by a live worker is left alone while other eligible work proceeds.
Recovery confirms that its container has stopped, removes only resources carrying that run's ownership label, preserves available measurements/workspace, and records the interrupted outcome without replaying the model task.
Keep both batch state and local run artifacts for this recovery.
If an immutable record already exists but its writers were unconfirmed, successful reconciliation appends a linked recovery observation and preserves the original record bytes.
The record itself and the queue carry `recovery_of` and `execution_run_id`, so a reader of the records tells this additional observation apart from another model execution.
Each host maintains its own queue and login state.
A scheduler interrupted before a run wrote its `run-input.json` never launched that run; the entry is recorded as failed with `interrupted_before_launch` and the batch continues.

`silverquillm recover RUN_ID` recovers a direct run the same way, from its retained artifacts and without the candidate image.
It refuses a run whose container is still running unless `--stop` is given, and refuses a run another process is still executing.
Recovering an already recovered run returns the existing record.
SIGTERM and SIGHUP interrupt `run`, `scheduler`, and `recover` like Ctrl-C, so the workload is stopped and the interrupted outcome recorded; a grading or probe container in progress is killed and removed rather than left running.
The scheduler stops dispatching, interrupts its active workers, and waits for them to finish cleanup and state updates before releasing the queue lock.
One worker that is interrupted, or one run that ends `interrupted`, stops the whole scheduler the same way.

To stop launching without interrupting anything, pause or drain instead of signalling:

```bash
silverquillm queue pause    # no new runs; runs in flight finish; the scheduler keeps serving
silverquillm queue drain    # pause, and the scheduler exits 0 once no run is in flight
silverquillm queue resume   # launch again (start the scheduler again after a drain)
```

Both persist in the batch directory's `control.json` across scheduler restarts until `queue resume`, and `queue ls` and `top` show them. A finished drain leaves dispatch paused. The operator procedure is in the Results Repo runbook, `runbook/operations.md` ("Pause, drain and resume"; snowfoxbuilds/bench-results#20).

### Recovery guarantees

- Recovery never runs the workload again, never needs the candidate image, and never changes a published record.
- A record is retained in the run directory before it is published: `run-record.json`, or for a linked recovery `recovery-N/run-record.json`, which recovery finds by directory name and never through a path read from a file.
  Record writes wait up to 120 seconds for concurrent writers; on timeout, `recover` or a later scheduler pass publishes that same retained record under the same id, without recovering or grading again.
  A retained record is never rewritten.
- A stopped record, one whose workspace writers were confirmed stopped, is final: recovery only publishes it if it is not published yet.
- An unconfirmed record, one with `workspace_stopped: false`, stays the run's original observation whether or not it was published.
  Recovery stops the workload, settles the run's own login, and grades once, all before it needs the results lock.
  It then retains a single linked recovery under its own stable id, with `recovery_of` and `execution_run_id` naming the original run, and publishes the original unchanged before the linked recovery.
  If either publication is blocked, or recovery is interrupted anywhere after the linked recovery is retained, the next `recover` or scheduler pass publishes whichever of the two is still unpublished, with the same ids and without grading again.
  An interruption before the linked recovery is retained leaves nothing to reuse, so the next recovery grades again.
- Authentication is settled separately from the record.
  A run whose login harvest failed (`login_harvest_failed` or `login_harvest_pending` in its execution) still owns the profile's pending login after its record is written.
  Before `recover` returns any stopped record, it checks whether this run owns the pending login and, if so, settles it under the login lock with the exact plugin artifact retained in the run directory, preserving the run's native sessions into its own evidence first.
- Recovery never settles or harvests another run's pending login: that run's container may still be live, and its native state belongs to that run's own evidence.
  Recovering that run, or the login's next run, settles it.
- Settlement never blocks publication.
  If it fails for any reason, a busy login included, the record is still published and the pending login is kept; `recover` prints the final record and exits non-zero with `login_settlement_pending:<reason>`.
  Run `recover` again once the cause is fixed.
- In a batch, a recovered row takes its execution status and recovery linkage (`recovery_record`, `recovery_of`, `execution_run_id`) from the linked recovery as soon as it is retained, even while publication is still blocked, and is marked `record_write_pending` or `login_settlement_pending` until a later scheduler pass finishes publication or settlement.
  These retries read only the batch state, so they continue after the batch file is removed, and the batch's other entries keep running.

### Records affected by the former scheduler bug

Before this fix, a scheduler that hit a busy results repository while recovering a running row marked that row `failed` with `recovery_failed:record_write_pending` and never published its record.
To find affected rows:

```bash
grep -l 'recovery_failed:record_write_pending' batches/state/*.json
```

For each such row, run `silverquillm recover RUN_ID` with the same `--results-dir`, `--results-repo`, `--state-root`, and `--bench-root` the scheduler used.
A plain recovery publishes the retained `run-record.json` unchanged.
A linked recovery never wrote its link, so `recover` reconciles the run once more and publishes a single linked record; the earlier unpublished `recovery-N/` directory stays as evidence and is never published.
Neither path replays the model task.
The batch state row is not rewritten and still reads `failed`; the published record is authoritative for that run's outcome.

## Reading results

- The stub workspace already passes 14 of hob-medium's 69 target cases, so read card correctness against that floor.
- `fdn_regression.complete` is always false on hob-medium because the coverage ledger lists uncovered FDN cards; filter on the coverage fields instead.
- For smoke, fra-hard-v2 and later benchmarks, read the Net Card Score, derived from a record's per-test outcomes; new records name their suites `target`, `fdn` and `engine`, while older records keep `card_correctness`, `fdn_regression` and `engine_regression` (grilling 2026-10-14).
  `silverquillm net-card-score PATH...` prints it as one JSON line per record or re-grade, for a record directory, a re-grade output, or a directory of either such as `results/` or `regrades/<hex>/`; each line names its `scoring_data_digest`, or says why the score is unavailable. A score depends on the bench checkout's scoring data, so state that digest beside the grading-inputs digest.
- The Test Harvester reads only records that point into the historical `docker/` tree, so Karn records do not yet feed agent-test promotion.

## Historical records

Schema 1 records and their identities, including `legacy` and `ozolith-v1`, keep their existing meaning and stay readable without Ozolith; every `ozolith-v1` record carries its vendored bundle.
The shared record reader accepts both schemas; new records do not invent a historical mode or leaderboard flag.
Candidate Bundles can no longer be run, promoted, or published; rebuild an old candidate as a Karn construct to run it again.
Batch files and state in the Candidate Bundle format are shown as unsupported and never run or rewritten.
`legacy resume` replaces a prior leg's `prompt.md` and `run_manifest.json` with fresh files instead of writing through links, and refuses a prior leg whose `prompt.md` is a link or whose `workspace_final` holds a FIFO, socket, or device.
The historical `--image` lineage remains under `silverquillm legacy`; `legacy rescore` grades with the authoritative `test_utils` in an isolated copy, so re-grading an old run can change its numbers without touching stored records.

## Re-grade retained runs

After Audited Tests or other grading inputs change, re-grade the runs already recorded instead of rerunning them. From the results repository, publish into the directory named by the digest being graded on:

```sh
cd ~/bench-results   # the results repository checkout (results_repo in the host configuration)
hex=$(silverquillm grading-inputs hob-medium | python3 -c 'import json, sys; print(json.load(sys.stdin)["digest"].removeprefix("sha256:"))')
silverquillm regrade --benchmark hob-medium --out "regrades/$hex"
```

Any other `--out` inside the results repository is refused; outside it, any directory works as scratch output.

- Each run is graded again from the workspace it was graded from (`grading_source.selected`), found under `--results-dir/<run-id>`, on the grader image its record names, with the same container isolation as a run. A record's artifact pointers are not followed, so a record from another host never chooses what is mounted.
- Nothing in the results repository or the run artifacts is written; an `--out` that overlaps either is refused, except the results repository's `regrades/<digest hex>/` for the grading inputs being graded on (`silverquillm grading-inputs BENCHMARK` prints that digest), where re-grades are published. `--out` holds `<candidate-hash>/<run-id>.json` per run, with the new scores in the record's `scores.json` shape, the record's own counts and grading-inputs digest, the new digest, and a digest of the grading code.
- Every read and write under `--out` goes through directory descriptors that never follow a link. A candidate directory that is a link, or that is replaced while a run grades, fails that run with `regrade_output_unsafe:…` and nothing is written through it; an existing output file that is a link is replaced, never followed.
- `summary.json` and the table compare mean pass rates before and after per cohort, and, for a benchmark with scoring data, give each cohort's mean Net Card Score after the regrade (`net_card_score`: the means of the score and of each count, over `scored_runs`) under the summary's `scoring_data_digest`: one candidate whose runs were originally graded on one grading-inputs digest. Original scores from different digests are never averaged together, and a run whose original digest is unknown is its own cohort, named by run id. Each suite reports `paired_runs`, the runs observed both before and after, which both means cover. The table's `graded on` column shows the cohort's original digest.
- `--run` narrows by run-id prefix and `--candidate` by candidate-hash prefix; a prefix that matches nothing is an error. `--workers` grades runs concurrently (default 2).
- Excluded runs (see [Exclusions](#exclusions)) are graded like any other but left out of every cohort; the summary lists them under `excluded` with their reasons and notes, and the command prints them beneath the table. Exclusion files are read on every invocation and never stored with a run's output, so adding or deleting one changes the next summary even when every output is reused. A malformed or misplaced exclusion file stops the regrade before anything is graded.
- A run with no run artifacts on this host, such as another host's, is graded from its workspace archive in the results repository instead, which is rebuilt and verified against the record first, in a scratch directory under the system temp dir (`TMPDIR`) rather than `--out`; the output's `source.workspace` says which (`run_artifacts` or `results_repo`).
- Grader images are built per host, so another host's recorded image is normally absent and its runs are skipped with `grader_image_unavailable`. `--substitute-grader` grades them on this host's grader for the recorded Python; the output's `grading_isolation` names the image used and `grader_substituted_for` the recorded one.
- A run whose workspace or grader image is unavailable is skipped with a reason. A record whose `grading_inputs` is not an object, or whose digest is neither absent, null nor a `sha256:` digest, is skipped as `invalid_record` before grading, because the digest keys its cohort. A run whose grading fails keeps the error in its output file, the others continue, and the command exits 1.
- A rerun reuses an output only when it is a complete success graded on the same inputs and grading code by the image this invocation grades with (under `--substitute-grader`, only an output substituted for the same recorded image), its identity and copy of the record's scores still match the record, and its scores satisfy the record score invariants. Anything else is re-graded, only for that run, and its file is rewritten: a cache file that is not a regular file (a FIFO is opened without blocking), cannot be decoded, or fails any check is a miss, never an error; `--force` grades every run again. New scores that break the invariants are a per-run error (`regrade_scores_invalid`), never an output. Ctrl-C, SIGTERM and SIGHUP remove the grading containers still running, and write no partial output.

## Shared results repository

Several hosts write to the same bench-results repository. Records never collide, since each has its own path, so pull before a batch and push its records after. Every record, workspace archive and exclusion the bench writes there is write-once; a published re-grade under `regrades/<digest hex>/` is the exception, rewritten when that run is graded again (a cache miss or `--force`).

### Workspace archives

Each run archives its graded workspace beside its record, as a diff from its benchmark input's staged baseline under `baselines/` (see ADR-015), after rebuilding it and checking it against the record's grading digest.
The outcome is kept in the run artifacts as `results-attachments.<run-id>.json`; a failed archive never affects the record.
Records from before archives, or whose archive failed, are backfilled on the host that holds their run artifacts:

```sh
silverquillm results archive --dry-run
silverquillm results archive
```

A record whose run artifacts are elsewhere is skipped (`run_artifacts_unavailable`), as is a run with no graded workspace; anything that fails verification is `refused` with its reason, and the command exits 1.
Commit `baselines/` and `workspaces/` with the records.

### Exclusions

An exclusion file, `exclusions/<candidate-hash>/<run-id>.json`, leaves a run out of every analysis; nothing edits its record.
An analysis may also select runs by their recorded attributes, such as a subagent policy over `subagents`, under criteria it states and publishes with its own results (the Results Repo runbook, snowfoxbuilds/bench-results#20); that selection is the analysis's alone and is never written as an exclusion file, so two analyses can decide differently about the same run while an excluded run stays out of both.
The run writer adds one when a rule fires on an observed fact: `host_failed` or `never_executed` (zero agent turns).
Subagent use is a run attribute, not a rule (#230); records from before that change may carry `subagents_used` or `subagents_uncounted` rule exclusions, which stay.
An unknown measurement never excludes a run: absent, null or empty measurements, or an unknown turn count, leave it in.
Exclude anything else yourself, with a note a later reader can check:

```sh
silverquillm results exclude RUN_ID --reason pilot --note "predates the #92 workspace fixes"
silverquillm results exclude RUN_ID --reason superseded --superseded-by RETRY_ID --note "rerun after the host outage"
```

Reasons are `subagents_used`, `subagents_uncounted`, `never_executed`, `host_failed`, `superseded` (requires `--superseded-by`), `benchmark_defect`, `pilot` and `other`.
An exclusion is written once; to change one, delete its file and exclude again, and git history keeps the trail.
`silverquillm results check` lists records a rule excludes that have no exclusion (`--write-rules` writes them) and exclusions whose record or superseding record is missing, exiting 1 on either.
`silverquillm results exclusions` prints every excluded run with its reason and note: a results table lists these beneath the included runs.
