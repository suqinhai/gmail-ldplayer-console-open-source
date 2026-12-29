# Gmail LDPlayer Console

[中文](#中文) | [English](#english)

作者 / Maintainer: [Flynn883106](https://github.com/Flynn883106)

使用说明 / User guide: [USAGE.md](USAGE.md)

---

## 中文

Gmail LDPlayer Console 是一个仅监听本机的 Windows 控制台，用于管理 LDPlayer
模拟器中的 Gmail 账号创建、短信验证、二次登录、TOTP/手机 2FA、代理与环境快照。

本项目由 Flynn883106 使用 AI 辅助开发并维护，采用 LDPlayer
`ldconsole.exe` / `dnconsole.exe` 管理模拟器实例，包含本地控制台、批量任务、
账号仓库、环境备份和恢复登录流程。

### 功能

- 发现、启动和停止 LDPlayer 实例，检查 ADB 与应用运行状态。
- 从 Google Play Store 入口创建 Gmail，并可选择自动接码或人工验证。
- 支持 Hero SMS、SMS-Man 等短信服务，也支持人工输入验证码。
- 完成注册后的二次登录、TOTP 设置和手机 2FA 流程。
- 对成功账号保存完整 LDPlayer 环境快照，用于后续恢复登录。
- 本地账号仓库使用 Windows DPAPI 加密密码、恢复邮箱、TOTP 密钥等敏感字段。
- 提供任务日志、运行历史、CSV 导出和账号搜索筛选。
- 通过本地 SOCKS5 桥接为模拟器提供 HTTP CONNECT 代理。
- 支持人工接管手机验证、CAPTCHA 和未知安全页面。

### 系统要求

- Windows 10/11 x64
- BIOS 已启用 VT-x 或 AMD-V
- Python 3.10 或更高版本
- Node.js 20 或更高版本，包含 `npm`
- LDPlayer 9 或 14
- 目标实例已通过 Google Play 安装 Gmail

### 安装

```powershell
git clone <YOUR_REPOSITORY_URL>
cd gmail-ldplayer-console
copy .env.example .env
.\install.bat
```

`install.bat` 会执行以下操作：

1. 如果未检测到 LDPlayer，则下载并启动经过 Authenticode 校验的官方安装器。
2. 创建 `.venv` 并安装 `requirements.txt` 中的 Python 依赖。
3. 下载 Android SDK Platform Tools。
4. 安装 Appium 2.19.0 和 UiAutomator2 driver。
5. 在 `.env` 不存在时从 `.env.example` 生成配置。

如果 LDPlayer 已安装，可以跳过模拟器安装：

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\setup_windows.ps1
```

安装完成后，在每个需要使用的 LDPlayer 实例中：

1. 打开 LDPlayer 设置。
2. 进入“其他设置”。
3. 将 ADB 调试设为“开启本地连接”。
4. 保存并重启实例。
5. 在 Google Play 中安装 Gmail。

检查本机环境：

```powershell
.\scripts\check_env.ps1
```

### 启动

双击 `start.bat`，或运行：

```powershell
.\scripts\start_console.ps1
```

控制台默认地址：

```text
http://127.0.0.1:8796/
```

控制台固定绑定环回地址。Appium 默认运行在 `http://127.0.0.1:4723`。

### 命令行

```powershell
# 列出 LDPlayer 实例
.\.venv\Scripts\python.exe .\ldplayer.py list

# 启动并检查 index 0
.\.venv\Scripts\python.exe .\ldplayer.py status --instance 0

# 运行完整注册流程
.\.venv\Scripts\python.exe .\gmail_register_local.py --instance 0 --via-play-store --auto-phone --enable-2fa --snapshot-after

# 人工完成手机验证后继续
.\.venv\Scripts\python.exe .\gmail_register_local.py --instance 0 --resume-after-phone --keep-emulator
```

每个实例的默认 ADB 端口为 `5555 + index * 2`，Appium `systemPort` 为
`8200 + index`。非标准端口可以在 `.env` 中设置 `LDPLAYER_ADB_PORT`，或通过
`--adb-port` 传入。

### 配置

示例配置位于 `.env.example`，不会包含任何真实密钥。主要配置项包括：

- `APPIUM_SERVER`：Appium 服务地址。
- `LDPLAYER_CONSOLE`：自定义 LDPlayer 控制台路径。
- `SMS_PROVIDER`：`hero`、`smsman` 或人工验证。
- `SOCKS5_PROXY_URL`：模拟器使用的 SOCKS5 代理池。
- `RECAPTCHA_AUTO_SOLVE`：是否启用本地 CAPTCHA 识别。
- `SNAPSHOT_ENABLED`：成功后是否备份完整模拟器环境。

模型权重不包含在开源包中。CAPTCHA 识别首次启用时会按需下载本地 ONNX 模型到
`.runtime/models/`；离线环境可关闭自动识别并使用人工接管。

### 目录结构

```text
.
├── appium_api.py             # Appium 客户端封装
├── captcha_solver.py         # 本地/外部 CAPTCHA 识别
├── config.py                 # 环境变量配置
├── console_server.py         # 本地 HTTP 控制台
├── console_store.py          # 账号仓库、DPAPI 加密和运行历史
├── coordinator.py            # 注册流程协调
├── environment_manager.py    # LDPlayer 环境快照管理
├── gmail_register_local.py   # Gmail 注册主流程
├── gms_captcha.py            # GMS WebView CAPTCHA 处理
├── ldplayer.py               # LDPlayer 与 ADB 控制
├── proxy_bridge.py           # SOCKS5 -> Android HTTP 代理桥
├── proxy_switch.py           # 代理节点切换
├── scripts/                  # 安装、启动和诊断脚本
├── static/                   # 控制台前端
└── tests/                    # 单元测试
```

运行时会创建以下目录，均已被 `.gitignore` 排除：

```text
.data/      账号数据库与加密设置
.runstate/  当前任务、完成记录和控制台状态
.runtime/   Platform Tools、模型、下载缓存和环境快照
logs/       Appium 与注册流程日志
```

### 隐私

- 开源包不包含 `.env`、账号数据库、运行状态、日志、截图、浏览器配置或模拟器快照。
- 仓库中的 `.env.example` 只包含空值或示例值。
- 账号密码、恢复邮箱、手机号、TOTP 密钥和第三方 API Token 应由使用者自行配置。
- Windows DPAPI 加密绑定当前 Windows 用户。迁移到另一台电脑或用户后，旧数据库无法直接解密。

更多说明见 [SECURITY.md](SECURITY.md)。

### 测试

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

### 作者与许可

项目作者与维护者：Flynn883106

- GitHub: `https://github.com/Flynn883106`
- License: MIT
- 开发方式：由作者使用 AI 辅助工具开发、整理和维护

项目代码、文档、打包配置和原创修改均按 [MIT License](LICENSE) 发布。第三方依赖、
Appium、LDPlayer、Android/Gmail 服务、模型下载源和可选 API 服务仍遵循各自的许可
与使用条款，详见 [NOTICE.md](NOTICE.md)。

### 合规使用

本软件会自动化第三方平台的账号创建流程。使用者应确保拥有操作账号的授权，并自行确认
其使用方式符合平台条款和适用法律。

---

## English

Gmail LDPlayer Console is a local-only Windows control panel for managing Gmail
account creation inside LDPlayer. It covers SMS verification, second login,
TOTP and phone 2FA, proxy routing, and full emulator snapshots.

The project is developed for and maintained by Flynn883106 with the assistance
of AI coding tools. It uses LDPlayer `ldconsole.exe` / `dnconsole.exe` to manage
emulator instances and includes the local console, batch runner, encrypted
account vault, environment backup, and restore-login flows.

### Features

- Discover, start, stop, and inspect LDPlayer instances over ADB.
- Start account creation from Google Play and use SMS or manual verification.
- Integrate SMS services such as Hero SMS and SMS-Man.
- Perform second login, TOTP setup, and phone-based 2FA.
- Save complete LDPlayer environment snapshots after successful creation.
- Encrypt passwords, recovery addresses, phone numbers, and TOTP secrets with Windows DPAPI.
- Search, filter, export, and review accounts and run history.
- Bridge a SOCKS5 upstream into an Android-compatible local HTTP proxy.
- Hand off CAPTCHA, phone verification, and unknown security pages to a human operator.

### Requirements

- Windows 10/11 x64
- Hardware virtualization enabled in BIOS
- Python 3.10+
- Node.js 20+ with `npm`
- LDPlayer 9 or 14
- Gmail installed from Google Play in the target instance

### Install

```powershell
git clone <YOUR_REPOSITORY_URL>
cd gmail-ldplayer-console
copy .env.example .env
.\install.bat
```

The installer performs the following steps:

1. Download and launch the Authenticode-verified LDPlayer installer if needed.
2. Create `.venv` and install the Python dependencies.
3. Download Android SDK Platform Tools.
4. Install Appium 2.19.0 and the UiAutomator2 driver.
5. Create `.env` from `.env.example` when no local file exists.

If LDPlayer is already installed:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\setup_windows.ps1
```

For each LDPlayer instance:

1. Open LDPlayer settings.
2. Open “Other settings”.
3. Set ADB debugging to “Open local connection”.
4. Save and restart the instance.
5. Install Gmail from Google Play.

Run the environment check:

```powershell
.\scripts\check_env.ps1
```

### Run

Double-click `start.bat`, or run:

```powershell
.\scripts\start_console.ps1
```

Default console URL:

```text
http://127.0.0.1:8796/
```

The console listens on loopback only. Appium defaults to
`http://127.0.0.1:4723`.

### CLI

```powershell
# List LDPlayer instances
.\.venv\Scripts\python.exe .\ldplayer.py list

# Start and inspect instance index 0
.\.venv\Scripts\python.exe .\ldplayer.py status --instance 0

# Run the complete registration flow
.\.venv\Scripts\python.exe .\gmail_register_local.py --instance 0 --via-play-store --auto-phone --enable-2fa --snapshot-after

# Resume after manual phone verification
.\.venv\Scripts\python.exe .\gmail_register_local.py --instance 0 --resume-after-phone --keep-emulator
```

The default ADB port is `5555 + index * 2`, and the Appium `systemPort` is
`8200 + index`. Override the port with `LDPLAYER_ADB_PORT` or `--adb-port`.

### Configuration

Configuration starts from `.env.example`. Important settings include:

- `APPIUM_SERVER`: Appium endpoint.
- `LDPLAYER_CONSOLE`: custom LDPlayer console path.
- `SMS_PROVIDER`: `hero`, `smsman`, or manual verification.
- `SOCKS5_PROXY_URL`: SOCKS5 proxy endpoint for the emulator.
- `RECAPTCHA_AUTO_SOLVE`: enable local CAPTCHA recognition.
- `SNAPSHOT_ENABLED`: back up the emulator after a successful account.

Pretrained model weights are not included. When local CAPTCHA recognition is
enabled, the required ONNX models are downloaded on demand into
`.runtime/models/`. In offline environments, disable automatic recognition and
use manual handoff.

### Privacy

- The package excludes `.env`, account databases, runtime state, logs,
  screenshots, browser profiles, and emulator snapshots.
- `.env.example` contains empty or example values only.
- Account credentials and third-party API tokens remain under the operator's control.
- DPAPI encryption is tied to the current Windows user. Databases copied to a
  different user or machine cannot be decrypted directly.

See [SECURITY.md](SECURITY.md) for the sanitization checklist.

### Tests

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

### Author and License

Author and maintainer: Flynn883106

- GitHub: `https://github.com/Flynn883106`
- License: MIT
- Development model: authored, maintained, and packaged with AI-assisted tools

The project code, documentation, packaging configuration, and original changes
are released under the [MIT License](LICENSE). Third-party dependencies,
Appium, LDPlayer, Android/Gmail services, model download sources, and optional
API services remain subject to their respective licenses and terms. See
[NOTICE.md](NOTICE.md).

### Responsible Use

This software automates account creation on a third-party platform. Operators
are responsible for authorization, platform terms, and applicable law.
