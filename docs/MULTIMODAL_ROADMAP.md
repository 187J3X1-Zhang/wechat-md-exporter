# 多模态聊天记录导出架构与扩展指南

本文档记录 `WeChat MD Exporter` 的统一多模态导出架构（**v2.1.0 已完整实现语音、图片、视频、文件四大模态**）以及后续新模态的泛化扩展规范。

---

## 1. 实现状态总览

| 模态 | 子目录 | 引入版本 | 本地数据源与解码机制 | Markdown 呈现 |
|---|---|---|---|---|
| 语音 | `voice/` | v2.0.0 | `media_*.db` `VoiceInfo` (`\x02#!SILK_V3`) + `pysilk-mod`（WAV）+ 可选 `ffmpeg`（MP3）；内置转文字取自 `packed_info_data (5,2)` 与 XML `transtext` | `[语音 8"](voice/xxx.wav) 转文字内容` |
| 图片 | `image/` | v2.1.0 | `packed_info_data (3,4)` + `hardlink.db` 定位 `msg/attach/<chat_md5>/<YYYY-MM>/Img/*.dat`；V2（`kvcomm` UIN + `wxid` 派生 AES-128-ECB + 明文中段 + XOR）/ V1 / 旧版 XOR 解密；WXGF 自动经 `ffmpeg` 转 JPG 或优雅回落 `_t.dat` | `![图片](image/xxx.jpg)` |
| 视频 | `video/` | v2.1.0 | `packed_info_data (4,8)` + `hardlink.db` 定位 `msg/video/<YYYY-MM>/*.mp4`（明文）；未下载原视频时回落 `_thumb.jpg` 封面 | `[视频 18"](video/xxx.mp4)` / `![视频 18" 封面](video/xxx_thumb.jpg)` |
| 文件 | `file/` | v2.1.0 | `hardlink.db` + `packed_info_data (7,1,2)` + XML 标题定位 `msg/file/<YYYY-MM>/*`（明文）；保留净化后原文件名、重名自动编号、支持单文件体积上限 | `[文件: 季度报告.pdf (2.0MB)](file/季度报告.pdf)` |
| 离线 ASR | — | 规划中 | 基于已解码的 24kHz WAV 对接可选本地模型（`faster-whisper` / `sherpa-onnx` / `FunASR`），为未点击过微信「转文字」的历史语音补齐文本 | `[语音 8"](voice/xxx.wav) [ASR] 识别文本` |
| 动画表情 | `emoji/` | 规划中 | `emoticon/emoticon.db` + 缓存按 MD5 去重导出（`extreme` 模式默认保持过滤） | `![表情](emoji/xxx.gif)` |

---

## 2. 统一输出目录规范

### 2.1 纯文本模式（未勾选任何多模态开关）

```text
<out_dir>/
├── INDEX.md
├── 私聊/
│   └── 张三.md
└── 群聊/
    └── 项目群.md
```

### 2.2 多模态目录包模式（勾选任意开关）

每个会话输出为独立可迁移目录，仅对实际有产出的模态创建子目录（绝不留空目录）：

```text
<out_dir>/
├── INDEX.md
├── 私聊/
│   └── 张三/
│       ├── 张三.md
│       ├── voice/
│       ├── image/
│       ├── video/
│       └── file/
└── 群聊/
    └── 项目群/
        ├── 项目群.md
        └── ...
```

### 2.3 合并单文件模式（`--merge-single`）

```text
<out_dir>/
├── 微信聊天记录合并_<时间戳>.md
├── voice/
├── image/
├── video/
└── file/
```

---

## 3. 低耦合架构与泛化扩展方式

全链路采用单一职责分层，确保后续新增任意模态（如表情包、笔记附件、离线 ASR）时改动最小化：

1. **统一配置（[media.py](../src/wechat_md_exporter/media.py)）**：
   - `MODALITY_SUBDIRS`、`MODALITY_LABELS_ZH`、`SUPPORTED_MODALITIES` 集中注册全部模态；
   - `MediaExportOptions` 统一封装各模态布尔开关及细项参数，通过 `any_enabled` 与 `enabled_modalities` 驱动后续管线。
2. **统一底层加密与解码（[crypto.py](../src/wechat_md_exporter/crypto.py) / [media.py](../src/wechat_md_exporter/media.py)）**：
   - `crypto.py` 基于 `_BaseAESDecryptor` 同时提供 `AES256CBCDecryptor`（数据库页）与 `AES128ECBDecryptor`（V1/V2 图片），在 Windows 下直接调用系统 CNG `bcrypt.dll` 硬件加速，零 OpenSSL 依赖。
   - `media.py` 为每种模态提供无状态、可独立单测的纯导出函数（`export_voice_blob`、`export_image_candidates`、`export_video_file`、`export_attachment_file`）。
3. **统一 Protobuf 路径提取与链接注入（[parser.py](../src/wechat_md_exporter/parser.py)）**：
   - 单个 15 行通用函数 `extract_protobuf_nested_str(data, path)` 覆盖全部已知 `packed_info_data` 路径：`(5, 2)` 语音转文字、`(3, 4)` 图片哈希、`(4, 8)` 视频哈希、`(7, 1, 2)` 文件磁盘名；
   - `parse_message_content` 通过统一的 `media_link` / `media_is_thumb` 参数注入相对链接，且凡携带有效链接或转文字的条目自动升级为 `"card"` / `"text"`，避免被压缩引擎误折叠或过滤。
4. **可选辅助库容错（[wechat4.py](../src/wechat_md_exporter/wechat4.py)）**：
   - `extract_db_keys` 通过 `optional_rel_paths` 在同一次内存扫描中顺带提取 `media_*.db` 与 `hardlink.db`；若某些辅助库缺失或未被微信打开，仅降级对应模态，绝不中断主文本导出。
   - `exporter.py` 使用单一 `media_handler(msg, modality)` 回调分发全模态导出与只读预览，并在 `min_kb` / 空会话跳过时自动清理全部模态目录中的已写入文件。

---

## 4. 微信 4.x 图片 V2 解密技术备忘

- **15 字节文件头**：`07 08 56 32 08 07`（`\x07\x08V2\x08\x07`）+ `aes_size`（4B LE，通常 1024）+ `xor_size`（4B LE，上限 1 MiB）+ `1B` 保留位。
- **三段载荷**：
  1. `AES-128-ECB` 密文头段：长度 `((aes_size // 16) + 1) * 16`（PKCS#7 填充，1024 → 1040 字节）；
  2. 明文中段：文件大于 ~1 MB 时位于 AES 段与 XOR 尾段之间，无需解密；
  3. 单字节 XOR 尾段：末尾 `xor_size` 字节逐字节异或 `xor_key`。
- **密钥派生**：从 `%APPDATA%\Tencent\xwechat\net*\kvcomm\` 文件名提取账号 `UIN`，按 `aes_key = md5(f"{uin}{wxid}").hexdigest()[:16]`、`xor_key = uin & 0xFF` 派生，并以真实 V2 `.dat` 首块解密结果（JPG/PNG/GIF/WEBP/WXGF 魔数）做强校验。
