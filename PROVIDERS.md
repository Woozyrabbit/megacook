# Provider endpoints and limits

Documentation checked on 29 December 2026 (Europe/London). No completion request was sent to any real provider. Each base URL receives `POST {base_url}/chat/completions`.

Limits that live in `megacook/config.toml` can be corrected without code changes. SambaNova, Cohere and Z.ai adapters ship **disabled** until an owner independently confirms free-tier limits and terms.

| Provider | Base URL | Endpoint source | Limits and reset |
|---|---|---|---|
| OpenRouter | https://openrouter.ai/api/v1 | https://openrouter.ai/docs/quickstart | Verified: 20 RPM, 50 requests/day for free models without purchased credits; daily reset 00:00 UTC. Configured as one shared account bucket. https://openrouter.ai/docs/api-reference/limits and https://openrouter.ai/docs/client-sdks/python/components/freemodeldailyrequests |
| Nous | https://inference-api.nousresearch.com/v1 | https://portal.nousresearch.com/api/openapi and https://portal.nousresearch.com/api-docs | Assumed: 5 RPM, 30/day, reset 00:00 UTC. Model `upstage/solar-mini-4-5:free` as listed by the maintainers; not independently tested. |
| Groq | https://api.groq.com/openai/v1 | https://console.groq.com/docs/openai.md | Verified for `openai/gpt-oss-20b` and `openai/gpt-oss-120b`: 10 RPM, 100 RPD, 8K TPM, 200K TPD per model. https://console.groq.com/docs/rate-limits.md . UTC midnight reset is assumed. |
| Cloudflare Workers AI | https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1 | https://developers.cloudflare.com/workers-ai/configuration/open-ai-compatibility/ | Verified: 10,000 Neurons/day, reset 00:00 UTC. https://developers.cloudflare.com/workers-ai/platform/pricing/ . Local defaults of 10 RPM and 50 requests/day are assumptions. Additional estimated budget: 8,000 Neurons/day. |
| Gemini | https://generativelanguage.googleapis.com/v1beta/openai | https://ai.google.dev/gemini-api/docs/openai | Verified: RPD resets at midnight Pacific time. https://ai.google.dev/gemini-api/docs/rate-limits . Gemini 3.5 Flash-Lite is listed as free at https://ai.google.dev/gemini-api/docs/pricing . Local defaults of 5 RPM and 20/day are assumptions; check AI Studio. |
| Cohere (trial, disabled) | https://api.cohere.ai/compatibility/v1 | https://docs.cohere.com/docs/compatibility-api | Verified trial chat: 20 RPM per model and 1,000 calls/month (https://docs.cohere.com/docs/rate-limits). megacook enforces a stricter hard cap of **500 calls per UTC calendar month** and **10 RPM** in the shared persisted quota store. TPM is unpublished (assumed unused). Daily 500 is assumed so one day cannot exceed the monthly cap. Reset is the UTC calendar month. Ordered default models on the OpenAI-compatible endpoint: `command-a-03-2025` then `command-r7b-12-2024`. `north-mini-code-1.0` is optional, **for evaluation**, and not a default; compatibility-endpoint support for that id is **unverified**. If the compatibility endpoint rejects a model, the native Chat V2 endpoint (`https://api.cohere.ai/v2/chat`) is the documented alternative; this adapter uses the compatibility endpoint only. On a 400/404 model-not-found error megacook marks that id unavailable and tries the next configured Cohere model; each attempt counts against the same 500/month and 10 RPM caps. |
| Z.ai (disabled) | https://api.z.ai/api/paas/v4 | https://docs.z.ai/guides/develop/openai/python | Pricing lists GLM-4.7-Flash and GLM-4.6V-Flash as Free (https://docs.z.ai/guides/overview/pricing). API ids used here: `glm-4.7-flash`, `glm-4.6v-flash` (lowercase, matching Z.ai model-code style). Numeric RPM/RPD are unpublished (FAQ points at a signed-in console). Assumed: 5 RPM, 200/day, max concurrency 1, reset 00:00 UTC. |
| SambaNova Cloud | — | https://docs.sambanova.ai/docs/en/models/rate-limits and https://docs.sambanova.ai/docs/en/get-started/api-keys-urls | **Excluded: requires payment.** Current English rate-limit docs apply Developer Tier to every account and return HTTP 402 `PAYMENT_METHOD_REQUIRED` without a linked payment method and credits. megacook is free-only, so no SambaNova adapter is shipped. |

Limits count megacook requests only. If other applications use the same free accounts, lower the configured limits accordingly.

OpenRouter and Nous model IDs must end in `:free`. Every model must be explicitly listed with `free = true`. Cohere and Z.ai also have an exact free-id allowlist in code: paid or unlisted ids are refused even if marked `free = true`. GLM-5.3-Flash and FlashX ids are paid and refused. For Groq, Cloudflare and Gemini, confirm that any newly added model is available on the free plan. New Cloudflare models also need Neuron pricing in their configuration.

Per-provider reset settings: `reset_timezone` and `reset_time` (HH:MM). Default when omitted: UTC 00:00. Cohere's monthly window always resets at 00:00 UTC on the first of the calendar month.

Minute limits use persistent token buckets plus a rolling 60-second count, so bursts cannot exceed the configured requests per minute. Daily buckets reset at the configured daily boundary. Monthly buckets reset at the UTC month boundary. Every upstream attempt consumes quota, including failed attempts.

## Cohere trial terms

Use one trial key only. Do not rotate keys, and do not retry a 429 except by honouring `Retry-After` through the existing cooldown. Trial keys are not permitted for production or commercial use (https://cohere.com/pricing). When the 500/month or 10 RPM cap is reached, megacook refuses Cohere-specific requests; it does not reroute those pinned requests to another provider and does not retry past the cap. Cohere may be used only for `code`, `review` and `second_opinion` on non-personal content. Trial terms say do not submit personal information; trial inputs and outputs may be used to improve products after de-identification (https://cohere.com/privacy). Hosted processing for the public API is documented as GCP US-Central in operator review notes; retention for trial content is unknown. The no-personal-context gate is enabled: the caller must label the content source as `code`, `technical` or `public_doc`, must not mark email, messages, memory, person or contact sources, must pass the denylist, and must not tag the request private. Missing or unknown labels fail closed. The gate relies on honest caller labels. Cohere is never on the private-data allowlist.

## Z.ai terms and keys

Z.ai Terms of Use forbid decision-making activities (https://docs.z.ai/legal-agreement/terms-of-use). megacook therefore routes Z.ai only for `drafting`, `summarising` and `extraction` of non-personal content, and never for feedback or rating calls. The same no-personal-context gate applies. API terms say Z.ai does not train on API content except for safety, abuse prevention, security or troubleshooting; retention is the minimum necessary, with no fixed public deletion period; processing is generally in Singapore (https://docs.z.ai/legal-agreement/privacy-policy and https://docs.z.ai/legal-agreement/terms-of-use). The gate relies on honest caller labels. Standard API keys and Coding Plan keys are different products (https://docs.z.ai/devpack/notice/api-key-management): use a Standard key with `https://api.z.ai/api/paas/v4`. A Coding Plan key is the wrong credential for this adapter. Provider error 1302 is treated as a rate-limit backoff. Error 1113 (no balance) hard-disables Z.ai until the owner runs `megacook enable-provider zai`. Z.ai is never on the private-data allowlist.

## Enable a disabled adapter

After confirming the account is on a free or trial plan that matches these limits:

1. Put the key in `~/.config/megacook/env`.
2. Set `enabled = true` for that provider in `/etc/megacook/config.toml`.
3. Restart the router. Do not add Cohere or Z.ai to `security.private_providers`.
