# WeChat MD Exporter

> **本地离线、面向阅读与 AI（LLM）语料整理的 Windows 微信 4.x 聊天记录与多模态语音导出工具**

[![CI](https://img.shields.io/badge/tests-pytest-07c160)](#开发与测试)
[![Version](https://img.shields.io/badge/version-2.0.0-07c160)](#v200-核心升级)
[![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11-2563eb)](#系统要求)
[![License](https://img.shields.io/badge/license-MIT-64748b)](LICENSE)

将电脑版微信 **4.x（`Weixin.exe`）** 的本地聊天记录按**指定会话**与**指定时间跨度**导出为干净、紧凑的 Markdown 文件，大幅压缩反复出现的用户名、日期、秒级时间戳与微信原始 XML 噪音；同时内置 **SILK v3 语音解码导出**与**微信原生语音转文字提取**，并预留了面向图片、视频、文件的统一多模态导出架构（详见 [多模态扩展架构方案](docs/MULTIMODAL_ROADMAP.md)）。

---

## v2.0.0 核心升级

- **语音消息完整解码与可选导出**：
  - 自动探测并顺带解密微信 4.x `message/media_*.db`（`VoiceInfo`），通过 `server_id == svr_id` 精确关联原始 SILK v3 音频流。
  - 开启语音导出后，自动解码为标准 24 kHz 单声道 **WAV**（零外部工具依赖，开箱即播）或 **MP3**（检测到系统 `ffmpeg` 时压缩约 90% 体积，否则自动回落 WAV），输出至会话同级 `voice/` 子目录并在 Markdown 中生成可点击相对链接。
  - **自动还原微信内置转文字**：默认提取 `packed_info_data`（Protobuf `field 5 -> field 2`）与 `<voicemsg transtext="...">` 中微信本地已缓存的语音转文字内容，无论是否勾选导出音频都会自动保留文字。
- **多模态目录化导出形态**：
  - 纯文本导出保持轻量扁平结构（`私聊/<会话>.md`）。
  - 开启语音（及未来图片/视频/文件）模态开关后，单会话自动切换为便携式目录包：`<会话名>/<会话名>.md` + `<模态目录>/`（本版本为 `voice/`，后续平级扩展 `image/`、`video/`、`file/`），整包迁移至 Obsidian / Typora / 本地归档均无断链。
- **底层可靠性与解析增强**：
  - WAL 合并改用 **SQLCipher 4 逐页 HMAC-SHA512 精确校验**与连续 salt 扫描，彻底消除非 B-tree 页（如溢出页、指针映射页）误判风险。
  - 进程内存扫描按主进程内存占用优先排序，加快密钥提取；`media_*.db` 采用可选提取策略，缺失或未打开时不阻断主流程。
  - 解析 `contact.db` 的 `chat_room.ext_buffer` 还原**群内自定义昵称**，并补充**群公告（`49/87`）**、**传输附件（`49/74`）**与陌生人/历史会话表索引。
  - 后台异步导出增加会话引用计数保护，修复导出过程中触发刷新/退出可能导致的临时目录竞态问题；精简移除冗余的旧版 Markdown 二次压缩功能，界面与代码架构更纯粹。

---

## 核心功能

- **零安装独立可执行文件（`.exe`）**：双击 `WeChatMDExporter.exe` 自动在本地浏览器打开离线图形界面，同时支持完整命令行模式（CLI）。
- **可视化会话筛选与实时预览**：
  - 自动探测微信 4.x 数据库目录，列出所有私聊、群聊、企业微信联系人及系统会话，显示消息总数、时间跨度与已索引语音数量。
  - 支持关键词搜索、分类筛选、按消息数/最近活跃/名称排序、批量勾选（全选/反选/仅选 ≥100 条）。
  - 支持在界面内按当前时间跨度、压缩策略与语音开关**实时预览 Markdown 渲染效果、源码与精确压缩率**。
- **灵活的时间跨度**：一键预设 **全部时间 / 近 7 天 / 近 30 天 / 近半年 / 今年 / 自定义起止日期**。
- **三档智能压缩策略**：
  - **紧凑压缩（`compact`，推荐）**：按日分节 `## YYYY-MM-DD`；同人 5 分钟内（可调）连续发言合并并省略重复用户名与时间；时间精确到 `HH:MM` 且同分钟切换不重复；连发相同纯媒体占位折叠为 `[表情] ×5`（含音频链接或转写文字的语音不会被折叠）；超长昵称自动简称。
  - **极限压缩（`extreme`，面向 AI/LLM）**：15 分钟合并窗口，过滤纯表情/拍一拍/系统通知，大群自动生成短代号映射表（`U1`/`U2`…）。
  - **轻度压缩（`light`）**：仅按日分节并合并同人同分钟发言，完整保留每块时间戳与全部内容。
- **全消息类型结构化解析**：完整支持文本、引用回复、图片、语音（含内置转文字与音频链接）、视频时长、表情、文件（含大小）、链接卡片、合并转发摘要、笔记、转账、红包、拍一拍、接龙、群公告、位置、音视频通话、小程序、视频号、名片与系统/撤回提示，无原始 XML 残留。
- **体积过滤 & 灵活输出**：支持自定义输出目录、跳过小于指定 KB 的文件（如 `≥10 KB`）、自动生成总索引 `INDEX.md` 或将所选会话合并为单个 Markdown 文件。

---

## 快速开始

### 方式一：直接运行 Windows `.exe`（推荐）

1. 在 [Releases](../../releases) 下载 `WeChatMDExporter.exe`（或按下方说明本地一键打包）。
2. 确保电脑版微信（4.x）处于**已登录运行**状态。
3. **双击 `WeChatMDExporter.exe`**，浏览器会自动打开本地离线界面（`http://127.0.0.1:<随机端口>`）。
4. 勾选需要导出的会话、选择时间跨度、压缩模式与「导出语音音频」开关，点击预览或导出即可。

### 方式二：命令行（CLI）模式

`WeChatMDExporter.exe` 与源码模式 `python -m wechat_md_exporter` 参数完全一致：

```powershell
# 启动本地图形界面（无参数默认执行）
.\WeChatMDExporter.exe

# 列出所有会话（支持 --scope private|group|all 与关键词筛选）
.\WeChatMDExporter.exe list --scope all --search "项目,张三" --limit 30

# 导出指定会话、指定时间跨度，跳过小于 10 KB 的文件
.\WeChatMDExporter.exe export --contacts "张三,李四" --since 2026-01-01 --until 2026-06-30 --min-kb 10 --out-dir ./my_exports

# 导出近 30 天会话并同时解码导出语音音频（WAV 或 MP3）
.\WeChatMDExporter.exe export --scope all --contacts "张三" --recent 30d --export-voice --voice-format wav

# 极限压缩合并为单文件（适合喂给 AI）并附带 MP3 语音（无 ffmpeg 时自动回落 WAV）
.\WeChatMDExporter.exe export --scope group --contacts "技术交流" --recent 30d --compression extreme --merge-single --export-voice --voice-format mp3
```

---

## 导出目录形态

**纯文本模式（默认，未勾选多模态开关）：**
```text
wechat_exports/
├── INDEX.md
├── 私聊/
│   └── 张三.md
└── 群聊/
    └── 技术交流.md
```

**多模态导出模式（勾选「导出语音音频」，未来支持图片/视频/文件按模态分目录）：**
```text
wechat_exports/
├── INDEX.md
├── 私聊/
│   └── 张三/
│       ├── 张三.md
│       └── voice/
│           ├── 20260417_084012_1000000000000000001.wav
│           └── ...
└── 群聊/
    └── 技术交流/
        ├── 技术交流.md
        └── voice/
            └── ...
```

在 Markdown 中的呈现效果示例：
```markdown
## 2026-04-17

**张三** `08:40`
- 明天上午有空吗？
- [语音 8"](voice/20260417_084012_1000000000000000001.wav) 顺便把实验报告核对一下

**我** `08:42`：有的，十点图书馆见
```

后续扩展图片（`image/`）、视频（`video/`）、文件（`file/`）及离线语音转文字的技术方案请见 [docs/MULTIMODAL_ROADMAP.md](docs/MULTIMODAL_ROADMAP.md)。

---

## 从源码运行与打包 `.exe`

### 系统要求

- Windows 10 / 11（64 位）
- 微信 PC 版 **4.x**（`Weixin.exe`，已测试 4.1.x ～ 4.2.2.x）
- 从源码运行需 Python 3.10+（64 位，推荐 3.11～3.13）
- 可选：`ffmpeg`（仅在选择 MP3 语音导出时需要；未安装时自动回落 WAV）

### 源码运行

```powershell
git clone https://github.com/187J3X1-Zhang/wechat-md-exporter.git
cd wechat-md-exporter
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
pip install -e .

# 启动图形界面
wechat-md-exporter
```

### 一键打包独立 `.exe`

```powershell
.\build_exe.ps1
```

构建完成后将在 `dist\WeChatMDExporter.exe` 生成单文件可执行程序（利用 Windows 原生 CNG `bcrypt.dll` 执行硬件加速 AES-256-CBC 解密 + 轻量 `pysilk-mod` SILK v3 解码，无需打包庞大的 OpenSSL 依赖）。

### 开发与测试

```powershell
pip install -r requirements-dev.txt
pytest -v
```

---

## 隐私、安全与免责声明

1. **100% 本地离线运行**：前端零外部 CDN 请求，所有密钥提取、数据库解密、语音解码与 Markdown 渲染均在本机完成，绝不向任何网络接口上传数据。
2. **仅限本机访问**：本地 Web 服务仅绑定 `127.0.0.1` 随机端口，并通过单次随机令牌（`X-Auth-Token`）防跨站请求伪造。
3. **不留明文密钥与临时库**：工具采用只读方式扫描当前登录用户的 `Weixin.exe` 进程内存获取 SQLCipher 4 密钥，密钥仅驻留内存不落盘；临时解密的 SQLite 副本存放在系统临时目录，点击「安全退出」或关闭窗口时自动彻底删除。
4. **合规声明**：本工具仅用于备份、整理和分析**您个人合法拥有的聊天记录**，严禁用于侵犯他人隐私或其他违法违规用途。因滥用产生的任何后果由使用者自行承担。

## License

[MIT License](LICENSE)
