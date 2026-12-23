Status: ACCEPTED
Date: 2026-12-22

# ADR-026: Review Findings Are Judged Against an Adjudicated Defect List

## Context

Every other benchmark is graded by running Audited Tests, but a code review is prose and no test can run it.
The failing Audited Tests of a reviewed implementation prove some of its defects and say nothing about the rest, so they cannot show that a reviewer's extra claim is false.

## Decision

A review is scored against its Review Item's Defect List, which holds confirmed defects, neutral defects and known false claims.
Two inexpensive models from different families match Findings with the list, in both directions, and a stronger model settles their differences.
The judges only match; they never decide whether an unlisted claim is true.
A claim matching no entry is pending until it is adjudicated: a reproduction is run against the reviewed Workspace, its baseline and the Test Oracle Workspace, and the operator approves the ruling, which then joins the list and re-scores every review.
The baseline run tells a defect the change introduced from an older one.
No ruling, confirmed or neutral, is approved before someone who did not propose it has tried to refute it (amended 2026-12-23, #344, #345).
Once the lists are locked by release, such a claim stays pending with the review that made it and never enters the list.

## Consequences

- **Positive**: A reviewer that finds a real defect the Audited Tests miss gains from it instead of being penalised, whether the change introduced it or it is older, as long as it is related to the implementation task (amended 2026-12-23, #345).
- **Positive**: The Review Items never change, so the lists converge and adjudication tapers off.
- **Negative**: Models enter the scoring path, so scores depend on judges whose accuracy must be measured.
- **Negative**: A score is provisional while its pending claims can still be adjudicated, and scores compare only on one version of the lists.
- **Negative**: The operator approves every ruling.

## Alternatives Considered

- **Count every unmatched claim as false**: rejected because it penalises the strongest reviewers most.
- **Score recall only**: rejected because a reviewer could report everything it can think of at no cost.
- **Require a runnable reproduction with every Finding**: rejected because it measures test writing as well as review, and reviewers execute no code.
- **Let the judges rule on unlisted claims**: rejected because deciding whether subtle rules behaviour is wrong is as hard as the review itself.

## Amendments

- **2026-12-23** (#344, #345): Rulings need an independent attempt to refute them, since the first set of proposals held false ones. A correct report of an older fault is no longer neutral for want of an Audited Test that fails because of it: the tests cover too little of what reviewers find for that to be a fair line.

## Relevant PRs

- #344
- #345
