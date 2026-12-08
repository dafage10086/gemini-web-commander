# 🚀 Gemini Web Commander（网页版 Gemini 本地代码桥 + 多 Agent 并行编排器）

> **把你的 Gemini（Pro / Ultra）/ ChatGPT / Claude 网页版，变成能直接操作本地电脑写代码、跑测试、甚至多 Agent 并发干活的「零额度焦虑开发台」！**

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](./LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10+-green.svg)](https://www.python.org/)
[![MCP Protocol](https://img.shields.io/badge/MCP-15%20Local%20Tools-purple.svg)](#核心功能15-个本地开发工具)

---

## 💡 为什么要做这个项目？

- **IDE Agent 额度太贵、用得太快**，但你手头已经有 **Gemini Pro / Ultra 网页版** 的充裕对话额度；
- **纯浏览器插件不安全、没工程护栏**，直接暴露全盘终端容易把系统盘改乱；
- **单网页窗口想并发“多 Agent”干活**，又怕脚本多开网页触发账号风控封号！

**Gemini Web Commander** 用「**包工头 + 并发打工仔**」架构彻底解决这三个痛点：

```mermaid
flowchart LR
    U["Chrome 网页版 Gemini (Pro / Ultra 总指挥)"] <-->|"MCP SuperAssistant 扩展 (SSE)"| P["本地安全代码桥 :3006"]
    P --> F["14 个本地受控开发工具\n(弹窗选目录 / 批量改文件 / Git回滚 / 后台任务)"]
    P --> O["外置多 Agent 并行编排器\n(orchestrate_agents)"]
    O --> A1["子 Agent 1\n(只读审计 / 白名单文件A)"]
    O --> A2["子 Agent 2\n(并行改造 / 白名单文件B)"]
    O --> A3["子 Agent 3\n(自动语法自检 + 写前快照备份)"]
```

- **总指挥（包工头）**：你在 Chrome 里正常登录的 **Gemini 网页版**（单窗口真人节奏，不逆向、不抓 Cookie，护号安全）；
- **并发子 Agent（打工仔）**：由外置编排器通过你配置的 **DeepSeek / 硅基流动 / OpenRouter / 本地 Ollama** 等任意 OpenAI 兼容模型同时并发干活，写完自动做 `Python AST / node --check / JSON` 语法检查，写前自动快照支持一键回滚！

---

## ✨ 核心功能（15 个本地开发工具）

| 分组 | 工具 | 能力说明 |
|---|---|---|
| **工作区管理** | `pick_workspace_folder` / `set_workspace` / `get_workspace` / `list_allowed_roots` | 弹窗可视化选项目文件夹，持久化锁定工作区；自动预读项目 `brain/index.md` |
| **源码探索** | `list_dir` / `find_files` / `read_file` / `search_text` | 按通配符递归找文件、按行号读代码、全文关键词检索（自动跳过 `.git`/`node_modules`） |
| **安全编辑** | `edit_file` / `write_file` / `delete_file` | 支持单处与 **`edits` 原子批量替换**（任一不匹配全回滚）；物理拦截 `.env` / `.session` / `auth.json` 与系统盘目录 |
| **执行与回滚** | `run_command` / `background_task` / `git_ops` | 跑 `pytest`/`node --check`、后台起 dev server 看日志、`git status/diff/log/restore_file` 一键后悔药 |
| **多 Agent 编排** | `orchestrate_agents` | 一次并发 2~5 个子 Agent；强制 **无交集文件白名单**（含父子目录防重叠）、写后自动语法自检、**`rollback_run_id` 一键撤销整轮修改** |

---

## ⚡ 3 分钟快速上手（Windows / macOS / Linux）

### 第 1 步：启动本地代码桥
- **Windows**：双击根目录的 **`start_windows.bat`**（首次运行会自动安装 `mcp-superassistant-proxy` 并监听 `http://127.0.0.1:3006/sse`）；
- **macOS / Linux**：终端运行 `chmod +x start_unix.sh && ./start_unix.sh`。

### 第 2 步：安装 Chrome 扩展并连接
1. 在 Chrome 应用商店安装开源扩展 **[MCP SuperAssistant](https://chromewebstore.google.com/search/MCP%20SuperAssistant)**；
2. 打开 `https://gemini.google.com/`，点开右侧 **MCP SuperAssistant** 侧边栏，确认地址为 **`http://127.0.0.1:3006/sse`** 显示绿灯 **`Connected`**（建议只勾选 `local-dev · 15/15`）；
3. 点输入框里的 **`MCP`** 按钮 → 打开 `Auto Insert / Auto Submit / Auto Execute` → 点 **`Insert`** 注入工具说明，直接说：
   > *“调用 `pick_workspace_folder` 弹个文件夹选择框让我选项目目录，然后帮我读目录结构开始干活。”*
4. **（推荐）加载附赠防休眠与防漏捕护航扩展**：在 `chrome://extensions/` 打开右上角「开发者模式」→ 点「加载已解压的扩展程序」选中本仓库的 **`chrome-guard-extension`** 目录，即可让 `gemini.google.com` 切后台 24 小时永不休眠冻住定时器，并自动补捕 Gemini 弹出内置记忆卡片/思考卡片时漏掉的工具代码块！

### 第 3 步（可选）：开启外置多 Agent 并行编排
复制 `subagent_llm.example.json` 为 `subagent_llm.json`，填入任意 OpenAI 兼容接口（DeepSeek / 硅基流动 / OpenRouter / 本地 Ollama `http://127.0.0.1:11434/v1`）的 `base_url` 与 `api_key`，即可在 Gemini 网页版里直接说：
> *“用多 agent 并行检查当前项目：Agent 1 查后端逻辑，Agent 2 查前端安全隐患，汇总给我。”*

---

## 💬 加入交流群（领 Windows 免折腾懒人包 · 交流 AI 编程与模型方案）

欢迎加入我们的 **AI 交流群**，群内分享：
- 📦 **Windows 开箱即用懒人包 & 最新版本更新**
- 🧠 **多 Agent 免费/低成本模型池配置教程**
- 🛠️ **Gemini / Claude / MCP 实战踩坑答疑与玩法交流**

- **QQ 群名**：`AI交流群`
- **QQ 群号**：**`950916664`**

<p align="left">
  <img src="./assets/qq-group-qr.png" alt="AI交流群 QQ群 950916664" width="240" />
</p>

---

## 📄 开源协议

本项目基于 [MIT License](./LICENSE) 开源，欢迎 Star、Fork 与 PR！
