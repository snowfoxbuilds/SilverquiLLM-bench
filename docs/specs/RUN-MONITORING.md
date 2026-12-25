Status: DRAFT

Last updated: 2026-11-29

# Run Monitoring

`silverquillm top` is a terminal monitor over this host's live Benchmark Runs, the batch queue, the Login Pools, and the Results Repo's history; the only things it changes are the Login Pools' slots and the GPU Slots' Cooldown Schedules, when the operator asks, and, on its own, its Monitor Snapshot and Monitor Cache.

## Context

The scheduler and `silverquillm run` print nothing while a run is in progress, and the previous `top` showed only batch counts.
An operator needs to see what is running, what it costs, how close each Login Profile is to its weekly subscription limit, what is queued, and how past runs went, without reading run directories by hand.
This page replaces the historical image-run artifact and telemetry spec; that layout is recoverable from git history, and [Benchmark Runner](BENCHMARK-RUNNER.md) keeps the legacy runner overview (grilling 2026-10-07).

## Design

### Command and scope

`silverquillm top` opens the monitor; `silverquillm queue ls` stays the scriptable one-shot queue listing (grilling 2026-10-07).
The monitor is a Textual application shipped as the optional `monitor` extra (`silverquillm-bench[monitor]`), so grader and candidate environments never install it; without the extra, `top` prints a one-line install hint.
Without a terminal, `top` draws nothing and points to `top --json`.

`silverquillm top --json` prints one snapshot of what the dashboard shows as a JSON document and exits; it needs no terminal and no `monitor` extra, so an operating agent without a TTY sees the same facts (grilling 2026-10-14, #225).
It is built from the same poll as the dashboard, so its stages follow [Run stages](#run-stages) exactly, and it is read-only like the monitor.
The document (`schema_version` 1) has the host label, each resolved location and its source, the configuration, Docker and exclusion errors, the dispatch mode, the queue ledger's status (`none`, `ok` or `damaged`, with the error), and the dashboard counts.
`capacity` has the host configuration's `max_live_runs`, re-read on every snapshot so it is never older than `taken_at` (null for no cap, and for a configuration that cannot be read, which `errors.config` then reports) and `batch_live`, the live runs the monitor attributes to a Batch, which can differ from the scheduler's own count for the cap (for example while a worker is probing, or when a worker has died) (grilling 2026-11-29).
`runs` lists every live run with its stage and needs-recover reasons, in the target design a Held Run's cause, reset time and remaining budget (`held`) and the number of Run Legs it has run, the Batch and entry that started it, benchmark, construct, Candidate Hash, model and effort, Login Profile, budget, start time and elapsed container time, its container, run directory, estimate, and Run Cost with its source (`run_cost_usd`, `run_cost_source`: `reported` or `estimated`, provisional until `cost_recorded`).
Live and queued runs carry `review_item`, the Review Item a code review run reviews and null for any other run; the dashboard shows it beside the benchmark (grilling 2026-12-22).
`queue` lists every Batch in queue order with its status, the run ids it has started and its unstarted entries; the status uses `queue ls`'s strings (`pending`, `running`, `done`, `missing_state`, `ledger_damaged`, `unsupported_legacy_batch`, `error`) (grilling 2026-10-14).
`logins` lists every Login Profile with one state word (`pending`, `blocked`, `unknown`, `busy`, `cooldown` or `free`, most blocking first), the pending run, its Login Block's reason and run, its Cooldown Schedule (`cooldowns`: each Cooldown's start, end, scope, source, set time and note; the state is `cooldown` only while one for every run is in force), its Usage Limit (`usage_limit`: `weekly_percent`, `fable_percent`, each null when unset), the other slots of its pool on the same subscription account (`account_slots`, null when its account cannot be told), the run holding it, its Estimated Weekly Usage, and its Fable limit (`fable_usage_percent`, `fable_usage_estimated`, `fable_resets_at`, null until a reading of it has been seen) whatever model it runs.
`gpu_slots` lists every GPU Slot with one state word (`held`, `unusable`, `busy`, `unknown` when the lock table cannot be read, or `free`, most blocking first), why no run can use it (`unusable`: the reason admission gives, `gpu_slot_unknown_gpu:…` or `model_server_lock_unusable: …`), why it is busy (`compute_process` or `memory_used`), its Cooldown Schedule (`cooldowns`, as for a Login Profile, each with `extend` when it is extended while used outside the bench and its `extensions`, and `cooldown_until` with the `cooldown_extensions` of the one in force that ends last; the state word `cooldown`, after `unusable`, while one is in force), the run holding it, and each of its GPUs' index, name, UUID and used and total memory from `nvidia-smi`, or null with `gpus_reason` when `nvidia-smi` cannot be read (grilling 2026-11-16).
`orphaned_gpu_schedules` lists each Cooldown Schedule kept for a value `gpu_slots` no longer lists that still has a Cooldown not yet ended, with its `gpu_slot` and `cooldowns` (grilling 2026-11-18).
A run's Batch and entry come from the retained Batch state files (`state/<batch>.json`), not from the Batch TOMLs, so a run keeps its Batch after the TOML is removed or stops parsing, as when recovery publishes a run whose Batch file is gone; a missing, oversized or invalid state file attributes nothing, and a run two entries claim has no Batch, never an arbitrary one (grilling 2026-10-15).
Since it follows no log, the one-shot snapshot reads each running Claude container's recent log once, `docker logs --timestamps --tail` without `--follow`, through the same line and usage parsers a followed log uses, so the live weekly reading the dashboard would show feeds the same [Estimated Weekly Usage](#estimated-weekly-usage); the read is bounded in time (5 s) and bytes (8 MiB), its `docker logs` is always ended, and only the parsed reading is kept, never a log line (grilling 2026-10-15).
When Docker cannot be read or the log holds no valid reading, the estimate rests on the records, as the dashboard's would without a reading.
`queue ls --json` keeps its own row shape for scripts that read the queue alone.

While the dashboard is open, it also writes that document to a **Monitor Snapshot** file, so a reader on another host, such as the operator's web dashboard, sees this host without running anything here (grilling 2026-11-29).
The path is the host configuration's `monitor_snapshot` (unset writes nothing), on the host's own disk: readers elsewhere reach it through the host, and the shared backup mount is never used for it.
It is written from the poll the dashboard already takes, at most every 10 s, by writing a sibling file and renaming it over the old one, so a reader never sees a partial document.
A new file is created with mode 0644 less the process umask, and a refresh gives the replacement the mode the file already has, so an operator's `chmod` stays.
A write that fails never stops the poll: the dashboard shows a row directly below its top bar, "snapshot write failed:" then the reason and the path (which may wrap), until a later write succeeds.
The document is the one `top --json` prints, built from the dashboard's own poll: its live weekly readings come from the followed logs rather than a one-shot read.
Nothing writes the file while no dashboard is open, so it ages; a reader judges it by `taken_at`, and the runbook treats one older than 5 minutes as "no live monitor on this host".
A failed write (the mount is gone, the disk is full) shows once in the dashboard's error line and never stops polling.

A cold `top --json` reuses the **Monitor Cache**, so with the cache warm it costs what a warm poll does and several callers on one host never multiply the work; before the first write (just after installing, or after a code update) each caller reads every record once (grilling 2026-11-29, #259).
The cache holds what the poll derives from files: validated retained and published records, the Results Repo history and its grades and Net Card Scores, and the weekly-usage accounting; each entry is keyed by its files' identity (device, inode, modification and change times, size, link count, and whether the monitor may read the file now, so a new link, a permission or ownership change, or a file becoming unreadable is a miss), and for a Net Card Score by the scoring data's files' identity together with the target ids the audited tests' directories give and whether the benchmark loads at all, resolved once per derivation and used both for that key and for the scoring data the score is derived from, so a call stats every file and re-reads only those that changed, and a score never outlives a checkout that can no longer produce it.
The locations the monitor polls, keys and keeps in the Monitor Cache, and reports in the snapshot are used as given: a relative one is joined to the working directory and nothing is normalised or canonicalised, so the kernel resolves every `..` and link on each open (grilling 2026-11-29).
A run's live-output redactions are found exactly as the runner finds its Login Profile (`logins_root`), so the monitor hides what the run was given; when a run names a profile whose stored login cannot be read, its live output is withheld, with a notice in place of its lines, until it can be, and no unredacted line reaches a view.
A Net Card Score is derived only while the configured bench checkout is reachable as given, and its cache key takes the scoring files' identities from the benchmark root the loader resolved and read; otherwise the score is absent for that pass and nothing derived from it is kept.
The slot actions (cooldowns, enrollment, removal) and the GPU Slot schedules resolve their paths themselves; how they treat a location the kernel cannot reach is tracked in #313.
`pointer/../state` therefore names the `state` beside wherever `pointer` really points, and a path whose component before a `..` is missing or cannot be searched makes every poll and cache open through it fail, never a sibling the configured path cannot reach; a relative Results Repo or runs directory reuses the same entries from the same working directory, and the snapshot reports each location as given.
A verdict no file settles is never kept for another process: a read that failed for a moment (too many open files, an I/O error), a record refused for having a second link, and a summary derived while its benchmark's scoring data failed to load are all derived again by the next call; a cached score whose scoring data fails to load in a pass is shown as none for that pass, as a fresh read would show it, and never kept. A record whose benchmark is not one directory name has no score, and its path is never built from that name; the rule is the one the benchmark loader and the Run Record validator apply, so no reader accepts or refuses a name the others don't.
The whole cache is keyed by the code that derived it: every file of the `silverquillm` package (sources, schemas and other package data), hashed first thing when the package is imported, before any of its modules runs, and checked again under the writer lock before every write, an explicit rebuild's included; the installed versions of `silverquillm-bench`, `jsonschema`, `jsonschema-specifications`, `referencing` and `rpds-py`, and the Python version; a file written by other code is never read, and a process whose package files changed after it started writes none.
What only the moment can say is read fresh on every call: Docker, the lock table, Login Profiles, GPU Slots, and a running Claude container's recent log.
The cache lives under the state root, which it never creates: with no state root, nothing is written and the dashboard says so; the cache's own directories are made owner-only, and every file operation is anchored to them without following a link, so a linked cache directory is refused and nothing outside it is read, replaced or removed. One process writes it at a time, and a writer that cannot take the lock reads the cache and leaves it as it is; a writer encodes its entries only once it holds the lock and knows it will write. A temporary file a killed writer left is removed once it is an hour old, and a run directory that went away takes its entries out at the next write.
Opening the dashboard rebuilds the cache from nothing, as `top --json --rebuild-cache` does, reading every record, so a stale entry never outlives a restart: the rebuild writes a new generation and swaps it in whole, and other callers keep the old one until then. An ordinary writer that finds a newer generation adopts it; one that fails to read it, or its header, for a moment leaves it in place, reports that in the error row and tries again on a later poll. The header read and the full read make the same checks on the file (regular, one link, within the cap, no link followed), and a file found unusable is replaced only while the file there is still that very one, compared by device, inode, change time and size under the writer lock, so a repair or a rebuild another caller wrote meanwhile wins; replacing it writes a new single-linked file, so a hard-linked backup of the cache stops costing every later call a cold start. An open dashboard checks the generation on disk at every poll, by its header alone, and adopts a newer one even with nothing of its own to save, so a `--rebuild-cache` run elsewhere reaches it at its next poll; a header it cannot read is reported in the error row, and a generation that loads clears an earlier failure to load one.
Until the first snapshot arrives the dashboard says it is building the monitor cache, in the row below the top bar, where it stays visible on a narrow terminal and beside any first poll's failure.
A rebuild that cannot take the writer lock is not silent: `top --json --rebuild-cache` waits up to 5 seconds, then prints the document, names the lock on stderr and exits 1; the dashboard never blocks its poll for it, says in its error row that the rebuild is waiting, and tries again on each later poll.
The cache keeps the inputs of every figure, never a figure the moment decides: a weekly percentage is computed at each poll from the readings and spend the cache holds, so a window's reset shows with every file unchanged.
The cache is the file `<state_root>/cache/monitor/monitor-cache.json`: a header line naming its format, code version and generation, then the entries as plain JSON, decoded field by field into the summaries' own types. It can name no code; an entry holding anything the record path could not have produced (a time without a zone or before 2000, a negative count or amount, a Net Card Score of another shape, a summary of another path) is left out and derived again, and anything other than a regular file at the path, a corrupt file, one from other code or one over 128 MiB reads as an empty cache, which the dashboard reports until the next write replaces it. A cache that would exceed 128 MiB is not written, and the dashboard says why.
A poll that fails shows its message in the dashboard's error row below the top bar, with the Monitor Snapshot's and the Monitor Cache's failures; the last good snapshot stays on screen, and each message clears once its cause does.
The Monitor Cache keeps its failures apart: a header that could not be read, a generation that could not be loaded, and a write that did not happen are each their own message, so a clean header read clears only its own and a write still pending keeps showing (grilling 2026-11-29).
A cache file seen as a link is condemned only while a no-follow look still finds a link there; a regular file renamed over it meanwhile, such as another caller's rebuild, is read again instead, and one that vanished is absent, so a race never discards a rebuild.
Adopting another caller's generation, whether between polls or while saving, makes the next history read come through the adopted entries at once.
A cold `top --json` on a host with about 1,300 run directories and 3,000 published records takes under 5 seconds, and its document equals the one a rebuild would give.
The operator procedure that uses this document is in the Results Repo runbook (`runbook/monitoring-and-recovery.md`, snowfoxbuilds/bench-results#20).

The monitor is read-only except for the Login Pools' slots, the GPU Slots' Cooldown Schedules, its Monitor Snapshot and its Monitor Cache (grilling 2026-10-07, 2026-11-04, 2026-11-18, 2026-11-29).
It never stops or recovers a run except to settle a slot's pending login before signing that slot in, edits a Batch, or fetches or pulls the Results Repo, and it takes no lock a runner or the scheduler takes except a slot's own, the way `silverquillm login` does.
Besides its Monitor Snapshot and Monitor Cache, which it writes on its own, every write is one the operator asks for with a key in the LOGINS pane or the [capacity view](#capacity-view) and goes through the same code as the matching `silverquillm login` or `silverquillm gpu` subcommand, only for an enrolled Login Profile or a GPU Slot:

- adding, changing or removing a Cooldown (2026-10-08; schedule grilling 2026-11-18), which touches nothing else of the slot (not its stored login, its lock, or a run holding it);
- setting or clearing a Login Profile's Usage Limit, which checks the limit at once ([Karn Benchmark Contract](KARN-BENCHMARK-CONTRACT.md#subscription-authentication)) (grilling 2026-11-18);
- signing a new slot in, or an enrolled one again, which ends the slot's Login Block when it succeeds (grilling 2026-11-04); a slot an interrupted run left pending is settled first, keeping that run's native sessions in its evidence, exactly as `silverquillm login refresh` settles it ([Karn Benchmark Contract](KARN-BENCHMARK-CONTRACT.md));
- removing a slot and its stored login, only after the operator confirms, and never one in use or holding a pending login (grilling 2026-11-04).

A sign-in prints a long URL and reads a pasted code, so the monitor hands the terminal over for it: it suspends its own screen, runs the same enrollment as `silverquillm login refresh` in the plain terminal, waits for Enter so the outcome can be read, and then redraws (grilling 2026-11-04).
Polling pauses while the terminal is handed over; runs and the scheduler carry on.
A terminal the monitor cannot hand over to refuses the key and names the CLI command instead.
Stopping a run, recovering, resuming or settling a Held Run, and editing the queue stay CLI and file operations.

Live views cover this host only: its Docker daemon, its run directory, its batch queue, and its Login Pools (grilling 2026-10-07).
History comes from the local Results Repo clone as it stands; runs from other hosts appear once the clone is pulled and show their host label.

### Locations and host configuration

The monitor resolves the Results Repo, batch queue directory, run directory, and state root exactly as every Karn command does, through the host configuration described in [Karn Benchmark Contract](KARN-BENCHMARK-CONTRACT.md#operator-entrypoints-and-records).
The STATUS pane names each resolved location and the source it came from (flag, environment, or configuration file).

The configuration file also carries the monitor's own settings (grilling 2026-10-07):

| Key | Default | Meaning |
| --- | --- | --- |
| `[usage_rates] codex` | `5` | Run Cost in USD that counts as 1% of a Codex Login Profile's weekly allowance |
| `[usage_rates] claude` | `25` | Run Cost in USD that counts as 1% of a Claude Login Profile's weekly allowance |
| `[monitor] theme` | the built-in theme | Theme name, see Look and feel |
| `monitor_snapshot` | unset, no file | Where an open dashboard keeps its Monitor Snapshot, see Command and scope; a relative path resolves from the file's directory |

A provider is named by its login plugin: `karn-codex-login` is `codex`, `karn-claude-login` is `claude`.

### What the monitor reads

| Source | Used for |
| --- | --- |
| Docker containers labelled `org.silverquillm.run` | Which runs are executing, container start time, and the run directory (the `/workspace` bind source) |
| `<run-dir>/run-input.json` | Benchmark, construct, Login Profile, budget, and host start time of a live run |
| `<run-dir>/candidate/constructs/<construct>/definition.json` | Candidate display of a live run |
| The kernel's lock table (`/proc/locks`) for `<run-dir>/.runner.lock` and each Login Profile's `runner.lock` | Whether a runner or recovery still owns a run, and whether a Login Profile is busy, without taking or creating any lock |
| `<run-dir>/run-record.json` and `<run-dir>/recovery-N/run-record.json` | Whether a run's record is retained, whether its workspace writers were confirmed stopped, and its linked recovery |
| `<run-dir>/observations.events.jsonl` | Live request rows, provisional Run Cost |
| `docker logs -f`, then `<run-dir>/host/stdout.log` and `stderr.log` | Activity, stderr and raw tabs; Claude subscription usage readings |
| `<run-dir>/snapshots.json`, workspace git history | Workspace tab |
| `batches/<id>.toml` and `batches/state/<id>.json` | Queued runs and Batch status |
| Login Pool directories under the state root | Enrolled Login Profiles, each one's pending login journal with the run that owns it, its Cooldown Schedule and its Usage Limit, which slots share an account, a reported early reset, and usage no Run Record holds |
| `gpu-slots/` under the state root | Each GPU Slot's Cooldown Schedule, and any left for a value `gpu_slots` no longer lists |
| A Login Profile's stored login (`secret.json`) | The values its login plugin redacts, so live lines can be redacted; nothing derived from it is shown |
| A live Codex rollout under a busy Login Profile's `plugin/work/sessions/` | Codex subscription usage readings, the `rate_limits` field only |
| Results Repo `results/` and `exclusions/` | History, Exclusions, past durations, recorded subscription usage readings, and whether a retained record is published |
| The bench checkout's `benchmarks/<benchmark>/data/known_defects.json`, `attribution.json` and `target_attribution.json` | Each historic run's Net Card Score, derived again when those files change |

The Results Repo has no index, so the monitor reads its records directly and caches each one by modification time (grilling 2026-10-07).
A Login Profile's `plugin/work` directory sits beside its live credentials, so the monitor reads nothing there except the `rate_limits` field of Codex rollout lines.

### Run stages

The monitor follows every run on this host that has a run directory or a run container, and puts each in exactly one stage (grilling 2026-10-07).
A run directory and a run container are one run when the directory's path, taken under its resolved parent, is the container's bind source, so a relative or linked run root still yields one row per run; a linked run directory itself is never followed.
A stage comes from these observations, never from a record's existence alone:

| Observation | Source |
| --- | --- |
| Owner | Whether a process holds the run's `.runner.lock`; the runner and `silverquillm recover` both hold it, so it is read from the kernel's lock table and never taken |
| Container | Whether `sq-run-<run-id>` is running, stopped, or absent |
| Retained record | The original `run-record.json`, and any linked recovery `recovery-N/run-record.json` whose `recovery_of` names the run and whose writers were confirmed stopped |
| Final record | A linked recovery, retained or published and named by `recovery-record.json`, or an original whose `execution.workspace_stopped` is true; an original with `workspace_stopped: false` is an unconfirmed observation and never final |
| Publication | Whether each retained record is published: a record in the Results Repo under its Candidate Hash and run id whose own identity matches that location; unknown when no Results Repo is resolved |
| Pending login | Whether a Login Profile's pending login journal names the run |
| Hold (target design) | Whether the run directory has a readable hold (`held.json`), which names the cause, when the last Run Leg ended, the budget used, and the reset time when known |

The first matching row decides the stage; the Held stage, and everything on this page that names a Resumable Run, a Held Run, a Multi-leg Run or a `provider-limit` Cooldown, is target design until [Held and multi-leg runs](KARN-BENCHMARK-CONTRACT.md#held-and-multi-leg-runs) ships (#309):

| Stage | Rule | Shown as |
| --- | --- | --- |
| Finished | No owner holds the run, or ownership is unknown, a final record exists, every retained record of the run is published (or no Results Repo is resolved), and no pending login journal names the run | not shown; the run belongs to history |
| Unknown | The kernel's lock table cannot be read | `?`, with the Needs recover reasons that would apply |
| Starting | An owner holds the run, no record is retained, its container has not started, and no `host/host-result.json` exists | ◌ |
| Running | An owner holds the run, no record is retained, and its container is running | ▶ |
| Grading | An owner holds the run, no record is retained, and its container has stopped or been removed | ⚖ |
| Recording | An owner holds the run and a record is retained: the runner or a recovery is publishing, settling its login, or reconciling an unconfirmed stop | ✎ |
| Held | No owner holds the run, no record is retained, no pending login journal names it, and its hold is present: a Held Run waiting for the operator to resume or settle it ([Karn Benchmark Contract](KARN-BENCHMARK-CONTRACT.md#held-and-multi-leg-runs); grilling 2026-11-29) | ⏸, with the cause and, for a Provider Limit Stop, the reset time |
| Needs recover | No owner holds the run | red, top of the running pane |

Ownership comes from the kernel's lock table, never from taking the lock: a probe that held the lock even briefly could make a starting recovery refuse the run.

Every record, retained or published, counts only when it passes the Run Record's own validation, read from regular files within a size bound and cached by file identity.
A record that fails it, or a directory without a valid record, establishes nothing: it is never final and never published.

A Needs recover row names every reason that applies, and whether the run's container is still running:

| Reason | Meaning | What `silverquillm recover` does |
| --- | --- | --- |
| No record | The runner died before retaining a record; a detached container may still be running with nothing to harvest it | Stops the workload on request, grades once, and publishes; a Resumable Run whose workload was interrupted is held instead, its login settled, unless `--settle` is given, while one whose workload had already reached a final ending is settled for that ending (grilling 2026-11-29) |
| Unconfirmed stop | The only record is an original with `workspace_stopped: false` and no linked recovery | Stops the workload, settles the login, grades once, and retains and publishes a linked recovery; the original stays unchanged |
| Unpublished | A retained record, original or linked recovery, is missing from the Results Repo, though its scores may be final | Publishes the same retained record under the same id, without grading again |
| Login settlement pending | A pending login journal still names the run, so its login harvest failed or was interrupted | Settles that login under the login lock, preserving the run's native sessions first |
| Unreadable record | A retained record, original or linked recovery, fails validation | Refuses the run until the record is repaired |
| Mismatched record | The retained original names another run | Refuses the run (`recovery_run_identity_mismatch`) |
| Ambiguous linked recovery | More than one linked recovery is retained | Refuses the run (`ambiguous_retained_recovery`) |
| Unreadable published record | The Results Repo holds a directory for the record that is not a valid record of that identity | Refuses to read it until it is repaired |
| Ambiguous published record | With no retained record, more than one published record carries the run id | Refuses the run (`ambiguous_interrupted_run_record`) |

A linked recovery that is retained, published, and settled makes the run Finished, so the original's unconfirmed record stops raising a warning while staying unchanged in history.
A run directory with no `run-input.json`, no retained record, and no owner never launched; recovery has nothing to settle, so the monitor ignores it.
With no local retained record, the run's only published record decides: final when its `workspace_stopped` is true, otherwise an unconfirmed stop.
A run whose records cannot be read, are misplaced, or are ambiguous is shown as Needs recover with the error, since `recover` would refuse it too.

These cases must hold:

| Case | Stage over time |
| --- | --- |
| A normal run | Starting, Running, Grading, Recording while its record is published, then Finished |
| The runner is killed while the workload runs | Needs recover (no record), with the container still running |
| A record retained with `workspace_stopped: false` | Needs recover (unconfirmed stop) until a linked recovery is retained and published, then Finished |
| A record retained but not yet published | Needs recover (unpublished), even with final scores, until `recover` or a scheduler pass publishes it |
| A failed login harvest after a published, stopped record | Needs recover (login settlement pending) until settlement succeeds, then Finished |
| A Resumable Run whose runner died during execution, once recovered without `--settle` | Held, until the operator resumes it or settles it |
| A Resumable Run whose runner died while grading a workload that had already ended | Needs recover (no record), then Finished with that ending; never Held |
| A Resumable Run ended by a Provider Limit Stop | Held, with the reset time |
| A Held Run whose resume is refused because its session directory holds nothing | Held, unchanged, however often it is tried, until `recover --settle` |
| A resume whose leg launches and reports that its session cannot be continued | Finished, with the `interrupted` outcome |
| A Resumable Run's container created and never started, its runner dead | Needs recover; recovery cleans up, and a first leg fails as never launched while a later one leaves the run Held |
| A recovery in progress | Recording while it holds the run, then Finished, or Needs recover with whatever it left unfinished |
| Only a published record, stopped or not | Finished, or Needs recover (unconfirmed stop) |
| An empty or misfiled Results Repo directory | Needs recover (unreadable published record) |
| A record missing its scores or naming another run | Needs recover (unreadable record, or mismatched record) |
| A malformed linked recovery beside an unconfirmed original | Needs recover (unreadable record) |

### Candidate display

A Benchmark Candidate is shown as `name · model · effort`: the Construct Definition's `name` and its `CONSTRUCT_MODEL` and `CONSTRUCT_EFFORT` runtime environment values, with `—` for a missing value (grilling 2026-10-07).
A Construct Definition's name alone does not identify a configuration, since one name has been built with different models and efforts, and every rebuild changes the Candidate Hash.
Secondary labels, shown dimmed, are the first eight characters of the Candidate Hash and of the image's recipe revision, a full commit id (2026-10-08).
Run details show the recipe revision whole.

### Dashboard

The dashboard's top row holds the STATUS pane, a single column on the left, and the LOGINS pane, which takes the larger share of the width; below them the running pane and then the queued pane each span the full width (2026-10-08).
Below 150 columns the STATUS column narrows, cutting long paths, and the two top panes stay side by side.
Live panes refresh every two seconds by default (`--interval`).
Reads run off the interface thread, one at a time: a refresh asked for while one is reading runs once after it, however many ticks or `r` presses arrived, so a slow Docker daemon delays the view rather than piling up reads.
Every read the app starts reports back exactly once, whether it read, was skipped as stale, or failed, so a read that fails or goes stale never stops later ones.
The reads run on the app's own daemon threads, never the event loop's default executor, so the process exits without waiting for a read in flight.
Quitting stops new reads, tells the monitor's followers to end their `docker logs` without waiting for them, and closes the monitor on the last read's own thread, or at once when none is in flight.

The STATUS pane shows, one above another (grilling 2026-10-07):

- the resolved locations and their sources, this host's label, and the Results Repo clone's last fetch time and how many commits it is behind its remote-tracking branch, both from local refs;
- counts of queued runs, live runs (every stage but Finished), and runs finished in the last seven days, with the all-time total dimmed.

The LOGINS pane shows each Login Pool under its own header with its untapped count, then one line per Login Profile, in slot-number order (`slot-2` before `slot-10`) (grilling 2026-11-04): a free, busy, pending, blocked or cooling-down marker, a usage bar, and its Estimated Weekly Usage with reset time and reading age (2026-10-08).
A profile with a pending login journal names the run that owns its settlement before its usage.
The pools sit side by side, one column each, so six profiles a pool fit in the height of the STATUS pane.
The pane takes the fullest form that fits the width uncut: usage bars and full wording, then without the bars, then with the wording shortened (`41% · Thu 14:00 · 12m ago`); failing those, the form that fits by cutting only profile names.
When no form fits two columns, the pools stack and the pane scrolls, as it does whenever a pool has more profiles than its height.
On a host with a local model server, one whose host config maps a llama.cpp build or lists `gpu_slots`, the LOGINS pane also shows a GPU section below the pools with its free count, one line per GPU Slot in config order (grilling 2026-11-16): its value, the GPUs' names, a used-memory bar, and a free, held, unusable, busy or unknown marker with the run holding it, why no run can use it, or why another job keeps it busy; an unusable slot is not counted free.
The monitor judges a slot unusable exactly as admission does, from the GPUs `nvidia-smi` lists and whether its lock file can be opened, without opening or locking it; an unread `nvidia-smi` alone never makes a slot unusable, and a held slot reads held whatever else is true (#269).
The holder is the live run whose server is on that GPU Slot and still serving; a run that is grading has released it.
The monitor asks `nvidia-smi` once per refresh, bounded to 10 seconds, and only on such a host; it honours the host's record of an in-flight probe but, writing nothing, keeps no record of its own, so a probe stuck under the monitor stops only the monitor's own later readings.
The section is read-only: no dashboard key acts on a GPU Slot; its Cooldowns are kept in the capacity view, and one in force shows the cooldown marker with its end, and `busy +N` once it has been extended N times while the GPU was used outside the bench (grilling 2026-11-19).

A Login Profile with a Cooldown in force for every run shows its own marker and colour and reads `cooldown until Thu 14:00 (3h12m)` before its usage, the end of the in-force Cooldown that ends last (grilling 2026-10-08); one scoped to Fable runs reads `fable cooldown until …` without the marker.
A profile or GPU Slot with a Cooldown still to come and none in force reads `⏲ Fri 09:00` (grilling 2026-11-18); the schedule itself is shown only in the capacity view, since the pane has no room for it.
A Login Profile under a Login Block shows the blocked marker in the alarm colour and reads `relogin · R re-enroll` before its usage (grilling 2026-11-04).
A pool's untapped count counts only profiles a new run could take now: not busy, not pending, not blocked, and with no Cooldown for every run in force; a Fable-only Cooldown leaves it counted.

Each pool takes the keyboard focus in turn, and the focused pool marks its selected profile; the pane scrolls to keep it in view (2026-10-08).
`t` holds the selected profile for one more hour: it moves the end of the in-force Cooldown that ends last an hour on, or adds an operator Cooldown from now to an hour from now when none is in force, so each press adds an hour.
`c` ends every Cooldown in force on the selected profile ten seconds from now rather than at once, leaves Cooldowns still to come alone, and does nothing but say so when none is in force.
`a` signs a new slot in to the focused pool, `R` signs the selected profile in again, and `D` removes the selected profile after a `y`/`n` confirmation (grilling 2026-11-04).
Each write refreshes the view at once and says what it set; a write that fails says why and changes nothing.

Each running-pane row shows the stage, benchmark, Candidate display, Login Profile, a progress bar with its Estimated %, elapsed container time with the budget beside it, Run Cost, and a cost sparkline.
The progress bar is the Estimated %, not the share of the budget used: a run is measured against how long past runs took, and the budget is only the limit it stops at (grilling 2026-10-08).
With no past runs to measure against there is no bar, only the elapsed time and budget.
A Needs recover or Unknown row shows whether its container is up or stopped, then its reasons, in place of the progress bar.
Selecting a row opens its run details.

**Estimated %** is the elapsed container time divided by the median container duration (`stopped_at` minus `started_at`) of completed, non-excluded runs of the same benchmark (grilling 2026-10-07).
A Multi-leg Run's container duration, historical and live, is the sum of its Run Legs' durations, and the gap between legs is shown apart, never counted in it (#309).
Those runs are the same Candidate Hash's when it has any, and otherwise the same Candidate display's.
The figure stays at most 99% while the run is live and is blank when no such run exists.

**Run Cost** is provisional until the run has a record, then the record's own (grilling 2026-10-07).
The provisional figure comes from the run's live telemetry events and is marked `~`; with native telemetry off it is blank.
Codex request events are priced with the bench's price table, as at the end of a run.
Claude request events lack the cache-write duration split that the price table needs, so Claude runs sum Claude Code's own per-request `cost_usd`, charging one logical request (`request_id`) once even when it is observed again; a repeat that disagrees is counted as a conflict, and an event without a request id stands alone.
Once a valid record applies to the run, the row shows that record's Run Cost, its completeness, and the requests its source gives a figure, without waiting for publication or for history to refresh.
A record's Run Cost is its recorded `run_cost`; a record written before the Run Cost was recorded takes its Reported Cost whenever it has one, otherwise its Estimated Cost, and a record written before the Reported Cost was recorded falls back to the reported total in its coverage, complete unless its Estimated Cost had a reason beyond pricing, and has no per-request reported figures, so its weekly spend counts its per-request Estimated Cost instead. That coverage total started at zero whenever any OTel event arrived, so a zero total beside a cost gap (`otel_cost_malformed` or `otel_missing_native_request`) is treated as no Reported Cost at all and the Estimated Cost is used, or the cost stays missing; the old record cannot tell that from genuine zero figures summed beside a gap, so both fall back conservatively.
The applicable record is a linked recovery before the original, and a locally retained copy before a published one; a missing recorded cost stays missing rather than falling back to the live figure.
A recorded figure drops the `~`, carries `*` when its record calls it incomplete, and shows `≠N` for N conflicting request observations.

The queued pane lists the not-yet-started run specs in queue priority order, under one header line per Batch (grilling 2026-10-07).
While dispatch is paused or draining, the pane's title says so (grilling 2026-10-13).
The scheduler may start a later Batch when an earlier Batch has no eligible Login Profile; dispatch follows the [Karn Benchmark Contract](KARN-BENCHMARK-CONTRACT.md#operator-entrypoints-and-records).
Each run takes one line with its benchmark, budget and Candidate display; a queued run has no Login Profile until it launches.
A Batch's header line shows its countdown to `not_before`, or `⚠ needs ack` for a stateless Batch the scheduler will not start by itself (lost state, or present before the queue ledger existed), and how many of its runs have started; a new Batch shows as pending, and every unstarted Batch shows the ledger error while a damaged queue ledger stops dispatch (grilling 2026-10-13).

### Estimated Weekly Usage

Each Login Profile shows its Estimated Weekly Usage and how old the underlying observation is (grilling 2026-10-07).
The estimate is computed by one estimator the monitor shares with the host's Usage Limit check, so the figure shown is the one that trips a Usage Limit (grilling 2026-11-18); the check runs without the monitor, from the records and readings the host itself holds.
A limit set from the monitor is checked by that estimator against what the monitor estimated the profile from: the run directory, Results Repo and bench root it was given, flags included, its host label and configuration, and the live readings it keeps for the profile, each with its own reset time (#298 review).

A subscription usage reading is a provider's own report of the weekly window: a utilization percentage, a reset time, and when it was observed.
Claude reports one in its `rate_limit_event` stdout lines (the `seven_day` window); Codex reports one in its rollout `rate_limits`, as whichever of its windows lasts 10080 minutes (see [Karn Benchmark Contract](KARN-BENCHMARK-CONTRACT.md#efficiency-measurements)).
The monitor takes the newest reading for a Login Profile from its live run's output, else from the Run Records that name that Login Profile.
A review judge leaves no Run Record, so its newest readings are kept beside the stored login it used (`unrecorded-usage.json`), and its spend only when it gave no weekly reading: Claude Code's reported cost, or Codex's token counts at the bench's prices.
A judge's spend whose output holds no cost or cannot be priced is missing from the estimate until the next reading.
Login Profiles known to share a subscription account ([Karn Benchmark Contract](KARN-BENCHMARK-CONTRACT.md#subscription-authentication)) show one estimate, made from the readings and spend of all of them, each only from when it was known to be on the account, and none from before an early reset the operator reported.
In the table below, "on the Login Profile" means on any of them.
A Multi-leg Run's readings and request costs count for the profile of the Run Leg that observed them, read from the leg's own frozen observations while the run is held or in a later leg and from the record's `legs` afterwards, each request once ([Karn Benchmark Contract](KARN-BENCHMARK-CONTRACT.md#efficiency-measurements); #309).
A reading seen live is kept in memory for its Login Profile after its run ends, since the run's record may hold only an untimed copy of it; a newer reading replaces it, and it is dropped once it can no longer anchor a value.

A reading speaks for its own weekly window, and for one window after that at most:

| Situation | Shown value |
| --- | --- |
| The newest reading's reset time has not passed | The reading's utilization, plus the Run Cost observed on the Login Profile after the reading divided by the provider's rate, marked `≈` when that addition is nonzero |
| The newest reading's reset time has passed, less than seven days ago | The Run Cost observed on the Login Profile since that reset, divided by the provider's rate, marked `≈` |
| The newest reading's reset time passed seven days ago or more, or no reading exists | The Run Cost observed on the Login Profile over the last seven days, divided by the provider's rate, marked `≈` |

A newer reading always replaces whatever an older one implied.
Only a value from an unexpired reading shows a reset time; after the reset, the provider's next reset is unknown, so none is shown.

Only this host's records count toward its Login Profiles, since a Login Profile is host-local and another host's identically named slot is a different login.
A record is this host's when it is retained in this host's run directory, or when its provenance names this host's label, resolved as run provenance resolves it (`SILVERQUILLM_HOST_LABEL`, else the hostname's first label).
A record without host provenance stays in history but never counts toward local usage, and a record naming only a slot, from before Login Pools, is matched to this host's Login Profile of that slot.

A record supplies a reading or spend only when it passes the Run Record's own validation and, when published, is filed under its own identity; history still lists the rest.

A record's spend is the per-request figures of its Run Cost's source, each at its request's time; a record written before the Reported Cost was recorded counts its per-request Estimated Cost, since it has no reported ones.

Each execution's spend counts once.
A linked recovery reconciles its original's execution without running the model again, so of an execution's records only one counts.
For a run with a directory on this host that is the record its own row applies, Finished or not, so the row and its Login Profile agree; otherwise a stopped linked recovery counts before its original.
A live run counts its applicable record once it has one, and its provisional Run Cost before that.
Excluded runs count too, since an Exclusion does not undo spend.

A Claude reading retained in a record has no time of its own; the run's container stop bounds it.
Such a reading counts spend only after that stop, so spend between the reading and the stop is missing: its value is always marked `≈`, and its age is shown as a lower bound, as in `read ≥3h ago`.
When the same reading was also seen live with a time, the timed observation is used.
Runs on slots of one account overlap, so the run that stops last need not hold the newest reading.
Usage only rises within one window, so when the newest reading by these times is an untimed one, the highest reading with the same reset counts, where resets less than a minute apart are the same one, since Codex reports one window's a few seconds apart.
A timed reading is taken at its word, so a lower one after an early reset replaces a higher one at once.
A lower untimed one does so only when the provider moved the reset time with it; otherwise, and when a run that straddled the early reset brings an old reading afterwards, the operator reports the reset with `login usage-reset`.
A value from an unexpired reading reads like `41% · resets Thu 14:00 · read 12m ago`.

#### The Fable limit

Claude reports a second weekly window in the same `rate_limit_event` lines, `seven_day_overage_included`, which Claude Code 2.1.321 labels the Fable limit: Fable requests are refused once it is spent, whatever the weekly window reads (#264).
Each record keeps its newest reading beside the weekly one, and the monitor estimates it per Login Profile exactly as the weekly window, from its own readings, except that only Fable runs' (`claude-fable-*`) spend is added; that spend is converted at the provider's weekly rate until the Fable limit's own is measured.
A Login Profile has a Fable limit once a reading of it has been seen, from a live run or a record.

The dashboard shows one figure per Login Profile, since the LOGINS pane has room for one.
While a Fable run holds the profile and its Fable limit is known, that figure is the Fable limit, labelled `Fable` (`Fable ≈ 96% · resets Thu 14:00 · read 2m ago`); otherwise it is the Estimated Weekly Usage.
`top --json` reports both.
The run holding a profile is the one the monitor can tell is using its login now, never merely one whose run input names it: the profile's login lock must be held, and the run must be Starting or Running, since the runner releases the login before grading. When the profile's login journal names a run, that run is the holder; with no journal, the one Starting or Running run naming the profile is. A free profile, a journal naming no live run, or two such runs leave it with no holder, and the profile shows the Estimated Weekly Usage. So a Fable run still Grading, Recording or awaiting recovery does not keep its slot on the Fable limit after the login has passed to another run (#267 review). The holder is also the run `logins` reports holding the profile; every run's spend still counts toward both estimates, whoever holds the profile.

### Historic view

The historic view browses by benchmark, by Candidate display, or by run (grilling 2026-10-07).
Selecting a benchmark or a Candidate display lists its runs; a Candidate display expands to its individual Candidate Hashes.

A run occupies one line: run date, benchmark, Candidate display, execution status, container duration over budget, scores, Run Cost, Agent Turns, total tokens, Login Profile, host label, and the short run id.
The scores are the Net Card Score with Cards Implemented, Cards Fixed and Cards Broken over its denominator (`+0.67 7+1-0/12`), then the target-card pass rate with passed/total and the FDN and engine suites' pass rates (grilling 2026-10-14).
The Net Card Score shows for smoke, fra-hard-v2 and later benchmarks, derived from the bench checkout's scoring data (`bench_root`), or why it is unavailable; older benchmarks show a dash there and are read by their pass rates.
Every column sorts.
Excluded runs are dimmed with their reason code, and a key hides them.
A line is one Run Record, identified by where it is stored: two published records can share a run id under different Candidate Hashes, and both stay listed, each opening as itself.
Selecting a run opens its run details.

### Run details view

The header carries `◉ LIVE` or `◼ HISTORICAL`, the stage for a live run, the Candidate display and secondary labels, Login Profile, timings, the Net Card Score where it can be derived and each suite's pass rate (grilling 2026-10-14), Run Cost with its source (`reported` or `estimated`) and the Estimated Cost's breakdown by token type, Agent Turns, and token usage, each as available (grilling 2026-10-07).

| Tab | Content |
| --- | --- |
| Activity | The candidate's stdout event stream rendered for reading: assistant text, tool calls with their commands, shortened tool results |
| Stderr | The candidate's stderr |
| Requests | One row per model request with model, token types, and cost, and a cost sparkline |
| Workspace | The agent's commits, read from the workspace's reflog as a file since no git command runs in a candidate-controlled repository, and the snapshot timeline with files changed per snapshot |
| Raw | Unrendered stdout |

A Needs recover or Unknown run's header also names its reasons and whether its container is up.
A live run's header shows the same progress bar and Estimated % as its dashboard row, with the budget as text beside the elapsed time.

A live run's tabs follow `docker logs -f` and the events file; a historical run's tabs read the retained files.
Opening a run clears every tab, table, sparkline and the header first, and they show loading or unavailable until that run's own evidence arrives: nothing of the previously shown run appears under another run's header.
The header's record facts, the Requests tab and the cost breakdown all come from one applicable Run Record, the one the dashboard applies to the run.
Any other run follows the record the monitor applies to its execution on each refresh, live or Finished, a retained copy awaiting publication or a linked recovery included, so a recovery that finishes entirely between two refreshes still replaces its original; the last applied record is kept only for a refresh that could not read one, and telemetry supplies requests only while no record applies.
When another record comes to apply, such as a linked recovery replacing its original, everything the old record supplied is cleared and a fetch made for it is ignored.
A record opened from history stays that record, found by its stored location, so an original keeps showing as the original; this host's live view, logs and workspace accompany it only when this host's run under that run id was launched for the record's Candidate Hash.
A run that leaves the live view reads its retained logs once, even when this host has none, and the applicable record's detail is asked for on every refresh until it reads: its summary can reach the history after the run finishes, and a record file can be briefly unreadable.
Each stream keeps its own newest 4000 lines in its tabs, so a flood of stderr never evicts stdout from Activity and Raw.
Everything taken from a run, its records or its workspace is drawn as literal text, never as markup, and an out-of-range or non-finite number in candidate output, telemetry or a record (a count above 10^15, a time no date can hold, a negative or wrong-typed value) is shown as unknown rather than as zero, while the request it belongs to still counts.
Live Docker logs are unredacted, so the monitor applies the login plugin's redactions to every line before showing it.
Those redactions are the Login Profile's stored login when the follow starts, so a token the candidate refreshes mid-run is redacted only from the retained logs, which the host redacts with the refreshed values at capture.
A followed run keeps its newest 2000 lines, each cut at 16 KiB.
The native transcript is not shown: for Claude it largely duplicates stdout, and it sits beside the Login Profile's credentials.

### Capacity view

The capacity view is the operator's place for everything that decides what a new run can claim: the Login Pools and the GPU Slots, with their Cooldown Schedules and Usage Limits, which the LOGINS pane has no room for (grilling 2026-11-18).
It shows one table per Login Pool, a profile to a row, in slot-number order: state word, the run holding it, its Estimated Weekly Usage and Fable limit with reset times and reading ages, and its Usage Limit's ceilings.
Below the pools, on a host that lists `gpu_slots`, a table of GPU Slots in config order: state word, the run holding it, its GPUs and used memory; schedules whose value `gpu_slots` no longer lists follow as orphaned rows.
The tables scroll together in one pane, which keeps the selected row in view as the selection moves, focus passes between tables, the terminal resizes and a refresh moves the row, the schedule having focus or not, so a resource's state, usage and hold stay in sight while its Cooldowns are changed (#298 review).
Selecting a row lists its Cooldown Schedule beneath the tables, soonest first: start and end in local time, scope, source, when it was set, and its note; one in force is marked so, and a GPU Slot's Cooldown also reads `busy +N` once it has been extended and `ends on time` when it never extends (grilling 2026-11-19).
`n` adds a Cooldown to the selected profile or GPU Slot, and `e` changes the selected Cooldown, through one form of start, end, scope (Claude Login Profiles only, since only Claude has a Fable limit) and note, which takes the times `silverquillm login cooldown` takes and refuses one it cannot read, saying why, without closing; a time left as the form printed it keeps its exact instant, so changing only a note never moves the window.
A new GPU Slot Cooldown's form also offers to extend it while the slot's GPUs are used outside the bench, checked by default, and unchecked is `gpu cooldown --no-extend` ([Local Model Server](LOCAL-MODEL-SERVER.md#gpu-slots)).
An edit replaces exactly the Cooldown it opened on, keeping its source, and is refused if that Cooldown has ended, been extended or gone meanwhile; an orphaned schedule takes no new Cooldown.
An edit is the operator's override of a GPU Slot Cooldown's extension: the edited Cooldown keeps its count of extensions but is never extended again, and its form offers no choice; `x` removing one ends its extension with it (grilling 2026-11-19).
`x` removes the selected Cooldown after a `y`/`n` confirmation, a `usage-limit` or `provider-limit` one included; `L` sets or clears the selected profile's weekly and Fable ceilings in a form, every ceiling left empty clearing the limit, and the check a new limit makes runs off the interface thread, since it reads the host's history, against the [estimate the view shows](#estimated-weekly-usage), and reports when it is done.
Like every other key's write it waits for another writer of the schedule no longer than the keys' bound; a check that cannot complete leaves the limit saved, says so, and setting it again checks it (#298 review).
`a`, `R` and `D` act as in the LOGINS pane, so all of a profile's management is in one place.
Every write is one of the monitor's [writes](#command-and-scope), refreshes the view at once and says what it set.

### Navigation

Every action has a key, and the mouse is a convenience on top: a terminal reached through mosh and a multiplexer may not deliver clicks at all (grilling 2026-10-08).
`?` lists every key over the current view, and the footer names the keys of the view in front.
The list never grows past the terminal: it opens focused, scrolls with ↑ ↓, page up/down, Home and End, and on closing returns focus where it was.

| Keys | Where | Action |
| --- | --- | --- |
| `1` `2` `3` `4`, or a click on a view tab | everywhere | dashboard, historic view, run details, capacity view |
| Tab, Shift+Tab | everywhere | move between panes and tables |
| arrows, PgUp, PgDn, Home, End | everywhere | move within, or scroll, the focused pane |
| Enter, or a click on a row | dashboard, history | open the selected run |
| ↑ ↓ or `k` `j`, or a click on a profile | LOGINS pane | select a Login Profile |
| ← → or `h` `l` | LOGINS pane | the other pool, or the neighbouring pane |
| `t` | LOGINS pane | hold the selected profile one more hour |
| `c` | LOGINS pane | end the selected profile's Cooldowns in force in ten seconds |
| `a` | LOGINS pane, capacity view | sign a new slot in to the focused pool, outside the TUI |
| `R` | LOGINS pane, capacity view | sign the selected profile in again, outside the TUI |
| `D` | LOGINS pane, capacity view | remove the selected profile, after a `y`/`n` confirmation |
| `n` | capacity view | add a Cooldown to the selected profile or GPU Slot, in a form |
| `e` | capacity view | change the selected Cooldown, in the same form |
| `x` | capacity view | remove the selected Cooldown, after a `y`/`n` confirmation |
| `L` | capacity view | set or clear the selected profile's Usage Limit, in a form |
| Escape | run details | back to the view it was opened from |
| `r` | everywhere | refresh now |
| `?` | everywhere | the key list |
| `q` | everywhere | quit |
| `b`, `l` | history | focus the browse tree, the run list |
| Enter, Space | browse tree | show that benchmark, candidate or hash; expand or collapse |
| `s` or `>`, `<`, or a click on a column header | history | sort by the next or previous column |
| `S` | history | reverse the sort |
| `x` | history | hide or show excluded runs, which otherwise sit dimmed beneath the included ones |
| `[`, `]`, or a click on a tab | run details | previous or next tab, whose log or table then takes the keys |

`--no-mouse` leaves the mouse to the terminal, for selecting text.
The monitor asks the terminal for mouse reports in character cells only, never in pixels: a multiplexer reached over mosh may offer pixel reports without knowing the real pixel size, which puts clicks in the wrong place.

### Look and feel

The monitor is a dense operations console with Magic: The Gathering flavour (grilling 2026-10-07): tapped and untapped glyphs for busy and free Login Profiles, a mana colour per provider, set-symbol-style benchmark badges, and sparklines.
Every colour, glyph, and border lives in one theme definition, so the look changes without touching the views.
The default theme reads on a 256-colour terminal, and `--no-flair` selects a monochrome, plain-glyph theme.
Glyphs are single-cell characters, so columns stay aligned in any terminal font.
Pass rates take a rarity colour: mythic from 90%, rare from 70%, uncommon from 40%, common below.

## Relevant ADRs

| ADR | Decision |
| --- | --- |
| [ADR-012](../adr/ADR-012-independent-host-for-karn-benchmark-candidates.md) | Karn v4 execution and observations have an independent consumer contract |
| [ADR-014](../adr/ADR-014-silverquillm-runs-karn-constructs-without-ozolith.md) | The Karn commands, `top` among them, own the top level |
| [ADR-020](../adr/ADR-020-net-card-score-is-the-headline.md) | The Net Card Score is the headline score |
| [ADR-022](../adr/ADR-022-pi-constructs-run-against-a-bench-started-local-model-server.md) | A model-server run claims one of the host's GPU Slots, shown beside the Login Pools |
| [ADR-023](../adr/ADR-023-run-cost-is-the-reported-cost-checked-per-request.md) | The monitor shows and sums the Run Cost, recorded with its source: the Reported Cost whenever the CLI gave one |
| [ADR-025](../adr/ADR-025-a-resumed-karn-run-is-one-benchmark-run-made-of-run-legs.md) | A Resumable Run that is cut short is a Held Run, shown until the operator resumes or settles it |
| [ADR-024](../tombstone/ADR-024-rename-login-cooldown-to-cooldown.md) | Rename record: Login Cooldown renamed Cooldown, one window of a Cooldown Schedule |
