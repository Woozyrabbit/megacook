# Provider endpoints and limits

Documentation checked on 29 December 2026 (Europe/London). No completion request was sent to any real provider. Each base URL receives `POST {base_url}/chat/completions`.

| Provider | Base URL | Endpoint source | Limits and reset |
|---|---|---|---|
| OpenRouter | https://openrouter.ai/api/v1 | https://openrouter.ai/docs/quickstart | Verified: 20 RPM, 50 requests/day for free models without purchased credits; daily reset 00:00 UTC. Configured as one shared account bucket. https://openrouter.ai/docs/api-reference/limits and https://openrouter.ai/docs/client-sdks/python/components/freemodeldailyrequests |
| Nous | https://inference-api.nousresearch.com/v1 | https://portal.nousresearch.com/api/openapi and https://portal.nousresearch.com/api-docs | Assumed: 5 RPM, 30/day, reset 00:00 UTC. Model `upstage/solar-mini-4-5:free` as listed by the maintainers; not independently tested. |
| Groq | https://api.groq.com/openai/v1 | https://console.groq.com/docs/openai.md | Verified for `openai/gpt-oss-20b` and `openai/gpt-oss-120b`: 10 RPM, 100 RPD, 8K TPM, 200K TPD per model. https://console.groq.com/docs/rate-limits.md . UTC midnight reset is assumed. |
| Cloudflare Workers AI | https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1 | https://developers.cloudflare.com/workers-ai/configuration/open-ai-compatibility/ | Verified: 10,000 Neurons/day, reset 00:00 UTC. https://developers.cloudflare.com/workers-ai/platform/pricing/ . Local defaults of 10 RPM and 50 requests/day are assumptions. Additional estimated budget: 8,000 Neurons/day. |
| Gemini | https://generativelanguage.googleapis.com/v1beta/openai | https://ai.google.dev/gemini-api/docs/openai | Verified: RPD resets at midnight Pacific time. https://ai.google.dev/gemini-api/docs/rate-limits . Gemini 3.5 Flash-Lite is listed as free at https://ai.google.dev/gemini-api/docs/pricing . Local defaults of 5 RPM and 20/day are assumptions; check AI Studio. |

Limits count megacook requests only. If other applications use the same free accounts, lower the configured limits accordingly.

OpenRouter and Nous model IDs must end in `:free`. Every model must be explicitly listed with `free = true`. For Groq, Cloudflare and Gemini, confirm that any newly added model is available on the free plan. New Cloudflare models also need Neuron pricing in their configuration.

Other OpenAI-compatible free tiers can be added in configuration with an optional `[extra_providers]` table mapping a provider name to its `https` base URL, plus a matching `[providers.<name>]` block. The provider's `base_url` must equal the declared URL (trailing slash ignored); extra providers cannot redefine a built-in name and the hard paid deny applies to them too (a paid provider such as Nous is refused whether declared as a built-in or as an extra), and every model still requires `free = true`. The `:free` suffix rule applies only to OpenRouter and Nous. See the README for an example.

Per-provider reset settings: `reset_timezone` and `reset_time` (HH:MM). Default when omitted: UTC 00:00.

Minute limits use persistent token buckets plus a rolling 60-second count, so bursts cannot exceed the configured requests per minute. Daily buckets reset at the configured daily boundary. Every upstream attempt consumes quota, including failed attempts.
