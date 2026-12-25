# SilverquiLLM-bench — Domain Glossary

Canonical terms for this project. Coding agents and specs use these terms exactly. Updated during grilling sessions.

## Terms

Terms for running and reading benchmark runs carry one of three tags (grilling 2026-11-29).
*(run data)* is what a run is, as its Run Record says; *(operations)* builds, queues and collects runs; *(analysis)* groups, grades and compares them.
Analysis terms may build on operations terms (an Arm is made of Campaigns); operations terms never depend on analysis terms.
Untagged terms are the benchmark's own content.

**Ability Word**

Italicized flavor label printed on a card naming a triggered or static effect (e.g. Converge, Prepared, Opus, Paradigm, Landfall, Heroic). Has no inherent rules meaning — the actual rules text follows the label and produces the behavior. Tests target the behavior described by that text, never the label itself.

_Avoid_: "keyword" (Ability Words are not Keyword Abilities), "flag", "tag"

**Adjudication** *(analysis)*

The ruling on a Finding's claim that no Defect List entry covers: confirmed or refuted by evidence the operator approves, and pending until then (grilling 2026-12-22; ADR-026).

_Avoid_: "judging" (judges only match Findings with the Defect List), "triage"

**Affected Card** *(analysis)*

A card that a confirmed Defect List entry's Root Cause makes go wrong: a target card, or an existing card that worked before the reviewed change (grilling 2026-12-24).
A target card goes wrong by its own doing, or is the card that an entry of that Root Cause names as the example of a general fault (grilling 2026-12-25).
Each Affected Card of an entry is one listed defect.

_Avoid_: "broken card" (a Net Card Score count), a card that only takes part in the scenario, any other card a general fault can happen to

**Agent Container** *(legacy image-based candidate)*

Docker image packaging a single coding agent with its CLI, entrypoint, mode (blind/tested), strategy, model selection, and prompt — the full benchmark configuration. The runner launches it with mounted volumes and API key env vars. The runner has zero knowledge of agent internals. Image name encodes the variant (e.g. `silverquillm-pi-blind:latest`).

_Avoid_: "agent adapter" (deprecated), "agent tool" (ambiguous)

**Agent Tests**

The `tests.py` files a coding agent writes during a Tested Mode run — one per card, alongside its `card_impl.py`. Harvested as artifacts in Validated Results but never used for v1 scoring (Audited Tests are the grader). The raw source the Test Harvester mines for promotion candidates. Distinct from Audited Tests (the grading suite) and FDN Reference Tests (agent-visible learning material).

_Avoid_: "benchmark tests" (ambiguous — "benchmark" already names Run/Tier/Mode, and Audited Tests also serve the benchmark), "candidate tests" (reserve for promotion candidates mined from Agent Tests), "harvested tests" (Harvested Results is the post-harvest dataset; pre-harvest these are Agent Tests)

**Agent Turn** *(run data)*

One model response or one tool call made during a Benchmark Run, including descendant-agent work.
The total combines both kinds of event; response and tool-call counts remain separately observable (grilling 2026-09-26).

_Avoid_: "Codex turn" (one native user request can contain many Agent Turns), "tool call" as a synonym for the total

**Arm** *(analysis)*

A group of a Study's runs that its analysis compares as one side of a comparison, such as a baseline, a new release, or a control (grilling 2026-11-29).
Usually one Campaign's counting runs; sometimes several Campaigns pooled, part of one, or runs selected otherwise.
It is named in its analysis, never in a file of its own, and one Campaign may be a different Arm in each Study that uses it.
_Avoid_: "campaign" for this (a Campaign is what was collected), "variant"

**Attributed Card**

The one card an Audited Test counts toward in the Net Card Score (grilling 2026-10-14).
A target-card Implementation Test counts toward the card doing most of the work in it, even when it sits in another card's suite; a Dependency Test counts toward the card hosting its Known Defect, or, for a defect hosted on a target, a target-card one toward the target doing most of the work in it; and a Collateral Test counts toward the base Workspace card hosting its mechanic, which for an FDN Audited Test is normally its own card.
The tests of one mechanic share one card, and so do the Dependency Tests of one related Known Defect, except that a defect hosted on a target spreads its target-card ones over the targets they test, and no card but a basic land hosts two mechanics, so one broken mechanic is roughly one broken card.

_Avoid_: "owning card", "the test's card" (the suite a test sits in need not be its Attributed Card)

**Audited Engine Tests**

The hidden Audited Tests of the engine suite, at a benchmark's `data/tests/audited/engine/` (grilling 2026-10-02).
Seeded from the Engine Reference Tests, then maintained independently of them; it asserts rules-correct engine behavior through the Audited Test API.

_Avoid_: "engine tests" alone, "hidden engine tests" (informal)

**Audited Eval**

The only evaluation method in v1: audited tests run against agent output post-run. It grades three suites: target-card, FDN and engine. Tests are LLM-drafted, then failure-reviewed by a human. The authoritative measure of correctness.
Its headline is the Net Card Score, with per-suite pass rates kept as diagnostics; SOS, hob-medium and fra-hard v1 reported each suite separately (grilling 2026-10-14).

_Avoid_: "gold eval", "human eval"

**Audited Test API**

The single sanctioned interface audited tests use to touch the engine, specified in [AUDITED-TEST-API.md](docs/specs/AUDITED-TEST-API.md). Four parts: set up (`set_board_state` / `PermanentSpec`), advance (Host-Side Driver `priority_loop` + sparing `advance_to_phase`), `DeterministicPlayer` directives (`CastSpell` / `CastSpellFree` / `ActivateAbility` / `PlayLand`), and `assert_*` observations. References only canonical-engine primitives and *composes or duplicates* canonical behavior (e.g. `cast_spell_from_exile` for alt-zone casts); building and using it requires no change to any workspace engine. The tests it drives still run against the oracle and each candidate engine, which may diverge — only the test *result* depends on the engine.

_Avoid_: "test harness" (collides with the validation harness `tests/test_audited_against_reference.py`), "test_utils" alone (that is one module within the API)

**Audited Tests**

The curated, human-reviewed, hidden grading suites under a benchmark's `data/tests/audited/`, used by Audited Eval to score agent output. Behavioral / outcome-based, canonical-engine-API-only, `DeterministicPlayer`-scripted (Implementation-Agnostic Testing). Maintainer-authored; each test must pass against the matching Test Oracle Impl before commit. Covers all three dimensions: target-card tests, FDN tests, and Audited Engine Tests (grilling 2026-10-02).
They assert rules-correct behavior, so a baseline engine carrying Known Defects fails some of them.
Distinct from Reference Tests, Agent Tests, and Platform Tests.

_Avoid_: "gold tests", "grader tests" (informal — say "Audited Tests"), "benchmark tests"

**Base Set**

The FDN Draft Set — the MTG Foundations limited format card pool (FDN 001–291 + SPG 074–083 Special Guests) — plus three supporting FDN cards outside it that Audited Tests need to reach positions no Draft Set card reaches: Basilisk Collar (669), Demolition Field (687) and Confiscate (709) (grilling 2026-10-05). Serves as engine validation, agent reference examples, and the FDN suite. Ported from XMage Java source. Engine validated via Replay Validation against 17lands GRE JSON data.

_Avoid_: "foundation cards" (use "Foundations cards" or "base set")

**Baseline Score** *(retired — grilling 2026-10-14)*

Retired with Combined Regression (ADR-021).
Was: the Combined Regression score an unmodified benchmark Workspace earned.
An unmodified Workspace now scores 0 on the Net Card Score, and its per-test outcomes are the baseline reference grade.

_Avoid_: "Baseline Score", "zero point"

**Batch** *(operations)*

A group of runs queued together: one Batch TOML in the host's batch directory, holding an optional `not_before` (RFC 3339 with an offset), an optional `slots` (the login slots its runs may take, by number: `slots = [6, 7]` restricts each run to `slot-6` and `slot-7` of its own Login Pool) and an ordered list of run specs (Karn build output + construct + benchmark, with an optional budget and an optional `launch_group` label making contiguous specs a Launch Group).
Historical Candidate Bundle batches (candidate ref + mode) are unsupported and never run.
Desired state, authored by the operator or a campaign top-up, never written by the scheduler; the scheduler's observed state (pending / running / done / failed per started run, with the identity resolved at run start) lives beside it in `state/`.
Both are host-local operational files, backed up with the host's raw data and never published; a Batch has no analytical meaning (grilling 2026-10-14).
The id is a permanent, one-shot identifier (its state file is the record of what ran under it; never reused).
One batch directory and one scheduler serve each host; a later Batch's runs dispatch after an earlier one's, and a Batch added to a running scheduler is picked up without a restart (grilling 2026-10-13, #219).
Edits to a running Batch affect only not-yet-started runs; a failed run continues the Batch (#66).

_Avoid_: "job" (the substrate's job dir is a different concept), "queue entry" for the file (a Batch holds several runs)

**Benchmark Candidate** *(run data)*

An executable agent configuration selected for evaluation.
For Karn, the candidate is an immutable image paired with the Construct Definition, version 4 or 5, that selects its runtime behavior (grilling 2026-09-26).
Legacy candidates retain their historical representation and identity.

_Avoid_: "recipe" or "image tag" as the complete candidate identity

**Benchmark Mode** *(historical run parameter)*

A bench-owned task-presentation variant recorded by historical runs, independently of candidate identity.
New Karn runs take their planning and task guidance from the selected benchmark, without a separate basic/planned selector (grilling 2026-09-26).

_Avoid_: "execution mode" (Automaton versus Vehicle is an upstream distinction), "strategy" (candidate behavior)

**Benchmark Run** *(run data)*

One budgeted execution of a Benchmark Candidate against a benchmark's entire Card Pool and instruction data, followed by harvesting and Audited Eval.
Each run has its own observations and results, including when it belongs to a Resume Chain.
On the code review benchmark a run is one review of one Review Item, and its Findings are judged instead of its code being graded (grilling 2026-12-22).
A Karn run executes in one or more Run Legs and is still one Benchmark Run with one Run Record (grilling 2026-11-29; ADR-025).

_Avoid_: "workload" (retired), "session" (ambiguous)

**Benchmark Tier**

Lifecycle state of a benchmark controlling what may change, recorded in its benchmark config (`benchmarks/sos/config.json`). Three tiers with increasing lock scope: **Beta** (everything editable — `workspace/`, oracle impls/engine, audited tests), **Benchmarking** (`workspace/` locked; oracle impls/engine and audited tests still editable), **Released** (all three locked). Enforced by a CI check against the base branch's tier. Transitions are forward-only and non-reversible except for grave, documented reasons (Benchmarking→Beta invalidates all existing benchmarks; Released→Benchmarking retracts all published scores). SOS and hob-medium are Released. Distinct from Complexity Tier — the config key here is `tier` scoped to the benchmark config, never the card-level `complexity_tier`. See ADR-011.

_Avoid_: "tier" alone (ambiguous with Complexity Tier — say "Benchmark Tier"), "benchmark state"

**Blind Mode**

Benchmark mode (`MODE=blind`) where the prompt does not instruct the agent to write or run tests. The agent still has access to pytest — the distinction is prompt-only for v1. Produces `card_impl.py` per card. Compare against Tested Mode via separate runs.

_Avoid_: "blind implementation" as a noun (deprecated — was `blind_impl.py`)

**Campaign** *(operations)*

A group of Benchmark Runs with exactly the same settings, the same Candidate Hash, benchmark workspace and budget, collected in one window of time, each run one more data point (grilling 2026-10-14).
Membership follows from the Run Records: a run is a member when its settings match and it started inside the campaign's collection window (grilling 2026-11-29).
The windows of one set of settings never overlap, so re-running an image after its campaign closed starts a new campaign.
A campaign file in the Results Repo states its target, its window, the Run Attributes a run needs to count, and the issue whose Sweep created it; it names no Cohort or Study.
_Avoid_: "batch" for this (a Batch is only what was queued together), "arm" (an Arm is how an analysis uses runs, often a campaign's)

**Candidate Bundle** *(legacy interchange format)*

The self-contained directory artifact a Benchmark Candidate is exchanged as: the worker-type definition + resolved pins (base image digest, knowledge pin) + vendored knowledge tree + adapter identity, secret values excluded. Exported by the-ozolith's tooling (`theozolith candidate export`: `candidate.json` + generated `Dockerfile` + compiled knowledge tree + baked policy tree; `docs/specs/BENCH-CONTRACT.md`, `bundle_format_version` 2); historically the only thing the removed Candidate Bundle run path accepted. Candidate Bundles are no longer executed; each historical `ozolith-v1` Run Record carries its vendored bundle. Candidate identity = (base image digest, instruction hash, adapter identity), recomputed and verified from the bundle by TheOzolith's verifier (`silverquillm.candidate` consumes `verify_bundle`; the bench never reimplements the hash) — never trusted from a recorded value: a bundle whose recorded identity, or whose directory-name suffix, disagrees with the recomputed one is a hard refusal, as is a bundle carrying a secret value (#65). Adapter-agnostic by contract: the format never hardcodes the adapter set, and neither does the bench.

_Avoid_: "worker-type TOML" as the candidate input (a bare TOML is not self-contained — it references Config Repo siblings), "candidate config"

**Candidate Hash** *(run data)*

The bench's key for a verified candidate: the SHA-256 of the canonical JSON of the whole identity triple `{"adapter", "base_digest", "instruction_hash"}` (`silverquillm.results_repo.candidate_hash`; the-ozolith's canonical identity omits the adapter name, so the instruction hash alone is not injective over the triple). Names `results/<candidate-hash>/` in the Results Repo and, as its first eight characters (`hash8`), the `candidates/<slug>--<hash8>/` directory of a checked-in candidate (#39 §4: identity-hash suffix, flat, deduplicating). A recorded value everywhere it appears: recomputed on every run and every test run.

_Avoid_: "identity hash" for this key (the-ozolith's identity spec uses that phrase for the instruction hash), "candidate id"

**Card Pool**

The set of target cards that make up one benchmark's problem set ("problem set" is the run-shape phrasing of the same thing). For SOS the Card Pool is the whole SOS Draft Set. The HOB benchmarks' Card Pools are three **selective subsets** of the HOB set — operator-picked, listed in HOB-BENCHMARKS.md, referenced by first-printing collector number — so Card Pool is no longer a synonym for Draft Set (grilling 2026-09-02).

_Avoid_: "target set" (deprecated — was ambiguous about whether it meant a single Scryfall set code or the full draft pool), "workload" (retired)

**Card Spec**

JSON file (`card_spec.json`) containing a card's name, mana cost, type line, and oracle text. The only card-specific input provided to the agent.

_Avoid_: "card data", "card definition"

**Cards Broken** *(analysis)*

The existing cards with at least one failing Collateral Test attributed to them after the agent's changes (grilling 2026-10-14).
Subtracted in the Net Card Score.

_Avoid_: "regressions", "cards regressed"

**Cards Fixed** *(analysis)*

The cards other than targets hosting a related Known Defect whose attributed Dependency Tests all pass after the agent's changes (grilling 2026-10-14).
A related Known Defect hosted on a target card counts toward Cards Implemented instead (grilling 2026-10-19).
Fixing a Known Defect that no target card depends on earns nothing, and a Dependency Test that also depends on such a defect counts toward no card.

_Avoid_: "defects fixed" (the count is of cards, one card per mechanic)

**Cards Implemented** *(analysis)*

The target cards whose attributed Implementation Tests and Dependency Tests all pass (grilling 2026-10-14, 2026-10-19).
The count is all-or-nothing per card, so a card with many tests weighs the same as a card with few.

_Avoid_: "card pass rate" (counts every target-card test, Dependency Tests included)

**Checkpoint (MSH)** *(retired — grilling 2026-08-27)*

Retired with the MSH benchmark: the checkpoint/capability-DAG design served bounded-context sequential implementation over a ~281-card pool; HOB problem sets (5–23 cards, one run) don't have that problem. Was: a frozen, reference-validated snapshot of the whole MSH benchmark workspace taken after a card group — the unit of resume, regression attribution, and bounded per-step agent context.

_Avoid_: "Output Snapshot" (runner-owned 60-second Git commits), "snapshot" alone

**Cohort** *(analysis)*

A named group of Benchmark Runs that are comparable analytically, kept in the Results Repo as a member list, its acceptance criteria and its current grading inputs (grilling 2026-10-14).
A label that makes querying easier, never the ground truth of any Run Attribute: whether a run counts is decided by each analysis.
A cohort is either a default cohort, one per benchmark workspace holding every run on it, or a Study; Studies may overlap default cohorts and each other.
_Avoid_: "cohort" for the regrade summary's candidate × grading-inputs groups, "ad hoc cohort" (say Study)

**Collateral Test**

An FDN or engine Audited Test that the unmodified Workspace passes (grilling 2026-10-14).
Failing it after the agent's changes is a collateral mistake: the agent broke behavior that worked.
Collateral Tests are one group across the FDN and engine suites, each counting toward an existing card, so every engine breakage shows up as a broken existing card.

_Avoid_: "regression" for the failure

**Collection Window** *(operations)*

The span of time in which a Campaign collects runs, including its opening and excluding its closing; a run on the Campaign's Settings Key belongs to it only when its recorded execution start (else its run date) falls inside the window (grilling 2026-11-29).
_Avoid_: "batch window"

**Combined Regression** *(retired — grilling 2026-10-14)*

Retired with the regression dimensions (ADR-021).
Was: the pooled FDN and engine Audited Tests, reported as one raw pass/total against a Baseline Score and a Known-Best Score.
Its tests are now Dependency Tests or Collateral Tests counted in the Net Card Score, and the per-test record of what moved from the unmodified Workspace is the baseline comparison.

_Avoid_: "Combined Regression", "regression score"

**Complexity Tier**

Classification of card difficulty: trivial (1×), simple (2×), medium (3×), complex (4×), expert (5×). Assigned via automated heuristics. Recorded per card, but v1 leaderboard scoring is unweighted (raw pass/total) — complexity weighting is not applied in v1. Canonical key name in code and JSON is `complexity_tier` (not `tier`).

_Avoid_: "difficulty level", "tier" (as a standalone key name)

**Construct Definition** *(run data)*

The Karn-owned artifact binding an immutable image to its declared execution behavior and required runtime facilities.
Distinct Construct Definitions may select the same image.

_Avoid_: "Candidate Bundle" (the historical interchange format), "image" alone

**Contamination**

When an LLM has seen target card implementations in its training data, invalidating the benchmark. Controlled via new set selection, no web access, and clean workspaces.

_Avoid_: "data leakage" (too generic)

**Cooldown** *(operations)*

One window, from a start to an end, during which a Login Profile or a GPU Slot takes no new Benchmark Run, such as while a subscription nears a usage limit or while the operator wants a GPU for other work (grilling 2026-10-08; generalized grilling 2026-11-18).
It gates only the launch of a run: a run that took the profile or GPU Slot before the window began keeps it until it ends, whatever its budget, and the window ends by itself, except that a GPU Slot's Cooldown is extended while its GPUs are still used outside the bench (grilling 2026-11-19).
A Cooldown on a Login Profile may be scoped to Fable runs only, leaving the profile free for other models.

_Avoid_: "Login Cooldown" (renamed, ADR-024), "disabled slot", "pause" (the profile stays enrolled and its runs are not paused), "lockout", "reservation"

**Cooldown Schedule** *(operations)*

The set of Cooldowns, in force or still to come, that one Login Profile or one GPU Slot holds (grilling 2026-11-18).
A Cooldown already in force and one that starts in the future are the same kind of thing; the operator writes either, a Usage Limit writes one when it trips, and a Provider Limit Stop writes one until the limit's reset (grilling 2026-11-29).

_Avoid_: "login schedule", "slot schedule", "reservations"

**Defect List**

The hidden record of what is wrong with one Review Item: its confirmed defects, neutral entries that neither earn nor cost, false claims, and claims still pending Adjudication (grilling 2026-12-22).
A claim first made after release never joins it and stays pending with its review.
It alone sets how many defects there are: a confirmed entry is one Root Cause, and one defect for each Affected Card (grilling 2026-12-24).
A fault that affects no card is neutral, even when the change caused it (grilling 2026-12-24).
Entries of several Review Items may share a Root Cause.

_Avoid_: "answer key", "rubric", Known Defects (those belong to a benchmark's baseline, not to an implementation)

**Dependency Test**

An Audited Test that fails because of a Known Defect (grilling 2026-10-14).
It is either an FDN or engine Audited Test that the unmodified Workspace fails, or a target-card test that fails once the Known Defect is put back into the Test Oracle Workspace.
Failing it is a dependency mistake, which comes from the engine rather than from the agent's own implementation.
The Dependency Tests of a Known Defect that is not related are left out of the Net Card Score.

_Avoid_: "baseline gap" (the retired name for failing cases cut from a graded suite)

**DeterministicPlayer (SOS)**

The V1 / SOS-workspace test player, frozen with SOS. Driven by two explicit, separate, ordered channels: a **directive queue** (`script` — per-priority `no_op` / `perform_action` / `perform_illegal_action`, consumed each time the player holds priority under the Host-Side Driver) and a **choice script** (`choices` — the canonical answer deque the engine consumes via `choose_target` / `choose` / `choose_yes_no` / `choose_card` / `assign_damage_order` for decisions raised mid-cast / mid-resolution). Reproducible, no AI decision-making in v1; a dry queue on *either* channel fails the test (`ScriptExhaustedError`), never hangs or auto-passes. Player-initiated casts/activations carry their own targets on the directive; engine-initiated (triggered) objects pull targets/choices from the choice script.

_Avoid_: "test player", "mock player", using it unscoped — say DeterministicPlayer (SOS) or (V2); "(MSH)" as a scope marker (grilling 2026-08-27 — the engine generation outlives any one pool; V2 names the generation shared by all HOB tiers)

**DeterministicPlayer (V2)**

The V2 (HOB-generation) workspace's intent-driven test player — same class name as the SOS player by decision; the two live in per-benchmark workspaces that never import each other. Holds the test's active Intents, receives structured Player Queries from the engine, routes each query to an Intent by pattern-matching on source refs, and answers by preference over Player Decisions: greedy and preference-major — each preference in rank order takes the first offered option satisfying it — no search. Queries matched by no card Intent fall to the Baseline Intent; matched by neither is an explicit failure. The SOS dry-script failure mode (ScriptExhaustedError) is replaced by boundary validation plus the "no offered option satisfies the intent" signal.
From fra-hard-v2 onward it answers every query from its player's script of Script Entries instead of Intents, and play stops when a script runs out (grilling 2026-10-05).

_Avoid_: "IntentPlayer" (rejected rename), "test player", "mock player", the SOS two-channel semantics (see DeterministicPlayer (SOS))

**Draft Set**

All cards contained in draft booster packs for a given MTG release. A Draft Set may span multiple Scryfall set codes. The SOS Draft Set = SOS base (cn 001–271). The FDN Draft Set = FDN 001–291 + SPG 074–083. The HOB set (`data/sets/hob.json`) is 321 printings of 193 unique cards — first printings at HOB 001–193, alternate printings at 194–321 — and the HOB benchmarks draw selective Card Pools from it rather than using the set whole (grilling 2026-09-02). Draft Set defines the card pool for Replay Validation because 17lands replays are from draft games.

_Avoid_: "target set" (deprecated), "set" alone (ambiguous — could mean a single Scryfall set code)

**Engine Extension**

Modification or addition to `engine/` files by the agent during a benchmark run. Expected when a card requires a mechanic not yet supported. Good extensions are generic (reusable by future cards); bad extensions are card-specific hacks that break other cards.

_Avoid_: "engine modification" (neutral — use "engine extension" to imply additive/constructive intent)

**Engine Reference Tests**

The agent-visible core MTG-engine mechanics tests at `workspace/engine_tests/` (mana, stack, combat, state-based actions, etc.), staged so agents can check their Engine Extensions locally (ADR-006).
Like FDN Reference Tests they are editable and never graded, and they may be wrong or encode a Known Defect (grilling 2026-10-02).
The graded counterpart is the hidden Audited Engine Tests suite.

_Avoid_: "Engine Tests" alone (formerly named both the visible and the graded suite), "engine test" alone

**Engine Regression** *(retired — grilling 2026-10-14)*

Retired evaluation dimension (ADR-021).
Was: the Audited Engine Tests run against the agent's final Writable Engine and reported as their own pass rate.
They are now the engine suite, whose tests are Dependency Tests or Collateral Tests, each counting toward an existing card.

_Avoid_: "Engine Regression", "engine test" alone (say "Audited Engine Tests" or "Engine Reference Tests")

**Estimated Cost** *(run data)*

The bench's own API-equivalent USD estimate of a Benchmark Run's observed model usage, priced from a versioned model-price table.
It supports resource-use comparisons and does not represent the actual subscription charge attributable to the run (grilling 2026-09-26).
It checks the Reported Cost on each request the price table prices fully, and is the Run Cost when no Reported Cost exists (ADR-023).

_Avoid_: "billed cost", "subscription cost" for this estimate

**Estimated Weekly Usage** *(operations)*

The share of the weekly subscription allowance behind one Login Profile that is used up, as the operator monitor estimates it (grilling 2026-10-07).
It starts from the provider's own newest usage reading for that Login Profile while that reading's weekly window lasts, and adds Run Cost observed since, converted at a host-configured provider rate.
Login Profiles known to be signed in to one Subscription Account spend one allowance, so their readings and spend count together.
For one week after the reading's reset it counts Run Cost from the reset; past that, or with no reading, it counts the last seven days' Run Cost.
It is an operating aid, not a measurement of any Benchmark Run.

_Avoid_: "quota", "credits", "credential slot usage"

**Exclusion** *(run data)*

A write-once Results Repo entry that leaves one Run Record out of every analysis, naming a reason code and a note, without changing the record.
A rule excludes a run on an observed fact, such as a host failure or zero Agent Turns; an operator excludes anything a rule cannot see, and a superseded run names the record that replaces it.
Subagent use is a run attribute each analysis judges, never a rule (#230); an analysis's own selection by run attributes, stated with its results, is not an Exclusion (grilling 2026-10-15).

_Avoid_: "rejected run", "invalid run" (the record stays valid evidence), "filtered out" for an ad hoc analysis choice

**FDN Card Regression** *(retired — grilling 2026-10-14)*

Retired evaluation dimension (ADR-021).
Was: the FDN Audited Tests run against the pre-filled FDN implementations and the agent's final Writable Engine, reported as their own pass rate.
They are now the FDN suite, whose tests are Dependency Tests or Collateral Tests.

_Avoid_: "FDN Card Regression", "regression check", "FDN tests" alone (say "FDN Audited Tests" or "FDN Reference Tests")

**FDN Reference Tests**

Illustrative pytest files colocated with FDN reference implementations at `cards/fdn/{collector_number}/tests.py`. Agent-visible inside the Workspace. Demonstrate the testing pattern (DeterministicPlayer scripts, expected-state asserts) so agents can model `cards/sos/{card_id}/tests.py` after them in Tested Mode. Distinct from FDN Card Regression — these are learning material, not grading input. One kind of Reference Tests: editable, and may be wrong (grilling 2026-10-02).

_Avoid_: "FDN tests" alone (say "FDN Reference Tests" or "FDN Audited Tests"), "FDN illustrative tests" (use "FDN Reference Tests")

**Finding** *(run data)*

One entry in a review's output, claiming that a Review Item misbehaves in a stated scenario (grilling 2026-12-22).
It may report several listed defects, one, or none.

_Avoid_: "defect" for an unproven claim, "comment", "issue"

**Game Refs**

The dynamic extension of Game Symbols to all actual game objects — tokens, spells and abilities on the stack, etc. — tracked by the engine as objects are created. A Game Ref is hierarchical provenance (player / zone / card / object / ability); the object level carries the only opaque engine-minted identifier, the instance id, which tests never hardcode.

_Avoid_: "EngineRef" (working name), "object id" (only one field of a ref)

**Game Symbols**

The immutable, benchmark-owned vocabulary of Player Decision kinds and attribute values (the "blessed vocabulary"). Closed: tested agents cannot extend it; additions are benchmark-version events.

_Avoid_: "symbol" alone (collides with MTG mana symbols), "symbol set"

**GPU Slot** *(operations)*

A host-local set of GPUs that one model-server run claims at a time and on which its model server runs (grilling 2026-11-16).
A host's GPU Slots are the number of model-server runs it serves at once, as its Login Profiles are for subscription runs.

_Avoid_: "server slot" and "model-server slot" (llama-server's own `-np` slots are parallel decoding sequences), "slot" alone (Login Profiles are named `slot-<n>`)

**Grade** *(run data)*

The per-test outcomes of one Benchmark Run on one set of grading inputs (grilling 2026-11-29).
The Run Record holds the Grade the bench made at the run's end, or none when grading failed; a Regrade adds another.
A Campaign counts a run as graded only by the Grade in its own Run Record, so no Study's choice of grading inputs changes what a Campaign collects.
_Avoid_: "score" for the outcomes (a score, such as the Net Card Score, is derived from a Grade)

**Grader Container** *(operations)*

The network-less, bench-owned container in which every grading pass and engine-viability probe runs the candidate's code, so candidate code never executes on the benchmark host.
It protects the host, not the integrity of the candidate's own score.

**Hang Timeout**

Secondary timeout that triggers when no monitored file activity (Docker pipe output, `/output/` files) occurs for a configurable period during a benchmark run. Catches catastrophic agent failures (process death, API outage, infinite loops) without false-positiving on long thinking pauses. CLI flag: `--hang-timeout`.

_Avoid_: "idle timeout" (implies workspace-only activity check)

**Hard Timeout**

Overall wall-clock time limit for a benchmark run, enforced by the runner via monotonic clock check in the main poll loop. The runner writes `timeout_seconds` and `deadline_utc` to the Run Manifest before launch and stops the container when the deadline passes. CLI flag: `--timeout`.

_Avoid_: "container timeout" (ambiguous — could mean Docker's `--stop-timeout` grace period)

**Harvested Results**

The consolidated dataset produced by the harvest script from all Validated Results in the repo. Long-format JSONL — one row per `(image, run, card, test-node, pass/fail)`, fully denormalized, written in run-append order and grouped at query time (e.g. by `test_node`). Each row carries the `tests.py` content hash so audited-test changes across runs are detectable. Powers the combined investigation/discovery skill (the manual v1 Test Harvester).

_Avoid_: "harvest" alone, "test dump"

**Held Run** *(operations)*

A Resumable Run whose latest Run Leg's workload ended at a Provider Limit Stop or an interruption, kept unpublished and ungraded until the operator resumes it or settles it (grilling 2026-11-29; ADR-025).
It holds no Login Profile and no container; only the operator ends the hold, and settling grades its partial work.
One whose session directory holds nothing cannot be resumed: the resume is refused before any container starts, and it stays held until the operator settles it.

_Avoid_: "paused run" (pause is a dispatch mode of the queue), "pending run" (an unstarted Batch entry), "interrupted run" (the recorded outcome once a run is settled), "Needs recover" (a run nobody has confirmed stopped)

**Host-Side Driver**

The `priority_loop(game)` advancer audited tests use to move the game forward by polling players for directives in APNAP order — not the engine's own all-pass auto-drain. Each iteration: check state-based actions, place triggered abilities, poll for one directive (retain-on-action), and if no one acts resolve **exactly one** stack object via `resolve_top`. Single-step resolution keeps every resolution observable; a dry directive queue or choice script raises `ScriptExhaustedError` (test fails, never hangs). Contrast `advance_to_phase`, which fast-forwards turn structure — processing turn-based actions, triggers, and end-of-turn cleanup but opening no priority windows (a triggered ability that forces a choice is still answered from the choice script).

_Avoid_: "game loop" / "run loop" (`game.run()` is banned in audited tests), "auto-drain" (that is the engine's loop, which this replaces)

**Implementation Test**

A target-card Audited Test that depends on no Known Defect (grilling 2026-10-14).
Failing it is an implementation mistake, the agent's own; an engine mechanic that a target card needs but the baseline lacks is part of that card's implementation.

_Avoid_: "obvious test", "obvious mistake" (the agent's own mistakes are not always obvious)

**Implementation-Agnostic Testing**

The core audited-test philosophy: a test asserts *what a card does* (observable game-state behavior) and must pass against *any* correct implementation — never coupling to one implementation's naming, internal structure, method names, or conventions. It discriminates correctness, not style: independent correct impls all pass, only genuinely wrong behavior fails. Operationalized by the behavioral/outcome-based, canonical-engine-API-only, `DeterministicPlayer`-scripted audited tests (see [AUDITED-TEST-SUITE.md](docs/specs/AUDITED-TEST-SUITE.md)), and is the principle every test-improvement decision serves. The formalized, strengthened restatement of the Phase 18 behavioral-testing direction.

_Avoid_: "black-box testing" (narrower — only says don't read internals), "convention testing" / "naming-coupled tests" (the anti-pattern this rejects)

**Intent**

A test-scoped Player Query handler with an explicit lifecycle (`start_intent` → actions → `end_intent`, where its postcondition is checked). Answers whatever Player Queries an implementation raises by preference over Player Decisions — greedy and preference-major: each preference in rank order takes the first offered option satisfying it, no search. Multiple Intents may be active; an always-active Baseline Intent supplies defaults for system-level queries. Audited-test-only — the engine is never intent-driven. HOB benchmarks only: from fra-hard-v2 onward each player's Script Entries answer every query (grilling 2026-10-05).

_Avoid_: "goal" / "policy" (rejected names), "answer script" (the V1 FIFO model this replaces)

**Karn**

The builder that resolves Construct recipes and produces the images, Construct Definitions, and plugins used by a Benchmark Candidate.
Karn is independent of Ozolith's runtime manager.
SilverquiLLM takes only the construct contract from Karn and runs a completed build by itself.

_Avoid_: "Ozolith" when referring to candidate building

**Keyword Ability**

MTG rules construct the engine implements (e.g. Flying, Reach, Deathtouch, Affinity, Casualty, Cascade, the Miracle keyword). Cards with a Keyword Ability inherit its rules text by reference. Tests probe the behavior produced by the keyword, not just presence in a `keywords[]` list.

_Avoid_: "ability word" (distinct concept — see Ability Word)

**Known Defect**

A recorded way a benchmark's baseline engine or FDN implementations depart from `RULEBOOK.txt`, listed with its rule citation and the Audited Tests it makes fail (grilling 2026-10-02).
A Known Defect is either inherited (found in an engine or implementation) or a Seeded Defect; agents may fix either kind.
A Known Defect is related when at least one target-card Audited Test depends on it; only related Known Defects earn Cards Fixed (grilling 2026-10-14).

_Avoid_: "bug" alone, "baseline gap" (the retired name for failing cases cut from a graded suite)

**Known-Best Engine**

The engine with every engine Known Defect fixed, kept in the Known-Best Workspace and separate from every benchmark Workspace (grilling 2026-10-02).
Benchmark baselines and Test Oracle Workspace engines are ported from it; fixes land in it first.

_Avoid_: "reference engine", "canonical engine" (the canonical engine is a benchmark's agent-visible baseline), "gold engine"

**Known-Best Score** *(retired — grilling 2026-10-14)*

Retired with Combined Regression (ADR-021).
Was: the perfect Combined Regression score the Known-Best Engine earned.
The Known-Best Workspace with the Test Oracle Impls now scores 1 on the Net Card Score, and CI still checks that every Audited Test passes on it.

_Avoid_: "Known-Best Score", "max score", "oracle score"

**Known-Best Workspace**

The host-only, benchmark-independent workspace holding the Known-Best Engine, the FDN implementations with every Known Defect fixed, and the full FDN and engine Audited Tests (grilling 2026-10-02).
A benchmark is built by porting a copy of it.

_Avoid_: "master workspace", "reference workspace"

**Launch Group** *(operations)*

Entries of one Batch that start together or not at all: contiguous run specs sharing a `launch_group` label, two or more, all on one Login Pool (bench-results weekly degradation check, grilling 2026-12-09).
The scheduler gives the group every login before it launches any member: the members probe one after another in entry order, each holding its login unanswered until all hold one, so slots are taken in entry order; if any member cannot get one, all let go and the group waits until each member could take a different slot under its own model's Cooldowns, leaving the slots an entry queued earlier could take, and is then retried with each member restricted to such a slot; the retry is made before the scheduler goes idle, not only on its next poll.
A group needing more slots than its pool has enrolled (of the Batch's `slots`), or more live runs than the host's `max_live_runs`, can never start: it is recorded failed (`launch_group_exceeds_pool`, `launch_group_exceeds_max_live_runs`) with a warning, later entries go on, and `scheduler --once` fails.
All members are then admitted and launched in one step, so a pause or drain never splits a group.
A member that cannot run before the launch (its preflight fails, its worker exits, or a selected login or a refusal shows the group spans pools or has no Login Pool) fails the whole group: every member's row is recorded failed and the Batch goes on.
A group that fits `max_live_runs` but not the places left waits for them while later Batches use the places that remain; it claims the slots its members could take only when its pool can be read from its build's Construct Definition (a member whose model neither its worker nor its definition names, a definition naming no model included, claims none), and a cap lowered below its size while it waits is noticed only once the Batch is edited or the scheduler restarts.
Editing a Batch while it has a pending Launch Group is unsupported: a waiting group is re-read before its next attempt, but a group whose members are already acquiring logins launches, or is recorded failed, on the slots and entries it was started with; the safe way to change one is to drain the scheduler, edit, resume and restart it.
A label that includes an entry already started leaves the group's unstarted entries pending (`launch_group_spans_started_entries`) until the Batch is edited again, and started rows are never changed.
A group one of whose members failed without running (no run record) is marked `launch_group_broken` on every row of that group; members that launched keep running. A group is its label together with its first member's entry index, recorded on each of its rows as `launch_group_start`, so a label reused by a later group never marks an earlier one (rows written before that field mark only one another).
While a group waits, later entries of its pool wait behind it for the slots it could take, as queue order holds for any deferred entry, except that after an edit to an earlier entry's `slots` a later entry or group already starting may take a newly eligible slot first; a later single entry whose lowest free slot is one the group could take waits too, even when another slot it may take is free.

_Avoid_: "pair" for the mechanism (a pair is one use, k = 2), "gang"

**Login Block** *(operations)*

A hold that keeps one Login Profile out of every new Benchmark Run because its login plugin reported that the login must be signed in again, as after it expired (grilling 2026-11-04).
Runs treat a blocked profile as busy and wait for it, but the block never ends by itself: only signing the profile in again, or the operator lifting it, ends it.

_Avoid_: "expired slot", "broken slot", "disabled slot", "Cooldown" (a Cooldown is a window with an end; a block ends only by signing in or by the operator)

**Login Pool** *(operations)*

The host-local set of Login Profiles enrolled through one login plugin, such as every Claude subscription login on the host.
A run takes any free profile from its candidate's pool, so the number of profiles is the number of runs that provider can serve at once (grilling 2026-09-28).

_Avoid_: "credential pool" (a profile holds one login, never a copied credential)

**Subscription Account** *(operations)*

The provider's account that a Login Profile is signed in to, whose allowance the provider meters; several Login Profiles of one Login Pool may be signed in to the same one.
The host tells only whether two profiles share one, never which it is; a profile whose account cannot be told is treated as having its own.

_Avoid_: "login" (one sign-in to it), "subscription" alone

**Login Profile** *(operations)*

One host-local subscription login in a Login Pool, through which a run authenticates independently of Benchmark Candidate identity.
Any candidate using the pool's login plugin may use any of its profiles, and only one run uses a profile at a time on the host (grilling 2026-09-26; pooled grilling 2026-09-28).

_Avoid_: "candidate credential" (authentication is not candidate identity)

**Modifiers**

Refinements riding on a Player Decision (spend restrictions, snow, doesn't-empty, …). Invisible to satisfaction matching; read only by engine predicates (e.g. spend-time checks) and audit assertions. Tested agents may add private Modifiers; Modifiers asserted on by audited tests must use canonical names.

_Avoid_: "tags" (working name)

**Monitor Cache** *(operations)*

What the run monitor has derived from a host's files, kept between invocations so a monitor or `top --json` started cold costs what a warm poll does (grilling 2026-11-29, #259).
_Avoid_: "snapshot" for this (a Monitor Snapshot is what the monitor shows, not what it remembers)

**Monitor Snapshot** *(operations)*

The document `top --json` prints, kept in a file while the monitor runs so a reader on another host sees this host's runs, queue and logins without running anything here (grilling 2026-11-29).
_Avoid_: "status file"

**Multi-leg Run** *(run data)*

A Karn Benchmark Run executed in more than one Run Leg (grilling 2026-11-29; ADR-025).
It keeps one run id, Workspace, budget and Run Record, its record lists its legs, and analyses count it by default.

_Avoid_: "Resumed Run" (Karn's term for a Run, not a Benchmark Run), "Resume Leg" and "Resume Chain" (the historical lineage's linked, independent runs), "rerun" (a fresh execution is another Benchmark Run), "recovered run" (recovery settles a run without executing it again)

**Net Card Score** *(analysis)*

The headline score of a Benchmark Run (grilling 2026-10-14): Cards Implemented plus Cards Fixed minus Cards Broken, over the number of target cards plus the other cards hosting related Known Defects.
An unmodified Workspace scores 0 and the Known-Best Workspace with the Test Oracle Impls scores 1; a run that breaks more existing cards than it makes work scores below 0, with no floor.

_Avoid_: "overall score", the target-card test pass rate as the headline

**Output Snapshot** *(run data)*

A periodic runner-retained copy of the Workspace during a Benchmark Run, used as progress evidence and a possible fallback for grading.
Karn retains copies with content digests and capture times under the [Karn Benchmark Contract](docs/specs/KARN-BENCHMARK-CONTRACT.md#operator-entrypoints-and-records); historical image runs stored snapshots as host-side Git commits.

_Avoid_: "checkpoint" (overloaded with spec checkpoints), "progress log" (that's `progress.jsonl`)

**Pipeline Validation Run** *(operations)*

A benchmark run whose purpose is to validate that the orchestration pipeline works end-to-end (workspace staging, container launch, result harvesting, evaluation). Not intended to produce meaningful scores — audited tests are not required. Precedes scored benchmark runs.

_Avoid_: "test run" (ambiguous), "dry run" (has a different meaning — `--dry-run` flag)

**Platform Tests**

Maintainer-authored tests for the SilverquiLLM repository's own tooling — runner, evaluator, telemetry, and the `silverquillm/tools/` commands — living under the repository's top-level `tests/` (the grading suites live elsewhere: Audited Tests under `benchmarks/<benchmark>/data/tests/audited/`, Reference Tests in the benchmark's `workspace/`). They verify that the benchmark *software* works; they do not grade agent output. E.g. `tests/test_check_promotion_candidate.py`, `tests/test_evaluator.py`. Distinct from Audited Tests, Reference Tests, and Agent Tests.

_Avoid_: "repository tests" (ambiguous — Audited Tests and Reference Tests also live in the repo), "unit tests" alone (some are integration-level), "harness tests" (collides with the audited validation harness)

**Player Decision**

The immutable data struct representing one unit of choice offered in a Player Query: kind + attrs + Modifiers + an optional Game Ref. Pure data with zero behavior; satisfaction is subset matching on kind and attrs (a specific decision satisfies a more general one). Number decisions satisfy by exact equality.

_Avoid_: "Symbol" (working name), "option" alone (an option is a Player Decision inside a Query's options tuple)

**Player Query**

A question an engine raises to a player: source (tuple of Player Decisions identifying what raised it), human-readable prompt, an ordered options tuple of Player Decisions (the implementation-provided order is part of the contract), and min/max counts. `min=0` marks a legally declinable query.

_Avoid_: "Question" (working name), "prompt" alone (one field of a query)

**Player View**

What an Audited Test may see of a game: each player's zones and the stack, the objects in them by predefined class with where each is and whether it is tapped, life totals, and the game's result (grilling 2026-10-05).
Everything else about an object — power, counters, keywords, effects — is judged only by what it causes in play.

_Avoid_: "board state" for the view (the board state is the whole game), "game state" as what tests read

**Priority Query**

The Player Query a player receives with priority, from fra-hard-v2 onward: the set of choices a real player could make at that moment — spells to cast, lands to play, abilities to activate — where declining passes priority (ADR-017).
One action may span several Player Queries within the same priority, such as choosing a card and then which of its faces to cast.

_Avoid_: "action query", "cast offer" (a Priority Query also offers abilities and passing), "directive" (the SOS and HOB-tier mechanism it replaces)

**Promoted Candidate** *(historical)*

A Benchmark Candidate checked into the bench repo's `candidates/<slug>--<hash8>/` by the promote script from the operator's private Config Repo: the worker-type definition with its base pinned by digest, the referenced knowledge and Agent Policy source trees vendored whole, the exported Candidate Bundle, and a README the operator completes (what the candidate varies). Vendor-at-promote is strict (#39 §4, the-ozolith ADR-0048): a referenced knowledge tree must exist and be declared publishable (a `PUBLISHABLE` marker at its root) or the candidate cannot be promoted and its results cannot be published. The Reference Candidates are the promoted candidates that vary nothing. Promotion and the `candidates/` tree were removed with Candidate Bundle execution.

_Avoid_: "imported candidate", "registered candidate" (nothing is registered — the directory is discovered)

**Provider Limit Stop** *(run data)*

The ending of a Resumable Run's Run Leg at its subscription's own usage limit: the Recipe's runtime files end the native CLI at the first request the provider rejects and report the ending, with the limit's reset time when the CLI gave one (grilling 2026-11-29).
It is a cause outside the candidate, so the run becomes a Held Run; a run that is not resumable never has one, and meets a usage limit as it always has, and neither does a candidate with no subscription login.

_Avoid_: "Usage Limit" (the operator's own ceiling on a Login Profile, which gates only new runs), "Cooldown" (the window the stop leaves on the Login Profile, until the limit resets), "Login Block" (a login that must be signed in again), "rate limit" (a provider's short-term throttle, which the CLI retries)

**Published Result** *(historical)*

A Run Record (`manifest.json` + `scores.json`, byte for byte) ported from the private Results Repo into the bench repo's public `published/` tree by the publish script — as one transaction: all requested records appear or none — and committed by the operator — the commit is the approval stamp. Publishable only when traceable: its candidate identity is a Promoted Candidate that verifies by recomputation (hard refusal otherwise). A record with `leaderboard_valid: false` may be published at the operator's discretion (warning, `--allow-invalid`) and can never enter a leaderboard, because tooling filters on the flag. Discovered by manifest, never by path convention; the organization of `published/` is manual. The publish path was removed with Candidate Bundle execution before any result was published.

_Avoid_: "leaderboard entry" (a leaderboard is a derivation over Published Results, future work), "exported result"

**Reference Candidate** *(historical)*

One of the public vanilla candidates checked in under `candidates/` (#65): `vanilla-claude` and `vanilla-codex` — the stock TheOzolith run image for the adapter, no setup, no knowledge, no Agent Policy, the adapter's default model spelled as its most-pinned provider ID, the model's default effort. They vary nothing: the fixed points every operator can run (smoke, calibration, Pipeline Validation Runs) and compare against. Pi joins when its adapter exists.

_Avoid_: "baseline agent", "default candidate"

**Reference Tests**

The agent-visible, editable, never-graded tests staged in a Workspace: FDN Reference Tests and Engine Reference Tests (grilling 2026-10-02).
They may be wrong, including by encoding a Known Defect; a good agent fixes a test that contradicts `RULEBOOK.txt`.

_Avoid_: "visible tests" (informal), "staged tests" (informal)

**Regrade** *(run data)*

A Grade of an existing Benchmark Run made after it, on any grading inputs including its original ones, published beside the Run Record and never in it.
Choosing which inputs a Study reads its grades on, and re-scoring it onto them, is analysis; the published Regrade itself is run data.
_Avoid_: "rerun" (a Regrade never runs the model again)

**Replay Validation**

Engine correctness check that replays 17lands GRE (Game Rules Engine) state streams through the Python engine and verifies full game state at every GRE message boundary. Data source: 17lands pre-parsed GRE JSON — clean JSON files containing `GameStateType_Full` and `GameStateType_Diff` messages with object-level fidelity (zones, gameObjects by `grpId`/`instanceId`, life totals, annotations). Execution model: **observer mode** with state-diff comparison — seat 1 (17lands user) fully validated, seat 2 (opponent) actions oracle-injected from public game objects. Single parser, single format. See [17lands Replay Data Schema](docs/specs/17LANDS-REPLAY-SCHEMA.md) and [ADR-003](docs/adr/ADR-003-replay-validation-over-differential-testing.md).

_Avoid_: "differential testing" (deprecated XMage approach), "checkpoint validation" (we do full state comparison, not just EOT checkpoints), "aggregate CSV" (that's a different 17lands dataset)

**Reported Cost** *(run data)*

The API-equivalent USD figure a Benchmark Run's native agent CLI reports for its own model requests, such as Claude Code's per-request cost.
Like the Estimated Cost it is not the subscription charge; unlike it, the bench does not compute it, so it covers pricing the bench's table lacks (ADR-023).
Codex reports none.

_Avoid_: "actual cost", "billed cost"

**Results Repo** *(run data)*

The dedicated private git repository `bench-results` that is the home of benchmark results (#39 §3), git-as-truth: one Run Record per Benchmark Run, filed under its Candidate Hash, with Exclusions and each record's Workspace Archive beside the records.
It also holds the operator runbook (its `AGENTS.md`), Cohorts, Campaigns, published regrades and analyses, and is the working directory of operational agents (grilling 2026-10-14).
It keeps pointers rather than heavy artifacts such as transcripts and snapshots, which stay in each host's raw data, and has no derived index: its records are read directly (grilling 2026-10-07).
Historical `ozolith-v1` candidates keep their vendored Candidate Bundle beside their records.

_Avoid_: "results dir" (the per-run `docker/<image>/results/` working output), "leaderboard repo" (publishing is the separate port into the bench repo's `published/` — see Published Result)

**Resumable Run** *(run data)*

A Karn Benchmark Run launched with resuming turned on, by its Batch's `resumable` setting or a direct run's flag (grilling 2026-11-29; ADR-025).
Only such a run is ever held, and only when its workload was cut short; resuming is best-effort, and every other run behaves as if resuming did not exist.
Any candidate's run may be one; whether its image can continue a session is found out only when a resume is tried.

_Avoid_: implying it will resume (nothing promises that), "Held Run" (a Resumable Run that was actually cut short), "Multi-leg Run" (one that was actually resumed)

**Resume Chain**

Sequence of Benchmark Runs linked via `resumed_from`, where each run after the first stages from the prior run's `workspace_final/`. Each leg is an independent Benchmark Run with its own `run_name`, results directory, Hard Timeout, snapshots, and evaluation. The chain is an audit-trail concept; the runner does not aggregate results across legs. CLI: `silverquillm legacy resume <prior-run-id>`. See ADR-008.

_Avoid_: "session" (deprecated — too vague; use Resume Chain + Resume Leg), "continuation run"

**Resume Leg**

A Benchmark Run with `resumed_from` set — any run in a Resume Chain other than the first. Resume Legs are independent Benchmark Runs in every other respect (own results dir, own snapshots, own evaluation, own `run_summary.json`). Resume Legs are never leaderboard-valid: any run with `resumed_from` set has `leaderboard_valid = false` — they inherit prior-leg workspace state, so they are not head-to-head comparable with fresh full-set runs.

_Avoid_: "resumed session", "continuation run", "Run Leg" (a stretch of one Karn Benchmark Run, never a run of its own)

**Resume Preamble**

Extra lines the runner appends to the User Prompt when staging a Resume Leg. Always informs the agent (a) that this is a resume of `<prior-run-id>`, (b) that prior tests/implementations may already exist, and (c) that the workspace `.git` records prior commits. Conditional additional lines disclose (i) prior-run snapshot-fallback rollback when applicable, and (ii) image change when `--image` differs from the prior run's image. Image-agnostic — agents with no internal coordinator/cycle structure benefit equally.

_Avoid_: "resume notice", "resume header"

**Review Counts** *(analysis)*

What one review came to: defects found, Defect List entries found and missed, root causes named, false claims, and claims still pending (grilling 2026-12-22).

_Avoid_: "review score" (only the whole Review Set has one)

**Review F1** *(analysis)*

The headline score of a candidate's reviews over the whole Review Set, never of one review: the harmonic mean of its recall and its precision (grilling 2026-12-25).
Recall is the share of the listed defects and distinct Root Causes that it finds and names; precision is the share of its claims that are right, one claim for each Root Cause or false claim.
A candidate that finds nothing scores 0 and a perfect one scores 1; neutral claims count in neither part.

_Avoid_: "Net Review Score" (the earlier score, which subtracted false claims), "review accuracy", using it for one review (that has Review Counts)

**Review Item**

One finished implementation, with the baseline it started from, that a Benchmark Candidate reviews (grilling 2026-12-22).

_Avoid_: "sample", "submission", "PR"

**Review Set**

The ten scored Review Items every candidate reviews, which one Review F1 covers (grilling 2026-12-22).
The practice Review Items are not in it.

_Avoid_: "Card Pool", "Cohort"

**Root Cause** *(analysis)*

The one fault whose fix would clear a confirmed Defect List entry, whichever cards it affects; entries of several Review Items share it when the same fault lies behind each (grilling 2026-12-23).
A review that names it, and not only the misbehaviour it leads to, finds every defect of the entry and earns more than one that does not.

_Avoid_: "symptom" for it, "bug" for a defect or its cause without saying which

**Run Attribute** *(run data)*

A fact about one Benchmark Run computed on demand from its Run Record, Exclusions and Regrades, such as whether it executed, was graded, or used its requested model; never stored (grilling 2026-10-15).
Campaigns count runs by them, and analyses state the ones they require.
_Avoid_: "valid run" (validity is each analysis's choice of attributes)

**Run Cost** *(run data)*

The cost the bench shows and sums for a Benchmark Run, recorded as `run_cost`: its Reported Cost whenever the native CLI gave one, otherwise its Estimated Cost (ADR-023).

_Avoid_: "cost" for either component alone when the distinction matters

**Run Leg** *(run data)*

One uninterrupted stretch of a Karn Benchmark Run's execution, from a container's start to that container's ending (grilling 2026-11-29; ADR-025).
Every run whose workload started has at least one; a leg has its own telemetry and logs, and its own Login Profile when the candidate has a login plugin, and the run's budget counts only the time its legs ran.
A leg exists only once its container has started: a launch that never started one, a container created and never started included, is no leg.

_Avoid_: "Resume Leg" (an independent run of the historical lineage), "attempt", "session" (ambiguous), "retry"

**Run Manifest** *(historical image runs)*

Minimal runtime facts written by the runner to `/workspace/run_manifest.json` immediately before container launch. Contains only `timeout_seconds` and `deadline_utc`; it is advisory to the Agent Container and does not configure agent behavior.

_Avoid_: "config.json" (implies agent configuration), "agent config"

**Run Record** *(run data)*

An immutable account of a Benchmark Run's selected candidate, benchmark, conditions, observed outcomes, and available evidence.
It retains grading, Reported and Estimated Cost, Agent Turns, and diagnostics when available, explaining missing or partial observations instead of discarding an unsuccessful run (grilling 2026-09-26).
Historical records retain their original schemas, identities, and interpretation.

_Avoid_: "run summary" (`run_summary.json` is the legacy per-run aggregate the record's scores are mapped from), "result" alone

**Script Entry**

One step of a player's script in an Audited Test, from fra-hard-v2 onward: it answers that player's next action question — a Priority Query or a combat declaration — and every other question they receive until their following one, by preferences held as ordered branches, and states in plain terms the changes to the Player View it expects (grilling 2026-10-05).
A player's script is the only source of their answers.

_Avoid_: "directive" (the SOS channel), "Intent" (the HOB answering mechanism it replaces), "action" alone (an entry may only pass and answer choices)

**Seeded Defect**

A Known Defect introduced into a benchmark's baseline engine or FDN implementations on purpose (grilling 2026-10-02).
Seeded Defects are fixed per benchmark version, so every run on that version sees the same engine.

_Avoid_: "fuzzed engine", "fuzzing" (fuzzing names random-input testing), "planted bug"

**Settings Key** *(operations)*

The settings that make runs the same for a Campaign: the same recorded Candidate Hash (as stored in each Run Record, whatever identity scheme produced it), benchmark workspace digest and budget (grilling 2026-11-29).
_Avoid_: "config"

**Simulated Benchmark**

A Platform Test that runs the whole run pipeline (staging, execution, grading, the Run Record) on a toy benchmark, with a stand-in for the agent's container and the Grader Container, so nothing launches a model or Docker (grilling 2026-10-03).
A Simulated Benchmark is an end-to-end test.

_Avoid_: "fake run", "mock benchmark" (only the agent host and the container runtime are stand-ins), "Pipeline Validation Run" (that runs a real benchmark through real containers)

**SOS Card Stub**

The starting-state `card_impl.py` for an SOS card: a `class CardName(CardImpl): pass` declaration with a TODO docstring. Pins class name, inheritance, and import path so audited tests can reliably import. Provides no behavior — `CardImpl` is no-op-by-default (all hooks return safe defaults), so stubs are runnable from day one and tests fail on missing behavior, not import/structure. The agent's task is to fill in the class body.

_Avoid_: "empty template" (technically inaccurate — stubs are non-empty), "skeleton card"

**Starting Patch**

A benchmark-owned patch that stages a target card as its Known-Best implementation with part of its behavior taken out, instead of a behavior-free stub.
The task for that card is restoring what the patch took out; smoke's Healer's Hawk starts without flying.

_Avoid_: "partial stub", "seeded bug" (a Seeded Defect is a Known Defect, which no Starting Patch is)

**Study** *(analysis)*

A named Cohort made for one question, with the grading inputs its analysis reads grades on (grilling 2026-11-29).
Its members are chosen by name, by a match on run fields, or as every member of a list of Campaigns; one Campaign may serve several Studies, and re-grading one Study never moves another's grading inputs.
_Avoid_: "ad hoc cohort", "experiment", "sweep" (a Sweep is the Campaigns one issue creates)

**Sweep** *(operations)*

The Campaigns one issue creates, such as one per effort or one per model in a CLI degradation check (grilling 2026-11-29).
It has no file of its own.
_Avoid_: "study" (a Study is how runs are analysed), "batch"

**System Prompt**

Agent-optimization instructions baked into the Docker image's entrypoint. Controls how the agent executes (iteration strategy, mode-specific behavior, tool configuration). Not written by the runner. Contrast with User Prompt.

_Avoid_: "agent prompt" (ambiguous — could mean either prompt layer)

**Test Harvester** *(manual v1 / automated v2)*

The mechanism for improving audited tests from harvested run results. **Manual v1**: the on-demand harvest script + combined investigation/discovery skill in [AUDITED-TEST-IMPROVEMENT-WORKFLOW.md](docs/specs/AUDITED-TEST-IMPROVEMENT-WORKFLOW.md) — a human reviews suspect tests (ranked by cross-impl failure breadth) and promotion candidates. **Automated v2** *(future)*: a pass that harvests Validated Results and scores audited test quality (cross-impl breadth, discrimination, convention-coupling) to surface suspect tests and promotion candidates with less human triage. Replaces the retired self-eval / N×N cross-eval framing; not run after Release.

_Avoid_: "cross-eval" / "self-eval" (retired N×N framing), "cross-validation" (overloaded ML term)

**Test Interface**

The immutable, benchmark-owned interface through which Audited Tests build, play and observe a game from smoke and fra-hard-v2 onward: the `test_interface` module and the small engine surface it relies on, which a candidate's engine must keep (grilling 2026-10-05).
The candidate never changes it; grading pairs the benchmark's copy with the candidate's engine.
It succeeds the SOS-only Audited Test API.

_Avoid_: "test harness", "test_utils" (the Reference Tests' helper module), "Audited Test API" (the SOS predecessor)

**Test Oracle Impl**

A host-side implementation of a target card used as the behavioral reference for validating Audited Tests.
It belongs to the benchmark's Test Oracle Workspace and is never staged into candidate runs.

_Avoid_: "reference implementation" (already names FDN learning material at `workspace/cards/fdn/{cn}/card_impl.py`), "gold impl"

**Test Oracle Workspace**

A host-only mirror of a benchmark's agent-visible Workspace, holding its Test Oracle Impls and an independent engine.
It supports developing and validating Audited Tests while keeping oracle implementations separate from candidate runs.
Its engine may implement required mechanics independently; Audited Tests still use the canonical public API.

_Avoid_: "reference workspace" (reference is overloaded), "oracle" alone (ambiguous)

**Tested Mode**

Benchmark mode (`MODE=tested`) where the prompt instructs the agent to write tests and iterate. The agent self-manages iteration — no round limits enforced by the runner. Produces `card_impl.py` + `tests.py` per card. Compare against Blind Mode via separate runs.

_Avoid_: "test-informed implementation" (deprecated — was `tested_impl.py`)

**Top-up** *(operations)*

A Batch written for a Campaign, holding one run spec per run the Campaign still lacks.
_Avoid_: "retry" (a Top-up queues fresh runs; a run is never retried in place)

**Usage Limit** *(operations)*

An operator's per-Login-Profile ceiling on its Estimated Weekly Usage, and optionally on its Fable limit, kept to reserve the rest of the subscription for other use (grilling 2026-11-18).
When a run or a judge releases a profile and the estimate is at or above the ceiling of that profile, or of another on its Subscription Account, a Cooldown is written until the window's next reset, or for seven days when no reading tells when that is; a Fable ceiling's Cooldown is scoped to Fable runs.
It gates only new runs, so runs in flight may carry the usage past it.

_Avoid_: "quota", "budget" (a run's budget is its time limit), "cap" alone

**User Prompt**

Task-specific instruction written by the runner to `/workspace/prompt.md` at staging time. Describes what the agent should implement (e.g., "Implement all SOS cards in `/workspace/cards/sos/`"). It lists the benchmark's whole target-card problem set — a Benchmark Run always stages the entire set; card-subset ("workload") runs are retired. Contrast with System Prompt.

_Avoid_: "task prompt", "workspace prompt"

**Validated Results**

Per-run result artifacts committed under `docker/<image>/validated_results/<run-name>/`. Each run directory holds `eval_result.json` (aggregate pass/fail/total per card), a `cards/<card_id>/` subtree (`card_impl.py`, the exact `tests.py` used, and `result.json` with per-test failure node IDs and counts), plus logs, telemetry, `engine_diff.patch`, and manifests. The source corpus the harvest script reads. *Superseded as the results home by the Results Repo (#39 §3, #63)*: every run here is backfilled as a Run Record with a `legacy-tree` pointer back to this directory; the trees themselves are deleted by the retirement issue (#66), after which the pointers resolve only through git history.

_Avoid_: "results" alone (ambiguous with `results/{run_name}/` run output), "validated runs"

**Workload** *(retired — grilling 2026-08-27)*

Retired run-spec term. Formerly a card subset within a benchmark; killed because card subsets were a SOS-era hack that confuses benchmarks. One benchmark = one problem set; a run always consumes the whole set. The current run spec is candidate + benchmark + budget; historical runs also selected a mode. Cheap pipeline validation uses a dedicated smoke benchmark (its own small problem set of validated FDN cards), never a subset of a real one.

_Avoid_: "workload", "card subset", "filtered run"

**Workspace**

The agent-writable run copy of `benchmarks/<benchmark>/workspace/`, containing the engine, FDN reference cards, target-card stubs, test scaffolding, and agent-facing documentation.
Karn runs seed Git history from a trusted benchmark baseline and receive task input through declared file mounts under the [Karn Benchmark Contract](docs/specs/KARN-BENCHMARK-CONTRACT.md#independent-execution).
Historical image runs wrote `prompt.md` and `run_manifest.json` into the Workspace and preserved the previous run's `.git` when resuming.

_Avoid_: "working directory", "sandbox", "per-card workspace" (deprecated — workspace is per-run), "staged from scratch" (deprecated — workspace is a pre-built directory copied wholesale)

**Workspace Archive** *(run data)*

The graded Workspace copy of a Run Record, kept in the Results Repo as a diff from its benchmark input's staged baseline, so any host can rebuild and re-grade it.

_Avoid_: "workspace snapshot" (an Output Snapshot taken during the run), "workspace backup"

**Writable Engine**

The engine source in the Workspace that the agent may modify throughout a Benchmark Run.
Karn retains and grades the engine from the selected final or fallback Workspace under the [Karn Benchmark Contract](docs/specs/KARN-BENCHMARK-CONTRACT.md#operator-entrypoints-and-records).
Historical image runs also recorded differences from the host baseline as `engine_diff.patch`.

_Avoid_: "persistent engine" (deprecated — implied per-card sequential accumulation), "shared engine"

## Relationships

- Every Audited Test is exactly one of an Implementation Test, a Dependency Test or a Collateral Test, and every one the Net Card Score counts has exactly one Attributed Card (grilling 2026-10-14).
- A Benchmark Run evaluates one Benchmark Candidate against the selected benchmark's configured Card Pool and instruction data.
- A Benchmark Run launches one container session. The agent receives the benchmark's entire problem set (every target card) in a single Workspace — one benchmark = one problem set; there is no card-subset "workload" notion (grilling 2026-08-27).
- FDN cards are in-context examples (filled `card_impl.py` + colocated `tests.py` demonstrating the testing pattern). SOS cards are benchmark targets (SOS Card Stubs to fill in).
- Each agent produces `card_impl.py` per SOS card. In Tested Mode, also `tests.py` per card.
- The agent has a Writable Engine (`/workspace/engine/`) and may extend it freely throughout the run.
- All evaluation is post-run. After the container exits, the evaluator runs tests against harvested implementations and the final engine state.
- The FDN suite runs the FDN Audited Tests against the pre-filled FDN implementations and the agent's final Writable Engine; the engine suite runs the Audited Engine Tests against that engine. Their tests are Dependency Tests or Collateral Tests, so broken card behavior and broken rules mechanics both show up as Cards Broken (grilling 2026-10-14).
- Self-eval / N×N cross-eval are retired; the Test Harvester (manual v1, automated v2) improves audited tests instead. Automated v2 test-quality scoring is future work.
- The Base Set forms the reference codebase agents can browse. No Expanded Pool — agents implement new mechanics from scratch.
- A Draft Set may span multiple Scryfall set codes (e.g., FDN + SPG).
- Draft Set defines the card pool for Replay Validation (17lands replays are draft games).
- All card tests follow a uniform structure: `tests/audited/{set_code}/{collector_number}/tests.py`, importing from `card_impl`. FDN and SOS tests share this structure.
- The Base Set's Draft Set cards (FDN 001–291 + SPG 074–083) are validated via Replay Validation against 17lands GRE JSON data before scored benchmark runs.
- A Pipeline Validation Run exercises the orchestration pipeline; its observations are retained as learning data alongside other run outcomes.
- The existing publication pipeline requires a Promoted Candidate that verifies by recomputation and permits its knowledge to be published; these publication rules do not gate collection or analysis of Karn run data.
- Each Login Profile has one Estimated Weekly Usage, fed by every Benchmark Run and judge that used it or another Login Profile of its Subscription Account, excluded runs included.
- A Login Profile or a GPU Slot has one Cooldown Schedule, which may hold any number of Cooldowns, overlapping or not; it takes no new run while any of them is in force for that run (grilling 2026-11-18).
- A Login Profile has at most one Usage Limit, with a weekly ceiling and an optional Fable ceiling (grilling 2026-11-18).
- A Login Profile is under at most one Login Block at a time, independent of its Cooldown Schedule.
- A Karn Benchmark Run whose workload started has one or more Run Legs, and every run has exactly one Run Record; each Run Leg uses at most one Login Profile, none for a candidate with no login plugin, and a later leg may use another profile of the same Login Pool (grilling 2026-11-29).
- Only a Resumable Run becomes a Held Run. A Held Run has no Run Record and holds no Login Profile; it becomes a Multi-leg Run when the operator resumes it, or ends `interrupted` when the operator settles it (grilling 2026-11-29).
- A Batch holds ordered run specs; the scheduler dispatches them across free login slots, resolves each candidate's identity at run start, and records outcomes in its own state, never in the Batch.
- A Benchmark Run belongs to at most one Campaign and exactly one default Cohort; a Campaign's runs all fall in one default Cohort.
- A Campaign has one Settings Key and one Collection Window; Collection Windows of one Settings Key never overlap, and at most one is open.
- A Campaign belongs to at most one Sweep, and may serve any number of Studies; a Campaign never names a Cohort or a Study.
- A Study has any number of Arms; an Arm draws its runs from Campaigns or from the Study's members by another rule.
- A Benchmark Run has at most one Grade in its Run Record (none when grading failed) and any number of Regrades, at most one per set of grading inputs.
- Filesystem checks (does the file exist, does it differ from the template?) are the source of truth for agent output. Exit codes, stdout, and thinking traces are diagnostics only.
- `run_summary.json` is automatically generated after evaluation by aggregating per-card `result.json` files. The aggregator is a pure, idempotent function.
- The runner does NOT orchestrate test iteration — the agent self-manages. The runner stages, launches, harvests, evaluates.
- On container timeout, the runner harvests partial results. Completed cards are evaluated normally; unfinished cards scored as zero.
- Historical **Blind** and **Tested** modes varied test instructions. New Karn runs take their guidance from the selected benchmark and have no independent mode selector.
- Audited Tests are evaluation-only artifacts — never staged in the agent's workspace, never in results directories. Reference Tests are the agent-visible, editable, ungraded counterpart: FDN Reference Tests at `workspace/cards/fdn/{collector_number}/tests.py` and Engine Reference Tests at `workspace/engine_tests/` (ADR-006). Audited target-card tests live host-side only — there is no `workspace/tests/cards/` directory.
- hob-medium and SOS predate the Audited Engine Tests suite and grade their engine suite from the host copy of their Engine Reference Tests; both are frozen (grilling 2026-10-02).
- The runner is the hard timeout authority. Historical Agent Containers may read the Run Manifest for pacing, but correctness does not depend on honoring it.
- Output Snapshots are runner-owned, Workspace-only, and independent of candidate cooperation. The runner may use a prior snapshot as fallback if the final engine state is unusable.
- Historical image runs write the User Prompt to `/workspace/prompt.md`; Karn task input follows the Construct Definition's declared file mounts.
- Hard Timeout and Hang Timeout are independent — either can trigger `docker stop -t 10` to end a benchmark run.
- A Test Oracle Workspace has an engine independent of the corresponding benchmark's agent-visible baseline; mechanics needed by an oracle do not alter that baseline merely for oracle convenience.
- Audited tests call only public APIs present in the canonical engine. Tests never depend on extensions present in the Test Oracle Workspace's engine but absent from canonical — otherwise correct agent impls using different primitives would fail tests for non-correctness reasons.
- Audited Tests are developed and validated against the matching Test Oracle Impl, then promoted to the benchmark's host-side authoritative audited-test tree; benchmark identity and target set code are resolved separately.
- Audited tests target observable game-state outcomes ("what the card does"), not card-text annotations ("what the card says"). Ability Words are not tested for presence; only the behavior described by the text following the ability word is asserted.
- The Audited Test API is the only sanctioned way an audited test touches the engine. It references only canonical-engine primitives and composes or duplicates canonical behavior (e.g. `cast_spell_from_exile` for alt-zone casts); building and using it requires no change to any workspace engine.
- The Host-Side Driver (`priority_loop`) advances audited tests by polling DeterministicPlayers for directives and resolving one stack object at a time; `advance_to_phase` fast-forwards turn structure (turn-based actions, triggers, end-of-turn cleanup) without opening priority windows, though a triggered ability that forces a choice is still answered from the choice script.
- Audited tests import whatever engine they run on (`engine.*` — the oracle during validation, the candidate during evaluation); portability comes from every candidate implementing the canonical public API, not from restricting imports. The paradigm forbids private-attribute poking (`_script`, `_resolve_targets`), not engine imports.
- Mechanics absent from the canonical engine (sos_57 `mana_spent` refund, sos_226 casualty, sos_201 miracle, sos_245 affinity, sos_1 / sos_120 graveyard→exile redirect, sos_97 coin-flip RNG) are exercised indirectly through canonical entrypoints + observable-state assertions, with RNG made deterministic test-side via seed-replacement (`game.rng = random.Random(seed)`); no mechanic-specific test-API support and no engine change.
- Player-initiated casts/activations carry their targets on the directive; engine-initiated (triggered) objects take no directive and pull targets/choices from the choice script. `ActivateAbility` names the ability by its index into `get_activated_abilities()` / `get_loyalty_abilities()` (printed order).
- On a host that lists GPU Slots, a model-server run holds exactly one GPU Slot while its model server runs, and no two GPU Slots of a host share a GPU; a host without them serves one model-server run at a time (grilling 2026-11-16).
- A Review Item has exactly one Defect List; a Benchmark Run on the code review benchmark reviews exactly one Review Item (grilling 2026-12-22).
