# Antigravity Workbench

[简体中文](./README.md) | English

> An all-in-one local Web workbench for Antigravity: seamless multi-account switching, real-time model quota monitoring with automated conditional triggers, deep project & conversation management (including context editing and lossless cloning), and visual Skills & MCP server management.

## Features

- **Multi-Account Management & One-Click Hot Switching**
  - Add accounts via Google OAuth login, manual `refresh_token` entry, or one-click host scanning from local `cockpit-tools` data directories (with built-in AES-256-GCM decryption support).
  - Switch active Antigravity accounts in one click: refreshes OAuth tokens, gracefully closes and relaunches Antigravity, and syncs credentials across Windows Credential Manager (`gemini:antigravity`), desktop fallback token files, CLI tokens, and legacy `state.vscdb`.
- **Real-Time Quota Monitoring & Automated Task Triggers**
  - Polls and aggregates `gemini:5h`, `gemini:weekly`, `claude:5h`, and `claude:weekly` quota buckets and reset timestamps, with interactive 10h / 3d / 7d / 30d historical trend charts.
  - Triggers custom shell command sequences upon quota conditions (`increased`, `reset_to_100`, `gte`, `lte`) with priority ordering, global or per-account cooldowns, and secondary anti-glitch verification polls.
- **Deep Project & Conversation Management**
  - Aggregates local Antigravity sessions by project (active, archived, running status, step count, checkpoint count) with drag-and-drop project pinning, custom naming, project hiding/restoring, and workspace path migration (with optional disk folder move and automatic SQLite/Protobuf URI rewriting).
  - Supports archiving/restoring, cross-project session moves, **lossless conversation cloning** (rewriting internal UUIDs and trajectory references), and per-conversation token usage, cache hit rate, and TPS analytics.
  - Inspect and directly edit `USER_INPUT`, `PLANNER_RESPONSE`, and `CHECKPOINT` summary steps on idle sessions with automatic pre-write SQLite backups.
- **Skills & MCP Server Visual Center**
  - Browse and manage both global (`~/.gemini/config`) and workspace-scoped (`.agents/skills`) Skills — create, edit `SKILL.md` inline, toggle enable/disable, import local folders, or assign skills across projects.
  - Manage `stdio` and `http` MCP servers in `mcp_config.json` visually with JSON snippet batch import, enable/disable toggling, automatic config backups, and one-click JSON-RPC `initialize` handshake & `tools/list` probing.
- **Full Bilingual UI (`中文 / EN`)**
  - Instant zero-reload Chinese / English switcher in the top bar with `localStorage` persistence, `X-Lang` backend error localization, and bilingual log rendering.

## Requirements

- **OS**: Windows 10 / 11 (Windows Credential Manager integration and process lifecycle hooks are tailored for Windows)
- **Python**: Python 3.8+

## Quick Start

1. **Clone the repository**
   ```bash
   git clone https://github.com/czr27/antigravity-workbench.git
   cd antigravity-workbench
   ```

2. **Install dependencies**
   ```bash
   pip install -r requirements.txt
   ```

3. **Configure OAuth Credentials (Required for OAuth login & token refresh)**
   Copy [`oauth_config.example.json`](./oauth_config.example.json) to `oauth_config.json` and fill in your OAuth client credentials (or set environment variables):
   | Config Key / Environment Variable | Description | Placeholder |
   | :--- | :--- | :--- |
   | `client_id` / `ANTIGRAVITY_OAUTH_CLIENT_ID` | Google OAuth Client ID | `YOUR_GOOGLE_OAUTH_CLIENT_ID.apps.googleusercontent.com` |
   | `client_secret` / `ANTIGRAVITY_OAUTH_CLIENT_SECRET` | Google OAuth Client Secret | `YOUR_GOOGLE_OAUTH_CLIENT_SECRET` |

   > Runtime accounts, scheduled tasks, and logs are saved locally in `data.json` (see [`data.example.json`](./data.example.json) for schema), and database edits automatically create rolling backups in `backups/`. All local personal data and backups are excluded via `.gitignore`.

4. **Launch the Workbench**
   Double-click `run.bat` or run:
   ```bash
   python app.py
   ```
   Open `http://127.0.0.1:63721` in your browser.

## Running Tests

```bash
python -m unittest discover -s . -p "test_*.py"
```

## Project Structure

```text
antigravity-workbench/
├── app.py                        # FastAPI server & REST API endpoints (default port 63721)
├── antigravity_switcher.py       # Windows Credential Manager I/O, state.vscdb sync & process restart
├── oauth_client.py               # Google OAuth URL builder, code exchange & token refresh
├── host_importer.py              # Local cockpit-tools scanner & AES-256-GCM account decryptor
├── quota_fetcher.py              # Cloud Code quota polling & 5h/weekly bucket aggregation
├── scheduler.py                  # Periodic refresh loop, anti-glitch recheck, cooldowns & triggers
├── conversation_service.py       # Project/session management, cloning, Protobuf context editor & metrics
├── skill_mcp_service.py          # Global/project Skills manager & MCP config/handshake tester
├── i18n.py                       # Per-request backend i18n helper (X-Lang / Accept-Language)
├── static/
│   ├── index.html                # Single-page Web UI dashboard
│   └── i18n.js                   # Frontend bilingual dictionary & live language switcher
├── oauth_config.example.json     # Sanitized OAuth client config template
├── data.example.json             # Sanitized runtime store schema template
├── requirements.txt              # Python package dependencies
├── run.bat                       # Windows quick-launch script
└── test_*.py                     # Unit test suite
```

## Changelog

### v1.1.0 (2026-11-27)
- **Added**: Full Chinese / English (`中文 / EN`) bilingual internationalization across the Web UI and backend APIs, with top-bar instant switching, `localStorage` persistence, and bilingual log rendering.
- **Added**: Per-project and per-conversation total token usage and average cache hit rate statistics (with `mtime + size` transcript caching), plus ascending/descending token sorting.

### v1.0.0 (2026-11-27)
- Initial release featuring Antigravity multi-account hot switching, host account import, 5h/weekly quota monitoring and historical charts, anti-glitch conditional task triggers, deep project & conversation management (pinning, renaming, hiding, path migration, cloning, context editing, token/TPS metrics), and visual Skills & MCP server management with live handshake probing.

## Support & Sponsor

If you find this project helpful, please consider giving it a **⭐ Star** in the top-right corner! Your support keeps this project alive and growing. You can also buy the author a coffee via WeChat Sponsor ☕:

<p align="center">
  <img src="https://raw.githubusercontent.com/czr27/.github/main/assets/wechat-sponsor.jpg" width="260" alt="WeChat Sponsor QR Code" />
</p>
