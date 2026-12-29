# Security policy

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
