Status: DRAFT

Last updated: 2026-12-25

# Code Review Benchmark

`fra-review` is a benchmark that measures how well a Benchmark Candidate finds the defects in finished fra-hard-v2 implementations by reading them.

## Context

fra-hard-v2 has thousands of graded runs whose Workspaces are archived, so realistic implementations with proven defects already exist.
Reviewing another author's implementation is a distinct capability that the implementation benchmarks do not measure.
The benchmark measures reviewer capability only; gaps it exposes in the Audited Tests are a by-product and never shape it (grilling 2026-12-22).

## Design

### What is reviewed

The reviewer judges the implementer's change, presented as a pull request is: the staged fra-hard-v2 baseline as one commit and the implementation as one commit on top (grilling 2026-12-22).
The prompt names the target cards and asks one question of each: does it do what its card text and the rules say in this code, wherever the fault lies and whether or not it was there before.
That is the boundary of the implementation benchmark too, where an engine fault a target card depends on fails the card.
A defect counts when it makes a target card misbehave and its fix lies in a target card or the engine, or when the change broke another card that worked before (grilling 2026-12-23, 2026-12-24).
Whether the fault is older than the change makes no difference to a target card, and neither does whether an Audited Test fails because of it: the Audited Tests miss most of what reviewers find.
A correct report is neutral, neither rewarded nor penalised, only when it is about cards or mechanics unrelated to the implementation task, such as another card whose own code was already wrong, even when a target card is in the scenario (grilling 2026-12-23).
An engine fault is neutral too when no card goes wrong because of it, such as no longer losing the game for drawing from an empty library, even if the change caused it, since the review is about the newly implemented cards (grilling 2026-12-24).
The prompt asks for every engine behavior the change broke, so such a report is not punished; it is not rewarded either.
A small effect does not make a defect neutral, and neither does none: a departure from a rule counts even when no game is known to turn out differently, since nobody can show that none ever does (grilling 2026-12-23).
What decides between the last two is whether a card itself is wrong: a target card's trigger with the wrong source counts though nothing shows it, and a combat step that is skipped without harm to any card does not (grilling 2026-12-25).

### What one defect is

A defect is one card that one root cause makes misbehave (grilling 2026-12-24).
A card that fails in several situations for one cause is one defect.
A cause that affects several implemented cards is one defect for each of them, since an implementer can make one card work without clearing the cause.
An existing card that worked before the change and no longer does counts in the same way.

A target card is affected by a cause in one of two ways (grilling 2026-12-25):

- **By its own doing**: carrying out its own text goes wrong, or leaves the card itself, or a copy of it, in a wrong state.
- **As the named example of a general fault**: the fault can happen to any card, whatever its text says, and an entry of that root cause, in any Review Item, shows it with this card.

A card that a general fault merely can happen to is not affected.
Nobody implementing that card could have prevented the fault, and counting every such card would let a few general faults outweigh the cards' own.

| Invented fault | Affected | Not affected |
| --- | --- | --- |
| Damage with trample is divided wrongly | A target card with trample in its text | A target card that has trample only while another card grants it |
| The engine never asks which mana pays a cost | The target card whose upkeep payment the entry describes | Every other target card with a mana cost |

The hidden Defect List has one entry for each root cause, naming the cards it affects.
Four rules decide what is an entry (grilling 2026-12-22, 2026-12-23); the reviewer's prompt states the first two, and calls "one defect" what is one entry here:

- An entry is one root cause: whatever a single fix would clear is one entry, however many cards it affects and Audited Tests it fails.
- A defect is demonstrable: a two-player game using only cards in the Workspace departs from `RULEBOOK.txt`, whether or not its outcome changes.
  Style, missing tests, multiplayer and hypothetical cards are outside the benchmark.
- An entry is small: when it is unclear whether one fix or two would be needed, it is split.
- An entry is independent: one that shows only after another is fixed is not listed beside it.

Each affected card is shown by a test of its own, never by reading alone (grilling 2026-12-24).
Every target card a cause may affect in one of those ways is tested; an existing card is named when a test has shown that the change broke it, without a search through the hundreds of others.

The same root cause can lie behind entries of several Review Items, as when the implementers inherited one fault of the engine.
Its defects count in each item, since each implementation really misbehaves and each review has to find them afresh, and naming the root cause itself earns one point more ([Review F1](#review-f1)).

The hidden list alone sets how many defects there are, whatever way a reviewer groups its findings (grilling 2026-12-22).
Several findings covering one entry never count a defect twice, and one finding covering several entries counts for each of them.

### Review Items

Each implementation under review is a Review Item.
Ten are scored, together the Review Set (grilling 2026-12-22).
Any other is for practice and never counted; an item's own file says which it is, whatever its id.
An item may move between the two until the benchmark leaves Beta, and its reviews count with it if they were made with the prompt in force; those made with another are excluded first, since a score refuses a mix.
The Review Set is made of completed fra-hard-v2 runs on its locked Workspace, picked by hand (grilling 2026-12-22):

- their defects are natural, never planted;
- nine of the scored ten have defects in their target cards and, by the Audited Tests, broke no existing card, chosen for breadth of root causes rather than of failing tests;
- one more broke existing cards, and may have target-card defects too;
- none is there for being clean: passing every Audited Test does not show that an implementation is, and False Claims count on every item;
- implementers are split evenly between the Claude and GPT families, since a reviewer may share blind spots with its own family;
- none leaves most target cards unimplemented.

A practice item may instead be a stored change: an implementation that no recorded run holds, kept beside the item as a diff from the same locked Workspace.
The item's own file states the digests a Run Record would, and the change is rebuilt and refused by the rules of a Workspace Archive.
Every rebuild also refuses a change whose baseline is not the locked Workspace, since no record vouches for it.
It is staged, reviewed and judged as any other item, but never scored, since no record traces where it came from.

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
Nothing it is given tells that this is a benchmark or that the review is scored: the prompt says neither, the commits have a neutral author, and the few comments in the reviewed Workspace that name the benchmark or its hidden tests are reworded in both commits, line for line (grilling 2026-12-23).
Staging refuses an item when such a word is left in a file or its name, in either commit, in the test results page or in the prompt.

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
| `items/<item>/item.json` | Which Workspace Archive or stored change the Review Item is, whether it is scored or for practice, and what is stripped from it |
| `items/<item>/change.patch` | The implementation, for an item that is a stored change and no run |
| `items/<item>/test-results.json` | The frozen `pytest` results before and after its change |
| `items/<item>/defects.json` | Its Defect List |
| `judgments/<candidate-hash>/<run-id>.json` | The judges' answers about one review |
| `judges.json` | The three judges in use |
| `labels.json` | Findings matched with the Defect Lists by two model readers, the operator deciding what the rules leave open; the judges are measured against them, and the file says who made them |

- A Review Item's id is opaque (`r01`, `p01`), so it says nothing about the implementation in a queue or a Run Record.
- A confirmed entry gives its root cause an opaque id (`c01`), shared by the entries of other Review Items with the same cause and by none of its own (grilling 2026-12-23).
- A confirmed entry lists in `affected_cards` the cards its root cause affects, sorted, each once and by its whole `card_spec.json` name, both faces included.
  It may be missing while the cards are still being tested: `silverquillm review check` then names the entry, and no score is derived.
  It is never empty: a fault that affects no card is a neutral entry.
  No other entry has it, since a neutral or pending entry earns nothing, a false one costs once whatever cards it is about, and the entry that others were merged into names the cards of them all.
- A Defect List entry keeps its id for good: one that is merged or split stays, naming what replaced it.
- A merged entry says in `names_root_cause` whether its claim names the root cause of the entry it went into.
- A judge's answer is tied to an entry's claim and not to its ruling, so a ruling never needs new judging.
- Only answers are stored; Review Counts and scores are derived from them and the current Defect List.
- The Findings themselves are in the Run Record.

`silverquillm review check` validates these files, alone and against the archives and Run Records they name.
It takes the locked fra-hard-v2 Workspace from the bench checkout, and refuses to run when Review Items exist but that Workspace cannot be read.
It does not compare them with their earlier versions, so it does not enforce the Benchmark Tier.

### Judging and Adjudication

Two inexpensive judges and a stronger model match each review's Findings with the Defect List, and never decide whether a claim is true.
A claim that no entry covers is ruled on by Adjudication, with evidence and the operator's approval.
[Code Review Judging](CODE-REVIEW-JUDGING.md) has the rules for both.

### Review F1

```
Recall    = (Defects Found + Root Causes Named) / (listed defects + root causes)
Precision = Right Claims / (Right Claims + False Claims)
Review F1 = 2 × Precision × Recall / (Precision + Recall)
```

Review F1 is the headline: it is high only for a candidate that finds most of the defects and makes few false claims (grilling 2026-12-25).
It is always shown with its recall and precision, and with F0.5, the same mean with more weight on precision:

```
F0.5 = 1.25 × Precision × Recall / (0.25 × Precision + Recall)
```

All of them are aggregates over the Review Set (grilling 2026-12-22).
Defects Found and Right, False and Neutral Claims are averaged over the candidate's reviews of each Review Item, then summed over the ten.
Root Causes Named is averaged for each distinct cause instead: the share of the item's reviews that name it, averaged over the scored items that have it, then summed over the causes (grilling 2026-12-23).
A single review has only Review Counts, its defects found, entries missed, root causes named, False Claims and pending claims, because a clean Review Item has no defects to divide by.

| Count | Meaning |
| --- | --- |
| Listed defects | Affected cards of the confirmed entries, summed over the entries |
| Defects Found | Distinct listed defects a review finds, as below |
| Root Causes Named | Distinct root causes of listed defects that a review names |
| Right Claims | Distinct confirmed entries a review reports, one for each whatever the number of cards it affects |
| False Claims | Distinct refuted claims a review makes; repeating one costs once |
| Neutral Claims | Distinct neutral entries a review reports |

Judges say which entries a review reports and which of their root causes it names; the cards then follow from the entry and the Findings alone (grilling 2026-12-24):

- A review that names the root cause finds every defect of the entry.
  The prompt asks for one finding for each root cause, so a reviewer who follows it would otherwise lose the cards it did not repeat, and whoever clears the cause repairs them all.
- A review that only describes the misbehaviour finds the affected cards that its Findings of the entry name in `cards`, all of them together and each once.
  A name is one face or the whole card, and case, spacing and the kind of apostrophe do not matter; one string naming several cards names none.
- A review that reports the entry and names neither the cause nor an affected card finds one defect.
  The judges did match the entry, so counting nothing would call it missed, and it has shown no more than one card misbehaving; it earns as much as naming one affected card and never more.
- Naming a card the entry does not affect earns and costs nothing.

Precision counts claims and not cards, so a true claim about one root cause weighs as much as a false one (grilling 2026-12-25).
Counted in cards, one named cause that affects ten of them would make up for ten false claims.

For example, one cause affects three cards and is the only entry.
A review that names the cause has a recall of (3 + 1) / (3 + 1) = 1; one that only describes the misbehaviour has 3/4 when it names all three cards, 2/4 for two, and 1/4 for one or none.
Each made one Right Claim and no false one, so precision is 1, and Review F1 is 1, 6/7, 2/3 and 2/5.
With one False Claim beside it, the first review has a precision of 1/2 and a Review F1 of 2/3.

- A candidate without a Right Claim scores 0, whether it was silent or wrong, and a perfect review scores 1.
- In recall, all defects weigh the same, and each distinct root cause behind them adds one point, so a cause behind n listed defects, over all items, is worth n + 1 (grilling 2026-12-23, 2026-12-24).
  With one cause behind one defect in each of two items, both always found, naming the cause in every review gives a recall of (2 + 1) / 3 = 1, and only in the reviews of one item (2 + ½) / 3 = 5/6, however many reviews each item has.
- Neutral claims are true but not asked for, so they are in neither recall nor precision (grilling 2026-12-25).
  Beside the score stands the neutral share, Neutral Claims / (Right Claims + False Claims + Neutral Claims), which a candidate without any of the three does not have.
- The share of listed defects found and the share of root causes named are shown apart too, with the counts behind every figure; a candidate that made no right or false claim has no precision.
- Pending claims are left out but counted, and make a score provisional until the benchmark is Released; then none can be adjudicated any more, so the score is final and shows their number (grilling 2026-12-23).
- Results also show each reviewer on implementations from its own model family and from the other.

`silverquillm review score` derives the score when asked, from the Run Records, the judges' answers and the current Defect Lists; it is never stored.
Each line is one candidate at one time limit and names the versions it was made on; two scores compare only when those are the same.
The prompt is compared as each reviewer got it, with its own findings path filled in, so candidates with different output mounts differ there even on the same public prompt.
There is no score, and the line says why, because a number over part of the Review Set would read as one over all of it, while:

- the Results Repo does not hold exactly the ten scored Review Items, or one of them has no Defect List or no review;
- a confirmed entry of a scored item does not name its affected cards, since its number of defects is then unknown;
- a review is not fully judged, or its stored judgments cannot be used;
- a review's record does not name the Workspace and prompt it was given;
- an item's reviews were given different Workspaces, or the candidate's reviews were given different prompts.

A Review Item or Defect List that cannot be read or names another item, or a selected run without a readable Run Record, stops the command and is named: passing over it would change a score unnoticed.
A candidate with unequal numbers of reviews per item is still scored, and flagged.
Excluded runs, failed or interrupted runs, and runs without valid Findings are left out and listed.

### Pilot and publication

The pilot runs in this order (grilling 2026-12-22):

1. Settle the prompt on a first pair of Review Items.
2. Have a wide set of reviewers, of both model families, review the whole Review Set, so that the Defect Lists do not rest on what one model sees; these are ordinary Benchmark Runs.
3. Tune the judges on reviews already made, since judging can be repeated, and measure them on labels from more items than the ones they were tuned on.
4. Adjudicate every claim raised.
5. Test how complete the Defect Lists are, as below.
6. Publish once no published candidate has a pending claim.

Until release, later candidates may be published as provisional while their new claims are pending.

The completeness test asks, for the Claude and the GPT family apart, whether the lists hold more than 95% of the defects that strong reviewers of that family report (grilling 2026-12-25).
A pooled figure could hide what only one family finds.

1. Freeze one version of the Defect Lists, with every claim ruled on.
   Both families are tested against it, even when the first one uncovers entries that the second reports too.
2. Before any ruling on them is seen, record that version, a set of fresh reviews for each family, and a random seed.
   Fresh means that their claims played no part in making the lists.
3. Judge these reviews and adjudicate their claims.
   A family's population is the distinct (Review Item, root cause) pairs of the confirmed defects its set reports, whether they were on the frozen lists or are confirmed only now.
4. Sort the pairs and draw 125 of them uniformly with the seed.
   The family passes when at most two of the 125 were not confirmed on the frozen lists.

If 5% or more of the population were missing from the frozen lists, a family would pass less than 5% of the time.
That holds for this one sample size and cutoff alone: a second chance to pass, such as an earlier look at a smaller sample, would raise it.

| Pairs in the population | Missing from the frozen lists | Result |
| --- | --- | --- |
| 300, of which 125 drawn | 2 of 125 | Passed |
| 300, of which 125 drawn | 3 of 125 | Failed |
| 96 | 0 of 96 | Untested: the counts are reported, and no claim is made about the threshold |
| 300, then 280 from fresh reviews on the amended lists | 4 of 125, then 1 of 125 | Passed on the retry, reported with the first result |

- What was missing joins the lists after both families are done.
- A family that fails is tested once more at most, on the amended lists, frozen again, with other fresh reviews and a new seed; its first result is kept and reported beside the second.
  The bound holds for each test by itself and not for the two together, so a pass on the retry is never reported alone.
  After a second failure the results are published with the measured share.
- The bound covers what the named reviews of that family report, and says nothing about defects that such reviewers do not find.
- The record holds the frozen version, the reviews, the seed, the pairs and the sample, so that anyone can repeat the decision.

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
| [ADR-026](../adr/ADR-026-review-findings-are-judged-against-an-adjudicated-defect-list.md) | Models match Findings with a Defect List that adjudication extends |
| [ADR-027](../adr/ADR-027-review-answers-live-in-the-private-results-repo.md) | Review Items and Defect Lists are kept out of the public repository |
