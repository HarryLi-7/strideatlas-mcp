# 把 StrideAtlas MCP 接到你的 AI 助手

[返回首页](README.md) · [开启写入或归档](#如何开启写入和归档) · [排查问题](#常见问题) · [English](#english-setup) · [日本語](INSTALL.ja.md)

第一次安装，建议先查到一条自己认得的活动，再决定要不要加权限。已经能查活动、只想管理课程？直接看[如何开启写入和归档](#如何开启写入和归档)，无需重新登录或重装基础服务。

## 准备好电脑和源码

在运行 AI 客户端的电脑上，准备 Python 3.12–3.14（含 `venv` 和 `pip`）。以下命令里的 `python` 指这个解释器，例如 macOS 上的 `python3.14` 或 Windows 上的 `py -3.13`。

解压[源码 ZIP](https://github.com/HarryLi-7/strideatlas-mcp/releases/download/v0.1.0rc4/strideatlas-mcp-0.1.0rc4-source.zip) 到新目录，在同时包含 `install.py`、`INSTALL.md`、`pyproject.toml` 和 `src/garmin_mcp_cn/` 的文件夹里打开终端。`.whl` 单独使用时没有下文的安装脚本。

> **交给 AI 操作时：** 只用本人确认的仓库、版本或本地文件。记录标签或提交，有校验值时先比对，检查脚本和构建配置。不要猜地址、安装同名第三方包或上传文件。客户端或源码目录不明确时先确认。缺 Python 时说明来源并征得同意，保留系统 Python、PATH、镜像及安全设置。没有本机命令权限时，只提供操作指导。

## 1. 看清安装位置，再安装

先预览，这一步不改客户端：

```sh
python -I install.py
```

结果中的 `status` 为 `plan`（准备安装）或 `installed`（已安装）时，核对版本 `version`、程序路径 `executable`、`client_changes=false` 和 `access=read-only`。首次安装会联网下载依赖，并在个人目录创建独立的版本环境。确认路径和下载范围后执行：

```sh
python -I install.py --apply
```

退出码为 0、`status=ready`、`checked.source=synthetic`，说明程序能通过本地 MCP 通道回答模拟查询。同一版本再次执行会检查已有安装。此时还没验证佳明账号。

**下面用 `APP` 代表结果里的 `executable` 完整路径。** 请替换 `APP`，保留路径两侧的引号。比如检查程序时，macOS 用 `"/完整路径/strideatlas-mcp" doctor`，Windows PowerShell 用 `& "C:\完整路径\strideatlas-mcp.exe" doctor`。AI 调用时把路径作为单独一个参数传入。

<details>
<summary>我已经有独立虚拟环境，想自己用 pip 安装</summary>

激活一个全新的虚拟环境后，在源码根目录运行以下命令，跳过上面的安装器：

```sh
python -m pip install .
strideatlas-mcp demo
strideatlas-mcp verify
```

`demo` 用模拟设备和活动演示，不读账号。`verify` 会启动独立进程检查默认的 40 个查询工具。下文用 `strideatlas-mcp` 替换 `APP`，配置客户端仍然使用预览生成的绝对路径。

</details>

## 2. 在自己的电脑上登录

请先看[非官方访问的使用限制](NOTICE.md)和[哪些数据可能交给 AI](SECURITY.md)。如果安装结果的 `next_step` 为 `verify --online`，说明已有账号配置和令牌文件。本人同意后直接验证，成功就跳到第 3 步。

首次登录或已退出时，在自己的桌面打开：

```text
APP setup --gui
```

按账号注册地区选择。中国区在 Windows 选「是」，macOS 选「中国大陆」。如果没有图形窗口或缺少 Tk，在本人可见的本机终端运行 `APP setup`，中国区填 `cn`，国际区填 `global`。仅查询可输入 `0` 跳过选表；准备写入时请选对手表。

**登录由本人完成。** AI 应等用户操作结束，不截图、不代填、不读取令牌，也不要在后台终端索要密码或验证码。原账号重新登录要沿用原地区。另一账号用 `APP --profile second setup --gui`，以后每条命令都在 `APP` 后加 `--profile second`，包括配置与审批。

本人允许联网后执行：

```text
APP verify --online
```

看到 `status=ok` 和 `source=account`，说明程序通过独立进程读取了账号的设备列表。失败时保留现场，按[错误类型](#常见问题)排查，不反复登录或切换到模拟数据充当成功。

## 3. 把服务加到一个客户端

例如使用 OpenCode：

```text
APP config opencode
```

把 `opencode` 换成你的客户端：`claude-desktop`、`cursor`、`vscode`、`codex`、`claude-code`。其他支持本地 stdio 的客户端可用 `generic` 参考，再查对应官方文档。

`config` 只提供预览。先核对客户端、作用范围和 `garmin` 条目的差异，经本人确认后在本机私下备份，再添加这一项。不要输出整份配置、读取无关密钥或覆盖其他服务。相同条目可跳过；遇到同名不同配置、注释或未知格式，先停下来核实。

- **JSON 配置**：保留生成的完整程序路径和参数。不要指向解压临时目录。
- **OpenCode V2**：将条目合并到 `mcp.servers.garmin`，保留 `protocol: legacy` 以匹配当前 SDK。建议仅在运动项目启用。可用 `/mcps` 或 `opencode mcp list` 核对连接，参见[官方文档](https://opencode.ai/docs/mcp-servers)。
- **返回 `argv`**：这是给客户端命令行程序的参数列表。先按已安装版本的帮助核对参数，再按顺序逐个传入。Codex 可能注册到全局；Claude Code 的 `local` 范围与当前目录有关，请先进入指定项目。

## 4. 用一条活动检查接入

保存手头工作，按需重新加载客户端。找到 `garmin` 下的 `get_activities`。工具返回给客户端的字段可能比聊天里看到的多。本人同意后，在目标客户端试问：

> 请调用 garmin 的 get_activities，参数用 `{"limit":1}`。只告诉我最近一次活动的日期和时长，省略路线和设备信息。

请分别核对三件事：**程序**通过模拟检查，**账号**返回 `source=account`，**客户端**确实调用了目标服务并收到合法列表。空列表说明调用成功，但还没核对活动。可以先同步手表，或改查有记录的一晚睡眠。没有执行的步骤标记为「未验证」。

## 如何开启写入和归档

两个选项都改在客户端的 `garmin` **启动参数**里。先停掉同一账号的其他服务，保留原路径和 `--profile` 参数，按需要替换从 `serve` 开始的部分。每个参数单独占一项，修改后重新加载客户端。

| 想用的功能 | 从 `serve` 开始的参数 | 工具数 |
| --- | --- | ---: |
| 查询 | `["serve"]` | 40 |
| 查询、管理课程和活动 | `["serve", "--allow-write"]` | 44 |
| 查询、保存本地档案 | `["serve", "--archive"]` | 44 |
| 全部开启 | `["serve", "--allow-write", "--archive"]` | 48 |

例如默认账号的完整写入参数是 `["--profile", "default", "serve", "--allow-write"]`。如果客户端把程序和参数放在同一个数组里，保留最前面的程序路径。关闭权限时移除对应开关并重载。`APP config` 始终生成默认查询配置，`APP verify` 也只检查查询服务；新增权限请在客户端核对下列工具。

### 写入：先看变化，再由本人批准

这是实验功能。启动时会核对绑定的手表，即使只改活动备注也需要选表。之前跳过的用户，先停服务，在本机终端运行 `APP device`。

- `manage_custom_workout`：在本工具登记的自建跑步课程中创建、检查、修改、发送或删除课程。
- `schedule_custom_workout`：把已登记的课程排到指定日期。
- `manage_running_shoes`：管理跑鞋、活动关联、默认鞋和本地穿着记录。
- `edit_activity_metadata`：修改已完成活动的标题、备注、用力程度或感受。其他补充字段只记在本地。

例如，让 AI 用 `manage_custom_workout` **预览**一堂 30 分钟的跑步课。下面是工具参数，心率范围仅演示格式：

```json
{"action":"create","spec":{"name":"Easy 30","steps":[{"kind":"interval","seconds":1800,"hr":[120,140]}]},"dry_run":true}
```

1. 默认 `dry_run=true`，先检查预览。决定执行后，让 AI 以 `dry_run=false` 和新的唯一 `operation_id` 发起请求。
2. 收到 `approval_required` 时保持服务运行。本人另开终端，在同一账号下执行 `APP approve CODE`，把 `CODE` 换成此次返回的审批码。核对工具、参数和手表，确认无误才输入 `YES`。不要交给 AI 审批。
3. 从申请发起算起 **5 分钟内**，让 AI 原样重试一次，保留同一个 `operation_id`。批准只生效一次，换参数会替换待批准请求。发送后还要同步手表。超时且结果不明时，先查实际状态。

### 归档：把原始文件留在这台电脑

这是独立的实验功能。先阅读 [FIT SDK 协议说明](NOTICE.md)。确认接受后，在源码根目录用 **`APP` 同一虚拟环境里的 Python** 安装组件。安装器用户可在 `executable` 同一目录找到 `python`（Windows 为 `python.exe`），按上文的路径引用方式运行：

```sh
python -m pip install ".[archive]"
```

开启 `--archive` 后，可保存活动原始 ZIP/FIT（`archive_activity_original`）、单项活动接口数据（`save_activity_raw`）和最多 31 天的健康记录（`archive_daily_health_history`）。`sync_garmin_incremental` 用于增量同步，默认预览。**单项归档会直接写入本机文件**，无需开启佳明写入，也不经过上面的终端审批。请先确认存储位置和隐私风险。

## 升级、回退与移除

- **升级**：新旧版本共用 Python 模块名，分别安装在独立环境中。保留旧程序、启动参数及 `verify` 结果。新环境验证通过后，比对备份与当前配置，确认后只换 `garmin` 的程序路径。保留账号别名，已有写入、归档等自定义选项需逐项确认。旧命令 `fitbridge-mcp`、`garmin-mcp-cn` 仍可用。
- **回退**：经确认换回原路径，重载并验证旧服务。其他配置已有变化时不要整份恢复。程序回退不会撤销已执行的操作或恢复数据。
- **移除**：先停用该条目。本人另行确认后才用 `APP logout` 清除本地令牌。只删除确定不再引用的 `runtime-版本`，保留 `~/.garmin-mcp-cn/` 下的账号和个人归档。

## 常见问题

安装失败看 `status`，验证失败看 `reason`。退出码非零表示未通过。程序已安装时可先用 `APP doctor` 离线检查。

| 提示 | 先做什么 |
| --- | --- |
| `invalid_source` | 重新检查源码是否完整，`install.py` 与 `pyproject.toml` 应在同一目录。 |
| `python_required`、`venv_failed` | 核对解释器版本、`venv` 和目标目录写权限。 |
| `install_failed`、`missing_wheelhouse` | 检查网络、磁盘和包源。离线安装用 `python -I install.py --apply --offline WHEELHOUSE`，将末项替换为含构建依赖和对应平台依赖的目录。保留 TLS 校验。 |
| `unsafe_or_incomplete_target`、`unexpected_install` | 停止覆盖，确认目标路径、原有安装和版本。 |
| `unsafe_profile`、`incomplete_profile` | 停止操作，检查账号目录结构。不要读取、搬动或删除令牌。 |
| `sign_in_required` | 本人核对地区和账号别名后再登录。 |
| `connection_failed`、`timeout` | 先检查网络，保留登录状态。 |
| `rate_limited`、`profile_busy` | 限流时停止请求；账号忙时等操作结束，检查其他归档或写入进程。 |
| `unexpected_tool_permissions`、`device_query_failed` | 核对程序路径和默认查询入口，不要增加写入权限来排错。 |
| `handshake_failed`、`dependency_error` | 用 `APP doctor` 检查依赖。RC4 下载包在 Windows 全局 Python 下可能找不到命令，建议用上面的独立环境。 |
| `opencode_trust_required` | 本人检查项目配置、插件和命令后再决定是否信任，只选目标目录。 |

## English setup

1. On the computer running your AI client, extract the trusted source ZIP into a fresh folder. Check `install.py`, `pyproject.toml` and `src/garmin_mcp_cn/`. A wheel alone lacks the installer. Use Python 3.12–3.14. Never guess a repository URL or upload user files.
2. Run `python -I install.py`. Review the destination and dependency downloads. With consent, run `python -I install.py --apply`. Look for `ready` and `checked.source=synthetic`. Use the returned absolute `executable` as `APP`. For manual installation in a fresh, activated virtual environment, use `python -m pip install .` and `strideatlas-mcp verify` instead.
3. Review [privacy](SECURITY.md#privacy-checklist) and [terms](NOTICE.md). Follow `next_step`. If signed in, verify with permission first. Otherwise sign in privately with `APP setup --gui` or `APP setup` in a visible terminal. Choose `cn` for mainland China or `global` for international accounts. Enter `0` to skip watch selection for queries. Never capture credentials or the login window.
4. With consent, run `APP verify --online` and check `source=account`. Preview `APP config CLIENT` with `claude-desktop`, `cursor`, `vscode`, `opencode`, `codex`, `claude-code` or `generic`. Review scope, privately back up settings and merge only the approved `garmin` entry. Reload and test `get_activities` with `{"limit":1}` in that client. Report installation, account verification and the client query separately.
5. Keep `["serve"]` for queries. For another profile, place `--profile second` before each command. Stop other sessions for that profile before enabling optional features. Append each requested flag after `serve` in the client and reload.
6. For writes, select a watch with `APP device` if needed, then add `--allow-write`. Preview first. A real request requires `dry_run=false` and a unique `operation_id`. Keep the server running. On `approval_required`, personally run `APP approve CODE` under the same profile, check the parameters and watch, then type `YES` only if correct. Repeat the identical request within five minutes of the initial request. Check uncertain outcomes before retrying.
7. For archives, review the FIT agreement and run `python -m pip install ".[archive]"` from the source folder using the same environment as `APP`. Add `--archive`. Individual archive calls can immediately save sensitive files without terminal approval.
8. Remove a flag and reload to turn it off. Keep older versions in separate environments. To roll back, restore only the previous executable path and verify the connection. Preserve account and archive files.
