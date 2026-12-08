# Notifications

Pernix does a lot on its own — it records how each turn ended, proposes changes to its own skills, dreams over its memory. Almost all of that needs nothing from you, so almost none of it should interrupt you. Every notification belongs to a **category**, and each category has one **tier** that decides how loudly it speaks.

| Tier | What you get | Used for |
|---|---|---|
| **Interrupt** | A number on the bell, a live desktop notification, and a Web Push / webhook to your phone | The agent needs you, or you must be told: a question, a failed job, a turn that stopped and needs a reply, a goal that ran out of budget, money (the fallback model carrying the load) |
| **Bell** | A quiet item in the bell panel and a small dot on the bell — never a number, never a push | Worth a look, not worth a buzz: an embeddings outage, an MCP server that stopped answering, a skill too full to take a proposed change |
| **Log** | A line in the **Activity** tab — never a badge | Receipts for self-maintenance that already has its own tab: skill auto-applies and rollbacks, dream corrections, space suggestions |
| **Drop** | Nothing recorded | Reserved for overrides, and for worker sessions (see below) |

Questions from the agent (`ask_user`) are separate from this: they live in the question panel, always count toward the badge and always push.

## Where to look

Open the bell. It has two tabs:

- **Needs you** — open questions and open interrupt items first, then the quiet bell items. *Dismiss* removes one; *Clear* removes them all.
- **Activity** — everything, newest first, grouped by day, with filter chips per area. A line that repeated shows `×N`. A line with a link opens the session or the tab it is about. The header says how many lines are new since your last visit — that is the daily summary; there is no digest push.

**Dismiss never deletes.** A dismissed item leaves *Needs you* and stays in *Activity* until the retention window ends (`notification_retention_days`, default 30). Open interrupt items are never pruned.

Some items close themselves when their cause goes away — the embeddings outage when the server answers again, an MCP alert when the connection is back. They leave the bell and stay in *Activity* marked resolved.

**One rollup instead of many.** Skill proposals that wait for *your* decision (the ones auto-apply's checks refused, or every pending one when auto-apply is off) are summed into a single item — "N skill proposals wait for your decision" — that opens the Skills tab and clears at zero.

## Sessions that are not your conversation

- **Worker sessions** raise no timeout or stream-error alert at all: a worker reports to the session that spawned it.
- **Cron sessions** fall one step: a stopped turn or a timeout in a scheduled job is a bell item, because a failed *job* already interrupts (`jobs.failed`).
- **`notify_user`** from the agent is quiet while you are in the session. From a cron or background session — or when the agent marks it `high` — it interrupts, at most three times per session per hour; further ones that hour are delivered quietly.

## Changing it

Settings → Integrations → **Notification tiers** has one choice per **area** (Default, Interrupt, Bell, Log only, Off). The default needs no tuning; override an area only if you disagree with it. In `settings.json`:

```json
{ "notify_tier_overrides": { "dream": "bell", "system.mcp_down": "interrupt" } }
```

A key is an area (`dream`) or a full category (`jobs.test_failed`); the category wins when both are set. A key for a retired area (`adaptive`, removed with the adaptive layer in 3.2, and `canary`, removed with the canary suite) is dropped silently when settings are saved. `notify_tiers_enabled: false` is the kill switch: every notice goes back to a bell row with its old urgency and its old channels — no restart needed. `push_urgency_floor` still applies on top of the tiers (set it to `urgent` to silence the phone entirely; questions keep pushing).

## Phone push

Web Push needs a real VAPID contact. Set `vapid_subject` to a `mailto:` address you own or to `https://…` — **not** the default `mailto:admin@localhost`: Apple's push service rejects placeholder subjects, and Pernix logs a warning at start-up when it sees one. A subscription is deleted only when the push service says it is gone (HTTP 404/410). A 401 or 403 means *our* credentials were refused, so the subscription is kept, the status code and reason are logged, and after three refusals in a row one bell item ("Push rejected by …") tells you. `GET /api/health` shows the running counters (`push.push_sent_ok`, `push_rejected`, `push_gone`, `push_failed`).

## Every category

Generated from `core/notices.py`. *Session types* lists where a category's tier differs from its default.

| Category | Tier | Session types / notes |
|---|---|---|
| `agent.notify_user` | bell | |
| `agent.notify_user_urgent` | interrupt | |
| `external.message` | bell | `POST /api/notify` with normal urgency |
| `external.message_urgent` | interrupt | `POST /api/notify` with `high`/`urgent` |
| `sessions.timeout` | interrupt | cron → bell, snooze → log, worker → drop |
| `sessions.goal_budget` | interrupt | cron → bell |
| `sessions.stream_error` | interrupt | snooze → log, worker → drop |
| `sessions.long_active`, `sessions.long_active_stale` | bell | a session busy for more than 24 hours: still working (something moved in the last 2 hours), or stale (nothing did). One open row per session, announced once per level, closed when the session comes to rest |
| `sessions.long_active_days` | interrupt | the same session once it has been busy for 3 days or more, working or stale. Nothing is cancelled for you |
| `jobs.failed` | interrupt | |
| `jobs.uncertain_after_restart` | bell | |
| `jobs.test_passed` / `jobs.test_failed` | log / bell | the Jobs tab already shows a test's result |
| `review.pending` | bell | one coalesced row counting the skill proposals only you can decide; opens the Skills tab, resolves at zero |
| `skills.rolled_back`, `skills.proposals_auto_applied` | log | |
| `skills.saturated` | bell | Once per blocked proposal, one open row per skill. The skill is at its size cap, so its proposals cannot auto-apply. |
| `dream.corrections_applied`, `dream.queue_stalled`, `dream.promotion_stalled` | log | corrections: once a day, lists archived memory entries and how to restore them |
| `dream.secrets_found` | bell | once a day at most; credential-shaped text in workspace files or chat history, by path or session id only |
| `spaces.suggested` | log | the suggestion row in the sidebar is the surface |
| `system.fallback_burn` | interrupt | the fallback model is carrying the load |
| `system.embeddings_down`, `system.mcp_down` | bell | coalesce; resolve when the service is back |
| `system.embeddings_switched`, `system.embeddings_recovered` | log | |
| `system.tavily_key`, `system.tavily_limit`, `system.memory_oversized`, `system.push_rejected` | bell | |

A failing check that runs out of retries is not a notification: it arrives as the SSE event `check.exhausted` or `check.circuit_breaker` and shows in the conversation. Their names before 3.5.2, `reflect.exhausted` and `reflect.circuit_breaker`, are still accepted until 3.5.3; no tier override was ever keyed by them.

## For contributors

Never call `db.add_notification` — call `core.notices.notify(category, title, body, …)` and, when the cause goes away, `core.notices.resolve(category, subject)`. A new kind of notification is a new entry in `CATEGORIES` with one tier; a test fails if a call site names an unregistered category or writes to the table directly. `notify()` never raises and never calls a model, and only the interrupt tier reaches the event bus, so a notice can never cause another notice.
