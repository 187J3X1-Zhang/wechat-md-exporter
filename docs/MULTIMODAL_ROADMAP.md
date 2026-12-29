# 多模态聊天记录导出架构与后续扩展方案

本文档阐述 `WeChat MD Exporter` 从 **v2.0.0** 起采用的多模态导出架构设计：在保持核心 Markdown 文本极简紧凑的基础上，允许用户按需勾选导出 **语音、图片、视频、文件** 等特殊消息附件，将单个会话的导出成果由「单个 `.md` 文件」平滑演进为「**`.md` 文件 + 按模态划分的若干子目录**」。

---

## 1. 统一输出目录规范

### 1.1 纯文本模式（默认，未启用任何多模态开关）

保持简洁的扁平结构，方便批量全文检索或直接投喂给 LLM：

```text
<out_dir>/
├── INDEX.md
├── 私聊/
│   ├── 张三.md
│   └── 李四.md
└── 群聊/
    └── 项目群.md
```

### 1.2 多模态目录包模式（启用任一模态导出开关）

每个会话生成独立的自包含目录，包含 1 份会话 `.md` 与若干按模态命名的子目录（仅在该会话实际存在对应模态文件时创建子目录，绝不产生空文件夹）：

```text
<out_dir>/
├── INDEX.md
├── 私聊/
│   └── 张三/
│       ├── 张三.md
│       ├── voice/     # v2.0.0 已实现：WAV / MP3 语音
│       ├── image/     # 后续扩展：JPG / PNG / GIF / WEBP 图片
│       ├── video/     # 后续扩展：MP4 视频与封面缩略图
│       └── file/      # 后续扩展：PDF / Office / 压缩包等原文件
└── 群聊/
    └── 项目群/
        ├── 项目群.md
        ├── voice/
        └── ...
```

**设计优势：**
- **单会话可移植**：直接拷贝或压缩某个 `<会话名>/` 文件夹即可完整迁移到 Obsidian、Typora、VS Code 或归档介质，所有相对路径链接（`voice/...`、`image/...`）均为同级向下引用，零断链。
- **合并单文件模式兼容（`--merge-single`）**：在 `<out_dir>/` 根目录生成 `微信聊天记录合并_<时间戳>.md`，同级生成 `voice/`、`image/`、`video/`、`file/`（文件名自动附加会话前缀防碰撞），同样满足「1 份 `.md` + 若干模态目录」。

---

## 2. 模块解耦与代码扩展点

v2.0.0 已在核心代码中预留完整的多模态抽象边界，新增一种模态只需 4 步接入：

1. **配置层（`src/wechat_md_exporter/media.py`）**：
   - `MODALITY_SUBDIRS` 已定义 `voice`、`image`、`video`、`file` 四个标准子目录名。
   - 在 `MediaExportOptions` 中增加布尔开关（如 `image: bool = False`、`video: bool = False`、`file: bool = False`）及格式选项，并在 `any_enabled` 属性中汇总。
2. **数据访问层（`src/wechat_md_exporter/wechat4.py`）**：
   - `extract_db_keys(db_dir, required_rels, optional_rel_paths=...)` 支持在**同一次进程内存扫描**中顺带提取任意可选辅助库密钥（如 `media_*.db`、`hardlink/hardlink.db`、`message/message_resource.db`、`emoticon/emoticon.db`），即使某些库尚未被微信打开也不会阻断主文本导出。
   - `RawMessage` 已完整携带 `local_id`、`server_id`、`local_type`、`message_content`、`packed_info_data`，足够覆盖全部模态的索引关联键。
3. **解析与链接注入层（`src/wechat_md_exporter/parser.py`）**：
   - 保持 `parse_message_content` 纯函数特性，通过可选参数注入已导出的相对链接（如 v2.0.0 的 `voice_link`，后续可扩展 `media_link` 通用参数）。
   - 凡携带有效本地文件链接或转写文本的消息，分类标签自动升级为 `"card"` 或 `"text"`，确保在 `compact`/`extreme` 压缩模式下**不会被错误折叠为 `×N` 或被当作噪音过滤**。
4. **导出调度与界面层（`exporter.py` / `cli.py` / `server.py` / `web/index.html`）**：
   - `exporter.py` 负责统一管理目录包创建、同名防碰撞、`min_kb` 跳过时的原子清理与 `INDEX.md` 统计汇总。
   - CLI（`--export-<modality>`）与 Web UI（「3. 多模态附件导出」卡片）以独立复选框暴露开关。

---

## 3. 各模态在微信 4.x 中的本地存储与实现路线

基于对 Windows 微信 4.x（`xwechat_files/<account>/`）本地数据结构的实测分析，各模态的实现方案如下：

### 3.1 语音 `voice/`（v2.0.0 已实现）

- **本地存储位置**：全部内嵌在 `db_storage/message/media_*.db` 的 `VoiceInfo` 表中（`voice_data BLOB`），不以独立文件落在 `msg/` 目录。
- **关联方式**：优先通过 `Msg_*.server_id == VoiceInfo.svr_id` 实现 1:1 精确关联，次选 `(chat_username, local_id)` 兜底。
- **编码与解码**：解密 `media_*.db` 后，`voice_data` 为明文微信 SILK v3 流（`\x02#!SILK_V3` + 20ms 帧序列）；通过轻量级 `pysilk-mod` 解码为 24 kHz 单声道 WAV，检测到本机 `ffmpeg` 时支持转码为 32 kbps MP3。
- **内嵌转文字**：同步解析 `Msg_*.packed_info_data`（Protobuf `field 5 -> field 2`）与 XML `<voicemsg transtext="..."/>`，自动还原微信本地已缓存的语音转文字内容。
- **Markdown 语法**：`[语音 8"](voice/20260417_084012_1000000000000000001.wav) 转文字内容`
- **未来可选增强（离线 ASR）**：在已解码的 WAV 基础上，可作为独立可选插件接入 `faster-whisper`、`sherpa-onnx` 或 `FunASR`，为未在微信内点击过「转文字」的历史语音批量生成文字稿，进一步提升 LLM 语料完整度。

### 3.2 图片 `image/`（规划中 — Phase 2）

- **本地存储位置**：
  - 索引库：`db_storage/hardlink/hardlink.db`（`image_hardlink_info_v4` 与 `dir2id` 表）及 `db_storage/message/message_resource.db`（`MessageResourceInfo` / `MessageResourceDetail`）。
  - 原始文件：`xwechat_files/<account>/msg/attach/<md5_dir>/<YYYY-MM>/Img/*.dat`。
- **关联方式**：从 `local_type == 3` 消息的 XML（`<img md5="..." cdnthumburl="..." .../>`）或 `message_resource.db` 提取图片 MD5 与相对路径，定位原图（优先）或缩略图 `.dat`。
- **解密与格式识别**：
  - 微信 4.x 图片 `.dat` 存在多种版本：传统单字节 XOR 加密（可通过 JPG `FF D8` / PNG `89 50` / GIF `47 49` / WEBP `52 49` 魔数自动反推密钥）以及新版 V4 头部加密（前段 AES-128-ECB + 尾部 XOR，需识别魔数头 `\x07\x08V1` / `\x07\x08V2` 并获取图片 AES 密钥）。
  - 解密后根据真实文件头确定扩展名（`.jpg` / `.png` / `.gif` / `.webp`），写入 `<会话>/image/`。
- **Markdown 语法**：`![图片](image/20260417_084012_<md5前8位>.jpg)`（可选开关：原图优先 / 仅缩略图以控制导出体积）。

### 3.3 视频 `video/`（规划中 — Phase 3）

- **本地存储位置**：
  - 索引库：`hardlink.db`（`video_hardlink_info_v4`）与 `message_resource.db`。
  - 原始文件：`xwechat_files/<account>/msg/video/<YYYY-MM>/<md5>.mp4` 及配套封面图 `*_thumb.jpg`（微信 4.x 视频本身通常为未加密的标准 MP4）。
- **关联方式**：从 `local_type == 43` 的 XML `<videomsg md5="..." rawmd5="..." .../>` 与 `video_hardlink_info_v4` 关联本地已下载的视频文件。
- **导出策略**：
  - 因视频体积较大，提供「复制原视频」与「仅复制封面图 / 创建硬链接（同盘零额外空间）」选项。
  - 若某条视频未在本地下载（仅存在于服务器），优雅回落为现有的 `[视频 18"]` 文本占位。
- **Markdown 语法**：`[视频 18"](video/20260417_084012_<md5前8位>.mp4)`。

### 3.4 文件 `file/`（规划中 — Phase 4）

- **本地存储位置**：
  - 索引库：`hardlink.db`（`file_hardlink_info_v4`）与 `message_resource.db`。
  - 原始文件：`xwechat_files/<account>/msg/file/<YYYY-MM>/<原始文件名>`（明文存储）。
- **关联方式**：从 `local_type == (6 << 32) | 49` / `(74 << 32) | 49` 的 XML `<appmsg><title>`、`<md5>` 及 `create_time` 匹配 `file_hardlink_info_v4` 记录与本地路径。
- **导出策略**：
  - 复制至 `<会话>/file/`（保留安全净化后的原始文件名，同名冲突自动加序号后缀），并提供单文件体积上限阈值（如跳过 >100 MB 的大文件，防止导出爆盘）。
- **Markdown 语法**：`[文件: 季度报告.pdf (2.0MB)](file/季度报告.pdf)`。

### 3.5 动画表情（可选补充）

- 对应 `db_storage/emoticon/emoticon.db` 与表情缓存目录；因聊天记录中表情重复率极高，若未来支持，建议按 MD5 去重存入共享表情池并在 `extreme` 模式下默认保持过滤。

---

## 4. 演进原则

1. **只读零入侵**：所有新增模态的解密与拷贝均严格只读，绝不修改微信原始文件或数据库。
2. **体积可控与优雅降级**：每个模态独立开关；未下载到本地的远端资源、未提取到密钥的辅助库均自动回落为结构化文本占位，绝不中断导出流程。
3. **保持单文件 `.exe` 轻量化**：优先采用纯 Python / Windows 原生 API / 极小预编译扩展，避免因重型依赖导致可执行文件膨胀。
