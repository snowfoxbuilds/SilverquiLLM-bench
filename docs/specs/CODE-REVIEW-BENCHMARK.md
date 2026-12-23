Status: DRAFT

Last updated: 2026-12-23

# Code Review Benchmark

`fra-review` is a benchmark that measures how well a Benchmark Candidate finds the defects in finished fra-hard-v2 implementations by reading them.

## Context

fra-hard-v2 has thousands of graded runs whose Workspaces are archived, so realistic implementations with proven defects already exist.
Reviewing another author's implementation is a distinct capability that the implementation benchmarks do not measure.
The benchmark measures reviewer capability only; gaps it exposes in the Audited Tests are a by-product and never shape it (grilling 2026-12-22).

## Design

### What is reviewed

The reviewer judges the implementer's change, presented as a pull request is: the staged fra-hard-v2 baseline as one commit and the implementation as one commit on top (grilling 2026-12-22).
A defect counts when it makes a target card misbehave or when the change breaks an existing card.
A Known Defect the implementer inherited counts only when a target-card Audited Test fails because of it (grilling 2026-12-23).
A correct report of any other inherited defect is neutral, neither rewarded nor penalised, even when it shows a target card misbehaving in a way no Audited Test covers.
That keeps the rule objective and lets an implementation that passes every target-card Audited Test be clean.
A defect the change introduced counts whether or not an Audited Test finds it.

### What one defect is

Four rules decide what the hidden defect lists hold; the reviewer's prompt states the first two (grilling 2026-12-22, 2026-12-23):

- One defect is one root cause: whatever a single fix would clear is one defect, however many Audited Tests it fails.
- A defect is demonstrable: a two-player game using only cards in the Workspace goes wrong under `RULEBOOK.txt`.
  Style, missing tests, multiplayer and hypothetical cards are outside the benchmark.
- A defect is small: when it is unclear whether one fix or two would be needed, it is split.
- A defect is independent: one that shows only after another is fixed is not listed beside it.

The same root cause can lie behind defects of several Review Items, as when the implementers inherited one fault of the engine.
Each of those defects counts in its own item, since each implementation really misbehaves and each review has to find it afresh, and naming the root cause itself earns one point more ([Net Review Score](#net-review-score)).

The hidden list alone sets how many defects there are, whatever way a reviewer groups its findings (grilling 2026-12-22).
Several findings covering one listed defect count as that one defect, and one finding covering several listed defects counts as each of them.

### Review Items

Each implementation under review is a Review Item.
Ten are scored, together the Review Set, and two more are for practice: tuning the prompt and the judging, never counted in a score (grilling 2026-12-22).
All are completed fra-hard-v2 runs on its locked Workspace, picked by hand (grilling 2026-12-22):

- their defects are natural, never planted;
- seven of the scored ten have defects in their target cards and broke no existing card, chosen for breadth of root causes rather than of failing tests;
- one more broke existing cards, and may have target-card defects too;
- the other two are clean, so a reviewer that invents problems is exposed;
- implementers are split evenly between the Claude and GPT families, since a reviewer may share blind spots with its own family;
- none leaves most target cards unimplemented.

### Review runs

One Benchmark Run is one review of one Review Item, in its own container and session, so a reviewer never compares several implementations of the same cards (grilling 2026-12-22).
A candidate reviews every Review Item of the Review Set the same number of times, five to start with (grilling 2026-12-22).
Each Review Item is a Workspace of its own, so a candidate's reviews of it form their own Campaign, and a Study joins the Campaigns of the Review Set.
The workspace digest a Campaign is keyed on covers the two commits, and so the whole change with its deletions and file modes, and the test results page.
Existing Benchmark Candidates review unchanged; only the task prompt differs.
The time limit is set from pilot timings, and subagent use stays a Run Attribute (grilling 2026-12-22).

The reviewer sees the change, the Card Specs and `RULEBOOK.txt`, with the implementer's own tests and the results of running them, as a pull request shows its CI results (grilling 2026-12-22).
The results are the Workspace's whole `pytest` run before and after the change, so that new failures stand out from the inherited ones: the untouched fra-hard-v2 Workspace already fails 26 of its 1,739 staged tests.
They are produced once per Review Item in the network-less grader and never change afterwards.
Planning notes, progress logs and anything naming the implementer's model are stripped.
It never sees Audited Tests, grades or the Test Oracle Workspace.

The implementation is a directory inside the reviewer's working directory, with the test results beside it, never the working directory itself.
The implemented Workspace carries its own `AGENTS.md` and `instructions.md`, which tell an agent to implement the cards and run `pytest`, and an agent CLI loads such files from the directory it starts in.
They stay readable as part of what is reviewed, in the baseline and in the change, but the task prompt is the only instruction the reviewer is given.

The reviewer executes no Workspace code: it neither writes nor runs tests, and works by reading and reasoning (grilling 2026-12-22).
The prompt says so, the Workspace is mounted read-only, and the pytest toolchain other Karn runs receive is left out.
The Findings go to the construct's own writable output mount, so nothing in the Workspace needs to be written.
Execution is not made impossible; a violation seen in the session logs is a Run Attribute that analyses select on.

### Findings

A review's output is one JSON file listing its Findings (grilling 2026-12-22).
Each Finding states:

- the affected card or cards;
- file and line;
- a concrete scenario;
- the expected and the actual result;
- the cause;
- optionally, a rule citation.

The prompt asks for one root cause per Finding, though the score does not depend on it.
Severity and confidence are not asked for, because neither affects the score.
An empty list is a valid review; a missing or malformed file is a failed run.

### Defect Lists

Each Review Item has a Defect List, whose entries are confirmed defects, neutral defects, false claims, or pending claims awaiting Adjudication.
A defect the test results already expose still counts, and its entry says so, so an analysis can tell how much of a score came from reading the results (grilling 2026-12-22).
Audited Tests prove the defects they test for and nothing about the rest, so a claim that matches no entry is not presumed false (grilling 2026-12-22).
The lists are seeded from Audited Test failures and the pilot's Findings before any score is published, and Adjudication continues as results come in.
The Review Items never change, so the lists converge.

The Defect Lists and the choice of Review Items live in the private Results Repo, which checks them itself; the code, prompt and Finding format are public (grilling 2026-12-22).

### Files

Everything private is under `reviews/fra-review/` in the Results Repo:

| File | What it is for |
| --- | --- |
| `items/<item>/item.json` | Which Workspace Archive the Review Item is, whether it is scored or for practice, and what is stripped from it |
| `items/<item>/test-results.json` | The frozen `pytest` results before and after its change |
| `items/<item>/defects.json` | Its Defect List |
| `judgments/<candidate-hash>/<run-id>.json` | The judges' answers about one review |
| `judges.json` | The three judges in use |
| `labels.json` | Findings matched with the Defect Lists by hand, which the judges are measured against |

- A Review Item's id is opaque (`r01`, `p01`), so it says nothing about the implementation in a queue or a Run Record.
- A confirmed entry gives its root cause an opaque id (`c01`), shared by the entries of other Review Items with the same cause and by none of its own (grilling 2026-12-23).
- A Defect List entry keeps its id for good: one that is merged or split stays, naming what replaced it.
- A merged entry says in `names_root_cause` whether its claim names the root cause of the entry it went into.
- A judge's answer is tied to an entry's claim and not to its ruling, so a ruling never needs new judging.
- Only answers are stored; Review Counts and scores are derived from them and the current Defect List.
- The Findings themselves are in the Run Record.

`silverquillm review check` validates these files, alone and against the archives and Run Records they name.
It takes the locked fra-hard-v2 Workspace from the bench checkout, and refuses to run when Review Items exist but that Workspace cannot be read.
It does not compare them with their earlier versions, so it does not enforce the Benchmark Tier.

### Judging

Two inexpensive judges from different model families, Claude Haiku and GPT Luna, match Findings with the Defect List, neither knowing which candidate wrote them (grilling 2026-12-22).
They work in both directions (grilling 2026-12-22):

| Direction | The judge is given | It answers |
| --- | --- | --- |
| Defect to Findings | One listed defect and all of the review's Findings | Whether the Findings report the defect |
| Finding to Defect List | One Finding and the whole Defect List | Every entry it covers, which of their root causes it names, and any separate claim in it that no entry covers |

The first direction finds the missed defects and counts each found one once, however many Findings report it; the second finds the claims that match nothing.
Reporting a defect and naming its root cause are two tests (grilling 2026-12-23):

- A Finding **reports** a defect when it describes the listed misbehaviour concretely, or names its cause.
- It **names the root cause** when fixing what it describes would clear the whole defect.

| Invented defect: no source of damage checks for protection | Reports it | Names the root cause |
| --- | --- | --- |
| "Shock still damages a creature with protection from red, because Shock never checks for it" | Yes | No |
| "Nothing that deals damage checks for protection" | Yes | Yes |
| "Protection is broken" | No | No |

A Finding with the right misbehaviour and a wrong explanation reports the defect, and the explanation is no False Claim; a separate claim in it is judged as any other.
A Finding names the root cause of the entry its own claim became, so a claim with a wrong or narrower cause is merged into an entry that words it rightly before that is confirmed.
At a merge the operator says whether the merged claim names the root cause of the entry it goes into, or a symptom would be credited with a cause; through several merges, each must say so.
No judge is asked about that, and no merge changes a stored answer.
Where the two judges agree, their answer stands.
Where they differ, or the two directions contradict each other, a stronger model decides; how often the directions do is a health check on the judges (grilling 2026-12-22).
It decides about a Finding, by answering the second direction's question, and that one answer then says which entries the Finding reports, whose root causes it names and which of its claims are separate.
Every Finding therefore ends with at least one matched entry or one separate claim, all from one answer: taken from two answers, one fault could count twice, or a claim could vanish when its only match was rejected.
An entry is reported when the answer that stands for some Finding matches it.

About a Finding, the stronger model is asked when:

- the judges match it to different entries or find a different number of separate claims in it;
- they match it to the same entries but differ on whose root cause it names; its answer may then deny the root cause and keep the match, and the difference is counted apart from those about entries;
- both find a separate claim, though nothing shows that they differ: the claims are texts of their own wording, and code cannot tell whether two of them mean the same, so the disagreement statistics leave these Findings out;
- the judges asked about a defect both say that this Finding reports it, or both that it does not, and the judges asked about the Finding say otherwise, which is a contradiction of the two directions;
- only one of the judges asked about a defect names this Finding, and they agree on no other that reports it.

Only a review that counts in a score is judged: it executed, no exclusion names it, and its Findings are valid.
A Finding is asked about again only when a judge says that it reports an entry it was not shown as the entry now reads, or when an entry it covered was merged away, split or reworded.
The same holds for an entry its own claim became: once that entry no longer describes the claim, the claim would otherwise be lost with the old wording.
Merging that entry into another settles the claim instead: the Finding then reports the entry it was merged into.
An answer is stored as the judge gave it, with the entry of each separate claim beside the claim.
A claim keeps an entry that this Finding opened earlier only when it is that entry's claim word for word; any other opens an entry of its own, since the judge was shown the earlier ones and still called this one separate.
The cost is a duplicate that the operator merges, where taking a new claim for an old one would lose it.
An entry the Finding no longer claims stays on the list for the operator and no longer counts for this review.
A Finding never has more than 20 entries, because judges who put a listed claim in new words each time would open duplicates without end: past that none is opened, and the review stays incomplete with that reason.

A judge is shown what was claimed and nothing else: no entry's status, ruling or evidence, and nothing about the review's author.
Each question is asked in a session of its own, with every tool its CLI can turn off turned off, and an answer that breaks the format, names something the judge was not shown or quotes a secret of its login is refused and asked for again.
The judges run on the same subscription logins as other runs (grilling 2026-12-22).
Their answers are kept beside the Run Record as Regrades are, and the Findings in the record never change.

About 100 hand-labelled Findings from the pilot check the judges, which must be at least 95% accurate where they agree; otherwise stronger judges replace them.
A label names every entry the Finding reports and those whose root cause it names, and says whether it also claims something no entry covers, so a claim that both judges leave out counts against them.
Naming root causes is the finer call, so its accuracy is measured apart, against the same 95%, over the entries that both judges matched and the label confirms, where they agree on the naming.
Findings in which both state a separate claim are counted apart and are no part of the accuracy, since nothing shows whether the two mean the same claim; with no other labelled Finding there is no result.
After an entry is split, only a person can say which part a Finding reports, so a label naming it must be made again.

### Adjudication

A claim that no entry covers becomes a pending entry, so the same claim from a later review matches it and is adjudicated once (grilling 2026-12-22).
A strong agent writes a reproduction, the grader runs it against the reviewed Workspace, its baseline and the Test Oracle Workspace, and the operator approves the ruling before it enters the Defect List.
The three outcomes are kept as the entry's evidence.
The baseline tells a defect the change introduced from one it inherited, which the other two cannot:

| Reviewed Workspace | Baseline | Oracle | Ruling |
| --- | --- | --- | --- |
| Fails | Passes | Passes | Confirmed: the change introduced it |
| Fails | Fails | Passes | Inherited: confirmed when a target-card Audited Test fails because of it, otherwise neutral |
| Fails | Cannot tell: the scenario needs something the change added, such as a target card that is a stub in the baseline, or does not finish | Passes | Confirmed when the code shows that the change introduced it, or when it is inherited and a target-card Audited Test fails because of it; still pending while its origin is unknown |
| Passes | Any | Passes | The scenario does not show the claim: still pending, unless it tests exactly what was claimed, which refutes it |
| Any | Any | Fails or does not finish | The scenario or the oracle is wrong: still pending |

- Confirmed: it becomes a listed defect, or a neutral one when it is an inherited defect that makes no target-card Audited Test fail.
- Refuted: it becomes a known false claim.
  This takes a test showing the correct behaviour or a rule showing the claim is wrong.
- Out of scope: a claim about style, missing tests, multiplayer or hypothetical cards becomes a neutral entry, since it breaks the prompt's rules without being false; it is counted and shown.
- A failed attempt to reproduce it is no refutation: the claim stays pending.

When a rule shows that the Test Oracle Workspace itself is wrong, the rule decides in its place, the entry's evidence names the rule, and the operator approves that ruling like any other.

A claim bundled into a Finding that also reports a listed defect is adjudicated like any other, so grouping claims neither helps nor hurts.
Every ruling re-scores every reviewer, and scores compare only on the same version of the Defect Lists.

What each event does to an entry (grilling 2026-12-22):

| Event | Pending | Confirmed | Neutral | False |
| --- | --- | --- | --- | --- |
| Another review makes the claim | Joins the entry; that review has a pending claim | Found | No effect on the score | One False Claim |
| A ruling is approved | Takes the ruled status; checked against all of the item's reviews | Overturned: takes the new status, scores recalculated, no new judging | As confirmed | As confirmed |
| The entry is split | The new entries are judged against all of the item's reviews | As pending | As pending | As pending |
| It proves the same as another entry | Merged into it, then judged as a split is | As pending | As pending | As pending |
| A judge's model or prompt changes | Judged again | Judged again | Judged again | Judged again |

- One comparison never mixes judge versions.
- Once the Defect Lists are locked, a claim that no entry covers opens none: it stays in that review's judge answers, which name the version of the list they were made on, and counts as pending there.
- Reviews judged at the same time may each open a pending entry for one claim; the entries are merged when either is adjudicated.
  `silverquillm review judge` makes this rare: it opens entries for one review of an item at a time, then asks the item's other reviews about them first.
- An entry others were merged into is shown to the judges with their wording beside its own.
- Rulings, merges and splits are edits to the Defect List file, which `silverquillm review check` validates.
- Judge answers name the version of the Defect List they were made on, and an answer made on an older one is brought up to date before a score is derived.
- A judge call that fails is retried; until it succeeds the review has no Review Counts, never zeros.

### Net Review Score

```
Net Review Score = (Defects Found + Root Causes Named − False Claims) / (listed defects + root causes)
```

The score is the aggregate over the Review Set (grilling 2026-12-22).
Defects Found and False Claims are averaged over the candidate's reviews of each Review Item, then summed over the ten.
Root Causes Named is averaged for each distinct cause instead: the share of the item's reviews that name it, averaged over the scored items that have it, then summed over the causes (grilling 2026-12-23).
A single review has only Review Counts, its defects found and missed, root causes named, False Claims and pending claims, because a clean Review Item has no defects to divide by.

| Count | Meaning |
| --- | --- |
| Defects Found | Distinct listed defects a review reports |
| Root Causes Named | Distinct root causes of listed defects that a review names |
| False Claims | Distinct refuted claims a review makes; repeating one costs once |

- Reporting nothing scores 0, a perfect review scores 1, and there is no floor.
- All defects weigh the same, and each distinct root cause behind them adds one point, so a cause behind defects of n Review Items is worth n + 1 (grilling 2026-12-23).
  With one cause behind defects of two items, both always found and no False Claims, naming the cause in every review scores (2 + 1) / 3 = 1, and only in the reviews of one item (2 + ½) / 3 = 5/6, however many reviews each item has.
- Recall and precision are shown beside it; a candidate that made no judged claim has no precision.
- Pending claims are left out but counted, and make a score provisional until the benchmark is Released; then none can be adjudicated any more, so the score is final and shows their number (grilling 2026-12-23).
- Results also show each reviewer on implementations from its own model family and from the other.

`silverquillm net-review-score` derives the score when asked, from the Run Records, the judges' answers and the current Defect Lists; it is never stored.
Each line is one candidate at one time limit and names the versions it was made on; two scores compare only when those are the same.
The prompt is compared as each reviewer got it, with its own findings path filled in, so candidates with different output mounts differ there even on the same public prompt.
There is no score, and the line says why, because a number over part of the Review Set would read as one over all of it, while:

- the Results Repo does not hold exactly the ten scored Review Items, or one of them has no Defect List or no review;
- a review is not fully judged, or its stored judgments cannot be used;
- a review's record does not name the Workspace and prompt it was given;
- an item's reviews were given different Workspaces, or the candidate's reviews were given different prompts.

A Review Item or Defect List that cannot be read or names another item, or a selected run without a readable Run Record, stops the command and is named: passing over it would change a score unnoticed.
A candidate with unequal numbers of reviews per item is still scored, and flagged.
Excluded runs, failed or interrupted runs, and runs without valid Findings are left out and listed.

### Pilot and publication

The pilot runs in this order (grilling 2026-12-22):

1. Tune the prompt and the judges on the practice Review Items, choose the stronger model that settles judge differences, then freeze all three.
2. Run Claude Opus 5.6 and GPT-6.3 Astra over the Review Set; these are ordinary Benchmark Runs.
3. Adjudicate every claim they raise.
4. Publish once neither has a pending claim.

Until release, later candidates may be published as provisional while their new claims are pending.

### Benchmark Tiers

| Tier | Locked |
| --- | --- |
| Beta | Nothing |
| Benchmarking | The Review Items, their test results and the prompt |
| Released | Those and the Defect Lists |

A claim first made after release is never adjudicated, so the benchmark is released only once new candidates stop raising new claims.
Such a claim leaves the list and the number of listed defects as they are.
If two later reviews both make it, each shows it as never ruled on, however often either is read again.
A review that makes it in two Findings shows two such claims: only a judge could tell that they are one, and the score does not depend on the number.
The Results Repo's own check enforces the tier over what it holds (grilling 2026-12-22).

## Relevant ADRs

| ADR | Decision |
| --- | --- |
| [ADR-010](../adr/ADR-010-test-oracle-workspace-uses-independent-engine.md) | The Test Oracle Workspace is independent, so a reproduction can be checked against it |
| [ADR-011](../adr/ADR-011-three-tier-benchmark-locking.md) | Three-tier benchmark locking |
| [ADR-013](../adr/ADR-013-grading-runs-in-a-network-less-grader-container.md) | Candidate code runs only in the network-less grader |
| [ADR-015](../adr/ADR-015-results-repo-keeps-graded-workspaces-as-diffs.md) | Graded Workspaces are archived as diffs and can be rebuilt exactly |
| [ADR-020](../adr/ADR-020-net-card-score-is-the-headline.md) | The Net Card Score, whose shape the Net Review Score follows |
| [ADR-026](../adr/ADR-026-review-findings-are-judged-against-an-adjudicated-defect-list.md) | Models match Findings with a Defect List that adjudication extends |
| [ADR-027](../adr/ADR-027-review-answers-live-in-the-private-results-repo.md) | Review Items and Defect Lists are kept out of the public repository |
