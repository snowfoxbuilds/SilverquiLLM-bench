Status: ACCEPTED
Date: 2026-11-29

# ADR-025: A Resumed Karn Run Is One Benchmark Run Made of Run Legs

## Context

A Karn run that a subscription's usage limit or a runner or host interruption cuts short is settled from what it left, and its unfinished cards score zero.
The costly losses were usage limits: the CLI retried rejected requests for hours, the login then failed, and the run was recorded as an authentication failure, among them a seven-hour run with ten of eleven cards passing and two October runs of about five hours each.
ADR-008 gave the historical `--image` lineage a resume in which each Resume Leg is an independent Benchmark Run, linked by `resumed_from` and never leaderboard-valid, and it rejected extending a run for three reasons: the prior run's audit trail would be changed in place, a run finished in a second half would look like one finished in one go, and snapshots tied to one run's deadline do not merge.
The Karn integration keeps every run as evidence and has no leaderboard eligibility gate, Karn's runtime files can continue a native CLI's own session, and a run's record is written once, at its end.
Whether each native CLI continues a session from a directory the host binds is not yet qualified, so resuming cannot be something a run's result depends on, and it must not change how any existing batch behaves.
This decision supersedes ADR-008 for Karn runs only; ADR-008 still describes `silverquillm legacy resume`.

## Decision

- **Resuming is opt-in and best-effort.** A run is a Resumable Run only when its Batch sets `resumable`, or a direct run asks for it; the setting is off by default, and a run without it behaves exactly as before in every respect. Nothing promises that a Resumable Run resumes: the operator may settle it, and a session that does not load ends the run with its partial work graded.
- **A resumed run stays one Benchmark Run.** It keeps its run id, run directory, Workspace, snapshot stream and budget, and has one Run Record, written once when it ends. Each stretch of execution between a start and an ending is a Run Leg, and a Benchmark Run with more than one is a Multi-leg Run.
- **Only the workload's own ending decides.** A leg is held only when its workload was interrupted or stopped by the provider. A workload that already reached a final ending is settled for that ending even when the runner died while grading or publishing it, and a launch that never started a container is no leg at all.
- **Two endings hold a Resumable Run.** A Provider Limit Stop, where Karn's runtime files, started with resume on, end the CLI at the first request the subscription's usage limit rejects; and an interruption of a started workload: a signal to the runner, the operator's included, or a runner or host that died. The model's own output-token limit, any other nonzero exit, and the budget deadline are the candidate's result and are never resumed.
- **A Held Run waits for the operator.** It is unpublished and ungraded, holds no Login Profile, and is listed with its cause and, for a Provider Limit Stop, the reset time. Only the operator ends the hold, by resuming the run or by settling it; settling grades the partial work as recovery does. Nothing resumes a run automatically, and nothing reruns one from the start.
- **The session lives in the run directory.** The host binds a session directory from the run directory into every leg's container, and Karn's runtime files keep the native CLI's session there and continue from it, telling the agent that it was interrupted from outside and that a tool call in flight did not finish. Nothing is copied into or out of a Login Profile's native state, and every leg gets a fresh CLI home.
- **The budget counts running time.** The time each leg used is kept, a later leg gets what remains, and the gap between legs is recorded and never charged.
- **A later leg may use another login.** The operator may resume on any Login Profile of the same Login Pool, by default the one the run last used, and the record names each leg's profile. Each leg's costs and usage readings count for the profile that leg used.
- **A Provider Limit Stop rests on the candidate's own report.** The usage-limit ending and its reset time come from the candidate's result document, and the host asks for no second observation of the provider. It writes a `provider-limit` Cooldown on the whole profile, bounded: a reported reset counts only when it is in the future and within seven days, the provider's longest window, and otherwise the bounded fallback a tripped Usage Limit uses applies. One stop writes one Cooldown.
- **No candidate is checked for the ability to resume.** Any candidate's run may opt in. One whose image has no session facility, or whose adapter keeps no session, is still held on an interruption, and resuming it settles it as interrupted with its partial work graded. Only a candidate with a subscription login can end at a Provider Limit Stop.
- **Each leg is observed on its own.** A leg has its own directory for telemetry and logs, and the record lists the legs with their cause of ending, the gap before each, the profile, and each leg's cost and Agent Turns, beside the run's totals.
- **Multi-leg Runs count.** Analyses include them by default, the record marks them, and an analysis may select on that attribute under criteria it states. Once enough exist, one analysis compares them with uninterrupted runs.

## Consequences

- **Positive**: no existing batch changes: a run that did not opt in meets a usage limit, an interruption and recovery exactly as before. For a run that did, a usage limit or a crash may cost only the gap and one re-reading of the session, and a limit ends the run in seconds under its true cause.
- **Positive**: ADR-008's reasons are answered for this path. No earlier evidence changes in place, since a leg adds a directory and the record is still written once; the leg list and each leg's own measurements keep a run finished after a gap distinguishable from one finished in one go; and the snapshot stream belongs to one run with one budget, which a gap pauses.
- **Negative**: the costly runs are saved only where the operator opted in beforehand. A Held Run has no record until the operator acts, so a forgotten one is evidence nobody can read; the queue and the monitor must keep showing it. A resume after the provider's prompt cache has expired sends the whole session again as input, which adds to that leg's Run Cost.
- **Negative**: resumable and other runs differ in how a usage limit ends them, an early stop against the CLI's own retries, so the two are not the same observation at that point; the record says which a run was. Whether a resume changes what a run achieves is assumed to be negligible and is not yet measured.
- **Negative**: a workload can put its own shared Login Profile on Cooldown by reporting a usage limit that did not happen. The bench already trusts the same result document for a stronger action: a failure code of `authentication` puts the profile under a Login Block with no end. The Cooldown is bounded to seven days, visible under its own source, removable, and possible only for a run that opted in.
- **Negative**: opting in does not tell the operator whether a candidate can resume. A Construct Definition declares no session facility, so a run of an image that cannot continue is held like any other and found out only at the resume, where it settles, visibly, with its partial work graded; the hold delayed its record for nothing.
- **Neutral**: a resume needs the candidate image and the run's retained definition, where recovery needs neither. Legacy Resume Legs, Resume Chains and their `resumed_from` records keep their meaning.

## Alternatives Considered

- **Hold every interrupted run**: rejected. It would change every batch: an operator's Ctrl-C and a restart's recovery would stop publishing records until someone settled each run, and every run would get the early usage-limit stop, all for a facility that is not yet qualified.
- **Linked independent runs, as ADR-008 has them**: rejected. Each leg would be graded and published apart, a leg starting from another's Workspace is not comparable with a full run, and the reader would have to rebuild one execution from several records.
- **Resume automatically at the limit's reset or after a restart**: rejected for now. The costly cases were weekly limits whose reset is days away, and the operator may prefer another login or to settle; a command keeps that choice visible.
- **Copy session files out of the login's native state after each leg and back before the next**: rejected. The login plugin clears that state, a copy in either direction can fail halfway, and a bound directory in the run directory needs neither.
- **Require a host-verified observation of the provider's rejection before the Cooldown**: rejected. The host has no view of the provider that the workload does not also control, the Login Block already acts on the same document with no bound, and a bounded, removable Cooldown on an opted-in run is the smaller risk.
- **Refuse to opt in a candidate that cannot resume**: rejected. Nothing in a definition says whether its image keeps a session, existing images are immutable, and a check that guesses would refuse candidates that work or admit ones that do not; settling at the resume is the honest best-effort outcome.
- **Charge the gap to the budget**: rejected. A run would lose its remaining time to a cause outside the candidate.
- **Rerun from the start when a session cannot be loaded**: rejected. A fresh execution is another Benchmark Run, which campaigns already schedule.
- **Leave Multi-leg Runs out of analyses by default**: rejected. Collection has no eligibility gate, and the marked attribute lets each analysis decide.
