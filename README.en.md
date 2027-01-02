# StrideAtlas MCP

**Review a run with your AI assistant, then send the next workout to your Garmin watch.**

StrideAtlas MCP connects an AI client on your computer to Garmin Connect. You can look up laps, compare heart rates and talk through a training plan in the same conversation. You start with read access. Enable **writes** to save a workout, put it on your calendar or queue it for your watch. Enable **local archives** separately to keep original files on your computer.

[中文](README.md) · [日本語](README.ja.md) · [Install and choose permissions](INSTALL.md#english-setup) · [Privacy](SECURITY.md#privacy-checklist) · [Changes](CHANGELOG.md) · [Terms](NOTICE.md)

## Try it after an interval session

Sync your watch after a session of five 800 m repeats. Start with the question you had on the way home:

> How much slower were my last two reps than my first two? Show time and average heart rate for each rep. List recoveries separately and flag any laps you can’t match.

> Put the last seven nights of sleep and overnight HRV side by side. Leave gaps where the watch missed a reading.

> For next time, sketch a 15-minute warm-up, four 800 m reps with two minutes of jogging between reps, and a 10-minute cool-down. Show me the steps before saving anything.

The default 40 tools cover the data you need for that conversation. Your AI assistant interprets the results. With writes enabled, ask for a preview of the Garmin workout. Check the steps before approving creation, scheduling or delivery. **Queued** means you still need to sync and check the watch.

## What else can I do?

| Task | Example | Access |
| --- | --- | --- |
| Track mileage | “Break down last month’s running by week. Exclude walks.” | Default |
| Check tomorrow’s session | “Compare my calendar with Garmin Coach. Flag duplicates.” | Default |
| Review shoes | “Which active shoes have the most distance in Garmin?” | Default |
| Manage workouts | “Preview shortening the easy run we created from 40 to 30 minutes.” | Writes |
| Correct a run | “Preview changing the shoes on last night’s run and adding a note.” | Writes |
| Save a race | “Keep the original activity file on this computer.” | Local archives |

You can create, edit, delete, schedule and send custom running workouts registered by this tool. For completed activities, supported edits include the title, description, perceived effort and feel. A default shoe assignment alone cannot tell you which pair you wore.

## Get started

Public preview `0.1.0rc4` targets mainland China accounts on Windows and macOS. You’ll need Python 3.12–3.14, your existing Garmin account and an AI client that supports local MCP servers. No personal API key or additional skill is required. Some results are in Chinese.

1. Extract the [source ZIP](https://github.com/HarryLi-7/strideatlas-mcp/releases/download/v0.1.0rc4/strideatlas-mcp-0.1.0rc4-source.zip). Open the folder containing `install.py` in an assistant that can run local commands, or follow the [manual instructions](INSTALL.md#english-setup).
2. Give the assistant this request:

   > Follow INSTALL.md to connect StrideAtlas MCP to my current client. Show me the installation path, downloads and proposed settings first. Wait for my approval. Keep existing settings and start with read access. I’ll sign in privately. Check the installation, account connection and a real query in this client separately.

3. Sign in locally. Enter `0` to skip watch selection for queries. Ask for the date and duration of your last activity and compare them with Garmin Connect.

**Before signing in:** this unofficial project contacts Garmin. Your AI provider may receive health data, device identifiers and locations. Review the [terms](NOTICE.md) and [privacy checklist](SECURITY.md#privacy-checklist). Keep passwords, verification codes and tokens out of chat.

<details>
<summary>How to interpret the numbers</summary>

- `get_activities` with `{"limit":3}` returns the latest three activities across sports. Filter and page for runs. `get_workouts` lists templates; `get_training_day` shows calendar and Coach entries, which can overlap.
- `get_running_totals` uses activity-local dates with a UTC+8 fallback. Sum metres before converting to kilometres. `get_wellness_trend` counts valid nights separately for sleep and HRV. Each report accepts 1–31 days. Later syncs can change historical results.
- `get_shoe_mileage` checks up to 20 shoes, active by default. Associated distance can include other sports. A `partial` result leaves the ranking uncertain.
- `get_daily_training_snapshot` offers `wellness` for a single day, including resting heart rate from daily or sleep records. `summary` includes load, 72-hour activity totals and 7/28-day running trends. It makes the same queries as `full`, the default detailed view.
- For Body Battery, use `last_sample_local` for the measurement time. `interval_end_local` marks the end of a window. Missing values remain `null`. `request_count` counts SDK calls within the snapshot, excluding sign-in. Snapshots and archives use UTC+8 in both regions. Use `YYYY-MM-DD` dates and months 1–12.

</details>

## What has been tested?

RC4 has had offline installation and simulated tests on macOS and Windows. Live conversational testing used RC1 with OpenCode on Windows. Live RC4 sign-in, MFA, international accounts and writes remain unverified. Configuration previews for other clients do not establish live compatibility.

New code is available under [0BSD](LICENSE), with no attribution required. StrideAtlas MCP uses [python-garminconnect](https://github.com/cyberjunky/python-garminconnect) and grew out of [Taxuspt/garmin_mcp](https://github.com/Taxuspt/garmin_mcp). Arguments and responses may differ. See [third-party notices](NOTICE.md) for upstream and FIT SDK terms.
