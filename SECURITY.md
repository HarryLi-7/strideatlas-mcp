# 安全与隐私 / Security and privacy

- 只连接自己的账号。密码和验证码仅在本机登录窗口或本人可见的终端输入；禁止在聊天、配置文件或问题报告中粘贴。令牌等同账号访问权。退出前先关闭服务，运行 `strideatlas-mcp logout` 只清除当前别名的本地令牌，不撤销云端会话。
- 服务通过本地 stdio 通信，访问 Garmin 需要联网。客户端及模型供应商可能收到原始健康、设备标识、活动地点和其他敏感字段。先确认其隐私设置。只读权限仍能读取敏感数据。
- 隔离目录是防串号措施。同一系统用户下的其他软件依然可能读写这些文件。请保护主目录和备份，不向不可信代理开放终端、文件系统或写入工具。请勿将归档目录加入云端共享。
- 终端审批限同一进程、同一参数、一次使用、五分钟有效。凡收到非预期申请，直接拒绝并关闭服务。写入超时先核实实际状态，不要用新编号盲目重试。
- 公开反馈请使用 `demo` 的模拟数据，附操作系统、Python 版本和错误类型即可。不要上传真实健康文件、设备编号、日志、令牌、截图或带坐标的数据。涉及安全问题请先私下联系维护者。

Use your own account. Treat session files as secrets. Read-only calls can disclose health and location data to a model provider. Keep files private, never let an agent approve its own requests, and check uncertain writes before retrying. Use synthetic data in public reports. Report security issues privately.
