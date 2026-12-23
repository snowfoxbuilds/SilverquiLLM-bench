Status: ACCEPTED
Date: 2026-12-22

# ADR-027: Review Items and Defect Lists Live in the Private Results Repo

## Context

The benchmark repository is public and holds every other benchmark's hidden grading data, Audited Tests included.
A review benchmark's answers are a short written list about implementations that never change, so a model trained on them would only need to recall them.

## Decision

The choice of Review Items and their Defect Lists live in the private Results Repo, beside the Workspace Archives the Review Items come from.
The code, the prompt and the Finding format stay in the public benchmark repository.

## Consequences

- **Positive**: The answers stay out of public text that later models may train on.
- **Negative**: The public repository's CI cannot check the Defect Lists, so the Results Repo needs its own check.
- **Negative**: Nobody without access to the Results Repo can run or verify the benchmark.

## Alternatives Considered

- **Keep them with the other benchmark data**: rejected because publishing the answers cannot be undone.
- **Publish them encrypted**: rejected because it adds key handling for no reader who needs it.
