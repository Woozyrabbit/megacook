Draft: the rest of the token-efficiency stack, stacked on #6. Please review #6 first; this branch exists so the whole change can be read in one place.

## Commits (in order)

1. `8e1e3ab` Per-call token usage accounting + `/stats usage` (that is PR #6)
2. `9b294e3` Task success and cost per successful task (`X-Megacook-Task-Id` / `X-Megacook-Task` headers, `POST /v1/megacook/task`, `/stats.tasks`, `megacook usage` TASKS block)
3. `603e7ea` Per-task circuit breaker (`[limits] max_attempts_per_task`, `max_identical_requests_per_task`; 429 `task_attempt_limit` / `task_identical_loop`; one row per client request)
4. `d995e31` One-time tool-result normalisation (`[tool_results] enabled=false` by default; deterministic, idempotent)
5. `ce2af35` Report-only stable-prefix guard (`[prefix_guard] enabled=true`; fingerprints system+tools per `X-Megacook-Session` scope, logs change reasons, `/stats.prefix`)
6. `296787b` Per-role caps and default reasoning effort (`[roles.<name>] max_output_tokens`, `reasoning_effort`)
7. `ad858a1` Per-role model routing (`[roles.<name>] model` tried first when the caller sends `model=auto`)

Metric: requests and tokens per successful task (`retries_per_successful_task = requests/successful - 1`).

## Notes

- All new config sections are optional; old configs still load unchanged.
- Only the prefix guard and usage accounting are on by default; breaker limits have defaults but only act when a task id header is sent. Tool-result compaction and role caps/routes are opt-in.
- 96 tests pass on this branch (`python -m pytest -q`).
- No provider allowlist changes here — that stays for #5.
