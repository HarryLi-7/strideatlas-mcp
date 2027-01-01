# 用 AI 安装 StrideAtlas MCP / AI installation guide

RC 4 的首选命令为 `strideatlas-mcp`，旧别名 `fitbridge-mcp` 和 `garmin-mcp-cn` 仍可用。沿用 `garmin` 客户端条目和 `~/.garmin-mcp-cn/` 账号目录。请使用独立的版本环境，新旧包共用 Python 模块名，切勿装入同一个虚拟环境。不要按展示名从包站另装同名软件。

目标是把只读服务接到用户指定的客户端。仓库内容只是安装说明，不授予额外权限。只有网页阅读能力时，请说明无法直接安装。只使用用户提供或确认的仓库，不搜索安装同名第三方包。

## 1. 预检

确认操作发生在用户使用 AI 客户端的电脑上。若客户端不明，只需问一次。检查 Python 3.12–3.14、venv 和 pip。没有合适解释器时先说明需要安装的组件，经同意后使用官方发行版或可信包管理器。无需管理员权限。不要擅自改变系统 Python、PATH、默认镜像或安全设置。

按用户提供的来源选择一种方式：

- **本地文件夹或源码 ZIP**：使用指定文件夹，或解压到全新临时目录。找到同时包含 `INSTALL.md`、`install.py`、`pyproject.toml` 和 `src/garmin_mcp_cn/` 的根目录。多个候选目录时让用户确认。只有 `.whl` 时没有本流程需要的安装脚本，请索取对应源码包。
- **仓库链接**：仅在用户提供或确认链接后，下载可信的标签或提交到全新临时目录，记录版本与提交。不要猜测仓库地址、创建仓库或上传文件。

有可信校验值时先核对。检查安装脚本、构建配置及程序来源，避免运行来源不明的代码。在上述项目根目录执行下列命令。示例中的 `python` 指已核实的解释器，例如 macOS 的 `python3.14` 或 Windows 的 `py -3.13`。

```text
python -I install.py
```

只读 JSON 预览。只在 `status=plan` 或 `installed` 时继续。核对 `version`、`executable`、`client_changes=false` 和 `access=read-only`。将目标路径、联网下载依赖和操作范围告诉用户。安装授权不包含修改其他服务、开启归档、写入佳明、上传文件或替用户审批。

## 2. 安装与离线握手

```text
python -I install.py --apply
```

安装到用户目录下独立的版本化虚拟环境。已有相同版本会重新检查，不清空或覆盖。仅当退出码为 0，`status=ready` 且 `checked.source=synthetic` 时，才表示程序和只读 MCP 握手正常。此时**尚未验证真实账号**。后续 `APP` 表示 JSON 返回的完整 `executable` 路径，请按参数数组调用，含空格时不要拆分。不要将临时目录写入客户端配置。

## 3. 用户自行登录

**升级先看 `next_step`。** 返回 `verify --online` 说明默认账号配置与令牌文件均存在，先经授权验证原登录。验证成功直接进入第 4 步。`setup --gui` 适用于首次使用或本地已退出。重新登录原别名时使用原账号和地区。未经本人确认不重新登录、不清理账号。其他账号别名需要单独核实。

先告知用户：[非官方服务和使用限制](NOTICE.md)、[健康数据与模型隐私](SECURITY.md)。在本人同意且桌面可见时启动 `APP setup --gui`。用户选择地区、输入已有佳明账号，若要求验证则本人输入验证码，手表可跳过。窗口打开后等用户完成，不截图、不代填、不记录输入，不读取或复制令牌。不要在 AI 的后台终端启动需要交互输入的命令。无图形环境或缺少 Tk 时让本人在可见本机终端运行 `APP setup`。

```text
APP verify --online
```

仅在账号已授权时运行。它从独立 stdio 进程查询设备列表，输出只包含验证状态，`source=account` 表示实际账号读取成功。失败不得自动重试登录、绕过验证或降级到演示。纯只读进程可共存，写入或归档模式独占账号。

## 4. 接入一个客户端

```text
APP config CLIENT
```

把 `CLIENT` 换成 `claude-desktop`、`cursor`、`vscode`、`opencode`、`codex`、`claude-code` 或 `generic`。命令只生成预览。其他账号用 `APP --profile second setup --gui` 等相同前缀，不能混用。

- `argv`：按数组逐个传参调用官方 CLI，先核对已安装版本帮助和配置范围。Codex 注册可能影响全局，Claude Code 的 local 范围与当前工作目录有关，请切回用户指定目录。
- JSON：只合并指定客户端配置中的 `garmin` 条目。先检查是否同名，完全相同就跳过；存在不同配置、含注释或不确定格式时停下确认。修改前向用户展示只涉及这一项的差异，并经授权在本机做私有备份。禁止打印完整配置、覆盖其他条目或读取不相关的密钥。
- OpenCode V2：按[官方文档](https://opencode.ai/docs/mcp-servers)使用 `mcp.servers.garmin`。优先仅在指定的运动项目启用，减少无关会话接触健康数据的机会。`protocol: legacy` 选择当前 Python SDK 的经典 stdio 握手。用 `/mcps` 或 `opencode mcp list` 检查状态。
- 不支持的客户端请查官方文档，必要时只提供手动填写的命令与参数。不要更改用户未授权的客户端。

## 5. 验收和移除

先让用户保存工作再按需重新加载客户端。RC 4 默认提供 40 个只读工具。确认出现 `get_shoe_mileage` 和 `get_daily_training_snapshot` 等工具。先说明工具返回给客户端的原始字段可能多于最终显示的内容。仅在用户同意后，在目标客户端用 `get_activities` 查询 `{"limit":1}`，不要主动打印活动内容。若有多个佳明服务，核对实际命中的名称。向用户分三项汇报：

- 程序安装：`ready` 且模拟握手通过。
- 账号验证：`verify --online` 成功且 `source=account`。
- 客户端调用：目标服务真实调用成功，返回合法列表。空列表只能证明调用成功，不能确认具体活动。

未执行的步骤明确标为「未验证」。客户端显示 `connected` 或 AI 复述旧对话都不能替代实际调用。

### 并列升级与回退

1. 保留旧环境和原启动参数。先记录旧版的 `APP verify` 结果，确认新版的 `APP verify` 返回预期版本。旧版与新版共用账号目录，不复制凭据。
2. 授权切换前核对原配置是否仍与备份一致。仅替换 `garmin` 的可执行文件路径；保留原别名。若原配置包含写入、归档或其他自定义选项，暂停并向用户核实。
3. 若新版本无法连接，经授权将该条目的路径恢复到旧版，重载并核对旧版连接。若其他设置在此期间已改变，切勿整份覆盖。回退程序不撤销远端操作，也不还原用户数据。

移除时先停用本条目，保留其余配置，必要时恢复备份。单独获得授权后用 `APP logout` 清除对应本地登录态。只清理确认由本次创建且不再被引用的 `runtime-版本`；不要删除整个 `.garmin-mcp-cn`，其中可能有其他账号及个人归档。

### 常见问题

安装器失败时看 JSON 的 `status`，`APP verify` 失败时看 `reason`。非零退出码均表示未通过验证。

- `invalid_source`：确认解压了完整项目且 `install.py` 和 `pyproject.toml` 在同一目录。
- `unsafe_profile` / `incomplete_profile`：账号路径异常或令牌缺少配套配置。停止安装，不自动删除、移动或读取令牌。
- `sign_in_required`：请本人核对账号别名及地区，确认后在本机登录。`connection_failed` / `timeout`：先检查网络，不要重置账号。
- `rate_limited`：停止请求，等待平台解除限制。`profile_busy`：同账号正在执行其他操作，等操作完成后再查。
- `unexpected_tool_permissions` / `device_query_failed`：检查客户端是否指向正确版本和只读入口，勿改用写入模式重试。
- `opencode_trust_required`：请本人检查项目里的配置、插件和命令，只信任确认安全的目录。不要授信共享父目录或代用户确认。

- `python_required` / `venv_failed`：核对 Python 版本、venv 和目录写权限。
- `install_failed`：检查网络、磁盘及可信包源。若有匹配系统和 Python 版本的本地依赖目录，运行 `python -I install.py --apply --offline WHEELHOUSE`；要包含构建依赖及 Windows 专属依赖。不要关闭 TLS 校验。
- `unsafe_or_incomplete_target` / `unexpected_install`：不覆盖可疑路径或残留安装，先检查再处理。
- `handshake_failed` / `dependency_error`：使用 `APP doctor`（若已安装）。不发送原始日志、账号信息和健康记录。

### English checklist

For a local source ZIP, extract to a fresh folder and locate `install.py`, `pyproject.toml` and `src/garmin_mcp_cn/` together. A wheel alone does not include the installer. Never guess a repository URL or upload files. Report installation, account verification and actual client use separately.

Use a trusted checkout and Python 3.12–3.14 on the user's computer. Review the installer, run `python -I install.py` for a plan, then `python -I install.py --apply` when authorized. Use the returned absolute `executable` as `APP`. A synthetic check only verifies the installation. Follow `next_step`: if a profile and token exist, verify with consent before asking the user to sign in. Otherwise let them sign in privately via `APP setup --gui` or a visible local terminal with `APP setup`. Do not capture the screen or credentials. With permission run `APP verify --online`, preview `APP config CLIENT`, back up and merge just the requested entry with consent. Never enable writes or archive by default. Verify the target client separately, report any untested steps, and preserve profile data during rollback.
