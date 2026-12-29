# Security and Privacy / 安全与隐私

## 中文

### 发布前清理范围

本次开源候选包在复制阶段排除了以下本地数据：

- `.env`：本机服务密钥、短信 API Key、代理凭据和测试配置。
- `.data/`：账号数据库、加密设置、TOTP 密钥和账号资料。
- `.runstate/`：待处理账号、阶段状态、完成记录和控制台日志。
- `logs/`：Appium 日志、注册流程日志、截图引用和调试输出。
- `.runtime/`：LDPlayer 环境快照、Android SDK、下载缓存、Chrome 包和模型文件。
- `.venv/`：本机 Python 虚拟环境和绝对路径。
- `__pycache__/`、`*.pyc`：本机编译缓存。
- `yolov8m-seg.pt`：大型本地权重文件，不随源码包分发。

同时已移除诊断脚本中硬编码的 Windows 临时文件绝对路径。

### 仓库内保留的示例值

`tests/` 中包含用于单元测试的合成数据，例如：

- `sample@gmail.com`
- `one@gmail.com`
- `+15551234`
- `socks5://user:pass@example.com:1000`
- `test-sms-token`

这些值只用于测试逻辑，不代表真实账号、手机号、代理或 API Token。

### 使用者数据

运行时生成的账号信息保存在 `.data/console.db`。敏感字段使用 Windows DPAPI
加密，加密上下文绑定当前 Windows 用户。不要把 `.data/`、`.env`、`.runtime/`
或 `logs/` 提交到公共仓库。

提交前建议运行：

```powershell
git status --ignored
git grep -n -I -E "(@gmail\.com|socks5://|API_KEY|TOKEN|PASSWORD|BEGIN .*PRIVATE KEY)"
```

### 漏洞报告

请通过仓库 Issue 或维护者提供的私密渠道报告安全问题。不要在公开 Issue 中粘贴真实
账号、短信密钥、代理凭据或访问令牌。

---

## English

### Removed from the public package

The sanitized package excludes:

- `.env`: local service keys, SMS credentials, proxy credentials, and test settings.
- `.data/`: account database, encrypted settings, TOTP secrets, and profiles.
- `.runstate/`: pending accounts, stage state, completion records, and console state.
- `logs/`: Appium logs, registration logs, screenshots, and debug output.
- `.runtime/`: LDPlayer snapshots, Android SDK, downloads, browser archives, and models.
- `.venv/`: local virtual environment and absolute paths.
- `__pycache__/` and `*.pyc`: local bytecode caches.
- `yolov8m-seg.pt`: large local model weight, not distributed with the source.

The hard-coded Windows temporary screenshot path in the diagnostic OCR script was
also removed.

### Synthetic test values

Files under `tests/` contain synthetic fixtures such as `sample@gmail.com`,
`+15551234`, `socks5://user:pass@example.com:1000`, and a fake SMS token. These
values exercise parser and encryption logic and are not production credentials.

### Operator data

Runtime account data is written to `.data/console.db`. Sensitive fields are
encrypted with Windows DPAPI and are bound to the current Windows user. Do not
commit `.data/`, `.env`, `.runtime/`, or `logs/`.

Before publishing:

```powershell
git status --ignored
git grep -n -I -E "(@gmail\.com|socks5://|API_KEY|TOKEN|PASSWORD|BEGIN .*PRIVATE KEY)"
```

### Reporting

Report vulnerabilities through the repository issue tracker or a private
maintainer channel. Never include live account credentials, SMS keys, proxy
credentials, or access tokens in a public report.
