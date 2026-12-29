# Provider endpoints and limits

Documentation checked on 29 December 2026 (Europe/London). No completion request was sent to any real provider. Each base URL receives `POST {base_url}/chat/completions`.

| Provider | Base URL | Endpoint source | Limits and reset |
|---|---|---|---|
| OpenRouter | https://openrouter.ai/api/v1 | https://openrouter.ai/docs/quickstart | 20 RPM, 50 requests/day for free models without purchased credits, 1,000/day once credits are purchased; daily reset 00:00 UTC. Configured as one shared account bucket. https://openrouter.ai/docs/api-reference/limits and https://openrouter.ai/docs/client-sdks/python/components/freemodeldailyrequests |
| Groq | https://api.groq.com/openai/v1 | https://console.groq.com/docs/openai.md | Verified for `openai/gpt-oss-20b` and `openai/gpt-oss-120b`: 10 RPM, 100 RPD, 8K TPM, 200K TPD per model. https://console.groq.com/docs/rate-limits.md . UTC midnight reset is assumed. |
| Cloudflare Workers AI | https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1 | https://developers.cloudflare.com/workers-ai/configuration/open-ai-compatibility/ | Verified: 10,000 Neurons/day, reset 00:00 UTC. https://developers.cloudflare.com/workers-ai/platform/pricing/ . Local defaults of 10 RPM and 50 requests/day are assumptions. Additional estimated budget: 8,000 Neurons/day. |
| Gemini | https://generativelanguage.googleapis.com/v1beta/openai | https://ai.google.dev/gemini-api/docs/openai | Verified: RPD resets at midnight Pacific time. https://ai.google.dev/gemini-api/docs/rate-limits . Gemini 3.5 Flash-Lite is listed as free at https://ai.google.dev/gemini-api/docs/pricing . Local defaults of 5 RPM and 20/day are assumptions; check AI Studio. |

Limits count megacook requests only. If other applications use the same free accounts, lower the configured limits accordingly.

OpenRouter model IDs must end in `:free`. Every model must be explicitly listed with `free = true`. For Groq, Cloudflare and Gemini, confirm that any newly added model is available on the free plan. New Cloudflare models also need Neuron pricing in their configuration.

Paid providers are refused outright: enabling one (e.g. Nous, whose `:free` model IDs bill the account's paid balance) is a hard config error, and the router never lists or routes a provider that is not on the built-in free allowlist. A disabled `[providers.nous]` stanza is tolerated in an existing file.

Per-provider reset settings: `reset_timezone` and `reset_time` (HH:MM). Default when omitted: UTC 00:00.

Minute limits use persistent token buckets plus a rolling 60-second count, so bursts cannot exceed the configured requests per minute. Daily buckets reset at the configured daily boundary. Every upstream attempt consumes quota, including failed attempts.

## Paid model (opt-in, owner-approved only)

One explicitly allowlisted paid model may exist, on OpenRouter only. It is a deliberate, capped exception for planning / review / stuck-worker triage; everything else stays free.

```toml
[paid]
daily_usd = 0.50          # UTC day
lifetime_usd = 8.00       # whole-account, never reset
roles = ["planning", "review", "triage"]
max_output_tokens = 4096  # upper bound applied to paid calls

[[providers.openrouter.models]]
id = "anthropic/claude-sonnet-5.6"   # a current Sonnet-class model
paid = true                          # exactly one model in the whole config may set this
input_usd_per_mtok = 2.00
output_usd_per_mtok = 10.00
rpm = 10
daily = 100

[roles.planning]
model = "openrouter/anthropic/claude-sonnet-5.6"
```

- The allowlist is one entry: a second `paid = true` model, a paid model on another provider, a missing price, or `free = true` on the entry is a config error.
- The paid model is never listed by `/v1/models` and never chosen by `auto`.
- A request may use it only when its role (`X-Megacook-Task` header or `roles.<name>.model`) is in `paid.roles`; otherwise the router answers **403 `paid_role_required`**.
- Spend is recorded per call from response `usage` (tokens × configured USD-per-million). Before each call the router checks `spent + worst-case call cost` (payload bytes as a token upper bound + the call's `max_tokens`) against both caps and refuses with **402 `paid_cap_reached`** if it would cross either. If a successful response carries no usage, the worst case is charged. Recorded spend therefore cannot pass either cap.
- Delete the `[paid]` table or the `paid = true` entry to turn the route off; nothing else changes.
