# 0001. Jira moves tickets along a configured status path, per machine and per repository

- Date: 2026-12-15
- Status: accepted
- Applies to: release-cli, built-in `jira` connector

## Context
Releasing still meant dragging tickets by hand: a final has to deliver every ticket and release the Jira version
before a deploy platform accepts a production deploy, and workflows differ by issue type. One machine releases many
repositories, and only some of them use Jira.

## Decision
- `jira` stays a built-in connector, extended generically. Site, statuses and project keys are configuration on the
  user's machine, never values in this repository (examples use `ABC`, `DEMO` and the statuses `To Do`, `In Progress`,
  `In Review`, `In Test`, `Done`).
- Configuration has the two layers release-cli already has: machine (`release.toml`) and repository (`.release`).
  A repository with `project_key` makes Jira mandatory; without it, `jira` applies only when a commit key is a real
  ticket, and otherwise skips without asking or blocking.
- `status_path` is one ordered list. From a ticket's status, take among the transitions Jira offers the one whose
  target is furthest ahead in the list; repeat; never move backwards; leave a ticket already past the target alone.
  Without a list, `delivered_transition` stays the default.
- Final: `jira` runs before the deploy connector and asks its own yes/no question first (many finals never reach
  production). It walks every ticket to the last status, then releases the version. A failed ticket leaves the
  version unreleased and stops the chain.
- RC: with `rc_status`, tickets move up to it only after the deploy connector ended `SUCCESS`; on that run `jira` is
  run right after the deploy, without changing the saved order.

## Options considered
- A separate, private connector for one company's workflow: not reusable and would leak its values.
- Moving RC tickets before the deploy: tickets would claim "in test" for builds that never reached the test
  environment.

## Consequences
`connector add jira` asks for the site and email; `config set` accepts lists. Setup and settings are in
`docs/connectors.md` ("jira").

## Enforcement
- Invariants in `.claude/review.md`.
- `tests/test_jira_connector.py` (walk, RC after deploy, skip rules), `tests/test_commands.py` (order on an RC).
