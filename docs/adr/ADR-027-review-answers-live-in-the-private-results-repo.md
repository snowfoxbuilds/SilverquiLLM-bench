Status: ACCEPTED
Date: 2026-12-22

# ADR-027: Review Items and Defect Lists Live in the Private Results Repo

## Context

The benchmark repository is public and holds every other benchmark's hidden grading data, Audited Tests included.
A review benchmark's answers are a short written list about implementations that never change, and that list keeps changing as Findings are adjudicated.

## Decision

The choice of Review Items and their Defect Lists live in the private Results Repo, beside the Workspace Archives the Review Items come from.
They live there because that is where they are worked on, not to keep them secret: publishing answers is acceptable, since the benchmark rotates every few months and candidates have no internet access (amended 2026-12-24, #350).
The code, the prompt and the Finding format stay in the public benchmark repository.

## Consequences

- **Positive**: A Defect List changes together with the runs and evidence it rests on, in one repository.
- **Negative**: The public repository's CI cannot check the Defect Lists, so the Results Repo needs its own check.
- **Negative**: Nobody without access to the Results Repo can run or verify the benchmark.

## Alternatives Considered

- **Keep them with the other benchmark data**: rejected because the runs and evidence that the lists are made from are in the Results Repo (amended 2026-12-24, #350).
- **Publish them encrypted**: rejected because it adds key handling for no reader who needs it.

## Amendments

- **2026-12-24** (#350): Publishing answers is acceptable. The lists were kept private so that later models could not train on them, but the benchmark rotates before that matters and candidates cannot look anything up.

## Relevant PRs

- #350
