# Documentation Index

## Current

- `development.md`: development, isolated acceptance scenarios, test suites, failure evidence, release source checks and feature entry points.
- `small-group-launch.md`: measured server snapshot, local capacity probe, first-cohort guidance and maintenance tradeoffs.
- `../CHANGELOG.md`: user-visible changes; unreleased work is not a deployment record.

- `../README.md`: project entry point and local quick start.
- `module-contracts.md`: current module boundaries, data contracts, and business invariants.
- `architecture.md`: runtime architecture, data boundaries, refresh flows, and release layout.
- `operations.md`: production deployment, rollback, services, health, TLS, and incident commands.
- `github-deploy.md`: GitHub Actions deployment, restricted deploy user, environment secrets, rollback workflow, and the backup-policy tradeoff.
- `backup-and-restore.md`: encrypted backups, key ownership, recovery drills, corruption handling, and production restoration.
- `zhihuishu-reusable-web-patterns.md`: reusable browser-worker/login-window design.
- `../design.md`: UI style guide, Figma-to-CSS token map, component rules, and responsive layout constraints.
- `../deploy/zhihuishu-login-tunnel.md`: concrete 智慧树 and Tongji browser-login production runbook.
- `../AGENTS.md`: coding-agent rules and current implementation contracts.
- `super-agent/`: planning baseline for the Super-Agent transformation (roadmap, MCP v2 plan and redo spec, meeting notes); merged from the former `super  agent` workspace on 2026-12-11, server connection details sanitized out.

## Historical

`archive/reviews/` keeps review records whose branches were superseded by later integration commits; `superpowers/plans/` and `superpowers/specs/` preserve dated design and implementation context. They are not task trackers or current runbooks. Unchecked boxes record the drafting state, not the current completion state. Each plan with superseded operational assumptions has a status note at the top.

External-platform subtasks are implemented for all six platforms; historical plans do not describe current completion status. See `architecture.md` and `external_subtasks.py`.

When behavior changes, update the current document that owns the contract and add or update matching tests. Keep historical records unchanged except for a short status boundary when they could mislead an operator.
