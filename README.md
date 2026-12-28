# WeChat MD Exporter

> **本地离线、面向阅读与 AI（LLM）语料整理的 Windows 微信 4.x 聊天记录导出与智能压缩工具**

[![CI](https://img.shields.io/badge/tests-pytest-07c160)](#开发与测试)
[![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11-2563eb)](#系统要求)
[![License](https://img.shields.io/badge/license-MIT-64748b)](LICENSE)

将电脑版微信 **4.x（`Weixin.exe`）** 的本地聊天记录按**指定会话**与**指定时间跨度**导出为干净、紧凑的 Markdown 文件，大幅压缩反复出现的用户名、日期、秒级时间戳与微信原始 XML 噪音；同时内置**旧版未压缩 Markdown 聊天记录压缩器**。

---

## 核心功能

- **零安装独立可执行文件（`.exe`）**：双击 `WeChatMDExporter.exe` 自动在本地浏览器打开离线图形界面，同时支持完整命令行模式（CLI）。
- **可视化会话筛选与实时预览**：
  - 自动探测微信 4.x 数据库目录，列出所有私聊、群聊、企业微信联系人及系统会话，显示消息总数与时间跨度。
  - 支持关键词搜索、分类筛选、按消息数/最近活跃排序、批量勾选（全选/反选/仅选 ≥100 条）。
  - 支持在界面内按当前时间跨度与压缩策略**实时预览 Markdown 渲染效果、源码与精确压缩率**。
- **灵活的时间跨度**：
  - 一键预设：**全部时间 / 近 7 天 / 近 30 天 / 近半年 / 今年 / 自定义起止日期**。
- **三档智能压缩策略**：
  - **紧凑压缩（`compact`，推荐）**：按日分节 `## YYYY-MM-DD`；同人 5 分钟内（可调）连续发言合并并省略重复用户名与时间；时间精确到 `HH:MM` 且同分钟切换不重复；连发相同纯媒体占位折叠为 `[表情] ×5`；超长昵称自动简称。
  - **极限压缩（`extreme`，面向 AI/LLM）**：15 分钟合并窗口，过滤纯表情/拍一拍/系统通知，大群自动生成短代号映射表（`U1`/`U2`…）。
  - **轻度压缩（`light`）**：仅按日分节并合并同人同分钟发言，完整保留每块时间戳与全部内容。
- **全消息类型结构化解析**：完整支持文本、引用回复、图片、语音时长、视频时长、表情、文件（含大小）、链接卡片（自动精简超长跟踪参数）、合并转发摘要、笔记、转账、红包、拍一拍、接龙、位置、音视频通话、小程序、视频号、名片与系统/撤回提示，无原始 XML 残留。
- **体积过滤 & 灵活输出**：支持自定义输出目录、跳过小于指定 KB 的文件（如 `≥10 KB`）、自动生成总索引 `INDEX.md` 或将所选会话合并为单个 Markdown 文件。
- **旧版未压缩 Markdown 压缩**：支持拖入或选择已有的旧版导出 `.md` / `.txt` 文件（兼容多种常见导出格式），按同样规则压缩并输出 `*_压缩.md`，绝不覆盖原文件。

---

## 快速开始

### 方式一：直接运行 Windows `.exe`（推荐）

1. 在 [Releases](../../releases) 下载 `WeChatMDExporter.exe`（或按下方说明本地一键打包）。
2. 确保电脑版微信（4.x）处于**已登录运行**状态。
3. **双击 `WeChatMDExporter.exe`**，浏览器会自动打开本地离线界面（`http://127.0.0.1:<随机端口>`）。
4. 勾选需要导出的会话、选择时间跨度与压缩模式，点击预览或导出即可。

### 方式二：命令行（CLI）模式

`WeChatMDExporter.exe` 与源码模式 `python -m wechat_md_exporter` 参数完全一致：

```powershell
# 启动本地图形界面（无参数默认执行）
.\WeChatMDExporter.exe

# 列出所有会话（支持 --scope private|group|all 与关键词筛选）
.\WeChatMDExporter.exe list --scope all --search "项目,张三" --limit 30

# 导出指定会话、指定时间跨度，跳过小于 10 KB 的文件
.\WeChatMDExporter.exe export --contacts "张三,李四" --since 2026-01-01 --until 2026-06-30 --min-kb 10 --out-dir ./my_exports

# 按快捷时间跨度导出近 30 天群聊，使用极限压缩并合并为单文件（适合喂给 AI）
.\WeChatMDExporter.exe export --scope group --contacts "技术交流" --recent 30d --compression extreme --merge-single

# 压缩已有的旧版未压缩 Markdown 聊天记录（默认输出 *_压缩.md，不覆盖原文件）
.\WeChatMDExporter.exe compress "./历史记录.md" --compression compact --since 2026-04-01
```

---

## 压缩效果示例

**压缩前（典型未压缩导出）：**
```markdown
**张三** · 08:40:46
明天上午有空吗？

**张三** · 08:41:15
一起把实验报告核对一下

**张三** · 08:42:29
顺便带下 U 盘[捂脸]

**我** · 08:42:47
有的，十点图书馆见
```

**压缩后（`compact` 模式）：**
```markdown
## 2026-04-17

**张三** `08:40`
- 明天上午有空吗？
- 一起把实验报告核对一下
- 顺便带下 U 盘[捂脸]

**我** `08:42`：有的，十点图书馆见
```

实测在数万条日常私聊记录中可减少 **45%～50% 的用户名重复**、**60%～65% 的时间戳重复**，文件体积显著下降且完整保留全部语义内容。

---

## 从源码运行与打包 `.exe`

### 系统要求

- Windows 10 / 11（64 位）
- 微信 PC 版 **4.x**（`Weixin.exe`，已测试 4.1.x ～ 4.2.2.x）
- 从源码运行需 Python 3.10+（64 位）

### 源码运行

```powershell
git clone https://github.com/<your-username>/wechat-md-exporter.git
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

构建完成后将在 `dist\WeChatMDExporter.exe` 生成单文件可执行程序（利用 Windows 原生 CNG `bcrypt.dll` 执行硬件加速 AES-256-CBC 解密，无需打包庞大的 OpenSSL 依赖，体积小巧）。

### 开发与测试

```powershell
pip install -r requirements-dev.txt
pytest -v
```

---

## 隐私、安全与免责声明

1. **100% 本地离线运行**：前端零外部 CDN 请求，所有密钥提取、数据库解密与 Markdown 渲染均在本机完成，绝不向任何网络接口上传数据。
2. **仅限本机访问**：本地 Web 服务仅绑定 `127.0.0.1` 随机端口，并通过单次随机令牌（`X-Auth-Token`）防跨站请求伪造。
3. **不留明文密钥与临时库**：工具采用只读方式扫描当前登录用户的 `Weixin.exe` 进程内存获取 SQLCipher 4 密钥，密钥仅驻留内存不落盘；临时解密的 SQLite 副本存放在系统临时目录，点击「安全退出」或关闭窗口时自动彻底删除。
4. **合规声明**：本工具仅用于备份、整理和分析**您个人合法拥有的聊天记录**，严禁用于侵犯他人隐私或其他违法违规用途。因滥用产生的任何后果由使用者自行承担。

## License

[MIT License](LICENSE)
