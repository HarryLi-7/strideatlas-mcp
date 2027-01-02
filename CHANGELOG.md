# 版本记录 · Changelog

## 主分支，尚未打包 · Unreleased

Windows 全局安装 Python 时，`verify` 现在也会到 `Scripts` 目录查找启动程序。`0.1.0rc4` 下载包仍保留发布时的版本，建议使用[独立环境安装](INSTALL.md)。

On Windows, `verify` now checks the global Python `Scripts` directory for the launcher. The RC4 downloads predate this fix. Use the isolated installer for that release.

## 0.1.0rc4 · StrideAtlas MCP

安装包和首选命令统一为 `strideatlas-mcp`。登录窗口、命令行、MCP 服务和安装器都使用新名称。原来的 `fitbridge-mcp` 和 `garmin-mcp-cn` 命令仍可使用，`garmin` 配置条目、账号目录和 40 个查询工具保持不变。升级时请为新版本保留独立环境。

新增代码采用 [0BSD](LICENSE)。上游 MIT 声明和可选 FIT SDK 协议见 [NOTICE](NOTICE.md)。

The package and preferred command are now `strideatlas-mcp`. Both previous commands, existing profiles and the `garmin` entry still work. Install each version in its own environment. New code uses 0BSD; upstream and FIT SDK terms still apply.

## 0.1.0rc3 · FitBridge MCP

这个版本采用 `fitbridge-mcp` 包名和命令，保留 `garmin-mcp-cn` 别名。切换版本时可继续使用原账号目录和客户端条目。

FitBridge introduced the `fitbridge-mcp` command while retaining the previous alias, profile location and client entry.

## 0.1.0rc2 · 更容易定位连接问题

安装器能区分已退出登录和账号目录不完整的情况，并保留旧环境和账号数据。`verify` 检查 40 个查询工具与设备列表格式，分别报告网络异常、限流、账号占用和登录失效。新增断网恢复、进程锁、异常退出与安装失败测试。

The installer distinguishes signed-out profiles from incomplete ones. Verification checks tool permissions and device responses, with separate errors for network, rate limits, busy profiles and sign-in. Recovery tests cover interrupted runs and failed installs.

## 0.1.0rc1 · 安装与回退

加强离线安装来源和令牌路径检查，补充新旧版本切换及回退步骤。

Stricter offline source and token path checks, with instructions for switching versions and rolling back.

## 0.1.0a5 · 常用汇总

可以直接查跑量、跑鞋里程、睡眠与夜间 HRV 趋势，以及某天的训练安排。身体电量分别显示实际采样时间和区间终点。

Added running totals, shoe mileage, sleep and HRV trends, and daily training plans. Body Battery now distinguishes measurement time from the end of a reporting interval.

## 0.1.0a4 · 每日快照

只看当天恢复数据可选 `wellness`，想看趋势摘要可选 `summary`。默认 `full` 继续提供明细。

Daily snapshots gained `wellness` and `summary` views alongside the default `full` view.

## 0.1.0a3 / 0.1.0a3.post1 · 本机接入

加入独立安装、图形登录、客户端配置预览和 stdio 验证。修订版支持 OpenCode V2，同一账号可在多个目录中同时用于查询。

Introduced isolated installation, graphical sign-in, configuration previews and stdio checks. The follow-up added OpenCode V2 and shared read access across project directories.
