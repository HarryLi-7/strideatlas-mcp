# StrideAtlas MCP · Ask your AI about your fitness and health data

An unofficial MCP server for Garmin Connect. Use `strideatlas-mcp`; the legacy aliases `fitbridge-mcp` and `garmin-mcp-cn` remain available. Install in a fresh virtual environment to avoid overwriting an older installation.

“How often did I run last week? How far did I go, and how long did the first two laps of my longest run take?”

**Public preview `0.1.0rc4`.** Intended for mainland China accounts on macOS and Windows. Use your existing account. No Personal API key or separate AI skill is required.

[中文](README.md) · [Installation guide](INSTALL.md#english-checklist) · [Security](SECURITY.md) · [Third-party terms](NOTICE.md) · [License](LICENSE) · [Changes](CHANGELOG.md)

## Install with an AI assistant

Extract the trusted source ZIP. Give an assistant with local shell access the folder containing `INSTALL.md` and `install.py`, then say:

> Follow INSTALL.md to install StrideAtlas MCP for my current AI client. Keep it read-only and preserve existing settings. Show me the changes first and wait for confirmation. I’ll sign in locally. Report installation, account verification and a real client query separately.

This unofficial client connects to Garmin from your computer. Tool results may expose health and location data to your AI provider. Review the terms and privacy settings first. Never send credentials, MFA codes or tokens in chat.

1. Confirm the installation path and dependency downloads. The installer leaves client settings untouched.
2. Sign in privately. For a mainland China account choose **Yes** on Windows or **中国大陆** on Mac. Enter `0` to skip watch selection. An existing valid sign-in can be reused.
3. Review the proposed client entry. Once connected, ask for the date and duration of your latest activity and compare with Garmin Connect. The offline demo uses synthetic data.

## Try asking

- “How many kilometres did I run this month, broken down by week?”
- “Which active shoes have the most recorded distance?”
- “Over the last seven nights, how much did I sleep on average? How many nights had HRV data?”
- “What’s on tomorrow’s calendar and Coach plan? Flag any overlap.”

<details>
<summary>Manual setup and client configuration</summary>

From the source directory in an activated Python 3.12–3.14 virtual environment:

```sh
python -m pip install .
strideatlas-mcp demo
strideatlas-mcp verify
strideatlas-mcp setup --gui
strideatlas-mcp verify --online
strideatlas-mcp config opencode
```

Use `cn` for mainland China or `global` for international accounts. Enter credentials and MFA privately in the local dialog or terminal. Select a watch by number or skip with `0`. For another account run `strideatlas-mcp --profile second setup` and include `--profile second` before every command for that account.

Configure your MCP client to launch `strideatlas-mcp` with `["serve"]` over stdio. Use the full executable path if needed. Read-only processes share a profile by serializing calls and rechecking credentials per call. Archive and write modes require exclusive access. `logout` removes local tokens only.

The last command previews an OpenCode V2 entry. Choose the matching client in the [installation guide](INSTALL.md). Use `strideatlas-mcp setup` in a visible terminal if the dialog is unavailable.

</details>

<details>
<summary>Query details and experimental permissions</summary>

Default: 40 read tools. Dates use YYYY-MM-DD. Aggregated training snapshots and archives use UTC+8 in both regions. Some output is in Chinese. Archive and write features are experimental and disabled by default.

Alpha 5 adds `get_shoe_mileage` (all associated activities, up to 20 shoe lookups, active by default), `get_running_totals` (activity-local dates, UTC+8 fallback), `get_wellness_trend` (separate valid-day counts) and `get_training_day` (calendar and Coach may overlap). Both range reports accept 1–31 days inclusive. Treat partial totals and rankings as incomplete.

Alpha 4: `get_daily_training_snapshot` accepts `view="wellness"` for a single day's metrics without history or activities (RHR from daily stats or sleep only), `view="summary"` for compact trends, load and running totals, or `view="full"` (default) for details. `request_count` counts SDK calls inside the snapshot, excluding login.

- After reviewing the FIT license, install `python -m pip install ".[archive]"` and add `--archive` to permit local storage of sensitive health and GPS data, including original activity files.
- Add `--allow-write` to enable four management tools. A registered watch is required. Review the default preview. For a real change, specify `dry_run=false` and a unique `operation_id`. When asked, keep the server running, use `strideatlas-mcp approve CODE` in a separate terminal for the same profile, review all parameters, then type `YES` and repeat the exact call within five minutes. Changed requests supersede pending approval. Delivery means queued until device sync.

Try `demo` before logging in. It calls two read tools with synthetic data and never accesses your account. Once connected, ask for your three most recent activities (`get_activities`, `{"limit":3}`) or an HRV trend from `get_daily_training_snapshot`.

Use a private OS account. Files in `~/.garmin-mcp-cn/` are unencrypted; never share them. Only use trusted clients: software with local file access can bypass terminal approval.

New project code is licensed under [0BSD](LICENSE), allowing any use, modification and redistribution without attribution. Third-party dependencies and upstream code retain their own licenses and notices; see [NOTICE.md](NOTICE.md).

</details>

RC 4 passed automated installation, full tests and permission checks in isolated macOS and Windows environments; no real account was accessed. Live natural-language tests used RC 1 with Windows OpenCode. Other client previews do not establish live compatibility. International accounts, real MFA and live writes remain unverified.
