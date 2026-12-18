# Layr

**Observability for AI agents.** Instrument your agents in a few lines of code and get full visibility into every action, decision, and resource they consume — works with the observability stack you already have.

## Requirements

- Python 3.8+

## Installation

[![PyPI version](https://img.shields.io/pypi/v/layr-sdk)](https://pypi.org/project/layr-sdk/)

Install the package from [PyPI](https://pypi.org/project/layr-sdk/) (the distribution name is `layr-sdk`; you import the `layr` module in code):

```bash
pip install layr-sdk
```

## Quickstart

Create an API key from your [Layr account](https://www.getlayr.co), then:

```python
import asyncio

from layr import Agent


async def main() -> None:
    agent = Agent(api_key="your-key", agent_name="support-agent")
    await agent.track(
        action="send_email",
        target="user@example.com",
        reasoning="Customer requested order update",
        input_tokens=450,
        output_tokens=210,
        latency_ms=1200,
    )
    await agent.aclose()


asyncio.run(main())
```

`track` is async. `agent_name` is optional and defaults to `"agent"`.

That constructor uses the OpenTelemetry exporter (`otlp`). To send events to Layr Cloud, set `LAYR_API_KEY` and do not set an exporter, or pass `exporter="layr"`.

## Exporters

| Setting | Argument | Environment variable |
| --- | --- | --- |
| Exporter | `exporter="otlp"`, `"layr"`, `"datadog"`, `"grafana"`, or `"local"` | `LAYR_EXPORTER` |
| API key | `api_key=` | `LAYR_API_KEY` |
| Layr Cloud URL | `endpoint=` | `LAYR_ENDPOINT` |
| Mode | `mode="production"` or `"local"` | `LAYR_MODE` |
| Raise on export failure | `raise_on_export_error=True` | — |

`endpoint` wins over `LAYR_ENDPOINT`, which wins over the default `http://localhost:3000/api/events`. A base URL such as `https://app.getlayr.co` is accepted; `/api/events` is appended when it is missing.

```python
agent = Agent(
    api_key="your-key",
    exporter="layr",
    endpoint="https://app.getlayr.co",
)
```

```bash
export LAYR_API_KEY="your-key"
export LAYR_ENDPOINT="https://app.getlayr.co"
```

```python
agent = Agent()  # Layr Cloud, because LAYR_API_KEY is set and no exporter was given
```

If `LAYR_API_KEY` is set and neither `exporter` nor `LAYR_EXPORTER` is set, the SDK selects Layr Cloud and logs that choice once. Passing `api_key=` in code without `LAYR_API_KEY` keeps the OpenTelemetry default. The SDK also logs the active exporter once when `LAYR_API_KEY` is present.

`LAYR_MODE=local` (or `mode="local"`) always uses the local stdout exporter. That overrides `exporter="layr"`.

A non-2xx response or a connection error logs a warning with the status, a short reason, and the endpoint. The API key is not logged. The host agent keeps running. The batch is retried up to five times. Pass `raise_on_export_error=True` to raise `ExportError` instead of keeping the batch for another attempt.

Ordinary `track()` events still use an in-memory queue of 5,000. With `fail_silent=True` (the default), a full queue or an exhausted retry drops those events, logs an error, and counts them on `agent.delivery_stats`. Evidence events are not dropped on that path. See [Evidence integrity](#evidence-integrity).

## See it in action

![Layr local output](docs/layr-output.png)

## Human checkpoint

`require_review` pauses a decision until a named person approves, overrides, or escalates it. The request and the outcome are normal `LayrEvent`s, so they export through OTLP, Datadog, Grafana, Layr Cloud, and local mode. Each review event is also appended to a hash chain.

Outcomes are `approved`, `overridden`, `escalated`, and `timed_out`. `on_timeout` is `escalate` (emit a timeout, then an escalation), `deny`, or `queue`. `enforcement="shadow"` records the request and returns without waiting.

`on_timeout="queue"` does not approve the action. It records `review_timed_out` with `queued: true` and keeps the review. `agent.queued_reviews()` lists those items. `await agent.resolve_queued_review(review_id, resolution)` appends the later human decision to the same hash chain. With `chain_store` set, the queue is still there after a process restart.

```python
import asyncio

from layr import Agent, CallbackReviewBackend, ReviewResolution, verify_events


async def main() -> None:
    def decide(request):
        return ReviewResolution(
            outcome="approved",
            reviewer=request.reviewer,
            reason="Score within policy band",
        )

    agent = Agent(
        api_key="your-key",
        agent_name="credit-decision-agent",
        exporter="local",
        mode="local",
        review_backend=CallbackReviewBackend(decide),
    )
    decision = await agent.require_review(
        decision_id="loan_88421",
        action="approve_loan",
        summary={"amount": 12000, "score": 0.71, "model": "gpt-4o"},
        reviewer="ava.chen@acme.com",
        timeout_s=3600,
        on_timeout="escalate",
    )
    if decision.outcome == "approved":
        await agent.track(action="approve_loan", target="loan_88421", success=True)

    check = verify_events(decision.events, expected_tip=agent.evidence_log.tip)
    if not check.ok:
        raise RuntimeError(check.reason)
    await agent.aclose()


asyncio.run(main())
```

From synchronous code, use `require_review_sync` (it cannot be called from a running event loop):

```python
from layr import Agent, CallbackReviewBackend, ReviewResolution

agent = Agent(
    api_key="your-key",
    exporter="local",
    mode="local",
    review_backend=CallbackReviewBackend(
        lambda request: ReviewResolution(
            outcome="overridden",
            reviewer=request.reviewer,
            reason="Adverse media hit — manual deny",
            to_action="deny_loan",
        )
    ),
)
decision = agent.require_review_sync(
    decision_id="loan_88421",
    action="approve_loan",
    reviewer="ava.chen@acme.com",
    on_timeout="deny",
)
```

To wait for a person outside the process, leave the callback empty and call `resolve` from another thread, or use `WebhookReviewBackend`. That backend POSTs the review to `url` (or calls your own `deliver` hook) and blocks until `handle_callback` receives the signed body. The signature header is `X-Layr-Signature: sha256=<hex>` over the raw body. Override and escalation require a non-empty reason.

**Migration (0.5.0).** `secret` is required. Pass `secret=` or set `LAYR_WEBHOOK_SECRET`. A callback is rejected unless the signature matches, the JSON body includes `timestamp` (UTC ISO-8601 or unix seconds) inside the signed bytes, and that signature has not already been used. Timestamps older than `max_age_s` (default 300) or more than 30 seconds in the future are rejected. `allow_insecure=True` is the only way to accept an unsigned body, and it logs a warning. Decisions accepted that way record `callback_authenticated: false` in the hash.

```python
from layr import Agent, WebhookReviewBackend

backend = WebhookReviewBackend(url="https://reviews.example.com/layr", secret="whsec")
agent = Agent(api_key="your-key", exporter="otlp", review_backend=backend)

# The signed JSON body must include timestamp, for example:
# {"review_id": "...", "outcome": "approved", "reviewer": "Ava Chen",
#  "reason": "ok", "timestamp": "2026-12-17T14:02:11.123456+00:00",
#  "reviewer_id": "U123", "reviewer_id_source": "slack",
#  "reviewer_verification": "slack_user"}
# backend.handle_callback(raw_body, request.headers["X-Layr-Signature"])
```

A reviewer can be bound to an authenticated id. Pass `reviewer_id`, `reviewer_id_source` (for example `slack` or `app`), and `reviewer_verification` (for example `slack_user` or `app_session`) on `require_review`, `human_review`, `override`, `escalate`, or `ReviewResolution`. Those fields are part of the hashed payload. An id with no verification method is stored as `reviewer_verification: "unverified"`. A signed webhook records `callback_authenticated: true`. The SDK does not call Slack or your identity provider; it records the verification method the caller supplies.

Explicit decisions that did not go through the checkpoint use the same chain:

```python
await agent.human_review(
    decision_id="loan_88421",
    reviewer="ava.chen@acme.com",
    outcome="approved",
    reason="Score within policy band",
)
await agent.override(
    decision_id="loan_88421",
    reviewer="ava.chen@acme.com",
    from_action="approve_loan",
    to_action="deny_loan",
    reason="Adverse media hit — manual deny",
)
await agent.escalate(
    decision_id="loan_88421",
    from_reviewer="ava.chen@acme.com",
    to_reviewer="cro@acme.com",
    reason="Edge case — policy silent",
)
```

### Evidence hash

```text
evidence_hash = sha256(prev_hash + canonical_json(payload) + timestamp)
```

`canonical_json` is UTF-8 JSON with sorted keys and no extra whitespace. The first record's `prev_hash` is 64 zeroes (`layr.GENESIS_HASH`). `timestamp` is the event's UTC timestamp. `verify_events` rebuilds the chain from exported events, including a JSON round trip. Pass `expected_tip=agent.evidence_log.tip` (or a tip you stored earlier) to detect a rewritten chain.

The hash algorithm is unchanged. New evidence payloads include `chain_id`, so a hash computed by 0.4.1 for the same logical review will not match a 0.5.0 event. Events already stored by 0.4.1 still verify.

### Evidence integrity

`agent_id` is still a new random id on each `Agent()` unless you pass `agent_id=` or set `LAYR_AGENT_ID`. `chain_id` defaults to `"{agent_name}/{environment}"`. Override it with `chain_id=` or `LAYR_CHAIN_ID`. It is written into every evidence payload and, when set, onto the event as `chain_id`.

The hash chain itself stays in memory until you set `chain_store` (or `LAYR_CHAIN_STORE`) to a SQLite path. The file is created mode `0600`. The next `Agent` with the same `chain_id` and path continues from the stored tip, including evidence that was accepted but not yet exported. If the file was truncated or a record no longer matches its hash, the SDK quarantines the broken tail and appends a `chain_gap` record (`evidence_kind="gap"`) that names the expected tip, the found tip, and how many records were lost. `verify_events` still succeeds: the gap is part of the chain, and `EvidenceVerification.gaps` counts those records.

Evidence events (reviews, retention changes, and gap markers) are written to an outbox before export. A full in-memory queue or a failed export leaves them there and records the error on `agent.delivery_stats` (`outbox_pending`, `export_failures`, `last_error`). `on_delivery_failure` is called with the same message. They are retried on `flush()`, `aclose()`, and the background exporter. This is the default (`evidence_fail_closed=True`).

`evidence_fail_closed=False` is the explicit opt-out. After the export retries are exhausted, those evidence events are dropped, `delivery_stats.dropped` increases, and a `chain_gap` record lists their hashes under `gap_reason="export_exhausted"`. Gap markers themselves are never dropped.

`fail_silent` still applies only to ordinary `track()` events. Drops are logged at error and counted. `fail_silent=False` raises `ExportError` when the queue is full or a non-evidence export is given up. `raise_on_export_error=True` also raises when an evidence batch cannot be exported, after the events have been kept in the outbox.

Without `chain_store`, the outbox is in memory. A crash can still lose events that had not been exported. Set `chain_store` when a restart must not lose them.

### Review event fields

A review event keeps the usual `LayrEvent` fields. The hashed metadata also includes `evidence_kind`, `decision_id`, `outcome`, `reviewer`, `reason`, `automatic`, `chain_id`, `prev_hash`, `evidence_hash`, and `decided_at`. When a reviewer id is supplied it also includes `reviewer_id`, `reviewer_id_source`, and `reviewer_verification`. Webhook decisions include `callback_authenticated`. Checkpoint events add `action`, `review_id`, `enforcement`, `on_timeout`, `timeout_s`, `escalate_to`, `requested_at`, and `review_latency_ms` where they apply. An override or escalation can include `from_action`, `to_action`, `from_reviewer`, and `to_reviewer`. A timeout escalation sets `automatic` to true. A queued timeout sets `queued` to true. A later resolution sets `resolved_after_timeout` to true. A gap record adds `gap_reason`, `expected_tip`, `found_tip`, `broken_index`, `dropped_count`, and `dropped_hashes`.

`configure_retention(days, region, immutable)` stores only the values you pass. Those values are copied onto later review events. Unset values are omitted.

OTLP spans keep the existing `layr.<field>` attributes. Scalar metadata is also copied to `layr.meta.<key>`, and the full metadata object is `layr.metadata_json`.

## LangChain

Install the optional extra:

```bash
pip install "layr-sdk[langchain]"
```

`import layr` does not import LangChain. `LayrCallbackHandler` and `LayrAsyncCallbackHandler` take an existing `Agent` and record tool and model calls. Prompt and response text is left out unless `capture_content=True`. `require_review_tool` runs a tool only when `require_review` returns `approved`. Any other outcome raises `ToolReviewDenied` and does not call the tool.

```python
from layr import Agent, CallbackReviewBackend, ReviewResolution
from layr.integrations.langchain import LayrAsyncCallbackHandler, require_review_tool

agent = Agent(api_key="your-key", agent_name="langchain-agent", exporter="local", mode="local")
handler = LayrAsyncCallbackHandler(agent)
# model.ainvoke("...", config={"callbacks": [handler]})

gated = require_review_tool(
    search_tool,
    agent,
    reviewer="ava@example.com",
    decision_id_fn=lambda tool_input: tool_input["id"],
    timeout_s=3600,
    on_timeout="deny",
)
```

A runnable local example is `examples/langchain_agent.py`.

## CrewAI

```bash
pip install "layr-sdk[crewai]"
```

`import layr` does not import CrewAI. `step_callback(agent)` and `task_callback(agent)` return callables for a CrewAI agent or crew. They record the step type, tool name, or task name. Tool input and task text are omitted unless `capture_content=True`.

`require_review_tool` wraps a tool that has `run` or `_run`. The tool runs only when `require_review` returns `approved`. Any other outcome raises `ToolReviewDenied`. Pass the wrapped tool to the agent before CrewAI copies `_run` into its structured tool. `examples/crewai_agent.py` runs without a CrewAI install.

```python
from layr import Agent
from layr.integrations.crewai import require_review_tool, step_callback, task_callback

agent = Agent(api_key="your-key", agent_name="crew", exporter="local", mode="local")
# Agent(..., step_callback=step_callback(agent))
# Task(..., callback=task_callback(agent))
gated = require_review_tool(
    search_tool,
    agent,
    reviewer="ava@example.com",
    timeout_s=3600,
    on_timeout="deny",
)
```

## AutoGen

The maintained packages are `autogen-agentchat` and `autogen-core` 0.4 or later. The `autogen` extra installs `autogen-agentchat`. Legacy pyautogen 0.2 `register_function` is not wrapped.

```bash
pip install "layr-sdk[autogen]"
```

`message_callback(agent)` records the message type and source. Content is omitted unless `capture_content=True`. `require_review_tool` returns an async function for a plain function, or a proxy with `run` and `run_json` for an AutoGen tool. `AssistantAgent(..., tools=[gated])` can take that function. The tool runs only after approval. Anything else raises `ToolReviewDenied`. `examples/autogen_agent.py` runs without a model client.

```python
from layr import Agent
from layr.integrations.autogen import message_callback, require_review_tool

agent = Agent(api_key="your-key", agent_name="autogen", exporter="local", mode="local")
gated = require_review_tool(
    lookup,
    agent,
    reviewer="ava@example.com",
    timeout_s=3600,
    on_timeout="deny",
)
```

## Documentation

Full documentation: [www.getlayr.co/docs](https://www.getlayr.co/docs)

## License

MIT — Built by the Layr team at [www.getlayr.co](https://www.getlayr.co)
