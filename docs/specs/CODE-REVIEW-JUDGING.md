Status: DRAFT

Last updated: 2026-12-25

# Code Review Judging

How the Findings of a code review are matched with a Review Item's Defect List, and how claims the list does not cover are ruled on.

## Context

The [Code Review Benchmark](CODE-REVIEW-BENCHMARK.md) scores a review by the listed defects it finds, the root causes it names and the false claims it makes.
Findings are prose, so no test can compare them with the list, and the list cannot be complete: a claim it lacks may be a real defect.
Judges therefore match texts, and Adjudication decides what is true.

## Design

### Matching Findings with the Defect List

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

In this table and in the judges' questions, a listed defect is one Defect List entry: a root cause with every card it affects.
No judge is asked which of those cards a review found; that follows from the cards its Findings name ([Review F1](CODE-REVIEW-BENCHMARK.md#review-f1)).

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

About 100 labelled Findings from the pilot check the judges, which must be at least 95% accurate where they agree; otherwise stronger judges replace them.
Two model readers make the labels, each matching every Finding with the list without seeing the other's answers, the judges' answers or the entries' statuses (grilling 2026-12-25).
Where both agree and are sure, their answer is the label; the rest is settled by these rules or by a test, and the operator decides only what those leave open.
A reader may share a blind spot with a judge of its own model family, so every accuracy figure says that models made the labels.
`labels.json` names their makers in `labelled_by`, and the accuracy report repeats it; for a file without it, the report gives the source as unknown.
A label names every entry the Finding reports and those whose root cause it names, and says whether it also claims something no entry covers, so a claim that both judges leave out counts against them.
Naming root causes is the finer call, and it alone can earn every card an entry affects, so its accuracy is measured apart, against the same 95%, over the entries that both judges matched and the label confirms, where they agree on the naming.
Findings in which both state a separate claim are counted apart and are no part of the accuracy, since nothing shows whether the two mean the same claim; with no other labelled Finding there is no result.
After an entry is split, no code can say which part a Finding reports, so a label naming it must be made again.

### Adjudication

A claim that no entry covers becomes a pending entry, so the same claim from a later review matches it and is adjudicated once (grilling 2026-12-22).
A strong agent writes a reproduction, the grader runs it against the reviewed Workspace, its baseline and the Test Oracle Workspace, and the operator approves the ruling before it enters the Defect List.
The three outcomes are kept as the entry's evidence.
The baseline tells a defect the change introduced from an older one, which the other two cannot, and that matters only where the fault lies in another card's own code or shows on no target card:

| Reviewed Workspace | Baseline | Oracle | Ruling |
| --- | --- | --- | --- |
| Fails | Passes | Passes | Confirmed: the change introduced it |
| Fails | Fails | Passes | Older than the change: confirmed when a target card misbehaves and the fix lies in a target card or the engine, otherwise neutral |
| Fails | Cannot tell: the scenario needs something the change added, such as a target card that is a stub in the baseline, or does not finish | Passes | Confirmed when a target card misbehaves and the fix lies in a target card or the engine; otherwise it depends on the fault's origin, and stays pending while that is unknown |
| Passes | Any | Passes | The scenario does not show the claim: still pending, unless it tests exactly what was claimed, which refutes it |
| Any | Any | Fails or does not finish | The scenario or the oracle is wrong: still pending |

- Before a claim is confirmed or ruled neutral, someone who did not propose the ruling tries to refute it: the rule cited, what the test shows, where the fix lies, whether the change caused it where that matters, and whether it is a defect of its own. A wrong confirmed entry charges every reviewer for not reporting something untrue, so the lists aim to hold no false entry and accept that they are never complete.
- Confirmed: it becomes a confirmed entry, naming the cards its root cause affects, when it counts, and a neutral entry when it is unrelated to the implementation task ([What is reviewed](CODE-REVIEW-BENCHMARK.md#what-is-reviewed)).
- Pending: a claim not shown to be true, and one whose origin decides whether it counts while that origin is unknown. Neutral is for what is known to be unrelated.
  For example, another card fails in the reviewed Workspace and passes in the oracle, the baseline does not finish, and the code does not tell: the claim stays pending. Once its origin is shown, it is confirmed if the change broke the card and neutral if the card was already wrong.
  When a target card misbehaves and the fix lies in a target card or the engine, the origin does not matter and the claim is confirmed.
- Refuted: it becomes a known false claim.
  This takes a test showing the correct behaviour or a rule showing the claim is wrong.
- Affecting no card: a claim about an engine fault, when no card goes wrong because of it, becomes a neutral entry, as out of scope, even if the change caused it (grilling 2026-12-24).
  A test must have looked for an affected card first; until then the claim stays pending.
- Out of scope: a claim about style, missing tests, multiplayer or hypothetical cards becomes a neutral entry, since it breaks the prompt's rules without being false; it is counted and shown.
- Hidden behind another defect: a claim about a defect that shows only after another is fixed becomes a neutral entry too, as out of scope, since it is true of the code but no game can demonstrate it (grilling 2026-12-23).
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
- An entry others were merged into is shown to the judges with their wording beside its own, and names the affected cards of them all.
- Giving a confirmed entry its affected cards or changing them is part of its ruling, so it re-scores every review and asks no judge anything.
- Rulings, merges and splits are edits to the Defect List file, which `silverquillm review check` validates.
- Judge answers name the version of the Defect List they were made on, and an answer made on an older one is brought up to date before a score is derived.
- A judge call that fails is retried; until it succeeds the review has no Review Counts, never zeros.

## Relevant ADRs

| ADR | Decision |
| --- | --- |
| [ADR-010](../adr/ADR-010-test-oracle-workspace-uses-independent-engine.md) | The Test Oracle Workspace is independent, so a reproduction can be checked against it |
| [ADR-013](../adr/ADR-013-grading-runs-in-a-network-less-grader-container.md) | Candidate code runs only in the network-less grader |
| [ADR-026](../adr/ADR-026-review-findings-are-judged-against-an-adjudicated-defect-list.md) | Models match Findings with a Defect List that adjudication extends |
| [ADR-027](../adr/ADR-027-review-answers-live-in-the-private-results-repo.md) | Review Items and Defect Lists are kept out of the public repository |
