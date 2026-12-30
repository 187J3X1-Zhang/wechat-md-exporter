# WeChat MD Exporter

> **本地离线、面向阅读与 AI（LLM）语料整理的 Windows 微信 4.x 聊天记录与全模态（语音 / 图片 / 视频 / 文件）导出工具**

[![CI](https://img.shields.io/badge/tests-pytest-07c160)](#开发与测试)
[![Version](https://img.shields.io/badge/version-2.1.0-07c160)](#v210-全模态导出)
[![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11-2563eb)](#系统要求)
[![License](https://img.shields.io/badge/license-MIT-64748b)](LICENSE)

将电脑版微信 **4.x（`Weixin.exe`）** 的本地聊天记录按**指定会话**与**指定时间跨度**导出为干净、紧凑的 Markdown 文件，大幅压缩反复出现的用户名、日期、秒级时间戳与微信原始 XML 噪音；同时提供**语音、图片、视频、文件**四个独立可选的多模态附件导出开关，可将单个会话导出为便携自包含的「`.md` + 分模态目录」归档包（架构细节见 [多模态架构与扩展文档](docs/MULTIMODAL_ROADMAP.md)）。

---

## v2.1.0 全模态导出

在保持**纯文本模式零冗余**与**单文件 `.exe` 极简依赖**的基础上，四大核心模态全部打通并支持按需独立开关：

- **语音 `voice/`**：
  - 顺带解密 `message/media_*.db`（`VoiceInfo`），通过 `server_id == svr_id` 精确关联原始 SILK v3 音频，内置 `pysilk-mod` 解码为 24 kHz 单声道 **WAV**（零外部依赖），本机存在 `ffmpeg` 时可选 **MP3**（体积缩减 ~90%，缺失时自动回落 WAV）。
  - 无论是否勾选音频导出，均自动提取微信本地已缓存的语音转文字（`packed_info_data` Protobuf `field 5 -> field 2` 及 XML `transtext`）。
- **图片 `image/`**：
  - 结合 `packed_info_data`（`field 3 -> field 4`）与 `hardlink.db` 精确定位 `msg/attach/<会话哈希>/<YYYY-MM>/Img/*.dat`；
  - 通过 `kvcomm` 账号 UIN 与 `wxid` 瞬时派生并校验 **V2 混合加密（15B 头 + AES-128-ECB + 明文中段 + 1MB XOR 尾）**密钥，采用 Windows 原生 CNG `bcrypt.dll` 硬件加速解密（零额外依赖），同时兼容 **V1**、**旧版单字节 XOR** 及明文图片；
  - 自动识别解密后的 **WXGF（HEVC）** 中图：本机有 `ffmpeg` 时无损转为标准 `.jpg`，无 `ffmpeg` 时优雅回落至同图标准 `.jpg/.png` 缩略图（`_t.dat`），保证所有导出图片 100% 可直接浏览；支持「优先原图/高清」与「优先缩略图」切换。
- **视频 `video/`**：
  - 通过 `packed_info_data`（`field 4 -> field 8`）与 `hardlink.db` 定位本地已下载的明文 `.mp4`；若原视频尚未在电脑端下载，自动回落导出视频封面图（`_thumb.jpg`）保留视觉上下文。
- **文件 `file/`**：
  - 通过 `hardlink.db`、`packed_info_data`（`field 7 -> field 1 -> field 2`）与消息标题定位本地已下载原文件，保留净化后的原始文件名并自动处理同名冲突，支持单文件体积上限阈值（默认 100 MB，可设 0 不限）防止大包爆盘。

---

## 核心功能

- **零安装独立可执行文件（`.exe`）**：双击 `WeChatMDExporter.exe` 自动在本地浏览器打开离线图形界面，同时支持完整命令行模式（CLI）。
- **可视化会话筛选与实时预览**：
  - 自动探测微信 4.x 数据库目录，列出全部私聊、群聊、企业微信联系人及系统会话，实时展示消息数、时间跨度与各模态本地索引状态。
  - 支持关键词搜索、分类筛选、排序、批量勾选（全选/反选/仅选 ≥100 条）与**只读实时预览**（含多模态链接模拟与精确压缩率）。
- **灵活的时间跨度**：一键预设 **全部时间 / 近 7 天 / 近 30 天 / 近半年 / 今年 / 自定义起止日期**。
- **三档智能压缩策略**：
  - **紧凑压缩（`compact`，推荐）**：按日分节 `## YYYY-MM-DD`；同人 5 分钟内合并；时间精确到 `HH:MM` 且同分钟切换不重复；连发纯占位媒体折叠为 `[表情] ×5`（已导出本地链接或含转写文字的多模态消息不会被折叠）；超长昵称自动简称。
  - **极限压缩（`extreme`，面向 AI/LLM）**：15 分钟合并窗口，过滤纯表情/拍一拍/系统通知，大群自动生成短代号映射表（`U1`/`U2`…）。
  - **轻度压缩（`light`）**：仅按日分节并合并同人同分钟发言，完整保留每块时间戳与全部内容。
- **全消息类型结构化解析 & 底层可靠性**：
  - 完整支持文本、引用回复、图片、语音、视频、表情、文件、链接卡片、合并转发摘要、笔记、转账、红包、拍一拍、接龙、群公告、位置、音视频通话、小程序、视频号、名片与系统/撤回提示，并自动还原 `chat_room.ext_buffer` 中的群内自定义昵称。
  - 采用 SQLCipher 4 逐页 HMAC-SHA512 精确合并 WAL 日志、主进程优先扫描与线程安全会话引用计数。

---

## 快速开始

### 方式一：直接运行 Windows `.exe`（推荐）

1. 在 [Releases](../../releases) 下载 `WeChatMDExporter.exe`（或按下方说明本地一键打包）。
2. 确保电脑版微信（4.x）处于**已登录运行**状态。
3. **双击 `WeChatMDExporter.exe`**，浏览器自动打开本地离线界面（`http://127.0.0.1:<随机端口>`）。
4. 勾选会话、时间跨度、压缩策略及需要导出的多模态开关（语音/图片/视频/文件），点击预览或导出即可。

### 方式二：命令行（CLI）模式

`WeChatMDExporter.exe` 与源码模式 `python -m wechat_md_exporter` 参数完全一致：

```powershell
# 启动本地图形界面（无参数默认执行）
.\WeChatMDExporter.exe

# 列出所有会话（支持 --scope private|group|all 与关键词筛选）
.\WeChatMDExporter.exe list --scope all --search "项目,张三" --limit 30

# 纯文本紧凑导出指定会话与时间跨度
.\WeChatMDExporter.exe export --contacts "张三,李四" --since 2026-01-01 --until 2026-06-30 --min-kb 10 --out-dir ./my_exports

# 一键导出全模态（语音 MP3 + 图片原图 + 视频 + 文件）
.\WeChatMDExporter.exe export --scope all --contacts "张三" --recent 30d --export-all-media --voice-format mp3

# 仅导出图片（缩略图优先省空间）与 50MB 以内的文件附件
.\WeChatMDExporter.exe export --scope group --contacts "技术交流" --export-image --image-thumb-only --export-file --max-file-mb 50
```

---

## 导出目录形态

**纯文本模式（默认，未勾选任何多模态开关）：**
```text
wechat_exports/
├── INDEX.md
├── 私聊/
│   └── 张三.md
└── 群聊/
    └── 技术交流.md
```

**多模态目录包模式（勾选任意模态开关，仅按实际内容创建对应子目录）：**
```text
wechat_exports/
├── INDEX.md
├── 私聊/
│   └── 张三/
│       ├── 张三.md
│       ├── voice/     # 语音（.wav / .mp3）
│       ├── image/     # 解密后的图片（.jpg / .png / .gif / .webp）
│       ├── video/     # 视频（.mp4 / 未下载时的 _thumb.jpg 封面）
│       └── file/      # 原文件附件（.pdf / .docx / .xlsx / ...）
└── 群聊/
    └── 技术交流/
        ├── 技术交流.md
        └── ...
```

在 Markdown 中的呈现效果示例：
```markdown
## 2026-04-17

**张三** `08:40`
- 明天上午有空吗？
- [语音 8"](voice/20260417_084012_1000000000000000001.wav) 顺便把实验报告核对一下
- ![图片](image/20260417_084035_1000000000000000002.jpg)
- [文件: 季度报告.pdf (2.0MB)](file/季度报告.pdf)

**我** `08:42`：有的，十点图书馆见
```

---

## 从源码运行与打包 `.exe`

### 系统要求

- Windows 10 / 11（64 位）
- 微信 PC 版 **4.x**（`Weixin.exe`，已测试 4.1.x ～ 4.2.2.x）
- 从源码运行需 Python 3.10+（64 位，推荐 3.11～3.13）
- 可选：`ffmpeg`（仅用于语音转 MP3 与 WXGF 高清中图转 JPG；未安装时语音自动输出 WAV、WXGF 图片自动回落标准 JPG/PNG 缩略图）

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

构建完成后将在 `dist\WeChatMDExporter.exe` 生成单文件可执行程序（利用 Windows 原生 CNG `bcrypt.dll` 执行硬件加速 AES-256-CBC 与 AES-128-ECB 解密 + 轻量 `pysilk-mod` SILK v3 解码，无需打包庞大的 OpenSSL 依赖）。

### 开发与测试

```powershell
pip install -r requirements-dev.txt
pytest -v
```

---

## 隐私、安全与免责声明

1. **100% 本地离线运行**：前端零外部 CDN 请求，所有密钥提取/派生、数据库解密、图片/语音解码与 Markdown 渲染均在本机完成，绝不向任何网络接口上传数据。
2. **仅限本机访问**：本地 Web 服务仅绑定 `127.0.0.1` 随机端口，并通过单次随机令牌（`X-Auth-Token`）防跨站请求伪造。
3. **不留明文密钥与临时库**：工具采用只读方式读取运行中 `Weixin.exe` 的 WCDB 密钥，密钥仅驻留内存不落盘；临时解密的 SQLite 副本存放在系统临时目录，点击「安全退出」或关闭窗口时自动彻底删除。
4. **合规声明**：本工具仅用于备份、整理和分析**您个人合法拥有的聊天记录**，严禁用于侵犯他人隐私或其他违法违规用途。因滥用产生的任何后果由使用者自行承担。

## License

[MIT License](LICENSE)
