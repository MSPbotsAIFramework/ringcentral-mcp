# PRD-22877 · Code review

Status: frozen @ PENDING

## Round 1 · 2026-12-18 · reviewed dev/PRD-22877 @ 7a91563 (base 9e27067)

Verdict: approved

### Findings
1. [suggestion] src/ringcentral_mcp/server.py:71 — sessions are stateful, so the credentials of the initialize request bind the session (pre-existing, already listed in the handoff); consider stateless_http as a separate ticket.
2. [suggestion] README.md Known Gaps — revisit the procurement wording once a sandbox account exists.

Checked: credentials only from headers, never stored or logged; the server-host allowlist (https, ringcentral.com or subdomains, port 443, no userinfo) protects the bearer token; any 401 on the token path maps to the reconnect message; JWT path unchanged; phone_number maps to phoneNumber on both call-log tools; tests cover the new paths (pytest 24 passed, ruff clean re-run in review); no Chinese text in the repo; README Connector section untouched.
