# ringcentral-mcp

RingCentral MCP Service — a stateless HTTP MCP server wrapping the [RingCentral REST API](https://developers.ringcentral.com/api-reference), covering account info, extensions, phone numbers, presence, call queues, contacts, and call logs/recordings.

**Tech stack:** Python 3.12 + uv + FastMCP (Starlette/Uvicorn)

<div align="center">

## MSPbots Connector

**The MCP Gateway built for MSPs: visible, controlled, and your data stays where it belongs.**

[**Get started at connect.mspbots.ai →**](https://connect.mspbots.ai)

</div>

---

MSPbots Connector gives your AI clients one MCP URL to reach your entire MSP stack (RMM, PSA, documentation, security, finance), and gives you control over who can call which tool and a record of everything that was called.

**Hosted service: [connect.mspbots.ai](https://connect.mspbots.ai)**

### Why Connector

![MSPbots Connector](https://stgoss.mspbots.ai/files/mcp/mspbots-mcp.png)

| | |
|---|---|
| **Visible** | Every tool call is logged: who, which vendor, when. Usage dashboard, CSV export, SIEM streaming. |
| **Controlled** | Role-based, per-tool allowlist. Deny by default. |
| **Protected** | Credentials encrypted per record. AI clients never see your vendor passwords or tokens. |
| **MSP-native** | Built for the MSP stack only: RMM, PSA, documentation, security, finance. |

### Quick start

1. **Sign up** at [connect.mspbots.ai](https://connect.mspbots.ai).
2. **Connect your vendors.** Pick from 150+ connectors and authorize each one on the vendor's own page, or bring your own API keys. No extra vendor accounts needed.
3. **Set access.** Create roles and decide which tools each role may call. Nothing is allowed until you allow it.
4. **Add your MCP URL to your AI client.** Copy the URL from your Connector dashboard into Claude, ChatGPT, Cursor, VS Code, Gemini, Codex, or any MCP-capable client.
5. **Ask your AI to do real work**, and watch every call appear in the audit log.

### Features

**Unified gateway**
- One MCP URL for all your AI clients
- 150+ connectors across the MSP stack
- Custom MCP servers supported
- Authorization happens on each vendor's own page; the AI never sees passwords or tokens
- Bring your own credentials: use the vendor API keys you already have
- Multiple accounts per app; connect once, reuse across AI clients
- Tool search: finds the right action for the task
- One sign-in; vendor credentials are injected behind the scenes and OAuth tokens refresh automatically

**Visibility**
- Audit log for every tool call (who, which vendor, when)
- Usage dashboard: call volume, top vendors, error rate, per-user activity
- Export audit logs to CSV, or stream to Loki, Graylog, or LogScale (SIEM)
- Optional recording of tool arguments and result summaries (off by default, enabled per organization)

**Control**
- Per-role, per-tool allowlist, deny by default
- owner / admin / member roles
- SCIM provisioning with Entra ID, Okta, JumpCloud, and Google Workspace

**Security**
- Credentials encrypted one record at a time (AES-256-GCM, per-record key)
- AI clients authenticate with OAuth 2.1 + PKCE
- Vendor responses are scanned for prompt-injection patterns and returned as structured data. This is one layer of defense, not a guarantee against every attack.
- Static egress IP for customer firewall and API allowlisting

Links: [connect.mspbots.ai](https://connect.mspbots.ai) · [mspbots.ai](https://mspbots.ai)

---

## What is RingCentral / when would an agent use this

RingCentral is a cloud phone / UCaaS (telephony) platform MSPs use to manage a customer's business phone system — extensions, phone numbers, presence, call queues, directory/personal contacts, and call history. An agent should reach for this MCP for requests like:

- "Who has extension 101 / what extensions exist?" → `ringcentral_list_extensions`, `ringcentral_get_extension`
- "Is this person available / on a call right now?" → `ringcentral_get_presence`
- "Which numbers are provisioned for this account?" → `ringcentral_list_phone_numbers`
- "Who staffs the support call queue?" → `ringcentral_list_queues`, then `ringcentral_list_queue_members`
- "Show recent inbound calls for extension X" / "get that call's recording" → `ringcentral_list_user_call_log` / `ringcentral_list_company_call_log`, then `ringcentral_get_call_recording` using the call log entry's `recording.id`

It follows the MSPbots **Vendor MCP Service SOP**: stateless sessions, no stored credentials, per-request header authentication. All 13 tools are read-only.

## Authentication

RingCentral's REST API uses the **JWT bearer flow** — a server-to-server grant with no user browser redirect. A JWT credential is generated in the RingCentral admin console for a dedicated "service user" (Roles & Permissions → the service user's JWT credential), then exchanged for a short-lived access token:

```
POST https://platform.ringcentral.com/restapi/oauth/token
Authorization: Basic base64(client_id:client_secret)
Content-Type: application/x-www-form-urlencoded

grant_type=urn:ietf:params:oauth:grant-type:jwt-bearer&assertion=<jwt>
```

### Access token cache (exception to "no caching")

The SOP's default is not to cache anything derived from credentials between requests; §3.4 allows it when the key contains a fingerprint of the credentials and every entry expires. This server uses that exception for the access token of the JWT form only, because RingCentral by default allows **5 sign-ins per user per minute**: signing in on every call would fail after a few tool calls.

- **Kept:** the access token, in process memory only. The client secret and JWT are not kept, and nothing is written to disk or logged. A restart empties the cache.
- **Key:** SHA-256 of Client ID + Client Secret + JWT + API server. If any of them differs it is a different entry, so one customer can never receive another's token, even with the same Client ID.
- **Expiry:** 2 minutes before the `expires_in` RingCentral returned; at most 1000 entries, oldest removed first.
- **Concurrent calls** with the same credentials share one sign-in. A failed sign-in is not cached.
- **A 401 with a cached token** drops it, signs in again and repeats the read once.

The `X-RingCentral-Access-Token` form is never cached.

**Credentials are read from HTTP headers only, on every request — never from environment variables.** There is no local/single-tenant fallback mode; this keeps one tenant's credentials from ever leaking into another tenant's request.

## Authentication headers

Every request to `/mcp` must include **either** the OAuth access-token header (sent by the MSPbots gateway after the admin signs in on RingCentral's own page; takes precedence) **or** the three JWT headers:

| Header | Type | Required | Default | Allowed values | Description | Example |
|---|---|---|---|---|---|---|
| `X-RingCentral-Client-Id` | string | Yes (JWT form) | None | None | Client ID of the RingCentral App (an app registered in the RingCentral developer console) | `abCdEfGhIjKlMnOpQr` |
| `X-RingCentral-Client-Secret` | string | Yes (JWT form) | None | None | Client Secret of the RingCentral App | `xYz123AbC456DeF789` |
| `X-RingCentral-Access-Token` | string | Yes, unless the three JWT headers are sent | None | None | OAuth access token issued to the connected admin; used as the Bearer token, never stored or logged | `eyJhbGciOiJSUzI1NiIs...` |
| `X-RingCentral-Server` | string | No | `https://platform.ringcentral.com` | `https` hosts of `ringcentral.com` and its subdomains only (e.g. `https://platform.devtest.ringcentral.com` for the developer sandbox) | RingCentral API host used with the access token; any other value returns `invalid_argument` and no request is made | `https://platform.devtest.ringcentral.com` |
| `X-RingCentral-Jwt-Credential` | string | Yes (JWT form) | None | None | JWT credential bound to a Service User (generated under Roles & Permissions in the RingCentral admin console); this service exchanges it for a short-lived access token and never stores it on disk | `eyJhbGciOiJSUzI1NiIs...`(a long JWT string) |

### Where to get the three JWT values

1. Sign in to the [RingCentral Developer Console](https://developers.ringcentral.com/console) with an account of your own RingCentral organization, open **Apps** and click **Create App > REST API App**.
2. Under **Authentication** choose **JWT auth flow**. Under **Security** choose the private option (callable only with credentials from the same RingCentral account) and add only the read permissions you need: `ReadAccounts` (account, extensions), `ReadPresence`, `ReadCallLog`, `ReadContacts` (personal contacts) and `ReadCallRecording` (recordings).
3. The app's dashboard shows the **Client ID** and **Client Secret**.
4. Hover over your name (top right), open **Credentials** and click **Create JWT**. Allow it for your organization's apps, or only for the app above by entering its Client ID. Copy the **JWT**.

The JWT acts as the RingCentral user who created it, so the tools see what that user may see; the company-wide call log needs a user with that right. A dedicated service user is recommended. The credentials must be for the production environment (`platform.ringcentral.com`); the JWT form does not support the developer sandbox.

**Sign-in limit:** RingCentral by default allows 5 sign-ins per user per minute. The access token is reused until it is about to expire, so normal use stays far below that. If the limit is reached anyway (for example the same user signs in from other apps), a tool returns `rate_limited` with the seconds to wait. Sign-ins are never repeated automatically after a failure, and never follow a redirect.

Rejected credentials return an `unauthorized` error that says whether the Client ID / Secret or the JWT was refused, without repeating any value.

With the access-token form, a RingCentral 401 (expired or revoked connection) returns a structured `unauthorized` error asking the user to reconnect RingCentral in MSPbots Connect. Neither form complete returns `401 Unauthorized` with a `required_headers` list in the body.

## Quick Start

### Docker (recommended)

```bash
docker compose up --build
```

The server starts on `http://localhost:8080`.

### Local (uv)

```bash
uv sync
python -m ringcentral_mcp
```

## Health Check

```bash
curl http://localhost:8080/health
# {"status": "ok"}
```

No credentials are required for the health endpoint (it is a pure local liveness probe and never calls the RingCentral API).

## Environment Variables

| Variable | Default | Description |
|---|---|---|
| `MCP_HTTP_PORT` | `8080` | Listening port |
| `MCP_HTTP_HOST` | `0.0.0.0` | Listening host |

No credential fields exist in configuration — see Authentication above.

## MCP Endpoint

```
POST http://localhost:8080/mcp
```

Connect your MCP client with:
- Transport: `http` (Streamable HTTP)
- Headers: `X-RingCentral-Access-Token` (optional `X-RingCentral-Server`), or `X-RingCentral-Client-Id`, `X-RingCentral-Client-Secret`, `X-RingCentral-Jwt-Credential`

## Available Tools (13)

| Tool | Description | Parameters | API |
|---|---|---|---|
| `ringcentral_get_account_info` | Get basic company/account information for the current account | None | `GET /restapi/v1.0/account/~` |
| `ringcentral_list_extensions` | List the extensions under the account (users/queues/departments) | `type?`, `status?`, `extension_number?`, `email?`, `page?`, `per_page?` | `GET /restapi/v1.0/account/~/extension` |
| `ringcentral_get_extension` | Get a single extension's details | `extension_id?`(default `~`, the currently authenticated extension) | `GET /restapi/v1.0/account/~/extension/{extensionId}` |
| `ringcentral_list_phone_numbers` | List company and extension phone numbers | `usage_type?`, `status?`, `page?`, `per_page?` | `GET /restapi/v1.0/account/~/phone-number` |
| `ringcentral_get_presence` | Get an extension's online/on-call/do-not-disturb status | `extension_id?`(default `~`) | `GET /restapi/v1.0/account/~/extension/{extensionId}/presence` |
| `ringcentral_list_queues` | List call queues | `page?`, `per_page?` | `GET /restapi/v1.0/account/~/call-queues` |
| `ringcentral_list_queue_members` | List the members of a call queue | `queue_id`(required), `page?`, `per_page?` | `GET /restapi/v1.0/account/~/call-queues/{groupId}/members` |
| `ringcentral_list_internal_contacts` | List the company directory (internal users) | `type?`, `site_id?`, `page?`, `per_page?` | `GET /restapi/v1.0/account/~/directory/entries` |
| `ringcentral_list_external_contacts` | List the personal address book contacts of an extension | `extension_id?`(default `~`), `starts_with?`, `phone_number?`, `page?`, `per_page?` | `GET /restapi/v1.0/account/~/extension/{extensionId}/address-book/contact` |
| `ringcentral_list_company_call_log` | List the company-wide call log | `date_from?`, `date_to?`, `view?`, `direction?`, `type?`, `phone_number?`, `page?`, `per_page?` | `GET /restapi/v1.0/account/~/call-log` |
| `ringcentral_list_user_call_log` | List a single extension's call log | `extension_id?`(default `~`), `date_from?`, `date_to?`, `view?`, `direction?`, `phone_number?`, `page?`, `per_page?` | `GET /restapi/v1.0/account/~/extension/{extensionId}/call-log` |
| `ringcentral_get_call_recording` | Get recording metadata (its contentUri needs a RingCentral access token to open) | `recording_id`(required, from `recording.id` in the call log) | `GET /restapi/v1.0/account/~/recording/{recordingId}` |
| `ringcentral_download_call_recording` | Get the recording media's content-type/size (without the audio itself) | `recording_id`(required) | `GET /restapi/v1.0/account/~/recording/{recordingId}/content` |

### Paging

Lists return `{records, count, total, page, per_page, has_more, next_page, next_per_page}`. The default page is **25** records and the maximum **200** (stricter than every RingCentral limit). While `has_more` is true, call again with **both** `page` = `next_page` and `per_page` = `next_per_page`, and the same filters. `page` above 1 without `per_page` is rejected with `invalid_argument`, because the page size may have changed and records would be skipped. A result is capped at 20,000 characters; when a page does not fit, only its first records are returned and `next_page` / `next_per_page` are set so that the next call starts right after the last one. Nothing is skipped or repeated.

### Call logs

- **Without `date_from` only the last 24 hours before `date_to` are covered** (RingCentral's own default). The result always contains `date_range` with the exact period, and a `note` when the default applied. Repeat that range as `date_from` / `date_to` when paging.
- Dates are ISO 8601, UTC when no offset is given. A `date_to` without a time includes that whole UTC day.
- `phone_number` needs the country code; a leading `+` and punctuation are removed, as the call-log API requires.

### Errors, retries and time limit

Errors come back as `{"error": {"code", "message", "retryable"}}` with fixed texts; RingCentral's own error text is never passed on (a 403 names the missing permission when it is one of the known names).

- A redirect, a page that is not JSON, an empty reply or a list without `records` is an `upstream_error`, never an empty result.
- On 429 the server waits once for `Retry-After` when that is at most 20 seconds, otherwise it returns `rate_limited` with the seconds to wait. No request is sent before that time is over, because RingCentral restarts the waiting period with every request.
- 5xx and network errors are retried twice. A call ends within 110 seconds, sign-in and retries included.
- `extension_id`, `queue_id` and `recording_id` become part of the URL path, so anything but letters, digits, `-` and `_` (and `~` for the own extension) is rejected.
- Logs contain the path and status of each request, not the filters, which can be phone numbers or email addresses.

## Test Example

```json
{
  "method": "tools/call",
  "params": { "name": "ringcentral_list_extensions", "arguments": {} }
}
```

Equivalent `curl` against the running server (streamable HTTP MCP endpoint):

```bash
curl -X POST http://localhost:8080/mcp \
  -H "Content-Type: application/json" \
  -H "X-RingCentral-Client-Id: <client_id>" \
  -H "X-RingCentral-Client-Secret: <client_secret>" \
  -H "X-RingCentral-Jwt-Credential: <jwt>" \
  -d '{
    "jsonrpc": "2.0",
    "id": 1,
    "method": "tools/call",
    "params": { "name": "ringcentral_list_extensions", "arguments": {} }
  }'
```

## API Reference

- [RingCentral API Reference](https://developers.ringcentral.com/api-reference)
- [JWT Auth Flow](https://developers.ringcentral.com/guide/authentication/jwt-flow)
- Per-page limits verified against RingCentral's own OpenAPI spec (`assets-developers.ringcentral.com/dpw/api-reference/specs/public/office/rc-platform.yml`): the generic `perPage` parameter (extensions, phone numbers, queues, queue members, contacts) has no documented maximum; call-log endpoints document a documented max of 1000; `directory/entries` documents a max of 2000. This server's own 200 hard cap is stricter than all of these, so it is always the binding limit.

## Known Gaps / Implementation Notes

- The page size never grows again once a page was cut, so a list with very uneven record sizes can take many calls (QA: 122 calls for 250 records in an extreme case).
- RingCentral's spec does not mark `records` as required for phone numbers and personal contacts. If it leaves the field out when there is no data, these tools report `upstream_error` instead of an empty list; only a live account can confirm this.
- **⚠️ Not yet tested against a live RingCentral account.** All 13 tools have been checked structurally only (MCP handshake, tools-list, schema validity, `/health`, gateway 401 credential-gating). Per the parent ClickUp task, this is currently blocked at the business/procurement level — MSPbots has never purchased a RingCentral service (no paid user seat), and a JWT credential can only be bound to a real service user account, so no test credentials are available yet.
- The access-token path (PRD-22877) is covered by unit tests with a mocked RingCentral API only; it needs the gateway's RingCentral OAuth module and a RingCentral developer sandbox account for an end-to-end check.
- Endpoints verified directly against RingCentral's official OpenAPI spec — not guessed.
- `ringcentral_get_call_recording`/`ringcentral_download_call_recording`: there is no standalone "list all recordings" endpoint — recording IDs must come from a call-log entry's `recording.id` field (query call logs with `recordingType`/`withRecording` params to surface them). `ringcentral_download_call_recording` cannot return actual audio bytes (not representable as MCP tool text output) — it returns content-type/size only; the `contentUri` returned by `ringcentral_get_call_recording` needs a RingCentral access token, so it does not open in a browser by itself.
- "Queues" have no separate `/call-queue` resource type in RingCentral's model — they're extensions with type Department/Call Queue, exposed at the dedicated `/call-queues` paths used here.
- Scope is limited to the 13 operations above, not RingCentral's full API surface (which also includes messaging/SMS, meetings, fax, call control/RingOut, and account provisioning).
- This server only runs in HTTP/gateway mode (no stdio transport, no single-tenant env-var credential mode) — the SOP requires credentials to come exclusively from per-request headers, so a code path that reads them from the environment instead was removed rather than kept as a "local dev convenience."
