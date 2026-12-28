# Security review (self-review, not an external audit)

Scope: auth, ACL, path traversal, concurrency, approval, deny_read bypass, token leakage, container, persistence, backup.
Every "Fixed"/"OK" item is covered by a test in `tests/` unless noted.

## Findings

| # | Area | Finding | Sev. | Status |
|---|---|---|---|---|
| S1 | Token in URL | An early private version allowed `?key=<token>` because web connectors (ChatGPT, Claude.ai) can't set headers. URLs end up in Caddy access logs, uvicorn access logs, vendor connector configs and browser history; turning off Caddy logs only fixes one of these. | High | **Fixed.** Added an OAuth 2.1 server (`app/oauth.py`) for web clients. `?key=` is off by default (`MEMORY_ALLOW_QUERY_TOKEN=1` turns it back on). The uvicorn access log is off. The Caddy log filter deletes query strings and Authorization/Cookie headers. Test: `test_query_param_token_disabled_by_default`. |
| S2 | deny_read via MEMORY.md | The routing table showed the id and summary of files the agent may not read. | Medium | **Fixed.** Routing rows for unreadable ids are removed in `read_memory`, `at_commit`, search snippets and `get_context`. |
| S3 | deny_read, other paths | Checked `list_memory`, `read_memory`, `read_memory(at_commit)`, `get_memory_history`, `search_memory` (results and snippets), `get_context` (loaded, skipped, index), and `propose_memory` on a denied target. | — | **OK.** A canary string never leaks (`test_deny_read_cannot_be_bypassed`). The permission check runs before the existence check, so there's no oracle for whether a file exists. |
| S3b | deny_read, second spelling of an id | Ids were cleaned twice, and the permission check sat in between. `global/profile.md.md` or a line break before `.md` was checked as one id and opened as another, so an agent could read, and with write access change, a note that a rule blocked by its exact name. Wildcard rules such as `projects/secret-*` still held. | High | **Fixed in public release v0.1.1.** Each note has exactly one valid id; every other spelling is refused before the permission check (`test_other_spellings_of_an_id_are_refused`). |
| S3c | deny_read, search and history | Denied notes used up the result limit, so an agent could get no results although a readable note matched. History followed renames and could show the commit messages of a denied, similar note. | Low | **Fixed in v0.1.2.** Permissions are applied before the limit; history covers one path only. Not fixed: relevance scores depend slightly on all notes, so they can hint that a word is common in notes the agent cannot read. |
| S3d | Lost edits | A manual edit that was not committed could be overwritten without a trace. If git failed, a write reported an error but was kept, so a retry stored it twice. | Medium | **Fixed in v0.1.2.** Manual edits are committed first and cause a conflict; a failed commit restores the old file. |
| S3e | OAuth switched off | Tokens stayed valid after `oauth: true` was removed from an agent, and anyone could fill the 100 client registrations for good. | Low | **Fixed in v0.1.2.** The setting is checked on every request; the oldest registration that was never connected makes room after 10 minutes. |
| S3f | Search by meaning (optional) | A nearest-note search always returns something, so it could reveal restricted notes or carry unrelated text into a conversation. | Low | Restricted notes are removed before the comparison (tested). The extra notes are labelled as often irrelevant. The model runs locally; its files are pinned by hash. onnxruntime sends usage reports to Microsoft by default since 1.31; the server switches this off before loading it. |
| S4 | Audit log | It isn't exposed through MCP and can only be read on the host. Each entry now records the OAuth `client` id as well as the agent. | — | OK |
| S5 | Path traversal | Ids must match a regex, the resolved path must stay under the memory root, and symlinks are now skipped. `_proposals/` can't be reached. | — | **OK, symlink skip added.** |
| S6 | Concurrent writes | Thread RLock plus `flock`, then compare-and-swap on `version`. Of 10 concurrent replaces, exactly 1 wins; of 20 concurrent appends, none are lost. | — | OK. Limitation: one container per data dir (flock covers processes on the same host). |
| S7 | Approval | Approval is CLI-only, so an agent can't approve itself. If the target changed after the proposal (base version differs), approval is refused without `--force`. Agents can't read or write `_proposals/`. | — | OK |
| S8 | Brute force / DoS | Static and OAuth tokens are 256-bit random. The consent page allows 5 wrong passwords per 15 minutes and stores the password as an scrypt hash. Content is capped at 100k characters. MCP calls have no rate limit. | Low | Size cap added; per-call rate limit accepted for now (open). |
| S9 | OAuth design | DCR is open, but redirect hosts must be on an allowlist (claude.ai, claude.com, chatgpt.com, localhost). The SDK enforces PKCE S256. Codes are single-use with a 5-minute TTL. Access tokens last 1 hour; refresh tokens last 30 days and are rotated. Tokens are stored hashed and each is bound to one agent profile the owner chooses. No profile is preselected on the consent page. It sends `X-Frame-Options: DENY`, CSP and `no-store`. Removing an agent from `agents.yaml` revokes it immediately. | — | New; tested (`tests/test_oauth_http.py`). |
| S10 | Secrets at rest | Static tokens are stored as SHA-256 hashes, OAuth tokens as hashes, the owner password as scrypt; `owner.json` is 0600. | — | OK |
| S11 | Container | Runs as uid 10001, with a read-only root filesystem, `cap_drop: ALL`, `no-new-privileges`, 512 MB memory and 128 pids. The port is bound to `127.0.0.1` only. | — | **Hardened** (verified: `CapEff=0`, writes to `/srv` fail). |
| S12 | Persistence / backup | Data lives on bind mounts (`data/`, `config/`). A daily `git bundle` plus a state tarball is kept for 14 days. | — | Restore drill passed locally. Off-site copies are up to you. |
| S13 | Stored prompt injection | Text one agent writes is later read by other agents as context. | Medium | **Open.** Partly mitigated: web clients can write only `projects/test-*` and `events/*`, rules need approval, and everything is audited and attributable. A content-trust label in `get_context` output is a candidate for later. |
| S14 | Secret guard | It's regex-based. It catches common key formats, `password: …`, and a password in a Chinese or Japanese sentence (`口令是 …`) if the value has a digit. It misses English sentences (`the password is …`), letters-only passwords in a sentence, and company-confidential prose. | Low | Open (by design a tripwire, not DLP) |
| S15 | Static tokens don't expire | Claude Code and Codex tokens last until rotated. | Low | Open. Rotate with `add-agent <name>` (same name). Alternative: use the OAuth flow for CLI clients too. |

## OAuth 2.1 conformance check

Protocol handling (authorize/token/register/revoke/metadata, PKCE verification, redirect matching) comes from the
**official MCP Python SDK** (`mcp.server.auth`) via FastMCP. Our own code (`app/oauth.py`) covers storage,
consent, agent-profile binding and policy. Each row has a test in `tests/test_oauth_http.py`.

| Requirement | Implementation | Test |
|---|---|---|
| PKCE | `code_challenge` required, `S256` only (SDK model); the verifier is checked at /token (SDK) | missing → error; `plain` → error; wrong verifier → 400/401 |
| Redirect URI | DCR: every host must be on the allowlist (claude.ai, claude.com, chatgpt.com, localhost; https except loopback). /authorize: exact match against the registered list, no redirect on mismatch. /token: must equal the URI used at /authorize | foreign host → 400 at registration; unregistered path on an allowed host → 400 with no Location; changed URI at /token → rejected |
| Auth code | 256-bit, stored hashed, 5 min TTL, single-use, bound to client_id and redirect_uri | replay → rejected; other client → rejected |
| Token expiry | access 1 h, refresh 30 d; expired rows purged | covered by load checks |
| Refresh rotation + reuse detection | each refresh issues a new pair; the old one is kept as `rotated`. **Presenting a rotated token revokes the whole grant** (OAuth 2.1 §4.3.1) and is audited | replay revokes the new tokens too |
| Revocation | `/revoke` endpoint (SDK); CLI `oauth revoke --agent/--client`; removing an agent from `agents.yaml` invalidates all its tokens at once | /revoke → 401 afterwards; CLI covered |
| Client registration | RFC 7591 DCR, capped at 100 clients, redirect allowlist; clients mean nothing without owner consent | foreign redirect rejected |
| Metadata discovery | RFC 9728 `/.well-known/oauth-protected-resource/mcp`; RFC 8414 `/.well-known/oauth-authorization-server` (S256 advertised); 401 carries `WWW-Authenticate: Bearer resource_metadata=…` | asserted |
| Audience (RFC 8707) | `resource` must equal `https://<host>/mcp` at /authorize; the stored token resource is checked on every request | foreign resource → error |
| Issuer (RFC 9207) | redirect carries `iss` exactly equal to the metadata issuer | asserted |
| Scope ↔ profile | the only scope is `memory`; unknown scopes rejected. **Permissions come from the agent profile the owner picks on the consent page** and are stored server-side with the token; the client can't choose or escalate them. Only profiles with `oauth: true` are offered | unknown scope → error; non-OAuth profile → 400 |
| Owner password | scrypt N=2^17, r=8, p=1 (OWASP), 16-byte salt, constant-time compare, file 0600, minimum 12 characters | asserted |
| Login rate limit | 5 wrong passwords per 15 min → 429 (global, single owner); every attempt audited | asserted |
| Consent page | `X-Frame-Options: DENY`, CSP `frame-ancestors 'none'`, `no-store`, no-referrer; shows client name **and redirect host**; request id is single-use, 10 min | asserted |

Remaining notes:
- AS metadata advertises `token_endpoint_auth_methods_supported: client_secret_post, client_secret_basic` (SDK default), not `none`. Public PKCE clients registered with `none` work (tested), ChatGPT's real DCR registration and token exchange worked (2026-12-03).
- The SDK's `/revoke` request model requires a `client_secret` field to be present (it may be empty) for public clients. This is an SDK quirk; server-side revocation is unaffected.
- The global password throttle can be used to lock the owner out for 15 minutes (DoS, not compromise). Accepted for single-user.
- Single factor (password). Option: put an upstream IdP with 2FA in front (FastMCP `OAuthProxy` with GitHub/Google) while keeping the profile choice. Not done, to avoid new features.
