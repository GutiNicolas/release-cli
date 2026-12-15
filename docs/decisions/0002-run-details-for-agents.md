# 0002. A saved run can be read as JSON, and connectors get a folder for their logs

- Date: 2026-12-15
- Status: accepted
- Applies to: release-cli and every connector (protocol 1)

## Context
After a failed build or deploy, an agent reading later needs the failed stage and the log from release-cli alone,
not from a terminal that scrolled away.

## Decision
- `release connectors status <tag> --json` prints the saved run as one JSON object (exit 0 with no saved run).
- A real `run` passes the optional request field `run_dir`: a folder per repository and tag, mode 0700, where a
  connector writes full logs with mode 0600 and puts only the file path and a short tail in `result`. It is `null`
  in `questions` and under `--dry-run`. `release undo` deletes it with the saved run.
- Protocol 1 stays compatible: every new request field is optional and a connector must work without it.

## Consequences
The contract is documented in `docs/connectors.md` ("Resume", "Writing a connector").

## Enforcement
- Invariants in `.claude/review.md`.
- `tests/test_history.py`, `tests/test_connectors_contract.py`.
