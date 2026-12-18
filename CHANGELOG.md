# Changelog

## 0.5.0 — 2026-12-17

Evidence integrity. The hash algorithm is unchanged. Not published to PyPI.

### Breaking

- `WebhookReviewBackend` requires `secret=` or `LAYR_WEBHOOK_SECRET`. Unsigned callbacks are rejected. Pass `allow_insecure=True` only to restore the old unsigned behaviour; that logs a warning and records `callback_authenticated: false`.
- Signed callbacks must include `timestamp` in the JSON body (UTC ISO-8601 or unix seconds). The timestamp has to fall within `max_age_s` (default 300 seconds) and not more than 30 seconds in the future. Replaying the same signature is rejected.
- New evidence payloads include `chain_id`. A 0.4.1 hash of the same logical review will not match. Events already stored by 0.4.1 still verify. `verify_events` uses the stored payload.

### Migration

- Set a webhook secret before upgrading any process that constructs `WebhookReviewBackend` without one.
- Add `timestamp` to signed callback bodies. Put `reviewer_id`, `reviewer_id_source`, and `reviewer_verification` in that body when the reviewer was authenticated (for example a Slack user id with `reviewer_verification="slack_user"`).
- Pin `agent_id=` or `LAYR_AGENT_ID` if a downstream system stored the old random id. `chain_id` defaults to `"{agent_name}/{environment}"` either way.
- Set `chain_store=` or `LAYR_CHAIN_STORE` to a SQLite path so the hash tip and undelivered evidence survive a restart. Without it, the outbox is in memory and a crash can still drop events that were not exported.
- Read `agent.delivery_stats` (and optional `on_delivery_failure`) for queue drops and export failures. `evidence_fail_closed=False` is the opt-out that drops evidence after retries and writes a `chain_gap` record.

### Added

- Evidence and review events go to an outbox before export. A full 5,000-event queue or a failed export no longer discards them when `evidence_fail_closed=True` (the default). `flush()` and the background exporter retry the outbox. `delivery_stats` reports `enqueued`, `exported`, `dropped`, `export_failures`, `outbox_pending`, `gaps_recorded`, and `last_error`.
- `chain_store` persists the hash chain, the outbox, and queued reviews in SQLite (file mode `0600`). A new process with the same `chain_id` resumes the tip. A truncated or tampered store quarantines the broken tail and appends `action_type="chain_gap"` (`evidence_kind="gap"`) naming the expected tip, the found tip, and the lost count. `EvidenceVerification.gaps` counts those records. `verify_events` stays successful when the gap is honestly linked.
- `agent_id=` and `LAYR_AGENT_ID` pin the agent id. `chain_id=` and `LAYR_CHAIN_ID` override the default `"{agent_name}/{environment}"`.
- Reviewer identity fields on `require_review`, `human_review`, `override`, `escalate`, `ReviewResolution`, and webhook bodies: `reviewer_id`, `reviewer_id_source`, `reviewer_verification`. They are part of the hashed payload. An id without a verification method is stored as `unverified`.
- `on_timeout="queue"` keeps the review. `queued_reviews()` lists it and `resolve_queued_review()` appends the later decision. The original call still returns `timed_out`, so the action is not approved by the timeout.
- Switching event loops no longer discards the in-memory queue. Leftover events are exported on the new loop.
- Layr Cloud export failures are retried. Previously a failed POST was logged and treated as success unless `raise_on_export_error=True`.

### Changed

- `fail_silent=True` still drops ordinary `track()` events when the queue is full or export retries are exhausted, but the drop is logged at error and counted. `fail_silent=False` or `raise_on_export_error=True` still raises `ExportError`.
- `evidence_fail_closed=False` drops evidence after the same retries, counts the drop, and records a `chain_gap` with `gap_reason="export_exhausted"` and `dropped_hashes`. Gap records are not dropped.

## 0.4.1 — 2026-12-03

- Homepage and Documentation project links point at https://www.getlayr.co and https://www.getlayr.co/docs. Added a Changelog link to this file.
- The README states Python 3.8+, the same requirement as the package metadata, and links to the package on PyPI.

## 0.4.0 — 2026-11-18

- Added optional CrewAI and AutoGen extras. CrewAI step and task callbacks record events, and `require_review_tool` runs a tool only after approval. AutoGen 0.4+ message callbacks and the same review gate do the same. Prompt and tool output text is omitted unless `capture_content=True`.

## 0.3.0 — 2026-11-17

- Added an optional LangChain extra. `LayrCallbackHandler` and `LayrAsyncCallbackHandler` record tool and model calls. `require_review_tool` runs a tool only after a named person approves it. Prompt and response text is omitted unless `capture_content=True`.

## 0.2.0 — 2026-11-17

Changes since 0.1.1.

- Added `Agent.require_review` / `require_review_sync` to pause a decision until a named human approves, overrides, or escalates.
- Added in-memory callback and webhook review backends, plus explicit `human_review`, `override`, and `escalate` events.
- Added a hash-chained event log (`verify_events`, `EvidenceLog.verify`) for review events.
- Evidence events export through the existing OTLP, Datadog, Grafana, Layr Cloud, and local exporters. OTLP spans keep `layr.<field>` attributes and add `layr.meta.*` plus `layr.metadata_json`.
- Layr Cloud endpoint is configurable with `endpoint=` or `LAYR_ENDPOINT` (default `http://localhost:3000/api/events`). A base URL gets `/api/events` appended.
- Layr Cloud HTTP and connection failures log a warning and do not raise unless `raise_on_export_error=True`.
- When `LAYR_API_KEY` is set and no exporter is given, the SDK selects the Layr Cloud exporter and logs the active exporter once. `LAYR_MODE=local` still forces the local exporter.

## 0.1.0

- Rebuilt SDK as `layr-sdk` with typed observability schema.
- Added async batching, retry, local mode, anomaly detection.
- Added exporters (OTLP, Datadog, Grafana, Layr Cloud, Local).
- Added framework integrations (LangChain, CrewAI, AutoGen wrappers).
