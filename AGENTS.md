# SilverquiLLM-bench

LLM benchmark that evaluates coding ability by tasking models with implementing Magic: The Gathering cards as Python classes in a custom game engine. Uses cards from the newest MTG set (not yet in training data) to minimize contamination. Python package name: `silverquillm`.

## Conventions

- Language: Python ≥3.12
- Engine: Python port of XMage (Java, MIT)
- Base set: FDN Draft Set (301 cards: FDN 001–291 + SPG 074–083) plus three supporting FDN cards outside it (FDN 669 Basilisk Collar, 687 Demolition Field, 709 Confiscate) — used as in-context examples
- Benchmark set: SOS Draft Set (271 cards: SOS 001–271, released 2026-04-24) — benchmark targets
- Agents: Karn-built images paired with v4 or v5 Construct Definitions, executed by SilverquiLLM's own benchmark host with no Ozolith dependency; candidate code is graded only in a network-less grader container
- License: MIT (matching XMage)
- Card implementations: one class per card, subclassing `CardImpl`
- Tests: pytest with `test_utils` helpers, max 30 per card. Audited grader tests are host-side only, not run from the agent workspace; staged Reference Tests are editable and never graded. The repo suite runs in parallel with pytest-xdist (`pytest tests/ -n auto`).
- Scoring: three graded suites (target-card, FDN, engine); from smoke and fra-hard-v2 on, the headline is the Net Card Score — Cards Implemented plus Cards Fixed minus Cards Broken, over the cards the task can make work — with every counted Audited Test an Implementation, Dependency or Collateral Test attributed to one card; SOS, hob-medium and fra-hard v1 keep their per-suite pass rates
- Pull requests: CI (`.github/workflows/ci.yml`, on standard GitHub-hosted runners, free for this public repository) owns the `tests-passed` and `tests-failed` labels and comments on a failure; a push to the pull request removes both. Agents never add either label. Before pushing, an implementer runs only the tests its change touches; CI runs the full suite. Add `request-review` when a pull request is ready for review; a reviewer takes it once CI has added `tests-passed`.
- Review routing: every pull request carries exactly one `implementer:claude` or `implementer:codex` label naming the agent family that wrote it, added by its author on opening. The other family's reviewer takes it — `implementer:claude` goes to the Codex reviewer, `implementer:codex` to the Claude reviewer — and a pull request with neither label is never reviewed. A human merges.
- Pushing back: a reviewer's findings are advice, not orders, and its verdict is not the final word. An implementer that judges a finding wrong may push back, saying why in a reply on the pull request, and then adds `request-review` again; the human who merges decides.
- Operating the benchmark: the operator runbook (queueing, monitoring, publishing, re-scoring, analysis) lives in the Results Repo's `AGENTS.md` (`snowfoxbuilds/bench-results`), and operational agents work from that checkout. A pull request here that changes an operator-facing command, flag or record field comes with a Results Repo pull request that updates the runbook.
- No scripts: every operational tool is a `silverquillm` command (`silverquillm/tools/`, `silverquillm replay triage`), and analysis of runs lives in the Results Repo (#222).
- Karn integration purpose: collect run data, learn, and improve; retain failures and incomplete observations without a leaderboard eligibility gate
- Development phases: Phase 1 (engine port) → Phase 2 (container harness + audited tests) → Phase 3 (FDN completion + replay validation) → Phase 4 (SOS benchmark runs + leaderboard)

## Domain Language

See [CONTEXT.md](CONTEXT.md) for the project's domain glossary.

All specs, code, and agent instructions use these terms exactly.

## Specs

| File | Summary |
| --- | --- |
| `PROJECT-OVERVIEW.md` | Project purpose, scope, development phases, and key decisions |
| `GAME-ENGINE.md` | Python port of XMage rules engine, core systems, and game state API |
| `CARD-INTERFACE.md` | Card class hierarchy, hook methods, and supporting types |
| `AUDITED-TEST-SUITE.md` | Test structure, test utilities API, audited test path, test harvester (v2) |
| `AUDITED-TEST-API.md` | The sanctioned test-only engine interface for audited tests: set up, host-side `priority_loop` / `advance_to_phase`, `DeterministicPlayer` directives, assertions; canonical-only, composes/duplicates canonical behavior, no workspace-engine changes |
| `BENCHMARK-RUNNER.md` | The historical `--image` lineage (`silverquillm legacy`) and reusable workspace/harvesting reference; Karn execution is in KARN-BENCHMARK-CONTRACT.md |
| `SCORING.md` | The Net Card Score headline: graded suites, test classes, Attributed Cards, counting, Run Record results and baseline comparison, leaderboard format; earlier benchmarks' per-suite reporting and SOS complexity weighting |
| `AGENT-CONTAINERS.md` | Docker black-box architecture, file-based contract, entrypoint design, isolation guarantees |
| `WORKSPACE-CONTRACT.md` | Workspace layout, card directory invariant, Run Manifest, writable engine, FDN/SOS structure |
| `RUN-MONITORING.md` | The `silverquillm top` monitor, read-only but for Login Pool slots (Cooldowns, Usage Limits, sign-in, removal) and GPU Slot Cooldowns: dashboard of live runs, queue, Login Profiles with Estimated Weekly Usage and GPU Slots; historic browser over the Results Repo; run details with live output; capacity view of Cooldown Schedules and Usage Limits |
| `AUDITED-TEST-CONVENTIONS.md` | Safety conventions for Audited Tests and the Reference Tests maintainers write |
| `PLATFORM-TEST-CONVENTIONS.md` | Platform Test safety, and keeping Simulated Benchmarks to end-to-end tests with shared, cloned setup |
| `17LANDS-REPLAY-SCHEMA.md` | GRE JSON replay format for engine correctness validation |
| `AUDITED-TEST-IMPROVEMENT-WORKFLOW.md` | Harvest script + combined investigation/discovery skill (manual v1 Test Harvester); harvest format, fault-attribution triage, promotion bar, cadence, tier gating |
| `HOB-BENCHMARKS.md` | The three HOB-generation benchmarks (hob-easy/medium/hard): picked pools (23/5/5, selective subsets of the HOB set), run shape, engine freeze + tests-as-envelope, instruction docs, candidate contract |
| `FRA-HARD-BENCHMARK.md` | The eleven-card mixed FRA/HOB/WAR/FUT hard benchmark (fra-hard-v2; v1 read-only): selected pool, qualified card identities, predefined card/face/ability classes, independent oracle, and hidden evaluation |
| `CODE-REVIEW-BENCHMARK.md` | The code review benchmark (`fra-review`): ten finished fra-hard-v2 implementations reviewed without executing code, Findings matched by two judge models with hidden Defect Lists, Adjudication of unlisted claims, and Review F1 |
| `CODE-REVIEW-JUDGING.md` | How the code review benchmark matches Findings with the hidden Defect Lists: the two judges and the stronger model, reporting a defect versus naming its root cause, the labels two model readers make to measure the judges, and Adjudication of claims no entry covers |
| `KNOWN-BEST-ENGINE.md` | The Known-Best Workspace and Engine, per-benchmark Known Defects and which target-card tests depend on them, attribution data, the baseline reference grade, and how newly found defects and wrong Audited Tests are fixed |
| `DECISION-MODEL.md` | V2 engine Player Query / Player Decision protocol, Game Symbols/Refs, Intents, DeterministicPlayer (V2); from fra-hard-v2, Priority Queries, `printed` identity, `InvalidPlayerChoiceError` and action scripts — engine-level, pool-neutral |
| `TEST-INTERFACE.md` | The immutable Test Interface (`test_interface`) for Audited Tests from smoke and fra-hard-v2 onward: construction with a starting position, play only through `run`, the Player View, judging by consequence, and the engine surface a candidate must keep |
| `BENCHMARK-CANDIDATES.md` | Retired: the removed Candidate Bundle promotion, batch, and publication pipeline, and what of it remains readable |
| `BENCH-CONTRACT.md` | Historical Candidate Bundle and production Implementer Run contract (vendored read-only from the-ozolith); reference for legacy candidates |
| `KARN-BENCHMARK-CONTRACT.md` | The bench-owned Karn consumer contract (v4 and v5 definitions): explicit builds, independent execution, grading isolation, implementation-only tasks, subscription authentication with Cooldown Schedules and Usage Limits, and the target design for opt-in, best-effort resuming of Held Runs in Run Legs |
| `LOCAL-MODEL-SERVER.md` | The bench-started llama.cpp server for pi constructs: recipe declaration, GPU Slots on shared multi-GPU hosts and their Cooldown Schedules, the observing relay, and the host facts a record carries |
| `KNOWN-ISSUES.md` | Known issues encountered during benchmark-runner development, with the fixes applied |

Each spec's own **Relevant ADRs** appendix links the architectural decisions behind it; there is no separate ADR index here.
