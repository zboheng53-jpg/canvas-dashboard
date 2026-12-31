# Architecture

本页描述当前运行架构。模块行为见[模块约定](module-contracts.md)，开发方向见[启枢产品定位与范围](product-direction.md)。课程信息共建尚未启用，账户之间仍然隔离。

Canvas Dashboard is a single-process Flask/Waitress application for a small group of independent users. It aggregates work from Canvas, 好课, 智学盟, 智慧树, 课堂派, 同济 OJ, and personal todos. It does not share tasks between accounts. Production uses nginx for TLS and reverse proxying, while a separate systemd worker refreshes 智慧树 data.

## Runtime Topology

```text
Browser / Apple Calendar / AI Agent (MCP / HTTP Tool API)
        |
        v
nginx :80/:443
        |
        +--> Gunicorn (1 worker x 16 gthreads) / Waitress 127.0.0.1:5000
        |      +--> account/session, /api/bootstrap (ETag/304) and platform APIs
        |      +--> authoritative account and application data in local JSON
        |      +--> bounded HTTP refresh queue and separate interactive operations
        |      +--> private token-authenticated ICS feed
        |      +--> Bearer token-authenticated /mcp & /api/agent/v2/tools/<name>
        |
        +--> token-gated noVNC login containers
               +--> persistent per-user 智慧树 profile
               +--> ephemeral per-user Tongji profile

zhihuishu-worker.service
        +--> API fast path + pooled/child Chromium fallback for 智慧树
```

The 智慧树 todo request path reads caches; interactive authentication explicitly starts a short-lived browser. Platform caches let the dashboard keep serving local data when an upstream service is slow or unavailable.

The SQLite migration and backup tools and the opt-in `canvas-sync-worker.service` sit outside the normal Web, calendar, and Agent request paths. The service is gated by `CANVAS_SYNC_WORKER_ENABLED`. JSON is the sole authoritative application store.

## Main Components

| Component | Responsibility |
| --- | --- |
| `app.py` | Application composition, global session/CSRF/rate-limit boundary, account/platform routes, health check, and ICS HTTP export |
| `routes/planning.py`, `routes/agent_v2.py`, `routes/bootstrap.py` | Blueprints for browser planning APIs, Agent v2 MCP/HTTP APIs, and the `/api/bootstrap` first-screen aggregator |
| `services/workspace.py`, `services/academic.py` | Shared workspace operations/projections and academic context |
| `time_semantics.py`, `task_state.py` | Single `Asia/Shanghai` time/week engine and 4-dimensional binary-completion task state resolver |
| `web_common.py`, `login_capacity.py` | Shared HTTP validation/auth helpers and the process-wide interactive browser startup budget |
| `auth.py`, `user_paths.py` | Site accounts, password hashes, persistent session key, mtime-cached identity lookup, and per-user paths |
| `storage.py` | Locked JSON reads and atomic updates with fail-closed corruption handling |
| `platforms/` | Shared platform item and cache retention rules plus adapters for the optional worker |
| `db.py`, `credential_vault.py`, `sync_worker.py` | SQLite migration and backup support, credential vault, and opt-in queue consumer |
| `agent_auth.py`, `agent_ledger.py` | Agent v2 Bearer token lifecycle (SHA-256 hashed, 3 permission tiers, multi-connection coexistence) and decoupled event ledger (`agent_changes.json` + `agent_snapshots.json`) |
| `canvas_auth.py` | Canvas iCalendar validation, fetch, parse, cache, and item state |
| `haoke_client.py` | Encrypted credentials, cache-first assignment fetch, and guarded background refresh |
| `zhixuemeng_client.py` | Token login, course selection, assignment fetch, cache, and logout cleanup |
| `ketangpai_client.py` | SMS/password login, encrypted token storage, course discovery, assignment/test fetch, cache, and state management |
| `zhihuishu_worker.py` | User discovery, per-user timeout isolation, refresh scheduling, and status updates |
| `zhihuishu_browser.py` | Playwright session checks, keepalive, and assignment extraction |
| `zhihuishu_login_sessions.py` | Short tokenized Docker/noVNC login windows backed by persistent per-user profiles |
| `tongji_login_sessions.py` | Short tokenized Docker/noVNC enhanced-auth windows with ephemeral per-user profiles |
| `apple_calendar.py` | Hashed subscription-token lifecycle and RFC 5545 serialization |
| `tongji_timetable.py`, `schedule_store.py` | Authenticated CDP timetable parsing plus per-user course and schedule-item storage |
| `project_store.py` | Per-user long-term tracks, legacy project migration and references, step ordering, and materials |
| `recurring_todo_store.py` | Atomic per-user native recurring todo series, range expansion, and occurrence state (skip/complete) |
| `frontend/templates/index.html` | Dashboard shell, view includes, and explicit script loading order |
| `frontend/templates/dashboard/*.html`, `frontend/assets/css/dashboard-shell.css` | Separate overview, projects, schedule, connections, calendar, Agent, settings and guide views; shared sidebar and right rail |
| `frontend/assets/js/core/`, `features/`, `projects.js`, `bootstrap.js` | Shell/context utilities, domain interactions, and startup; classic scripts retain shared globals during this incremental split |
| `frontend/assets/js/features/agent.js` | Agent management frontend module (token generation, revocation, MCP configuration preview, and clipboard copying) |
| `platform_state.py`, `platform_sync.py` | Per-item local overlay state (hidden/completed/overrides) and non-sensitive connection/sync metadata; kept separate on purpose |
| `http_sync.py`, `remote_operations.py` | Shared bounded executor for cache refreshes and the 202 task table used by slow login/refresh operations |
| `action_contract.py`, `workspace_agenda.py` | Shared action validation/idempotency and the date-range agenda projection over all action sources |
| `static_assets.py`, `runtime_metrics.py`, `system_monitor.py` | Content-hashed asset build, bounded latency samples, and host resource counters |
| `dashboard_preferences.py`, `maintenance.py`, `capacity_guard.py` | Per-user dashboard preferences, the cross-process maintenance lock, and the registration admission guard |

## Accounts And Data Isolation

Site accounts are separate from third-party platform accounts. `data/users.json` stores password hashes plus an immutable `account_id`, status, last-login timestamp, and session version. Usernames remain reusable, but sessions and deletion records bind to `account_id`; a new account with the same username never inherits old data. Each site account owns `data/users/<username>/`, including platform configuration, item state, caches, custom todos, Apple Calendar token hash, and its 智慧树 browser profile.

The non-backup `.account_deletion_ledger.json` contains only deleted account IDs and minimal audit metadata. It is reapplied during restore to remove an old account instance while preserving a later same-name account with a different ID. A daily timer conservatively removes only accounts idle for 90 days whose user directory has no entries at all.

The first registered account may claim eligible legacy top-level runtime files. Never create a throwaway first production account when legacy data may still exist.

### Account Lifecycle

Production sessions bind the username to both `account_id` and `session_version`; username-only session cookies are rejected. Permanent cookies use a 30-day sliding lifetime, but Flask does not refresh them on every request. Only login/register, a full homepage visit, and the CSRF-protected `/api/session/activity` endpoint can renew `last_active_at`; browser visibility/focus calls are throttled by both client and server to 12 hours. Suspending an account, resetting its password, permanently deleting it, or the password-confirmed “退出其他设备” operation invalidates old browser sessions through `session_version`; the revoking browser updates its own version and remains signed in.

Permanent deletion is a self-service operation in **偏好设置**. It requires the current password plus the exact confirmation text `永久删除`, records the immutable ID in the deletion ledger, stops short-lived platform login sessions, removes the account record and `data/users/<username>/`, and clears the current browser session. The ledger deliberately stays outside routine backups so restoring an older archive cannot revive a later-deleted account.

Global secrets and shared settings live under `data/`:

- `.flask_secret_key` signs sessions; replacing it logs everyone out.
- `.encryption_key` decrypts stored platform credentials; it must be restored with `config.json`.
- `term_config.json` provides the local term fallback.

See `docs/module-contracts.md` for the current file contract and `docs/backup-and-restore.md` for protection and recovery.

## JSON Safety And Concurrency

`storage.py` normalizes lock keys to absolute paths and uses a per-path re-entrant lock. Writes go to a temporary file, are flushed with `fsync`, and then atomically replace the destination. Custom-todo read/modify/write operations use `locked_json_update()` so Waitress threads do not lose updates.

Malformed or non-UTF-8 JSON is fail-closed:

1. The original remains untouched.
2. A sibling `.corrupt-<timestamp>` forensic copy is preserved.
3. `JsonFileCorruptionError` stops the operation.
4. Flask returns HTTP 503 for API requests instead of writing an empty default.

These locks and the operation, IAM, sync, and bootstrap registries are process-local. Production Gunicorn runs one Web worker (`CANVAS_DASHBOARD_WEB_WORKERS=1`, `--threads 16`). One Web process admits at most `CANVAS_DASHBOARD_LOGIN_MAX_SESSIONS` (default 3) total Tongji/智慧树 windows. Concurrent starts return 429. Existing containers count until stopped and cleaned up.

## Refresh Paths

- Canvas reads its cache and submits refreshes to the shared bounded HTTP executor. Only configured trusted HTTPS hosts on port 443 are accepted, with redirects disabled; the default host is `canvas.tongji.edu.cn`.
- 好课 serves its cache and submits refreshes to the shared bounded HTTP executor, including the first load. Refreshes are deduplicated per account/platform/task.
- 智学盟 caches assignments for 30 minutes; disconnect removes credentials while retaining cache and local state.
- 智慧树 runs outside Flask. Every all-user round rediscovers account directories. Each user runs in a child process with a 180-second default timeout, so one stuck account does not block later users. Per-user `last_success_at` values are summarized by `/healthz`.

## Unified Todo Semantics

`platform_sync_status.json` is a per-user, non-secret durable status record for all six platforms. It records connection/data state, timezone-aware attempts and successes, failures, a safe error summary, and `calendar_eligible`; it never contains credentials, URLs, cookies, or tokens. Existing accounts are inferred lazily and retain calendar export until an explicit disconnect. Disconnect deletes only the platform credential/login state and keeps its trusted cache plus local item state; it sets `calendar_eligible=false`. Reconnecting remains ineligible until a fresh successful sync. Clearing platform data deletes the named platform's credential, cache and state only, and still fails closed if any JSON targeted for removal is corrupt.

Imported platform items retain their upstream fields in each platform cache. Per-user platform state is stored separately and survives a refresh: users may hide, highlight, delete, complete, or uncomplete an imported item without mutating upstream data. A completed imported item is returned as `done: true`; a later cache refresh does not clear that local completion state.

The optional local title and deadline overlay uses `POST /api/platform/<platform>/override` for Canvas, 好课, 智学盟, and 智慧树. The response keeps the upstream values in `platform_title` and `platform_due_ts`; `DELETE` on the same route removes the overlay and restores the upstream display values. Only a non-empty title of at most 240 characters and a valid ISO deadline are accepted.

Completed items stay in the collapsible **已完成** section and are cleaned up according to `completed_retention_days` (default 7 days; ordinary custom todos are deleted while track steps, recurring items, and platform items are archived from the home list). Ignored platform items live in a separate **已忽略** section. The dashboard groups items as overdue, today, next 3 days, later, undated, completed, ignored, and deferred (`snoozed`/`someday`). See `module-contracts.md` for the shared deadline, retention, and recurring-todo rules.

## Custom Todos And Calendar

Custom todos store labels and subtasks in `custom_todos.json`. A subtask has `id`, `text`, `done`, and optional `due_date`; completing all subtasks does not complete the parent.

The private Apple Calendar feed includes:

- unfinished, visible, dated cached platform items;
- unfinished custom parent todos with `due_date`;
- unfinished custom subtasks with their own `due_date`, even when the parent has no date.

Completed parents suppress all their subtasks. Completed or undated subtasks are not exported. Only the SHA-256 hash of a subscription token is persisted, and nginx disables access logging for `/calendar/`.

All six imported platforms support local subtasks via `external_subtasks.py` and `/api/external-subtasks`. Records use stable `source:item_id` keys and never modify upstream caches. Dates in platform todo responses use Shanghai time and a full `YYYY-MM-DD` date, with time included when present; legacy cached display strings are normalized during projection.

## AI Agent Integration

The dashboard serves versioned tools over `/mcp` (Streamable HTTP) and `/api/agent/v2/tools/<name>`. They share the same per-account preferences, decoupled change ledger (`agent_changes.json` + `agent_snapshots.json`), canonical `entity_id`s, and three-tier permission checks (`read` / `academic_collaborate` / `full_collaborate`).

Agent tokens are stored as SHA-256 hashes. Multiple named v2 connections coexist independently without revoking each other; each can be revoked on its own. Legacy `/api/agent/v1/*`, `agent_mcp.py`, and downloadable Skill bundles have been removed.

## Dashboard Schedule And Tracks

The central column holds the unified todo list (with source/custom-tag single-row filtering and `item_type` filtering). The independent right-rail modules read per-user data through:

- `/api/tracks/overview` (with `/api/projects/*` compatibility routes) for lightweight long-term tracks backed by `projects.json` v4 metadata and `custom_todos.json` steps;
- `/api/schedule` and `/api/schedule/today` for courses, recurring items, and independent one-off/weekly time blocks (legacy `POST /api/schedule/refresh` returns 410).

`project_store.py` writes `projects.json`; `schedule_store.py` writes `course_schedule.json` and `schedule_items.json`. Frontend academic-week calculations use pure `Asia/Shanghai` calendar-day math (`time_semantics.py` / `schedule.js`) so every Monday-through-Sunday row maps to the same week regardless of host or browser timezone.

The two right-rail components keep separate DOM, state, rendering functions, and manager views. At desktop width they share the fixed-height rail; narrower layouts move the rail below the central todo column, and mobile stacks the project and schedule cards vertically.

## Production Releases

Production state is split deliberately:

```text
/home/ubuntu/canvas-dashboard/
├── current -> releases/<release-name>
├── releases/             immutable application releases
├── data/                 persistent runtime data
├── .venv/                legacy environment retained only for older rollback targets
├── backups/              encrypted server-side backup copies
└── incoming/             temporary upload area
```

Each release links to shared `data/`, creates its own `.venv/`, and records installed versions in `dependencies.txt`. Activation atomically switches `current`, installs systemd/nginx configuration, restarts services, and runs local plus HTTPS health checks. A failed activation restores the previous release automatically. After a successful activation, the installer keeps the newest five releases and always protects the active and recorded rollback targets.

Operational commands and rollback procedure are in `docs/operations.md`.

Project and task deletion is permanent within the same locked project store, with no recycle bin. The historical `materials` / `material_entries` fields are read-only compatibility data: they are preserved for restored projects but no longer written or shown by the UI. Agenda and calendar projections display saved personal time blocks independently of project status. Existing occurrence exceptions and schedule history are retained.
