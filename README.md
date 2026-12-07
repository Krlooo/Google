<p align="center">
  <img src="assets/banner.svg" alt="antigravity-login: Google Antigravity OAuth 2.0 PKCE Login for Hermes" width="100%" />
</p>

<p align="center">
  <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.11+"></a>
  <img src="https://img.shields.io/badge/dependencies-0%20(stdlib%20only)-10B981?style=flat-square" alt="Zero Dependencies">
  <img src="https://img.shields.io/badge/auth-OAuth%202.0%20PKCE%20S256-4285F4?style=flat-square&logo=google&logoColor=white" alt="OAuth 2.0 PKCE S256">
  <img src="https://img.shields.io/badge/tests-29%20passed-22C55E?style=flat-square" alt="Tests Passing">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-94A3B8?style=flat-square" alt="MIT License"></a>
</p>

# antigravity-login

**Google Antigravity OAuth 2.0 PKCE login, replicated in the exact style of Hermes's Anthropic login (`hermes auth add anthropic --type oauth`).**

Authenticate your Google Antigravity account straight from the terminal with zero third-party dependencies, automatic local loopback capture (plus headless `--manual` paste mode), Cloud Code Assist project discovery (`loadCodeAssist` + `onboardUser`), auto-refresh, and `agy`-compatible credential storage so Hermes and `agy` can share one login seamlessly.

---

## Quick Start

Choose either **Option A** (paste one prompt directly into Hermes) or **Option B** (install from your terminal).

### Option A: One-Paste Prompt for Hermes

Copy and send this prompt to your Hermes Agent session:

```text
Install and configure `antigravity-login` from https://github.com/Krlooo/Google so I can authenticate Google Antigravity with OAuth 2.0 PKCE:

1. Install the package with `pip install git+https://github.com/Krlooo/Google.git` (or into the active Python environment).
2. Run `antigravity-login add` (or `antigravity-login add --manual` if running headless/over SSH) so I can sign in with my Google account.
3. Run `antigravity-login verify` to confirm the token, account email, Cloud Code Assist `project_id`, and `plan`.
4. Wire `antigravity-login token` as the dynamic token command (`key_cmd`) or use `antigravity_login.resolve_token()` / `to_hermes_pool_entry()` so Hermes automatically refreshes expired access tokens without manual re-login.
```

### Option B: Manual CLI Install

```bash
# Install directly from GitHub
pip install git+https://github.com/Krlooo/Google.git

# 1. Sign in (opens your browser and captures the callback automatically)
antigravity-login add

# 2. Verify live token + Cloud Code Assist project_id & plan
antigravity-login verify

# 3. Print a fresh Bearer token anytime (auto-refreshes if expired)
antigravity-login token
```

<details>
<summary>Install from a local clone (for development)</summary>

```bash
git clone https://github.com/Krlooo/Google.git
cd Google
pip install -e .
```

</details>

---

## CLI Commands

| Command | What it does |
|---------|--------------|
| `antigravity-login add` | Opens your browser, listens on `http://127.0.0.1:<port>/auth/callback`, exchanges the code with PKCE `S256`, discovers `email` / `project_id` / `plan`, and saves the credential (`0600`). |
| `antigravity-login add --manual` | Headless / SSH / Docker mode using `https://antigravity.google/oauth-callback`. Paste the redirect URL, `code#state`, or bare code back into the terminal. |
| `antigravity-login add --select-account` | Forces Google's account chooser (`prompt=consent select_account`), ideal when adding multiple accounts for a credential pool. |
| `antigravity-login status` | Reports `logged_in`, `expired`, `expiry`, `has_refresh_token`, `email`, `project_id`, and `plan` without hitting the network. |
| `antigravity-login verify` | Resolves a valid token (auto-refreshing if needed) and verifies it live against Google `userinfo` and `cloudcode-pa.googleapis.com/v1internal:loadCodeAssist`. |
| `antigravity-login refresh` | Forces a `refresh_token` exchange and atomically updates the credential file while preserving account metadata. |
| `antigravity-login token` | Prints a valid `access_token` to stdout (auto-refreshing when within 60 s of expiry), ready for `key_cmd` or shell scripts. |
| `antigravity-login proxy` | Runs an OpenAI-compatible localhost proxy (`--host`, `--port`, `--path`, `--model`) backed by the Antigravity login, so OpenAI-speaking clients (e.g. Hermes Agent) can use Antigravity models. |

All commands accept `--path <file>` to store or inspect credentials outside the default `agy` path (`~/.gemini/antigravity-cli/antigravity-oauth-token`).

---

## How It Works

```mermaid
sequenceDiagram
    actor User
    participant CLI as antigravity-login
    participant Google as accounts.google.com / oauth2.googleapis.com
    participant CCA as cloudcode-pa.googleapis.com

    CLI->>CLI: Generate PKCE S256 (verifier, challenge) + CSRF state
    CLI->>User: Open Google OAuth URL (loopback 127.0.0.1 or --manual)
    User->>Google: Authorize Antigravity scopes
    Google-->>CLI: Redirect with ?code=...&state=...
    CLI->>CLI: Validate state (RFC 6749 §10.12)
    CLI->>Google: POST /token (code + code_verifier + desktop client)
    Google-->>CLI: access_token + refresh_token + expires_in
    CLI->>CCA: POST /v1internal:loadCodeAssist (fallback: onboardUser)
    CCA-->>CLI: cloudaicompanionProject (project_id) + tier/plan
    CLI->>CLI: Atomic 0600 write (~/.gemini/antigravity-cli/antigravity-oauth-token)
```

### Wire Parity: Hermes Anthropic OAuth vs. Antigravity OAuth

| Component | Hermes Anthropic OAuth (`hermes auth add anthropic --type oauth`) | `antigravity-login` (`agy` Protocol) |
|-----------|-------------------------------------------------------------------|-----------------------------------------------|
| **OAuth flow** | Authorization Code + PKCE (`S256`) | Authorization Code + PKCE (`S256`) |
| **Client** | Claude Code public client (`9d1c250a-...`) | Antigravity desktop client (`1071006060591-...` + public desktop secret) |
| **Authorize host** | `https://claude.ai/oauth/authorize` | `https://accounts.google.com/o/oauth2/v2/auth` |
| **Token endpoint** | `https://platform.claude.com/v1/oauth/token` | `https://oauth2.googleapis.com/token` |
| **Callback** | Hosted paste (`code#state`) | Automatic loopback `http://127.0.0.1:<port>/auth/callback` **or** `--manual` (`https://antigravity.google/oauth-callback`) |
| **Post-login discovery** | None | Google `userinfo` + Cloud Code Assist `loadCodeAssist` / `onboardUser` |
| **Grant errors** | `AnthropicOAuthError.relogin_required` | `AntigravityOAuthError.relogin_required` (`invalid_grant`, `invalid_token`, `unauthorized_client`) |
| **Shared CLI layout** | `~/.claude/.credentials.json` | `~/.gemini/antigravity-cli/antigravity-oauth-token` |

---

## Hermes Integration

### 1. Zero-Patch Integration via `key_cmd`

Any Hermes route or tool that supports a dynamic token command can invoke:

```bash
antigravity-login token
```

It returns the cached access token immediately while valid, and transparently refreshes and persists a new token when within 60 seconds of expiry.

### 2. Python API (Native Hermes Provider / Pool)

`antigravity_login` mirrors the structure of Hermes's `agent/anthropic_credentials.py` so it can be imported directly into a Hermes provider or credential pool:

```python
from antigravity_login import (
    AntigravityOAuthError,
    resolve_token,
    to_hermes_pool_entry,
)

# Always returns a fresh access token (auto-refreshes and persists atomically)
try:
    access_token = resolve_token()
except AntigravityOAuthError as exc:
    if exc.relogin_required:
        print("Refresh token revoked. Run `antigravity-login add` to sign in again.")
    raise

# Ready-to-store Hermes credential-pool entry (includes email, project_id, plan, expires_at_ms)
pool_entry = to_hermes_pool_entry()
```

### 3. OpenAI-Compatible Proxy (Hermes as a Model Provider)

Hermes Agent connects to custom providers through any OpenAI-compatible `base_url` with a `chat_completions` transport. The proxy translates that schema into Antigravity's native `v1internal` API (Gemini-style `contents`) and relays responses back as OpenAI `chat.completion` / `chat.completion.chunk` objects, including streaming:

```bash
antigravity-login proxy --port 8787
```

Then point Hermes at it (zero patches):

```yaml
# ~/.hermes/config.yaml
providers:
  antigravity:
    base_url: http://127.0.0.1:8787/v1
    key_cmd: antigravity-login token
    transport: chat_completions
```

`GET /v1/models` lists the account's available models via `fetchAvailableModels` (with a documented static fallback when the inventory call fails). `POST /v1/chat/completions` accepts `{model, messages, stream?, max_tokens?, temperature?, top_p?, stop?, tools?}` and translates per the OpenAI→Gemini rules (system → `systemInstruction`, assistant → `model`, tool calls → `functionCall`/`functionResponse`, `max_tokens` → `maxOutputTokens`, etc.).

---

## Credential Storage & Security

Credentials are written atomically (`mkstemp` + `fsync` + `os.replace`, `0600` on POSIX) to `~/.gemini/antigravity-cli/antigravity-oauth-token`:

```json
{
  "token": {
    "access_token": "ya29....",
    "token_type": "Bearer",
    "refresh_token": "1//04....",
    "expiry": "2026-12-07T15:50:13.258900Z"
  },
  "auth_method": "consumer",
  "metadata": {
    "email": "you@example.com",
    "account_id": "...",
    "project_id": "aicode-consumers",
    "plan": "g1-pro-tier"
  }
}
```

- **`agy` compatible**: preserves the exact top-level `token` and `auth_method` contract used by the Antigravity CLI, while keeping discovered account metadata intact across token refreshes.
- **Zero-network secret leakage**: tokens are never logged or printed by `add`, `status`, `refresh`, or `verify` (only `token` prints the Bearer token to stdout).
- **Environment overrides**: override the default public desktop client anytime via `ANTIGRAVITY_OAUTH_CLIENT_ID` and `ANTIGRAVITY_OAUTH_CLIENT_SECRET`.

---

## Development & Testing

All 41 tests run in ~2 seconds against local fake HTTP servers (`http.server`) with **zero external network calls**:

```bash
python -m pytest -v
```

### Checklist

- [x] Antigravity OAuth 2.0 PKCE (`S256`) with public desktop client credentials
- [x] Automatic local loopback callback (`127.0.0.1:<ephemeral>/auth/callback`) + headless `--manual` paste mode
- [x] Google `userinfo` + Cloud Code Assist `loadCodeAssist` / `onboardUser` project discovery
- [x] Atomic `0600` `agy`-compatible persistence with metadata-preserving refresh
- [x] OpenAI-compatible proxy (`/v1/models`, `/v1/chat/completions`, streaming) for Hermes Agent and other OpenAI-speaking clients
- [x] Live end-to-end verified (`add`, `status`, `refresh`, `verify`) against real Google OAuth & Cloud Code Assist

---

## License

[MIT](LICENSE)
