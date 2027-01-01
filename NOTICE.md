# 第三方软件与服务 / Third-party software and services

本项目为非官方客户端，与 Garmin 无隶属或背书关系。代码许可不授予使用 Garmin 服务、商标或访问他人数据的权利。

StrideAtlas MCP 仅以 Garmin Connect 说明兼容的服务。免费、本地运行、只读或仅访问本人数据均不能证明访问方式已获许可。平台接口可能变更、限流或拒绝访问。遇到限制请停止请求，不自动切换账号或尝试绕过限制。

当前版本使用非官方 `garminconnect`，没有接入 [Garmin Connect Personal API](https://developer.garmin.com/gc-developer-program/personal/personal-faq/)。官方个人接口的使用条件不能作为本项目当前访问方式的授权。本项目新增代码以 0BSD 授权，见 [LICENSE](LICENSE)；上游和第三方组件保留各自许可与声明。下方上游 MIT 声明针对相应上游代码，不因本项目采用 0BSD 而改变。

- [Garmin 中国使用条款](https://www.garmin.cn/zh-CN/legal/terms-of-use/)（核阅版本生效日期 2026-04-01）适用于发布这些条款的网站和在线服务。行为规则限制使用非特意提供的方式自动或手动访问、复制或抓取内容。另请核对所在地区及 Connect 专项条款。未经确认不能推定非官方访问已获许可；仅在允许的范围内使用，不绕过平台限制。
- 核心直接依赖：[python-garminconnect 0.3.17](https://pypi.org/project/garminconnect/0.3.17/) 和 [MCP Python SDK 1.30.0](https://pypi.org/project/mcp/1.30.0/)，安装元数据标明 MIT。由包管理器单独安装。
- 可选归档功能依赖 [Garmin FIT SDK 21.218.0](https://pypi.org/project/garmin-fit-sdk/21.218.0/)，适用 [FIT Protocol License Agreement](https://github.com/garmin/fit-python-sdk/blob/main/LICENSE.txt)，以安装版本随附的 LICENSE.txt 为准。项目不内嵌、修改或再分发 SDK；在安装归档组件前自行核对使用和分发限制。
- 原型基于 [Taxuspt/garmin_mcp](https://github.com/Taxuspt/garmin_mcp)，当前服务独立注册工具。下列许可保留上游署名。

Unofficial project. Software licenses do not grant permission to access Garmin services. Review applicable regional and product terms before use. Dependencies are installed separately. The optional FIT SDK is subject to its own agreement and is not bundled.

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
