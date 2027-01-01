# 版本记录 / Changelog

以下为公开预览版本。Public previews.

## 0.1.0rc4

- 产品名改为 **StrideAtlas MCP**，软件包名改为 `strideatlas-mcp`，首选命令为 `strideatlas-mcp`。旧别名 `fitbridge-mcp`、`garmin-mcp-cn` 仍可用；账号目录、客户端条目名和只读工具数量不变。请在新虚拟环境中安装，旧版独立保留。
- 项目新增代码采用 0BSD 许可证；上游 MIT 和第三方组件声明继续保留，可选 FIT SDK 仍适用单独协议。
- 登录窗口、CLI 描述、MCP 服务名和安装器目标程序同步更新。

StrideAtlas MCP is the primary package and command. Legacy aliases, profiles and client entry names remain compatible. New project code is licensed under 0BSD; upstream notices remain in place. Install in a fresh environment.

## 0.1.0rc3

FitBridge MCP 的包名及首选命令改为 `fitbridge-mcp`，保留 `garmin-mcp-cn` 命令、原账号目录和客户端条目。升级时请使用独立环境，避免新旧包覆盖同一组文件。

Use `fitbridge-mcp` in a fresh environment. The previous command remains available as an alias. Existing profile paths and client entry names are unchanged.

## 0.1.0rc2

- 安装时识别已退出登录和残缺账号目录；保留旧版程序及账号数据。
- `verify` 检查只读工具、设备列表格式和错误类别。网络故障、限流、账号忙和需要登录可分别处理。
- 增加模拟断网、恢复、进程锁、异常退出和安装异常测试。只读工具仍为 40 个。

Improved sign-in guidance, read-only verification, redacted errors and recovery tests. No new permissions.

## 0.1.0rc1

收紧离线安装来源与令牌路径检查；补充版本切换和回退说明。

## 0.1.0a5

新增跑量、跑鞋、睡眠与 HRV、训练日历四个只读汇总。区分身体电量采样时间与区间结束时间。

## 0.1.0a4

单日快照增加 `wellness`、`summary` 两种可选视图；保留默认 `full`。

## 0.1.0a3 / 0.1.0a3.post1

增加独立安装、登录窗口、客户端配置预览和 stdio 验证。修订版支持 OpenCode V2 及多目录共享只读账号。
