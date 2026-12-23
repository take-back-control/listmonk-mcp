# Security

## Reporting

Please don't open a public issue. Report it privately through GitHub:
<https://github.com/take-back-control/listmonk-mcp/security/advisories/new>

Include what the issue is, a minimal reproduction, and the version or image
tag you tested. Reports are read and answered as time allows; this is a small
project without a fixed response time.

Issues in the original server that also affect upstream should be reported to
[rhnvrm/listmonk-mcp](https://github.com/rhnvrm/listmonk-mcp) as well.

## Out of scope

- Anything that requires Listmonk itself or your secret store to be
  compromised already.
- Bugs in upstream dependencies (`mcp`, `httpx`, Listmonk). Report those
  upstream, and tell us too if this fork makes them worse.
