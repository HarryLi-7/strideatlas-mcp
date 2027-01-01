# StrideAtlas MCP · 用 AI 查询运动与健康数据

连接 Garmin Connect 与 AI 的非官方 MCP 服务。用自然语言查询跑量、睡眠、心率和训练计划。

在支持 MCP 的 AI 客户端里直接问：「上周我跑了几次、多少公里？最长的那次，前两圈各跑了多久？」

**公开预览版 `0.1.0rc4`。** 面向 Windows 和 macOS 上的佳明中国区账号。默认只读，用已有账号即可，无需新账号、个人 API 密钥或额外 Skill。

[English](README.en.md) · [AI 安装指南](INSTALL.md) · [安全与隐私](SECURITY.md) · [第三方条款](NOTICE.md) · [许可证](LICENSE) · [版本记录](CHANGELOG.md)

## 让 AI 帮我安装

解压可信的源码 ZIP，把含有 `INSTALL.md` 和 `install.py` 的文件夹交给**能在这台电脑上运行命令的 AI**。复制下面这段话即可。只有聊天权限的 AI 可以指导你操作，无法直接安装。

> 请按项目里的 INSTALL.md，帮我把 StrideAtlas MCP 接入当前 AI 客户端。只开查询，保留已有设置。先告诉我要改什么，等我确认。我会自己登录。最后请分别确认程序安装、账号连接和客户端实际查询是否成功。

**登录前请留意：** 这是非官方客户端。程序在本机运行，查询需要连接 Garmin，AI 服务商也可能收到健康和位置数据。请先查看[使用限制](NOTICE.md)，只在可信客户端和需要的项目中启用。**密码、验证码和登录令牌都不要发到聊天里。**

1. **确认安装范围。** AI 会检查 Python 环境、展示安装路径，并说明需要下载的依赖。安装程序不会自动改客户端配置。
2. **本人登录。** 在「StrideAtlas MCP · 本机登录」窗口按账号注册地区选择。中国区账号在 Windows 点「是」，在 Mac 点「中国大陆」。只查数据时，选表输入 `0` 即可跳过。升级后若已有有效登录，可以跳过这一步。
3. **确认接入并试问。** 查看 AI 准备添加的 `garmin` 配置。接入后试问：「请只查佳明里我最近一次活动的日期和时长，不显示路线或设备编号。」与 Garmin Connect 对照。离线演示成功只说明程序能运行。

遇到错误？先看[常见问题](INSTALL.md#常见问题)。若没有最近活动，可改查已同步的某晚睡眠。若结果缺失，先确认手表已同步。

## 可以直接这样问

- **跑量**：「这个月跑了几次、多少公里？按周列出来，步行不算。」
- **跑后复盘**：「列出上次跑步每圈的距离、用时和平均心率。」
- **睡眠和恢复**：「最近七晚我平均睡了多久？夜间心率变异性（HRV）有几天有效？」
- **跑鞋**：「还在用的鞋里，哪双关联的活动里程最多？」
- **训练日历**：「明天日历和教练计划里各有什么课？同一门课别重复算。」

<details>
<summary>查询范围、统计口径与工具参数</summary>

默认有 40 个只读工具，另可查询设备、个人纪录、训练负荷及已保存的课程。历史数据可能随后续同步更新。以下四个汇总工具适合常见问题。

- `get_shoe_mileage`：默认统计在用跑鞋的佳明关联活动里程，包括关联的非跑步活动。每次最多查 20 双，结果为 `partial` 时不应确定最高排名。
- `get_running_totals`：按活动本地日期统计 1–31 天的跑量和次数。子区间可直接汇总每日米数，最后换算公里。日期缺失时使用 UTC+8 时间回退。
- `get_wellness_trend`：查询 1–31 天的睡眠和夜间 HRV，分别统计有效天数及均值。
- `get_training_day`：按日期并列显示日历与教练计划。同一课程可能出现在两个来源；已保存模板仍用 `get_workouts` 查询。

`get_daily_training_snapshot` 支持三个视图（日期按 UTC+8）：

身体电量末值的采样时间看 `last_sample_local`，无法匹配时为 `null`。`interval_end_local` 仅表示数据区间结束时间。

- `wellness`：单日睡眠、HRV、静息心率、压力、身体电量和最近上传时间。跳过趋势和活动查询，静息心率仅使用日统计与睡眠来源。
- `summary`：增加负荷、近 72 小时活动合计、7/28 天跑量和趋势统计，省略逐日行及活动明细。请求范围与完整版相同。
- `full`（默认）：保留完整明细。`request_count` 仅统计快照内部 SDK 方法调用，不含登录；缺测保留 `null`。

「最近三次活动」对应 `get_activities`，参数 `{"limit":3}`。如只查跑步，需按活动类型筛选并按需翻页。

</details>

## 手动安装与高级选项

<details>
<summary>手动安装、验证与客户端配置</summary>

在源码目录内使用已激活的独立 Python 3.12–3.14 虚拟环境。仅安装可信源码，不要从包管理平台搜索同名项目。

```sh
python -m pip install .
strideatlas-mcp demo
strideatlas-mcp verify
```

`demo` 只调用模拟设备和活动，不联网、不读取用户目录。可在授权前验证安装：

```text
离线模拟 / Simulated data. Read tools: 40
get_devices [{"deviceId":1,"displayName":"Demo watch"}]
get_activities [{"activityId":1,"distance":3000,"duration":1200}]
```

本人同意连接账号后在本机运行以下命令。示例客户端为 OpenCode V2；其他客户端名称见[接入指南](INSTALL.md#4-接入一个客户端)。

```sh
strideatlas-mcp setup --gui
strideatlas-mcp verify --online
strideatlas-mcp config opencode
```

`config` 仅生成预览。备份后仅合并目标客户端对应的 `garmin` 条目，使用预览中的完整程序路径。没有图形环境时可在自己的终端运行 `strideatlas-mcp setup`。`strideatlas-mcp doctor` 可在离线状态检查依赖和账号配置。

在本机终端输入账号、密码及可能需要的验证码，不要放进聊天或 MCP 配置。`cn` 对应中国区，`global` 对应国际区。
选 0 可暂不指定手表。先关闭当前服务，再用 `device` 更换手表、`setup` 重新认证或 `logout` 清除本地令牌。
每个别名绑定一个地区和账号。换账号用 `strideatlas-mcp --profile second setup`，之后所有命令沿用相同前缀。

</details>

<details>
<summary>权限、实验性归档与写入（默认关闭）</summary>

启用写入工具后，以下 `manage_custom_workout` 参数用于预览 30 分钟轻松跑，不创建或发送课程。

```json
{"action":"create","spec":{"name":"Easy 30","steps":[{"kind":"interval","seconds":1800,"hr":[120,140]}]},"dry_run":true}
```

- `serve`：仅注册查询。快照和归档使用 UTC+8，国际区账号也一样。日期用 YYYY-MM-DD，月份 1–12。
- `serve --archive`：先查阅 FIT 协议并自行安装 `python -m pip install ".[archive]"`。另允许本地归档，可能保存完整健康数据、定位、原始 ZIP/FIT。增量同步默认仅预览。
- `serve --allow-write`：另允许修改佳明账号，启动时核对手表。写入工具默认 `dry_run=true`；实际修改需要 `dry_run=false` 和唯一 `operation_id`。只管理本工具登记的自建课程。发送成功表示排队，请同步设备确认。两个开关独立，可合用。

**写入确认**：收到 `approval_required` 后，保持服务运行，在自己的终端用相同账号别名执行 `strideatlas-mcp approve CODE`，核对参数和设备，再输入 `YES`。5 分钟内重试完全相同的调用才会执行。新请求会替换待确认请求。不要让 AI 代替你审批。

**安全**：仅对可信客户端开放。终端批准用于防止误操作，不能隔离有同一系统用户文件写入权限的程序。不要在共享系统账号使用。
`~/.garmin-mcp-cn/profile-别名/` 保存本地令牌、课程、操作凭据及可选归档；文件未加密，Windows 依赖用户目录 ACL。不要分享该目录、日志或真实接口回包。退出保留数据，不撤销服务器授权。
AI 客户端可能将工具返回的健康及位置信息交给模型供应商。纯只读模式允许多个目录连接同一别名，每次查询在账号锁内重新验证登录，等待锁最多 20 秒。归档或写入模式仍独占账号，使用前请关闭同账号的其他服务。

</details>

## 验证范围

RC 4 已在 macOS 和 Windows 隔离环境通过自动化安装、完整测试与权限核验，未操作真实账号。真实自然语言测试使用 RC 1 和 Windows OpenCode。其他客户端配置预览不代表实际接入已验证。国际区、真实多因素验证及远程写入尚未验收。

项目新增代码采用 [0BSD](LICENSE)，允许任意使用、修改和再分发，不要求署名。第三方依赖与上游代码保留各自许可与声明，见 [NOTICE.md](NOTICE.md)。

This preview uses [python-garminconnect](https://github.com/cyberjunky/python-garminconnect) directly.
Inspired by [Taxuspt/garmin_mcp](https://github.com/Taxuspt/garmin_mcp); tool arguments and outputs may differ.
No affiliation with Garmin. Verify applicable terms before use or redistribution.
