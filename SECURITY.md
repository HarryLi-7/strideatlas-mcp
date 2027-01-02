# 使用 StrideAtlas MCP 时，谁能看到我的数据？

假设你问：“昨天跑了多久？”聊天里可能只显示一个时长，但 AI 客户端拿到的活动记录还可能包含位置、心率和设备编号。**即使只开查询，也要先确认你愿意把这些信息交给所用的 AI 服务。**

## 登录前

- **选好客户端。** 客户端通过本机的标准输入输出（stdio）调用 StrideAtlas MCP。查询真实记录时，程序会联网访问 Garmin。客户端可能把结果发送给模型供应商；请检查其数据保留、共享和训练设置，尽量只在运动项目中启用。
- **用自己的账号。** 密码和验证码只在本机窗口或本人可见的终端输入。不要写进聊天、配置文件或问题报告。登录令牌能用于访问账号，也需要保密。
- **保护电脑上的文件。** `~/.garmin-mcp-cn/profile-别名/` 可能包含令牌、课程登记、操作记录和归档。程序没有对这些文件另行加密，Windows 依赖用户目录访问权限。请使用独立的系统账号，保护备份，不要把目录放进共享网盘。

## 想增加权限时

查询允许多个服务共用同一账号，程序会依次处理请求，每次重新核验登录，等待账号锁最多 20 秒。归档和写入都需要独占账号，切换前先停掉其他同账号服务。

**开归档前**，先想好原始文件放在哪里、谁能访问。活动 ZIP、FIT 和健康记录可能包含完整轨迹。归档工具可以直接保存文件，关闭开关后，已有文件仍会保留。

**开写入后**，在自己的终端逐项核对申请。批准只能使用一次，限同一服务进程、同一账号和同一组参数，有效期从发起申请时算起，共 5 分钟。遇到意外申请，不要输入 `YES`，请关闭服务并检查来源。终端确认有助于防止误操作；拥有同一系统账号文件权限的程序仍能接触审批文件。不要让 AI 自行批准请求。

## 出现意外怎么办？

- **写入超时**：先打开 Garmin Connect 核对课程、日历或活动的实际状态。如果涉及发送，再同步手表确认。结果不清楚时，先别换新编号重试。
- **怀疑登录信息泄露**：停掉相关服务。用 `strideatlas-mcp logout` 清除当前别名的本地令牌，并通过 Garmin 官方渠道检查账号安全。退出不会撤销云端会话，也不会删除本地档案。
- **不再使用**：从客户端移除 `garmin` 条目，按[移除说明](INSTALL.md#升级回退与移除)分开处理程序、登录状态和归档。

## 如何反馈问题

普通故障可以在 [GitHub Issues](https://github.com/HarryLi-7/strideatlas-mcp/issues) 描述。尽量用 `strideatlas-mcp demo` 的模拟数据复现，说明系统、Python 版本、客户端、操作步骤、预期结果和错误类型即可。

请勿公开原始日志、接口返回、截图、账号目录、设备编号、令牌、健康记录或坐标。涉及安全漏洞时请先私下联系维护者，避免在公开讨论中披露细节。

## Privacy checklist

- A short answer in chat may come from a detailed activity record. Your AI provider could receive locations, health metrics and device identifiers even with read access. Check the client’s privacy settings before connecting.
- Use your own account and sign in privately. Keep passwords, MFA codes and tokens out of chat and configuration files. Profile files under `~/.garmin-mcp-cn/` have no application-level encryption. Protect backups and avoid shared folders.
- Local archives can contain complete routes. Disabling archives leaves existing files in place. Approve writes personally in a separate terminal. Approval expires five minutes after the request and applies once to the same process and parameters. Software with access to your files can interfere with approval.
- Stop the server if an unexpected request appears. Check Garmin Connect before retrying a timed-out change. `logout` removes local tokens for the selected profile; cloud sessions and saved data remain.
- Use synthetic examples for public bug reports. Omit logs, screenshots, account files, identifiers and health data. Contact the maintainer privately about vulnerabilities.
