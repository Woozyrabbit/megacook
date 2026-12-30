## Per-call token usage accounting (tokenizer pack, item 1)

Additive; no routing, quota or request-shape changes.

### What

- New `usage` table in the state DB: `model, ts, success, prompt_tokens, completion_tokens, total_tokens, reasoning_tokens, cached_tokens` (bounded to the last 50k rows).
- `extract_usage()` normalises an OpenAI-compatible `usage` block:
  - `prompt_tokens` / `completion_tokens` / `total_tokens` (total derived if missing),
  - `reasoning_tokens` from `completion_tokens_details.reasoning_tokens` (fallback flat key),
  - `cached_tokens` from `prompt_tokens_details.cached_tokens` (fallback flat key),
  - booleans and negative numbers rejected; all-zero blocks kept.
- Non-streaming: usage recorded with the success event from the response JSON.
- Streaming: every SSE event is scanned for a usage chunk (works when the client sends `stream_options.include_usage`); the final chunk's usage is recorded on successful stream finish.
- Failures record no usage row.
- `Store.usage_summary()` → `{requests, successful, prompt_tokens, completion_tokens, total_tokens, reasoning_tokens, cached_tokens, tokens_per_success, by_model: {...}}`; exposed as `usage` in `GET /stats`.
- New CLI: `megacook usage [--json]` (reads live /stats like `rank`).

### Tests

`tests/test_usage.py` (6 new): non-streaming usage recorded, streaming usage from final chunk, multi-model aggregation, failed request not counted, and `extract_usage` edge cases. Full suite: **54 passed**.

### Notes

- `tokens_per_success` = total_tokens / successful requests — the metric from the pack ("requests and tokens per successful task").
- No personal data or secrets.
