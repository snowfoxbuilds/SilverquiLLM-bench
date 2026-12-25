Status: DRAFT
Last updated: 2026-11-29

# Karn Benchmark Contract

The bench consumes Karn v4 and v5 Construct Definitions through an independent execution host and evaluates implementations produced in the Workspace.

## Context

Karn owns the runnable definition and its build process.
The bench owns Benchmark Runs, task presentation, harvesting, Audited Eval, and observations used to learn from runs.
This page defines the bench's consumer contract; Karn's [Construct Contract](https://github.com/snowfoxbuilds/ozolith/blob/main/docs/specs/CONSTRUCT-CONTRACT.md) and [Construct Wire Format](https://github.com/snowfoxbuilds/ozolith/blob/main/docs/specs/CONSTRUCT-WIRE.md) own the producer interface.

## Design

### Purpose and retained observations

The goal of this integration is to collect data, learn from it, and improve candidates and benchmark tooling (grilling 2026-09-26).
It does not build a leaderboard eligibility system.
Completed, unsuccessful, interrupted, and partially observed runs remain useful evidence.
Record what ran, the available implementation and grades, Reported and Estimated Cost, Agent Turns, execution outcome, and observation completeness without reducing those facts to a single eligibility verdict.
Missing measurements are explained; they do not become zero and do not cause the available data to be discarded.

The analyst chooses comparisons and filters appropriate to the question being investigated.
Collection and retention do not depend on a publication or leaderboard gate.
For Karn execution and observations, this page takes precedence over the older entrypoint-specific runner and telemetry descriptions.

### Candidate and build boundary

A Karn Benchmark Candidate is the selected immutable image paired with its Construct Definition, version 4 or 5.
Karn's `karn build` emits only v5; intake validates each definition against the vendored schema its `definition_version` names, so earlier v4 build outputs still run, and it never migrates one (operators use `karn definition migrate`).
The two versions differ only in the version number and in renaming the `vehicle` mode to `bastion`; the bench runs `automaton` definitions alone.
The complete definition matters: different runtime selections can use the same image.
The bench verifies the supplied definition and selected image before execution and records the selected runtime configuration.

Building is an explicit operation completed before the Benchmark Run begins (grilling 2026-09-26).
Karn resolves and builds the candidate; the bench consumes the resulting build output and does not rebuild from a recipe when a queued run starts.
Image and definition selection are fixed for that run, and build time is outside its execution budget.
Recipes and other build sources provide provenance; they do not substitute for the artifact actually executed.

The candidate hash binds a result to the exact definition and image that ran, so a candidate's recipe need not be committed: a `--worktree` build, or one whose image has no `karn.config.revision` label, runs like any other (grilling 2026-11-16).
The record keeps the recipe revision, a commit or Karn's dirty marker, so a reader can tell a recipe that can be read back from one that cannot.
The bench's own sources are not hashed and grade the run, so they must be committed (#116): the bench checkout that runs and grades, and the one holding the benchmark data, must have no change to a tracked file and no untracked file under `silverquillm/` or `benchmarks/`.
Ignored files and untracked files elsewhere, such as scratch notes, worktrees and run artifacts, do not count.
`run` and `scheduler` refuse a run whose bench sources break this before any evidence exists, unless the operator passes `--allow-dirty`.
Every new record carries its provenance: the host label (`SILVERQUILLM_HOST_LABEL`, else the host configuration's `host_label`, else the hostname; grilling 2026-10-14), the commit and dirty state of both checkouts, the recipe revision, the Karn version from the image's `karn.version` label (grilling 2026-11-16), and any overridden reasons; the grader image is already recorded under `grading_isolation`.

### Independent execution

The bench launches the candidate directly, without an Ozolith Node Daemon (grilling 2026-09-26).
The bench owns scheduling, Workspace staging, User Prompt delivery, run launch, timeout enforcement, harvesting, and evaluation.
Karn configuration selects the container command, initializer, bootstrap, declared mounts and files, and required runtime facilities.
The benchmark host honors that selection.
Every container the bench creates runs with Docker's `runc` runtime, whatever the host's default runtime: no container needs a GPU, so every host runs candidates the same way (grilling 2026-11-16).

Karn allows an Automaton to omit a polling controller (grilling 2026-09-26).
A controller is needed for automatic scheduling, not direct execution; controller-free execution requires no new wire-format field.
Externally launched execution does not suppress authentication or other selected lifecycle hooks.

The first supported facilities are ordinary Docker, account bootstrap, temporary Workspace/input/output mounts, Codex and Claude subscription login, and restricted networking for model and authentication access (grilling 2026-09-26).
A pi construct may also declare a local model server the bench starts for it ([Local Model Server](LOCAL-MODEL-SERVER.md)).
Admission is not tied to a hardcoded model list.
The integration does not require an exhaustive rejection layer for every facility outside this initial implementation (grilling 2026-09-26).
The bench does not create a production issue claim or acquire authority to publish a pull request merely to execute a benchmark task.

### Implementation-only runs

The code review benchmark is the one exception: its runs ask for a review of a finished implementation and never for code ([Code Review Benchmark](CODE-REVIEW-BENCHMARK.md)).
Every other Benchmark Run in the new integration asks the candidate to implement the benchmark's problem set in its Workspace (grilling 2026-09-26).
The candidate need not produce a PR title, PR description, Decisions Section, commit message, or structured Implementer proposal.
Missing PR metadata is not a contract failure.
The bench imposes no production test, documentation, or lint workflow gate before accepting the implementation for evaluation.

Audited Eval grades the harvested Workspace against the host-side grading suites.
Candidate-written tests are artifacts and do not replace the grading suites.
The candidate may run available tests while implementing; iteration remains the candidate's responsibility.
The bench mounts a read-only test toolchain into every candidate container and adds it to `PYTHONPATH`: pinned, hash-checked pure-Python wheels of pytest and pytest-timeout vendored in the repo, so `python3 -m pytest` works on whatever Python the candidate image provides (grilling 2026-09-28).
Candidates stay generic: the bench never requires a construct to bake its test tooling.
Container termination and declared result files describe execution, while Audited Eval describes implementation correctness.

### Review runs

A Benchmark Run of the code review benchmark reviews one Review Item and is never graded ([Code Review Benchmark](CODE-REVIEW-BENCHMARK.md)).
It takes the same path as every other run: login, telemetry, Usage Limits, cost and recovery are unchanged. What differs (grilling 2026-12-22):

- The run or Batch entry names the item as `review_item`. A review without one, or an item on any other benchmark, is refused when the command or Batch is read; the item is staged once and discarded before a login is held, so one that is not ready is refused with no run directory.
- The Workspace is mounted read-only whatever access the definition asks for, and `execution.host_configuration.workspace_read_only` records it. A definition without a Workspace mount the container sees, one by which the host would mount or write anything below the Workspace (a mount, a declared file such as the bootstrap's handoff, or `CODEX_HOME`), or one without exactly one writable output mount, is refused before a login is held. So is one that declares the output mount's `findings.json` as a file of its own, since the host would record a declared result past the check for login secrets.
- The container gets no test toolchain and no `PYTHONPATH` from the host, and the run needs no grader, so neither its image nor the grader's Python probe, and no snapshots, baseline reference grade or Workspace Archive.
- Once the container has stopped, the host reads `findings.json` from the output mount: a single-linked regular file of at most 1 MiB, through no link. Nothing else there is read as Findings. A file that quotes a secret of the run's login, as written or behind JSON escapes, is malformed for one fixed reason and nothing of it is recorded; so is any file when the login's harvest did not finish, because a rotated secret may then be unknown.
- The record's `run_metadata.review` holds the item and its Findings, or why there are none; `grading_source` is null and every suite is missing for `review_run`.

A review is `completed` only with valid Findings.
One that exited cleanly with missing or malformed Findings is `failed` at stage `findings`; a review that ended any other way keeps that status, with whatever Findings it left recorded.
Recovery settles an interrupted review's login as for any run, grades nothing and reads no Findings: an interrupted review counts for nothing and is never judged. Its status stays `interrupted`.
A recovered review, and one that was never staged, whose container was not confirmed stopped, or whose harvest was interrupted or broke off has no `review` block.

### Grading isolation

Grading imports and runs code the candidate wrote, so it never executes on the benchmark host.
Every engine-viability probe and grading pass runs in a bench-owned grader image, built explicitly and referenced by image ID, with no network, the operator's UID, a read-only root, dropped capabilities, resource limits, an allowlisted environment, and read-only mounts of only the selected Workspace, SilverquiLLM, and the grading inputs.
A run refuses before launch when the grader image is missing; it never builds or pulls it.
Grading runs on the candidate's own Python minor version (grilling 2026-09-28).
Before launch the bench reads the version of `python3` on the candidate image's default `PATH`, in a container locked down like the grader, and selects the grader image built for that minor version from a pinned base.
A candidate without `python3`, or older than 3.13 (the floor SilverquiLLM itself requires), is refused as `candidate_python_unsupported`; a supported version without a built grader is refused as `grader_image_unavailable`.
The Run Record states the candidate's Python version, and SilverquiLLM's tests run on every minor version that has a grader.
The grader also runs two suites that are shown or compared and never scored: a Workspace's own whole `pytest` run, and one host-supplied test file with only the host's Test Interface beside it (grilling 2026-12-22).
The Workspace's run uses the grader's own pytest, without pytest-timeout, so a per-test timeout in the Workspace's configuration does not apply and only the whole suite has a deadline.
A suite that is cut short, leaves out a test it collected, or runs nothing is an error, never a partial result.
Nothing is mounted writable: the result returns as one size-capped, framed line on the container's stdout and is untrusted data, accepted only in the exact evaluation shape with bounded counts; a timeout, failure, oversized or rejected output records absent grades with the reason.
Each Run Record states its grading isolation and grader image ID.
Isolation protects the host's files, credentials, and network; it does not make scores tamper-proof, because candidate code shares the process that counts its results.

Planning and task guidance belong to each benchmark's instruction data, including the distinct hob-easy, hob-medium, and hob-hard benchmarks (grilling 2026-09-26).
New Karn runs have no separate basic/planned task-variation selector.
The benchmark's own guidance determines what the candidate is asked to do; historical Benchmark Mode values retain their original meaning.

### Subscription authentication

The first usable integration supports Codex subscription authentication (grilling 2026-09-26).
Resuming benchmarking does not require switching the Reference Candidate to separately billed API-key authentication.
The benchmark host reuses the existing Karn login plugin for preparing authentication before launch and persisting refreshed authentication after container stop (grilling 2026-09-26).
The bench supplies its host integration and does not replace the plugin's authentication parsing, refresh persistence, or recovery behavior.
The first real run validates this integration with a real device-authorization enrollment; the bench does not further replicate Karn's Node Daemon secret store, setup marker, or process environment, none of which the plugin relies on (grilling 2026-09-26).
As the Node Daemon does, the host kills a plugin process whose request timed out rather than reading its late reply, and admits the plugin's returned mounts only as an extension of those it passed: the passed mounts unchanged, each new source inside that plugin's own state directory, and no target overlapping another (grilling 2026-09-26).

Claude subscription authentication mirrors Codex through Karn's `karn-claude-login` plugin (grilling 2026-09-28).
The host accepts exactly the `karn-codex-login` and `karn-claude-login` plugins and refuses any other.
A Claude profile is enrolled through a fresh `claude auth login` session under the plugin's setup, and the operator's own Claude Code files are never copied into it.

Authentication values stay outside candidate identity and published results.
Cleanup retains authentication that has not been persisted until persistence succeeds or the operator explicitly abandons it, following Karn's [Login Plugins](https://github.com/snowfoxbuilds/ozolith/blob/main/docs/specs/LOGIN-PLUGINS.md) contract.
Authentication storage is distinct from the Workspace and from retained benchmark evidence.

A Login Profile selects subscription authentication independently of candidate identity (grilling 2026-09-26).
Profiles are pooled per login plugin: any candidate with that plugin may use any profile in its Login Pool, so adding a candidate needs no new login, and the pool's size is the number of concurrent runs on that provider (grilling 2026-09-28).
A profile is enrolled through a fresh login session, so it holds its own session and refresh chain, separate from the operator's own login, whose files are never copied into it (grilling 2026-09-26).
A login is never copied between profiles either, because refresh tokens rotate on use and a copy would invalidate its original (grilling 2026-09-28).
A profile records the plugin it was enrolled through and serves only that plugin's pool; a login from before pools joins one only by an explicit operator step that checks its stored login has that plugin's shape (grilling 2026-09-28).
Each run starts with fresh native state; only authentication persists between runs.
In the target design that holds for every Run Leg: a later leg of a Multi-leg Run continues from the session directory its own run keeps, never from a profile's native state ([Held and multi-leg runs](#held-and-multi-leg-runs); grilling 2026-11-29).
At most one runner on the host may use a login at a time because concurrent token refresh can invalidate the shared authentication (grilling 2026-09-26).
Use the existing local login binding and a host-local exclusive runner lock per profile, shared by direct runs, scheduler execution, and enrollment.
Exclusive ownership covers authentication preparation, execution, and final authentication harvest; recovery confirms that a prior runner's container has stopped before reusing its login.
When every usable profile of the pool is busy, a direct run waits for one instead of refusing; the scheduler leaves that batch's entries pending while other batches can run.
Nothing of the run exists, nor does a batch count it as started, until it holds a profile; a pool that can never serve it likewise leaves that batch's entries pending for a later pass (grilling 2026-09-28).
The run input and record name the profile a run used, so recovery settles exactly that profile; a profile left pending by an interrupted run serves no other run until it is settled, except that a run bringing the same plugin artifact may take it last and settle it first (grilling 2026-09-28).
Concurrent runs on one subscription share its rate limits; the operator accepts this, and the named profile lets a slowdown be traced (grilling 2026-09-28).
Each profile has a Cooldown Schedule of Cooldowns, each a window from a start to an end, in force now or starting later, that may overlap (grilling 2026-10-08; schedule grilling 2026-11-18).
An operator writes one for a set time, such as when a subscription nears its weekly limit or to keep it free for other use on a known day.
A profile with a Cooldown in force for a run counts as busy for it: a run passes over it and, with no other profile free, waits rather than refusing.
A Cooldown gates only the launch of a run, checked when the run takes a profile: a run already holding the profile keeps it to its end, whatever the window or its budget, since a budget does not say when a run will actually finish (grilling 2026-11-18).
A Cooldown records its start and end, its scope (every run, or Fable runs only, `claude-fable-*`, which leaves the profile free for other models), its source (`operator` or `usage-limit`, and in the target design `provider-limit`), when it was set and an optional note; the run's model is passed to acquisition to apply the scope.
The schedule is a host-local file beside the profile's stored login (`cooldowns.json`, its times in UTC), written atomically only by `silverquillm login cooldown` or the cooldown keys of [Run Monitoring](RUN-MONITORING.md), through the same code, by a Usage Limit, and in the target design by a Provider Limit Stop; it never touches the stored login, the profile's lock, or a run, an expired Cooldown is dropped at the next write, and an unreadable schedule is no Cooldown, so nothing has to remove it.
A schedule holds at most 256 Cooldowns in 64 KiB, the most its reader reads: a write that would go beyond either once expired Cooldowns are dropped is refused (`cooldown_schedule_full`) before anything is written, leaving the schedule, and any older single-cooldown file, as they were.
A profile still holding the older single-cooldown file (`cooldown.json`) has it converted once into an operator Cooldown starting at its `set_at`, and the old file removed, so a hold set before the schedule existed is never silently lost (grilling 2026-11-18).

A profile may have a Usage Limit, a ceiling on its [Estimated Weekly Usage](RUN-MONITORING.md#estimated-weekly-usage) and optionally one on its Fable limit, kept beside the stored login (`usage-limit.json`) and written by `silverquillm login limit` or the monitor, through the same code (grilling 2026-11-18).
An estimate rises only through runs and judges that hold a profile, so limits are checked when one releases its profile, the moment a Login Block is written, and when a recovery settles a login, and again whenever the operator sets or lowers one; a check needs no monitor running.
Each check covers the profile and every other one signed in to the same subscription account, each against its own limit, since the provider meters the account and a slot's own last reading may be days older than another's.
A failed check is reported and never fails the run or the judge, and one profile's failure leaves the others checked.
A slot's account mark, early reset or unrecorded usage that cannot be read counts as absent, and the check names the slot and which it was on stderr (`login_account_unreadable`, `usage_reset_unreadable`, `unrecorded_usage_unreadable`), never its contents.

Which slots of a pool share an account is told from their stored logins: the organization or workspace id together with the user's id, since members of one organization have allowances of their own.
A check and a sign-in keep the answer beside each stored login (`account.json`) as a digest keyed with a random secret of the host, so that slots can be compared and nothing says which account it is; neither the ids nor the digest is ever printed, recorded, or written outside the state root.
Only a sign-in changes a slot's account.
The mark says since when the slot is known to be on its account, and other slots count its readings and spend only from then; after a sign-in to another account the slot's own older ones no longer count for itself either, and the `usage-limit` Cooldowns they left are removed.
Anything else that changes what the host can tell, such as a lost or replaced key, a refreshed login that gives an id differently, or one a run left without its ids, never removes a Cooldown or a slot's own readings; with a new key or a differing id, a slot lends the others only what it reads and spends from then on, since nothing shows that the account is the same.
When a sign-in stores a login of another account, or one whose account cannot be compared with the last, it records that and when beside the login (`account-sign-in.json`) until the slot's mark holds it, storing and marking under one lock.
A sign-in stopped or failing in between is thus made up for by the next check, dated from the sign-in and not from the check, and only once; one stopped before its login was stored changes nothing.
Until then the slot counts alone.
A check looks at a slot's mark once more while it holds the slot's Cooldown Schedule, so a slot signed in to another account during the check takes no Cooldown from the old one.
A slot whose login never gave both ids is treated as on an account of its own.
The check uses the same estimator as the monitor, so the figure the operator sees is the one that trips it; without a provider rate there is no estimate, and the limit never trips.
Before a limited profile is released, the ending run's measurements are finalized from its telemetry and its native sessions, which are harvested before its login is, and recovery harvests a settled run's preserved sessions under the login lock; the check charges the run what its record will, in place of its provisional telemetry, so spend only the native sessions saw is held before another run can take the profile (2026-11-19).
The check runs once more after the run's record is written, as a backstop.
At or above the weekly ceiling, the check writes a `usage-limit` Cooldown on every run until the window's next reset: the newest reading's reset, or, once that has passed, that reset moved on in seven-day steps to the first one still to come; with no reading at all, for seven days.
At or above the Fable ceiling, it writes one scoped to Fable runs until the Fable window's next reset, found the same way from the Fable limit's own readings.
A check finding a `usage-limit` Cooldown of the same scope already in force writes nothing.
The limit gates only new runs: a run that starts below it may finish well past it, and the operator sets the ceiling with that headroom in mind; the usage of the subscription outside the bench appears only through the readings later runs bring.
The operator may delete a `usage-limit` Cooldown like any other; the next release checks again, and trips again while the newest reading still stands.
When the provider resets the usage early, `silverquillm login usage-reset` says so for the named profiles and every other one of their accounts: it records the moment beside each stored login (`usage-reset.json`), from which on only later readings and spend count, and removes their `usage-limit` Cooldowns, leaving the operator's own.
A `usage-limit` Cooldown the operator lengthened or otherwise edited keeps its source, so it is removed too: it was a hold for usage the operator now says is gone, a hold for another reason is a Cooldown of the operator's own, and the command names each one it removes with its end.
Such a reset is never guessed, since until the next reading nothing on the host shows it.
In the target design a Provider Limit Stop, which only a resumable run can have, writes a Cooldown too, since the provider has just refused the profile ([Held and multi-leg runs](#held-and-multi-leg-runs); grilling 2026-11-29).
It is a `provider-limit` Cooldown on every run of the whole profile, written before the stopped run releases the profile, so no run launches on that profile until the reset the stop reported.
Every `provider-limit` Cooldown starts at the leg's recorded stop and ends no later than seven days after it, the provider's longest window, whichever source supplied its end (#309).
A reported reset is used when it lies after the stop and within that bound; a stop that reports none, or one outside it, takes the weekly window's next reset from the profile's newest reading, or seven days with no reading at all, and an end from either source that lies beyond the bound is cut to it.
A `usage-limit` Cooldown keeps its own rule.
The Cooldown names the run and Run Leg whose stop wrote it, so settling the same stop again, after a crash or a retry, writes nothing; a recovery that settles the stop later anchors to the same recorded stop, never to the time it runs, and writes nothing for a window that has already ended.
A `provider-limit` Cooldown already in force that ends no earlier is left as it is, and the operator may delete one like any other.
The implementation is accepted against three stops: one reporting a reset inside the bound, whose Cooldown ends at that reset; one reporting no reset, or an invalid one, on a profile whose newest reading resets thirty days ahead, whose Cooldown ends seven days after the stop; and one whose settlement is retried after its window expired, which writes no new window.
The stop is the candidate's own report in its result document, the same evidence a Login Block already rests on: the login plugin shows `relogin needed` for a result document whose failure code is `authentication`, and that blocks the profile with no end time.
A `provider-limit` Cooldown is the weaker action: it is bounded, carries its own source, is removable, and only a run that opted in can cause it.
A profile whose login plugin reports after a run that its login needs signing in again (`relogin needed`, an expired or revoked login) is put under a Login Block, so a dead login stops failing run after run (grilling 2026-11-04).
A blocked profile counts as busy the way one with a Cooldown in force does, so with no other profile free a run waits rather than refusing, but the block has no end time: only a successful re-enrollment of that profile or `silverquillm login unblock` lifts it.
A run checks for the block again once it holds a profile, and a re-enrollment lifts it before releasing the profile, so a block written as a run releases the profile is never missed, and a sign-in never lifts a block written after it.
The block is a host-local file beside the stored login (`blocked.json`: its reason, the run that reported it, and when), written by the host when it reads the plugin's status after a run or a recovery's settlement; an unreadable one still blocks.
Profiles are tried, and listed, in slot-number order, so `slot-2` comes before `slot-10` (grilling 2026-11-04).
No new account registry, credential-deduplication system, or cross-host coordination is part of this integration (grilling 2026-09-26).
Each host benchmarks independently.

### Execution budget

The execution budget starts at container start and includes initialization (grilling 2026-09-26).
The default safety ceiling is 24 hours and can be changed explicitly for a run.
Builds, login enrollment, host staging, and post-run grading are outside that budget.
A definition timeout shorter than the requested Benchmark Run budget is refused before launch; the operator selects an explicit compatible definition.
The host enforces the requested run deadline when the definition permits a longer run.

In the target design ([Held and multi-leg runs](#held-and-multi-leg-runs)) the budget counts running time, across every Run Leg of a run; a run executed in one go has one leg, so nothing changes for it (grilling 2026-11-29).
Each leg's time from its container start to its stop is kept in the run directory as the leg ends, a later leg gets what remains, and the gap between legs is recorded and never charged.
A leg whose stop no runner observed is charged to its container's recorded stop, or failing that to the newest observation the run retained.
A Held Run with no budget left cannot be resumed and is settled.

Wall-clock observations support deadline enforcement and diagnosis, but are secondary comparison metrics (grilling 2026-09-26).
Run Cost and Agent Turns are primary efficiency measurements and are recorded rather than used as stopping limits in the first integration (grilling 2026-09-26).

### Efficiency measurements

An Agent Turn is one model response or one tool call (grilling 2026-09-26).
The total is the sum of response and tool-call counts; both component counts are retained.
Include descendant-agent and compaction responses and descendant-agent tool calls.
Count each logical response and call once, rather than counting streaming fragments or both start and completion notifications.
A tool call that reports an error remains a tool call.
Native user-request turns, such as Codex's, are a different observation and cannot substitute for this metric.

Estimated Cost is API-equivalent USD computed from observed token usage and a versioned model-price table (grilling 2026-09-26).
Retain the reported model, token breakdown, price-table version, and pricing assumptions so the estimate can be reproduced.
The cost breakdown tallies input tokens by type, for every provider: uncached input, cache reads, and cache writes, with 5-minute and 1-hour writes separate where the provider prices them differently; each type carries its token count and its cost beside the output tokens (grilling 2026-09-28).
Usage is normalized into these types from each provider's own convention: OpenAI's input total includes cached tokens, while Anthropic's input count excludes cache reads and writes.
The estimate is a comparison of resource usage and does not claim to allocate the actual subscription charge to the run.
Every request is priced at standard-tier rates, whatever speed or service tier served it (grilling 2026-09-28): a flex, fast-mode or priority request counts as its standard-rate equivalent, so estimates compare token usage rather than billing tier. Each request records the tier observed for it, the tier Claude Code's transcript reports or the tier Codex requested in its telemetry, and a request for an unpriced model stays unpriced.
Missing or incomplete observations remain explicitly missing or incomplete, rather than becoming zero.

A run's Run Cost is the native CLI's own figure, its Reported Cost, whenever the CLI gave one, and the bench's Estimated Cost otherwise; the Estimated Cost stays recorded beside it and checks the Reported Cost request by request (ADR-023).
Claude Code reports an API-equivalent USD figure for every request it makes, compactions and subagents included, so a Claude run records that figure per request and in total; Codex reports none, so a Codex run's Reported Cost is missing and its Run Cost is the Estimated Cost.
The Reported Cost shares the run's observation reasons but none of the price table's, so a model the table cannot price still has one.
It is the sum of the CLI's valid figures, each request's charged to one response only; a run with requests but no valid figure has no Reported Cost, never a zero one.
The run records `run_cost` with its `source`, and `cost_verification` counts the requests whose reported figure the table checked, left unchecked, or found disagreeing (null when the CLI reported no cost). A disagreeing request, or a complete Estimated Cost whose total differs, adds `reported_cost_disagrees_with_estimate` under `cost_warnings`, a signal to review the price table or the run, because the two agree on every request the table prices fully; a Reported Cost none of whose requests could be checked adds `reported_cost_unverified`. Neither demotes the Reported Cost.

Claude Code can put usage-limit text into the model's context near or past a usage limit ("Usage limit approaching. Checkpoint now…", a grace window's wrap-up, or a release), which may cut a run short. The measurements record it as `usage_wrap_up`: how many such messages the run's transcripts carried and of which kind (Claude Code's `usageLimitNote`), never their text. The counts are complete only when every transcript the run's telemetry implies was read; otherwise they are a lower bound. A note whose own label or id is malformed is still counted and is diagnosed on the note, never as a reason against the run's accounting. It is a run attribute for analysis, never an exclusion or a completeness reason for cost, because excluding the runs would be too expensive and their effect is not yet known (#265).

The measurements also record, as `executed_code`, which code the run's shell tool calls executed, so an analysis can tell whether a reviewer kept to reading ([Code Review Benchmark](CODE-REVIEW-BENCHMARK.md)).
Each command is classified from the harvested transcripts as it was written, and only counts per kind are kept, never its text.
Programs that only read count nothing; inline Python and the inline programs of other interpreters may only process text, so they have kinds of their own and the analysis decides which kinds matter.
The reader accepts a small grammar of plain commands: known reading programs, known ways to run code and known wrappers, by literal name, with variables and command substitutions only as data (`silverquillm/karn/executed_code.py` states it).
Anything else makes the call unparsed, whether or not it ran code, beside the kinds already found in it.
So a complete zero means that every call was plainly readable and none ran code.
The counts are a lower bound when a transcript went unread or a call was unparsed.
Codex offers some models only a JavaScript tool that calls the shell, and its journal keeps the script alone, so the commands are read out of the script: only a literal given directly to a shell call counts, and any other shell call is unparsed.
It is recorded for every run and is never an exclusion or a completeness reason for cost.

The integration qualifies response, tool-call, and usage capture against the pinned native CLI.
The current stock result file's usage:null and whole-request turn.completed events do not establish the required measurements.
Codex's existing opt-in telemetry is an implementation path to qualify without changing the task into a custom agent workflow.
Claude Code mirrors it (grilling 2026-09-28): the session transcript under its config directory is the durable source that recovery also reads, and its OpenTelemetry request and tool events cross-check it.
A request the two streams report differently, in shared token counts or model, keeps the transcript's values and leaves the measurements partial; OTel supplies usage only for a request the transcript never records, such as a compaction's.
The transcript's format is internal to Claude Code, but no Claude Code version is required: a run's measurements are partial only for what its own streams show, and qualifying a version from a real run is an optional check.
No Codex version is required either (grilling 2026-11-29): a Codex run's measurements are partial only for what its own telemetry shows, never for its version, and `qualify codex-telemetry`, which checks a version's capture against scripted ground truth offline, is an optional check the operator runs on each new version's image.

Each record also keeps the newest subscription usage reading the run observed for its Login Profile: the provider's weekly-window utilization percentage, the window length, its reset time, and when the reading was observed (grilling 2026-10-07).
Claude reports it in `rate_limit_event` stdout lines (the `seven_day` window); a Claude record also keeps, under `fable`, the newest reading of the Fable limit (the `seven_day_overage_included` window), in the same shape, when the run observed one (#264).
Codex reports it in its rollout `rate_limits`, whose window names do not fix their lengths: a `primary` window may be short, so the weekly reading is whichever of the reported windows has a `window_minutes` of exactly 10080.
The reading is qualified against the pinned Codex CLI's rollout format, with a preserved real rollout as the fixture, before capture counts.
Only those fields are kept, and a run that observed no valid weekly window records the reading as missing; the operator's estimate then falls back as [Run Monitoring](RUN-MONITORING.md#estimated-weekly-usage) describes.

| Codex rollout windows | Recorded reading |
| --- | --- |
| A short `primary` and a 10080-minute `secondary` | The `secondary` window |
| A 10080-minute `primary` | The `primary` window |
| No windows, or only windows of other lengths | Missing |
| A malformed window (a non-integer length, an out-of-range percentage, or an unreadable reset time) | That window is ignored, and the reading is missing unless another window qualifies |

Claude's stdout carries no time of its own, so a Claude reading's observation time is recorded as unknown; the run's container stop bounds it.
In the target design a Multi-leg Run keeps all of this per Run Leg, because its legs may use different Login Profiles ([Held and multi-leg runs](#held-and-multi-leg-runs); #309).
Before a leg releases its profile it freezes, in its own directory, its request costs, its usage readings and their observation times; each leg's stop bounds its own Claude readings.
The Usage Limit check and the monitor's Estimated Weekly Usage charge each leg's observations to that leg's profile, while the run is held, during a later leg, and from the final record, counting each request once across the run directory's copy and the published one.
A record without `legs` is read as before.
The implementation is accepted against a run whose two legs use different profiles, with distinct readings and costs, through a hold, a process restart and the final publication: each profile is charged its own leg's observations at every one of those points.
The reading feeds the operator's Estimated Weekly Usage in [Run Monitoring](RUN-MONITORING.md) and is not an efficiency measurement.

### Outcomes and retained evidence

Execution outcome, grading, and measurement completeness are separate observations (grilling 2026-09-26).
The bench harvests available work after confirming that the workload has stopped, including useful partial work.
Retain the final Workspace and existing Output Snapshot/fallback provenance so analysis can identify any recovered state used for grading.

| Observed outcome | Retained evidence |
| --- | --- |
| Execution budget exhausted | Deadline stop reason, partial implementation and grading, and available usage |
| Candidate exits nonzero after starting work | Exit status, available diagnostics, partial implementation and grading, and available usage |
| Authentication, launch, or host failure | Known failure stage and diagnostics, plus any implementation, grading, or usage obtained |
| Operator interruption | Explicit interruption reason and the available implementation, grading, and usage |
| Target design: Provider Limit Stop, or an interruption of a started workload, in a Resumable Run | Nothing is graded or recorded yet: the run is a Held Run until the operator resumes or settles it ([Held and multi-leg runs](#held-and-multi-leg-runs)) |
| Target design: a Held Run the operator settles, or a launched leg that reports its session cannot be continued | The `interrupted` outcome with the last leg's cause, and the available implementation, grading, and usage |

An unknown failure cause remains unknown instead of receiving a guessed attribution.
If grading could not run, record why; an absent evaluation is different from an evaluated implementation scoring zero.
A Karn grade also lists, per suite, the expected test functions that did not run and why, and a bounded failure message for each failing node; each function that did not run counts as a failed test in its dimension's score, cards and the engine count their reported nodes the same way, a suite whose pytest session did not run to its end (including an interruption or an internal error) is incomplete whatever its exit status (and so is one that reported errors in pytest's short test summary other than test failures, never a test's captured log), and the messages change no score ([SCORING.md](SCORING.md) → Tests that did not run; grilling 2026-10-15). The legacy SOS/FDN compatibility runner records none of these fields for its card results; its engine result carries them.
Incomplete cost or turn measurements are labeled as such alongside the available values.
No eligible/ineligible decision is required to retain or analyze these observations.
A missing result file after a forced stop does not prevent partial grading.
The stock entrypoint's result file is runtime evidence, not required model-authored PR metadata, and remains available to authentication exit hooks before cleanup.

### Held and multi-leg runs

This section is target design: none of its commands, flags, Batch keys, record fields or Cooldown sources exists until the implementation ships, and [the operating guide](../KARN-BENCHMARKING.md) describes only what runs today (#309).

Resuming a run is best-effort and opt-in (grilling 2026-11-29).
A run that was not launched as resumable behaves exactly as it did before resuming existed: its native CLI meets a usage limit as it always has, an interruption is recorded at once, recovery settles it, and nothing in this section applies to it.
Nothing promises that a Resumable Run resumes: the operator may settle it, its session may not load, and whether each native CLI continues from a bound session directory is not yet qualified against a real run.

A run is a Resumable Run when its Batch sets `resumable = true`, a key of the whole Batch like `not_before` and false when absent, or when a direct `silverquillm run` passes `--resumable`.
The run input records the choice, so recovery reads it from the run and never from a Batch file that may be gone.
For a Resumable Run the host starts the candidate with the Construct Contract's resume facility on and binds a session directory from the run directory into the container, where Karn's runtime files keep the native CLI's session files.
The bench copies nothing into or out of a Login Profile's native state, and every leg gets a fresh CLI home, as every run does.

A Resumable Run that a cause outside the candidate cuts short can be continued, and stays one Benchmark Run with one Run Record.
Each stretch of a run's execution, from a container's start to that container's ending, is a Run Leg, and a run with more than one is a Multi-leg Run.

Two endings of a started workload hold a Resumable Run:

| Ending | How the host sees it |
| --- | --- |
| Provider Limit Stop | The candidate's result document reports a usage-limit ending, with the limit's reset time when the native CLI gave one |
| Interruption | A signal interrupted the runner, the operator's own included, or recovery finds a run whose runner or host died |

Karn's Construct Contract owns the usage-limit ending, and produces it only when the host turned resume on: its runtime files then end the CLI at the first request the subscription's limit rejects.
A run that is not resumable therefore never has a Provider Limit Stop, and a usage limit ends it, and is recorded, as before.
A profile whose login must be signed in again still fails its run and is put under a Login Block.
Every other ending is the candidate's result and is final: a completed run, the budget deadline, and any other nonzero exit, the model's own output-token limit included.
A run that never launched fails as before.

A Resumable Run with one of those endings becomes a Held Run in place of being graded and published.
The host confirms that the workload stopped, settles the login, writes the profile's Cooldown after a Provider Limit Stop, releases its Login Profile, and writes the hold (`held.json` in the run directory): its cause, when the leg ended, the budget used, and the reset time when one is known.
A Held Run holds no profile and no container, keeps its Workspace, snapshots, session directory and legs in its run directory, and has no record.
`queue ls` and [Run Monitoring](RUN-MONITORING.md) list it with its cause and reset time for as long as it is held; no scheduler pass, recovery or timer resumes, settles or expires it.

Only the operator ends a hold, in one of two ways:

- `silverquillm resume RUN_ID` starts the next Run Leg. It takes a Login Profile of the run's Login Pool the way a new run does, considering only the profile the run last used unless `--login SLOT` names another, and waiting out a Cooldown in force on it as a new run would. It launches the same candidate, definition and Workspace with resume on and the same session directory bound, so a leg on another profile needs nothing restored. Karn's runtime files continue the native session from that directory and tell the agent that it was interrupted from outside and that a tool call in flight did not finish; the bench adds no prompt text of its own. It refuses a run that is not held, one with no budget left, one whose candidate image is no longer present, and one whose session directory holds nothing. A refused resume starts no container, makes no leg and no record, spends no budget, and leaves the run held.
- `silverquillm recover RUN_ID --settle` settles it: the partial work is graded and the record published with the `interrupted` outcome and the last leg's cause, as recovery settles an interrupted run. Without `--settle`, `recover` refuses a Held Run and names both commands, so a habitual recovery never ends a run that could continue.

Recovery of a Resumable Run, the scheduler's or `silverquillm recover RUN_ID`, decides from the workload's actual ending, never from the absence of a record (#309).
Each leg writes durable evidence of its start when its container starts, and of its ending once the workload has stopped, before any grading.
A container Docker started before its runner could write that marker still started: the owned container's own recorded start is start evidence too (#309).
Under the run lock, recovery takes the first of these that applies:

| What recovery finds | What it does |
| --- | --- |
| A retained record | Finishes its publication and settlement as recovery does today; the run is never held, and no workload runs again |
| A leg whose ending evidence, or whose confirmed stopped container, shows a final ending: completed, the budget deadline, or its own failure | Settles the run for that ending, grading once; the runner died after the workload, so nothing can be resumed |
| A leg with start evidence whose workload was interrupted, or whose ending evidence is a Provider Limit Stop | Confirms the workload stopped and holds the run; `--settle` settles it at once |
| No start evidence for the leg, and either no owned container or one Docker confirms was created and never started | The leg never launched: it is no execution and no Run Leg, and charges no budget. Recovery removes the run's owned container and resources and settles its pending login; a cleanup that is itself interrupted is finished by the next recovery, to the same result. A first leg fails as a run that never launched does today; a later leg leaves the run held as it was |
| A container or evidence state that cannot be verified | Decides nothing: the run stays recoverable, and a later recovery tries again |

The implementation is accepted against a runner killed at these points, on a first leg and on a later one: before the container is created; after it is created and before Docker starts it, with the cleanup interrupted once and retried; after Docker started it and before the runner wrote its start marker, which is an execution; during execution; during grading after a final exit; and on a retry after the record was retained.
On a run that is not resumable, `recover` does what it always did, and `--settle` changes nothing.

Any candidate's run may be resumable, and the host checks nothing about the candidate when a Batch opts in: a Construct Definition declares no session facility, so an image that cannot continue is found out only when it is resumed.
A Resumable Run whose image predates Karn's resume facility, or whose adapter keeps no session, is still held on an interruption.
It wrote nothing into the bound session directory, and neither did a run interrupted before its CLI wrote anything, so the host tells both before any container starts: `resume` refuses a Held Run whose session directory holds nothing (#309).
The run stays held, with no leg, no record and its budget untouched, however often the resume is repeated, and the refusal names `silverquillm recover RUN_ID --settle`, which alone ends it; no leg ever starts the task over on a used Workspace.
Only a candidate with a subscription login can end at a Provider Limit Stop; a candidate with no login plugin has no Login Profile, its legs name none, and `--login` does not apply to it.
A held entry never stops its Batch, which continues to its other entries, resumable or not.

A continuation that does launch and then reports that its session could not be continued is a different case: that leg ends the run, which settles as `interrupted` with its partial work graded; nothing runs the task again from the start, because a fresh execution is another Benchmark Run.
The implementation is accepted against both: a Held Run with an empty session directory whose resume is refused twice, its row still `held` and no record after each, and which one `recover --settle` then publishes as exactly one record; and a resume whose leg launches and reports its session unreadable, whose row takes `interrupted` and which publishes one record listing that leg.
A leg that ends in one of the two ways above holds the run again, and nothing but its budget limits how many legs a run has.

Each leg has its own directory under the run directory (`leg-N/`) holding its telemetry sink, container logs and host result, so no leg writes into another's evidence.
The Workspace, the snapshot stream and the session directory continue across legs, and the snapshot ledger marks where each leg starts.
The run's native sessions are read for its measurements from the session directory, where a run that is not resumable has them harvested from its profile's native state as before.
The record is written once, when the last leg ends or the run is settled, and lists the legs in `legs`: for each, its start and stop, the cause of its ending, the gap before it, its Login Profile when the candidate has one, the native CLI version, and its Run Cost and Agent Turns with their completeness.
The run's measurements are the legs' taken together, with each request and tool call counted once.
A leg that starts after the provider's prompt cache expired sends the session again as input; that cost is real, counts in the Run Cost, and stays visible in the leg that paid it.

### hob-medium workstream

Completing hob-medium is part of this workstream, including its missing Test Oracle Workspace and all five selected Test Oracle Impls (grilling 2026-09-26).
[HOB Benchmarks](HOB-BENCHMARKS.md) owns the selected Card Pool, benchmark assets, instruction data, and oracle-first validation requirements.
[FRA Hard Benchmark](FRA-HARD-BENCHMARK.md) defines the mixed FRA/HOB pool and its independent assets.
Mixed pools qualify target selections as `set:collector_number`; staging and grading retain each card's actual set identity.
Existing unqualified selections continue to use the benchmark's primary set.
The existing smoke benchmark exercises the integration before hob-medium runs collect implementation and efficiency data.
The workstream also covers the CLI and batch paths that retain those observations as Run Records.

### Operator entrypoints and records

`silverquillm run` and `silverquillm scheduler` share the same staging, execution, observation, harvesting, and grading lifecycle, and `silverquillm recover` settles an interrupted run from its retained evidence without rerunning work; the target design adds `silverquillm resume` for a Held Run ([Held and multi-leg runs](#held-and-multi-leg-runs)).
The scheduler dispatches concurrently into every free eligible Login Profile, with no fixed worker limit. Busy, unusable, or cooling-down profiles (a Cooldown in force) cannot increase available capacity; pending profiles retain the settlement requirements above.
Batches take priority in queue order among those whose next unstarted entry can start: a later Batch's entries follow an earlier one's. Queue order is the order in which the scheduler first recorded each Batch in its batch directory's queue ledger (`queue.json`), whatever the file names; Batches recorded together, and those present when a ledger is first created, are ordered by name (grilling 2026-10-13). Entries within a Batch start in file order: a blocked unstarted entry defers later entries in that Batch, but not another Batch with available capacity. Multiple entries of one Batch may run concurrently and finish out of order.
A running scheduler picks up a Batch file added to its directory without a restart. A valid Batch the ledger has never recorded is new: the scheduler writes its empty state and records it, in that order. A Batch the ledger already records but whose state file is missing has lost its state, and is refused until the operator restores the state or acknowledges a restart from entry zero with `--replay-without-state`. An acknowledgement is consumed by the one start it allows, and by any usable state the scheduler adopts for that Batch, whether written automatically for a new Batch or restored: a Batch whose state is lost again needs a new one. Without a ledger, nothing tells a new Batch from a lost one, so the first ledger records every stateless Batch present as needing that acknowledgement; a damaged ledger, or a ledger or Batch state the scheduler cannot write (including the acknowledgement of a replayed start, which is retried before anything else is admitted), stops all new dispatch until it is repaired, removed or made writable, while runs already in flight finish. The scheduler reports every such stop on every pass; the queue views show `ledger_damaged` only for damage visible in `queue.json` itself, since they never write and cannot see a failed write (grilling 2026-10-13). The scheduler warns, in serve mode too, about every Batch it skips and why, including a new file in an unsupported format, which stays unrecorded until it is a valid Batch. A renamed Batch file is a new Batch, and every `*.toml` file in the directory is a submission (grilling 2026-10-13).
A Batch may name the login slots its runs take, `slots = [6, 7]`, a key of the whole Batch like `not_before`: each run takes only those slots of its own Login Pool, by the usual rule (the lowest free slot, skipping Cooldowns and Login Blocks), and waits for one of them rather than taking another; a deferred restricted Batch holds back later entries of its pool only from the slots it names, so queue order is kept without idling the others. The key is checked when the Batch is read: distinct slot numbers from 1 to 10^59 − 1, the range whose `slot-N` fits a Login Pool slot name of 64 characters, compared as integers before any is turned into text. A named slot that is not enrolled is found when a run acquires its login, and is skipped with a warning, or, when none of the named slots is enrolled (an empty pool included), the run is refused as unavailable (`login_slots_not_enrolled`) and its entry stays pending. A changed `slots` reaches deferred entries: the scheduler re-reads a deferred entry's restriction on every pass and before judging queue order, keeps probing only capacity while it is unchanged, reports an edit that makes the Batch invalid through its deduplicated warnings, and when the restriction changes, reconsiders the entry at its place in queue order before any later Batch. The restriction is fixed for a run when its worker is dispatched: a run between dispatch and login acquisition (its preflight, a few seconds) keeps the restriction it was dispatched with, and its record's `login_profile` names the slot it took; the queue views do not show such a run, and a cutover that must reach every run drains the scheduler, waits for it to exit, edits the Batch, resumes dispatch and restarts it. Queue order holds among deferred entries: an entry a capacity poll finds a slot for keeps its place in queue order until dispatch reaches it, so an entry of a later Batch already probing cannot take that slot. An edit is the exception: a Launch Group's admission checks earlier entries' restrictions as last read, and an entry already freed for its retry keeps the restriction it had, so after an edit to an earlier entry's `slots` a later entry or group already probing may take a newly eligible slot first; the earlier entry then waits for the next free slot. A run without a login plugin ignores it (weekly degradation check, bench-results grilling 2026-12-09).
Contiguous run specs sharing a `launch_group` label form a Launch Group of k entries, k ≥ 2 and no more than the Batch's `slots` when it names them, checked when the Batch is read. The scheduler gives a group every login before it launches any member: its members' workers start one after another in entry order, each holding the login it selected unanswered until all hold one; then all are admitted under queue order and the dispatch mode together, and at launch all are recorded started in one state write, or, when dispatch closed meanwhile, none is and the group stays pending. A member that cannot hold a login releases every member's, and the group is deferred until each member could take a different claimable slot under its own model's Cooldowns, leaving every slot an entry queued earlier could take, as bipartite matching finds it (the earliest member the lowest slot that leaves every later one a slot); it is then retried with each member restricted to its assigned slot, before the scheduler goes idle as well as on its polls (once per unchanged deferral, so an unchanged refusal ends a pass rather than looping), and admission checks queue order again for races, so it neither churns nor starts partly, and a group whose models fit only in another order still starts. Every deferral and slot assignment is made for the Batch's cursor, the specs of the entries it starts and the Batch's `slots`; the scheduler re-reads the Batch before skipping a deferred entry or using an assignment, drops what an edit made stale and reconsiders the entry at its place in queue order. Editing a Batch while it has a pending Launch Group is otherwise unsupported: once a group's members are dispatched, their launch, and any failure recorded before it, follow the specs and slots they were dispatched with, without re-reading the Batch; the operator's cutover is to drain the scheduler, wait for it to exit, edit the Batch, resume dispatch and restart it. A label that includes an entry already started leaves the group's unstarted entries pending with a warning (`launch_group_spans_started_entries`; `scheduler --once` fails) while other Batches go on, and never changes a started row. The host's capacity is read once per dispatch pass, and once per capacity poll however many groups wait for places: dispatch stops only when the host configuration cannot be read or the host is full; a group that fits `max_live_runs` but not the places left is deferred while later Batches that fit are started, and is retried when a capacity poll finds places for all its members; it keeps its place in queue order for the slots its members could take only when its pool is read from its build's Construct Definition, which the scheduler reads as metadata only (at the path the worker's loader checks, with the same construct-name rule and no symlinked component; a regular file of bounded size, read without blocking, every field checked; any failure means unknown and reserves nothing), and a deferred group's size is checked against a lowered cap only when it is next dispatched, after an edit or a restart. A group that can never start (more members than its pool has enrolled slots, of the Batch's `slots` when it names them, or than the host's `max_live_runs`) records every member failed (`launch_group_exceeds_pool`, `launch_group_exceeds_max_live_runs`), is warned about, holds no later entry back, and makes `scheduler --once` fail. A member that fails before the launch, a member whose worker exits before it without the scheduler having interrupted it (`worker_exited_before_launch`), or a group whose members are shown, by a selected login or by the resource a refusal names, to need different pools or no Login Pool (`launch_group_mixed_pools`, `launch_group_requires_login_pool`), records every member failed once and the Batch goes on; contention within one pool, a deliberate interruption and the recovery of launched rows keep their ordinary handling. Any member row that ends failed without a run record marks every row of its group `launch_group_broken`; members that launched keep running. A group is identified by its label together with the entry index of its first member, recorded on each of its rows as `launch_group_start`, so a label reused by a later group never marks an earlier one; rows written before that field form groups by label among themselves only. A deferred group's claim on a slot counts each member's model, as its worker reported it or, failing that, as its Construct Definition names it in `CONSTRUCT_MODEL`; a member whose model is known by neither, a definition naming no model included, claims nothing, rather than standing for every model, and still takes part in the group's attempt once the group has room. A Batch state row's `launch_group_start`, when present, is an integer from 0, checked when the state is read; a damaged one makes that Batch's state invalid, and the queue views report it for that Batch alone. A deferred single entry is retried whenever any slot it may take is claimable and then takes the lowest free one, so while an earlier group waits for a slot that entry also names, the entry waits too, even when another of its slots is free. An entry whose pool freed keeps its place in queue order until dispatch reaches it, so a later Batch's entry probing at that moment cannot take the slot (bench-results grilling 2026-12-09).
An entry is recorded as started only once its worker holds a Login Profile. When execution and authentication harvest release a profile, another entry may claim it while the earlier worker grades or publishes its record.
A model-server candidate is bounded by the host's GPU Slots, or to one at a time on a host without them, instead ([Local Model Server](LOCAL-MODEL-SERVER.md)), and the scheduler defers it, in queue order, until one frees (grilling 2026-11-16).
An Anthropic-engine candidate is bounded by the host's relay slots, `anthropic_concurrency` of them, and deferred the same way (#291).
Other candidates without a login plugin have no pool to bound concurrency, so the scheduler runs at most one of them at a time.
A host may also cap its live runs in total, across every pool, with the host configuration's `max_live_runs` (grilling 2026-11-29).
The scheduler reads it on every pass, so a change takes effect without a restart.
Each pass counts every live run once, by run id, whether the scheduler or a running run container shows it: the scheduler's own live runs (its own workers and the launched Batch runs whose worker is still alive) together with the run containers running on the host, read from Docker with the run container label.
The scheduler's runs matter because a run has no container while it stages, starts a model server, harvests or grades; the containers also cover a direct `silverquillm run`, a run whose worker died, and a second scheduler on another Batch directory.
Docker is asked only while a cap is set, with a timeout of a few seconds; when it cannot be read, that pass counts the scheduler's own runs alone and the scheduler logs the change once.
While they reach it, no entry starts in any Batch, so queue order is kept, and lowering it below the live count never stops a run.
A host configuration the scheduler cannot read starts nothing until it is fixed, as a damaged control file pauses dispatch.
Unset, the pools alone bound concurrency.
The cap governs the scheduler's launches only: a direct `silverquillm run` counts toward it but is never refused by it, so a direct launch that races a scheduler pass can exceed the cap until a run ends.
It exists so several studies can share a host without exhausting its CPU, memory or disk.
With `--once`, the scheduler fills currently eligible slots and drains its own workers, continuing to dispatch as slots become available. It returns when no workers of its own remain and no queued entry is currently eligible; it does not wait for externally busy slots, cooldown expiry, or future `not_before` times. Continuous serving retries deferred entries on later passes.
On restart, recovery checks every running state row; a row still owned by a live worker is deferred without interrupting that worker. Other eligible work may proceed.
In the target design a row whose Resumable Run's workload was interrupted is held, with its login settled, by the precedence in [Held and multi-leg runs](#held-and-multi-leg-runs); every other row is settled as before, and a row whose run never launched still fails (grilling 2026-11-29).
Ctrl-C, SIGTERM, and SIGHUP stop new dispatch, interrupt the scheduler's own workers, and drain their cleanup and state updates before releasing the exclusive queue lock.
A worker reporting an interrupt, or a run ending `interrupted`, is treated the same way and stops the whole scheduler: a service stop or terminal hangup reaches the workers and the scheduler in no fixed order, and no new run may start in between (grilling 2026-10-13).
In the target design a Resumable Run interrupted this way is held; any other is recorded `interrupted` as before.
There, a Provider Limit Stop is no interrupt: its run is held, its entry's row reads `held`, and the scheduler keeps dispatching; a held row takes the run's final status when the operator's resume or settlement ends the run (grilling 2026-11-29).
Dispatch has three modes, set by the operator from any process and kept in the batch directory across restarts: running; paused, where no new run launches, runs in flight finish normally and the scheduler keeps serving recovery and pending publications; and draining, which is paused until no run of the scheduler's own is in flight, when the scheduler exits successfully and leaves dispatch paused. A run already past login selection when dispatch closes is refused at launch and its entry stays pending. A control setting that cannot be read counts as paused, never as running, and no fault in it ever interrupts a run in flight; every change of mode, the operator's and a finished drain's, is serialized and replaces the setting whole, so a drain's change to paused never overwrites an operator's later change and a failed change keeps the previous stopped mode. Pause and drain never interrupt a run; interruption is only by signal (grilling 2026-10-13).
The `login` subcommands manage one provider's pool by name (`claude` or `codex`), naming a slot as `3` or `slot-3` (grilling 2026-11-04): `login ls` lists every profile and its state, `login add` signs a new slot in, `login refresh` signs an enrolled one in again, `login remove` deletes a slot and its stored login after a confirmation, refusing one in use, holding a pending login, or enrolled again under that name since it was confirmed, and `login unblock` lifts a Login Block without signing in.
A slot is told apart from a later enrollment of its name by a random enrolment id written when the slot is created or adopted, never by its directory, whose inode a filesystem reuses; a slot whose `enrolment-id` file cannot be read refuses removal (`login_slot_identity_unavailable`) until the operator deletes that file, and the next confirmation writes a new one (#277).
They take the login plugin from the host's plugin cache, the verified artifacts runs have installed, choosing the newest one, or the artifact a pending login was mounted with so that login settles first, the way a recovery settles it: the pending run's container is confirmed stopped and its native session journals are copied into that run's own evidence before its login is harvested.
A copy that failed but could succeed on a retry refuses the sign-in and keeps the pending login (`login_native_state_not_preserved:<reason>`); one no retry can make, because the run directory is gone or the journals exceed the copy limit, is reported and the login settled; a sign-in that fails or is cancelled after settlement leaves the run settled and the slot's Login Block in place.
A cache entry that is not private to the operator, or whose manifest is incomplete or no longer matches its digest, is never used.
On a host where no run has installed the plugin yet, `login --build-output … --construct …` enrolls through a construct's own plugin, and `--adopt` moves a login from before pools; `login cooldown` adds Cooldowns to named profiles, or every profile, of one provider's pool, `--from` (default now) `--until` or `--duration`, with `--fable-only` and `--note`, or removes every one of theirs (`--clear`); the monitor removes one at a time; `login limit` sets or clears a profile's Usage Limit (`--weekly`, `--fable`, `--clear`) (grilling 2026-11-18); `login usage-reset` reports an early reset of the named profiles' usage. `login ls` also names the slots each profile shares an account with.
Times are entered in the host's local time: `14:00` (its next occurrence), `Fri 09:00`, `2026-11-20 09:00`, or an offset, `+3h` or `1d`, counted from now, or for an end from the start; none may lie more than 365 days ahead.
SilverquiLLM runs a completed Karn build by itself; the vendored v4 and v5 construct definition schemas are the only thing it takes from Karn, and no Ozolith package is involved.
[Operator instructions](../KARN-BENCHMARKING.md) show explicit builds, direct runs, batches, and recovery.
[Run Monitoring](RUN-MONITORING.md) defines `top`, the monitor over live runs, the queue, Login Pools, and history, read-only except for the slot keys of its LOGINS pane and its capacity view, which also keep GPU Slots' Cooldown Schedules, and for its own Monitor Snapshot and Monitor Cache.

Every Karn command resolves five host locations the same way: its flag, else its environment variable, else the host configuration file `~/.config/silverquillm/config.toml` (grilling 2026-10-07).

| Location | Flag | Configuration key |
| --- | --- | --- |
| Results Repo | `--results-repo` (env `SILVERQUILLM_RESULTS_REPO`) | `results_repo` |
| Batch queue directory | `--batches-dir` | `batches_dir` |
| Run directory | `--results-dir` | `runs_dir` |
| State root (Login Pools) | `--state-root` | `state_root` |
| Bench repo checkout | `--bench-root` | `bench_root` |

A location none of the three sources sets is an error naming all three, rather than a path relative to the working directory; the state root keeps its `~/.local/state/silverquillm` default, and the bench root falls back to the working directory.
Operational agents work from the Results Repo, whose `AGENTS.md` is the operator runbook, so each host names its one bench checkout in `bench_root`; `SILVERQUILLM_BENCH_ROOT` is not a source, because it already names the benchmark data root inside grading (grilling 2026-10-14).
The file also carries the host's `host_label`.
`silverquillm results-init PATH` lays out an empty Results Repo (`results/`, `exclusions/`, `cohorts/`, `campaigns/`, `regrades/`) and, when the host has no configuration file, writes a minimal one naming PATH and this checkout; it never writes `AGENTS.md`, and the record schema stays in the package at `silverquillm/results_repo_templates/AGENTS.md` (grilling 2026-10-14).
`silverquillm grading-inputs BENCHMARK` prints the benchmark's current grading-inputs digest, which Results Repo scripts compare with a cohort's.
`silverquillm net-card-score PATH...` prints the Net Card Score of Run Records and re-grades as JSON lines, derived from this checkout's scoring data (see [Scoring](SCORING.md#deriving-the-score)).

New immutable Run Records use schema 3 and an identity scheme that names the definition version: `karn-v4` for a v4 definition, `karn-v5` for a v5 one.
Schema 3 differs from the schema 2 records before it only in naming: its suites are `target`, `fdn` and `engine`, and it carries the `baseline_comparison` where schema 2 carried `combined_regression`; readers choose the keys by schema version.
An identity whose scheme does not match its `definition_version` is invalid, and records of either scheme stay valid side by side.
They retain the full selected definition, execution observations, the three graded suites' results, measurement completeness, and artifact pointers.
In the target design a Resumable Run's record says so (`resumable`) and carries `legs`, both additions to schema 3; a record without them describes a run that was not resumable, executed in one go (grilling 2026-11-29).
An unexecuted suite has null counts and pass rate with a reason.
Coverage names tested and uncovered cards, so an incomplete FDN suite does not imply full FDN coverage.

Workspace snapshots contain only workspace files and exclude authentication state.
Final evidence includes a Git bundle of available referenced commits, produced through a clean repository that excludes candidate hooks and credential configuration; an unavailable history is recorded explicitly.
The runner preserves the final workspace even when its engine is unusable; fallback selects the newest retained snapshot whose engine passes the same viability check, and records the selected path and reason.
A fallback grade describes that snapshot, while the execution outcome continues to describe the actual run.

Each record fingerprints the host-owned grading inputs it was graded against (`grading_inputs.digest`), and scores are comparable only between runs graded on the same digest.
`silverquillm regrade` re-grades retained runs on the checkout's current inputs, from the workspace each run was graded from and on its recorded grader image, with the same container isolation; a record's own paths never choose what is mounted.
The workspace comes from the local run artifacts, else from the run's workspace archive in the results repository, so any host can re-grade any archived run; grader images are built per host, so `--substitute-grader` grades on this host's grader for the recorded Python and names both images.
A re-grade never replaces or edits a record: its scores go to a separate output directory, tagged with the new digest, and a run whose workspace or grader image is unavailable is skipped with a reason.
The output directory may not overlap the records or the run artifacts, except that it may be the Results Repo's `regrades/<digest hex>/` for the grading inputs being graded on, where re-grades are published (grilling 2026-10-14).
The output directory is written only through descriptors that never follow a link, so no link inside it can redirect a write into the records or run artifacts.
A re-grade summary compares before and after within a cohort of one candidate and one original grading-inputs digest, never across digests, reports each cohort's mean Net Card Score after the re-grade where the benchmark has scoring data, leaves out excluded runs and lists them separately, and reuses an earlier output only when it is a complete, invariant-satisfying success on the same inputs, grading code and grader image; any unusable earlier output is a miss that re-grades only that run.

### Shared results repository

Hosts share one results repository, and everything an analysis needs lives there beside the immutable records (#116).
Each record's graded workspace is archived as a binary diff from its benchmark input's staged baseline, which is stored once (see ADR-015).
The run writer archives a workspace and verifies it rebuilds to the graded copy's recorded digest before writing; `silverquillm results archive` backfills records from before archives existed, on the host that holds their run artifacts.

An Exclusion, a write-once file under `exclusions/<candidate-hash>/<run-id>.json` naming a reason code and a note, leaves a run out of every analysis; nothing edits the record.
An analysis may also select runs by their recorded attributes under criteria it states and publishes with its own results, such as a subagent policy; that selection is the analysis's alone and is never an Exclusion, so analyses may decide differently about the same run while an excluded run stays out of all of them (grilling 2026-10-15, #230; the operator procedure is the Results Repo runbook).
The run writer excludes a run when a rule fires on an observed fact (a host failure or zero agent turns); absent, empty or unknown measurements never exclude.
Subagent use is a run attribute, not a rule: measurements record `subagent_threads` and, per subagent thread, the models observed on its requests and the reasoning-effort levels its own telemetry requested (`subagents`, with `requested_efforts` null when none was observed, as for every Claude subagent), so each analysis judges its own subagent policy. The rows are bounded (1,000 rows, 32 models each, with `subagents_truncated` counting the rest), and telemetry that cannot be read into rows leaves them out with `subagents_reason` rather than failing the run's collection; Codex names no parent thread, so its main thread is a best guess from timestamps the workload controls, which can mislabel only which thread is the subagent; an operator may still record `subagents_used` or `subagents_uncounted` by hand (grilling 2026-10-15, #230).
In the target design being a Multi-leg Run is a run attribute in the same way: `legs` marks it, analyses count such runs by default and may select on it under criteria they state, and it is never an Exclusion (grilling 2026-11-29).
An operator excludes anything a rule cannot see with `silverquillm results exclude`, a superseded run naming the record that replaces it, and `silverquillm results check` lists records a rule excludes without an Exclusion and Exclusions without a record.
Tables list the excluded runs with their reasons beneath the included ones.

### Historical evidence

Existing Run Records retain their original identities and interpretation.
A historical Candidate Bundle does not become a Karn Construct Definition by relabeling it.
The vendored [Bench Contract](BENCH-CONTRACT.md) remains the reference for the legacy Candidate Bundle API.
Candidate Bundles can no longer be executed; their records stay readable without Ozolith.
This consumer contract governs Karn v4 and v5 execution.

## Relevant ADRs

| ADR | Decision |
| --- | --- |
| [ADR-004](../adr/ADR-004-docker-agent-containers-replace-python-adapters.md) | The host stages, launches, harvests, and evaluates isolated candidates |
| [ADR-005](../adr/ADR-005-in-place-workspace-engine-with-snapshot-fallback.md) | Preserve final Workspace and snapshot/fallback evidence |
| [ADR-012](../adr/ADR-012-independent-host-for-karn-benchmark-candidates.md) | Karn builds candidates and an independent bench host executes their declared contract |
| [ADR-013](../adr/ADR-013-grading-runs-in-a-network-less-grader-container.md) | Candidate code executes only in a network-less grader container |
| [ADR-014](../adr/ADR-014-silverquillm-runs-karn-constructs-without-ozolith.md) | SilverquiLLM runs Karn constructs without Ozolith; Candidate Bundle execution is removed |
| [ADR-015](../adr/ADR-015-results-repo-keeps-graded-workspaces-as-diffs.md) | The results repo keeps each graded workspace as a diff from one shared baseline |
| [ADR-021](../tombstone/ADR-021-rename-regression-to-collateral.md) | Rename record: evaluation-sense "regression" names retired or renamed |
| [ADR-022](../adr/ADR-022-pi-constructs-run-against-a-bench-started-local-model-server.md) | pi constructs run against a bench-started llama.cpp server, observed by a host-side relay |
| [ADR-023](../adr/ADR-023-run-cost-is-the-reported-cost-checked-per-request.md) | A run's cost is its Reported Cost whenever the CLI gave one, checked request by request against the Estimated Cost |
| [ADR-024](../tombstone/ADR-024-rename-login-cooldown-to-cooldown.md) | Rename record: Login Cooldown renamed Cooldown, one window of a Cooldown Schedule |
| [ADR-025](../adr/ADR-025-a-resumed-karn-run-is-one-benchmark-run-made-of-run-legs.md) | Resuming is opt-in and best-effort: a Resumable Run that is cut short is held, and continues as one Benchmark Run made of Run Legs |
