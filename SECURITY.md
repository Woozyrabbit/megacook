# Security policy

## What megacook enforces

These controls are implemented in this repository. Anything not listed here is **not**
enforced by the router.

- **Loopback only.** The HTTP server binds `127.0.0.1` and rejects unexpected Host and
  Origin headers.
- **Free-only models.** Every model must be listed with `free = true`. OpenRouter and Nous
  IDs must end in `:free`. Request fields that could select another provider or model are
  refused.
- **Untrusted content wrapping.** Tool-role message content is wrapped as delimited data
  before it is forwarded. Delimiter sequences in that content are stripped so the wrapper
  cannot be closed from inside. Call `megacook.untrusted.wrap_untrusted` for any other
  fetched, tool or web content that is injected into a prompt.
- **Send-type tool enforcement.** On every upstream response, including streams, the
  router parses model `tool_calls`. Streamed tool-call deltas are buffered until the call
  is complete and are not released before that check. A call whose name matches
  `security.send_tool_patterns` is checked with the sendguard address normaliser against
  the single owner address from `MEGACOOK_OWNER_EMAIL` or `sendguard.owner_email`.
  Recipient fields are read from `security.send_recipient_paths`. If any recipient is not
  the owner, arguments cannot be parsed, or no recognisable recipient field is present,
  the router fails closed: it replaces that tool call with an assistant refusal and writes
  one deduplicated log alert. The kill switch blocks these send-type tool calls as part of
  refusing external model calls. `security.send_tool_strict` (default off) also refuses a
  request whose tool definitions include a send tool.
- **Private request routing.** A request tagged private (`X-Megacook-Trust: private`,
  `X-Megacook-Private`, metadata, or a content match against the redaction denylist or
  `private_markers`) is sent only to `security.private_providers`. If that list is empty
  or none of those providers can serve the request, the router refuses. It does not fall
  back to a provider outside the list.
- **Optional redaction.** `security.redact_denylist` and `redact_denylist_file` replace
  matching outbound prompt text with `[REDACTED]`. The default list is empty. Do not put
  real personal data in the repository.
- **Kill switch.** If `security.kill_switch_path` exists, or `MEGACOOK_KILL_SWITCH` is
  set, the router refuses every external model call. `megacook.sendguard` refuses every
  send while the same path exists. Keep the file where agents cannot remove it.
- **Config permissions.** The loader refuses to run if the config file or its directory
  is group- or world-writable, or is not owned by the running user. Adapter `command`
  values run via `/bin/sh -c`; treat `config.toml` as owner-owned and not agent-writable.

## What megacook does not enforce

- **The router does not send mail.** It only inspects send-type tool calls that a model
  proposes through this chat-completions endpoint. Fixed-target deliveries such as cron
  jobs and notification daemons, and browser form submits, are outside this check. A
  client that ignores the rewritten response can still attempt a send; the sending
  process must also call `megacook.sendguard`.
- **`megacook.sendguard` is a library.** A sending process must call `vet()` (or
  `SendGuard.vet`) inside its single send function and then send the returned
  `VettedMessage` directly. Enforcement exists only where that integration is done.
  The guard normalises addresses (case, whitespace, display names, IDNA, and the
  explicit plus-addressing policy), checks To/CC/BCC/Reply-To against a one-address
  owner allowlist, and persists idempotency keys so retries do not send twice.
- **Same-user agents.** Permission checks stop group/world writers. A process running as
  the same user can still edit owner-owned files unless the owner places the config and
  kill switch on a path that agent cannot write.
- **Provider data handling.** Free providers receive prompt text that is not classified
  private. Read each provider's terms before sending anything sensitive.

## Operator rule: personal data

Operator personal data (health, benefits, identity details) must never be placed in this
repository or sent in prompts to outside model providers. Keep such data off disk in
this project, out of issues and pull requests, and out of requests to free tiers.

## Reporting a vulnerability

Report security problems privately. Do **not** open a public issue, pull request, discussion
or gist for a vulnerability, and never post API keys, tokens, account IDs or other secrets
in any public place.

Preferred route: use GitHub's private vulnerability reporting on this repository —
**Security → Report a vulnerability** (GitHub Security Advisories). Include:

- the affected version, tag or commit;
- the impact you believe it has;
- the smallest reproduction you can give (a failing test is ideal);
- anything you think would fix it.

You should get an acknowledgement, normally within a few days. This is a personal
open-source project maintained best-effort; there is no bug bounty and no guaranteed
response time.

## What is in scope

The code in this repository: the router, quota store, autoscaler, CLI and install scripts.
Of particular interest:

- ways to make megacook call a paid model or bypass the `free = true` / `:free` checks;
- ways to reach the router from outside the loopback interface, or CSRF/DNS-rebinding
  tricks against it;
- leaking provider keys through logs, error messages, `/stats` or the autoscaler;
- command or argument injection through configuration or an adapter;
- quota-ledger bypasses that let a free limit be exceeded.

## What is out of scope

- Vendor services, their rate limits, billing or data handling (report those to the vendor);
- the security of an account or key that was put in a config file and shared by the user;
- denial of service against your own loopback router;
- reports produced only by a scanner with no demonstrated impact.

## If you have exposed a key

Revoke it with the provider first. megacook reads keys from
`~/.config/megacook/env` (mode 600) or the systemd environment; it never needs a key in
`config.toml`, a command line, a bug report, a screenshot or a chat message.
