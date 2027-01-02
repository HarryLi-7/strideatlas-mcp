# 使用前请了解 · Third-party terms

## 连接 Garmin Connect

StrideAtlas MCP 是独立开发的非官方项目。Garmin Connect 这个名称用于说明兼容的服务，Garmin 与本项目没有隶属关系，也未为本项目背书。

程序通过非官方 `garminconnect` 库访问服务，未接入 [Garmin Connect Personal API](https://developer.garmin.com/gc-developer-program/personal/personal-faq/)。官方个人接口的授权条件不能直接用于这种访问方式。即使免费使用、在本机运行、只读或只查本人数据，也需要先核对适用条款。

[Garmin 中国使用条款](https://www.garmin.cn/zh-CN/legal/terms-of-use/)（此前核阅的版本于 2026-04-01 生效）适用于发布这些条款的网站和在线服务，其中限制通过非特意提供的方式自动或手动访问、复制或抓取内容。请一并查看所在地区和 Garmin Connect 的专项条款，只在允许的范围内使用。接口可能变化，平台也可能限流或拒绝访问。遇到限制请停止请求，勿切换账号或尝试绕过限制。

## 代码和依赖的许可

- **项目代码**：新增代码采用 [0BSD](LICENSE)。代码许可不授予使用 Garmin 服务、商标或访问他人数据的权利。
- **基础安装**：包管理器分别安装 [python-garminconnect 0.3.17](https://pypi.org/project/garminconnect/0.3.17/) 和 [MCP Python SDK 1.30.0](https://pypi.org/project/mcp/1.30.0/)，两者的包元数据均标明 MIT。
- **可选归档**：安装前请核对 [Garmin FIT SDK 21.218.0](https://pypi.org/project/garmin-fit-sdk/21.218.0/) 的使用与分发限制。参见 [FIT Protocol License Agreement](https://github.com/garmin/fit-python-sdk/blob/main/LICENSE.txt)，以所安装版本附带的 `LICENSE.txt` 为准。本项目不内嵌、修改或再分发该 SDK。
- **上游代码**：原型基于 [Taxuspt/garmin_mcp](https://github.com/Taxuspt/garmin_mcp)，当前服务独立注册工具。相关上游代码继续适用下方 MIT 许可。

## Before connecting

This independent project has no affiliation with or endorsement from Garmin. It uses the unofficial `garminconnect` library. Garmin’s Personal API terms do not authorize this access method. Check the regional and product terms that apply to you, even for private, read-only use. Stop if access is restricted.

The software license grants no rights to Garmin services, trademarks or another person’s data. Dependencies install separately. Review the FIT SDK’s own license before enabling archives. The SDK is not bundled. The following MIT notice applies to the corresponding upstream code.

## Upstream notice — Taxuspt/garmin_mcp

MIT License

Copyright (c) 2025 Alexandre Domingues

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
