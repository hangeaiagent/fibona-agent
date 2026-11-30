# Fibona Agent 生产环境部署与全链路验收总结报告（`devrsi.agentpit.io`）

- **部署时间**：2026-11-10
- **目标服务器**：香港生产节点（`mixplode-hk-01` · `34.92.73.207`）
- **正式访问地址**：`https://devrsi.agentpit.io`
- **健康检查接口**：`https://devrsi.agentpit.io/api/health`
- **生产部署目录**：`/mnt/mixplode/hunter-prod/fibona-agent`（软链同步于 `/mnt/mixplode/hunter-dev/fibona-agent`）

---

## 一、部署概览（通俗说明 + 技术规格对照）

> **通俗总结**：
> Fibona Agent 是一个“一边运行、一边自己给自己写代码”的自演进通用智能体（Self-Improving Agent）。传统的 AI 智能体是由外部程序写死一个循环（“问模型 → 调工具 → 再问模型”），而 Fibona Agent 把方向盘完全交给了代码本身——它每次思考后只做一件事：编写下一个 Python 代码格（Cell），放进一个不断电、不清空内存的 IPython 环境里跑起来；当代码需要做新决定时，代码自己调用 `call_me(...)` 唤醒大脑继续写下一格代码；万一哪一格代码报错崩了，系统会自动插入一格“自我修复细胞（`Repair the failed cell`）”唤醒它检查现场变量并自己修好代码继续跑。
> 本次我们把 `fibona-agent` 完整部署到了香港服务器上，接通了本地高性能大模型网关（`/v1/responses`），并用原厂核心引擎搭建了带实时细胞流、全局变量透视、生成物实时预览与 `.jsonl` 轨迹审查器的 Web 生产平台，绑定域名 `https://devrsi.agentpit.io` 且配好了自动续期的 Let's Encrypt HTTPS 证书。

| 维度 | 技术配置详情 |
| :--- | :--- |
| **源仓库地址** | `https://github.com/hangeaiagent/fibona-agent` |
| **生产环境路径** | `/mnt/mixplode/hunter-prod/fibona-agent` |
| **Python 运行时** | `CPython 3.12.16`（由 `~/.local/bin/uv` 管理的 `.venv` 虚拟环境） |
| **监听地址与端口** | `127.0.0.1:8940`（FastAPI + Uvicorn 生产服务 `web_server:app`） |
| **Systemd 服务** | `/etc/systemd/system/fibona-agent.service`（已设置 `enabled` 开机自启与 `Restart=always`） |
| **公网域名与协议** | `https://devrsi.agentpit.io`（HTTP 80 自动 301 跳转 HTTPS 443，保留 ACME 验证目录 `/var/www/radar-acme`） |
| **SSL 证书信息** | Let's Encrypt 正式证书：`/etc/letsencrypt/live/devrsi.agentpit.io/fullchain.pem`（有效期：`2026-11-10` 至 `2027-02-08`） |
| **Nginx 配置文件** | `/etc/nginx/sites-available/devrsi.agentpit.io`（软链至 `/etc/nginx/sites-enabled/devrsi.agentpit.io`） |
| **运行日志目录** | `/mnt/mixplode/hunter-prod/fibona-agent/logs/*.jsonl` |
| **会话工作区目录** | `/mnt/mixplode/hunter-prod/fibona-agent/workspaces/<session_id>/` |

---

## 二、Fibona Agent 核心机制解析与 Web 化架构设计

### 1. 原厂核心引擎机制（`core/agent.py` & `core/env.py`）
1. **`Mind`（大脑与自我意识）**：
   - 承载系统核心指令 `INSTRUCTIONS`、推理强度（`reasoning_effort` / `lowest_reasoning_effort`）以及唯一的宿主工具定义 `SET_NEXT_CELL`（`set_next_cell(code, summary)`）。
   - 提供两个暴露在运行环境中的核心函数：
     - `call_me(input, **params)`（对应 `Mind.wake`）：唤醒智能体自身大脑，使用 OpenAI Responses API 无状态模式（`store=False`）完成工具循环，通过 `Slot.submit` 提交下一个要运行的 Python Cell。
     - `call_llm_api(input, **params)`（对应 `Mind.query`）：不携带宿主指令与 `set_next_cell` 的纯模型函数调用，支持在 Cell 内使用 `ThreadPoolExecutor` 并发执行子任务。
2. **`IPythonEnv` & `Memory`（持久化执行环境与活体记忆）**：
   - 基于 `IPython.core.interactiveshell.InteractiveShell` 构建进程内持久化会话。
   - 变量、函数、导入的模块跨 Cell 持久保存在 `globals()` 中；已完成的每个 Cell 记录在 `history` 列表中（包含 `{code, summary, output, error, status}`）。
3. **`Agent.REPAIR`（自主故障修复机制）**：
   - 当某个 Cell 抛出未捕获异常或未调用 `quit()` 也未通过 `set_next_cell` 选择下一格时，`Agent.run` 会自动注入恢复细胞 `Repair the failed cell`，将错误栈与上下文传给 `call_me`，由模型分析 `globals()` 与 `history` 后自主提交修复后的 Cell 继续执行（最多容忍连续 `max_failures=5` 次失败）。

### 2. Web 生产服务架构（`web_server.py` + `web_ui.html`）
在完全保留原厂 `core/` 与 `fibona.py` CLI 能力的基础上，新增了生产级 Web 服务端 `web_server.py`：
- **100% 真实引擎驱动**：每个 Web 会话（`FibonaSession`）在独立工作线程与独立工作区目录（`workspaces/<session_id>`）中实例化真实的 `IPythonEnv`、`Mind` 与 `Agent`，通过 `on_cell`、`on_result` 与自定义 `LiveStreamTee` 实时捕获每一个 Cell 的代码、标准输出与异常。
- **三大功能模块视图**：
  1. **在线自演进工作台（Live Console）**：支持自定义输入任务、4 个精选自演进预设模板（量化回测、自修复演示、Canvas 交互式应用生成、并发子查询）、推理强度切换、交互式 `input()` 实时回复、`globals()` 内存变量实时快照、工作区生成文件实时预览（支持 HTML iframe 直接渲染）及 `.ipynb` Notebook 导出下载。
  2. **运行日志与轨迹审查器（JSONL Logs Inspector）**：直接解析 `/mnt/mixplode/hunter-prod/fibona-agent/logs/*.jsonl`，统计每个 Run 的 Cells 数量、模型请求次数、Input/Output/Total Tokens，并可点击展开查看任意历史轨迹的完整细胞链。
  3. **核心架构、Demos 与实验项目导航**：展示 `core.agent.INSTRUCTIONS` 原文、多端实验（Electron / Chrome / iOS / ESP32 / REPL Agent）架构说明，以及内置 `demos/gomoku/gomoku.ipynb` 五子棋自演进 Notebook 预览。

---

## 三、OpenAI Responses API (`/v1/responses`) 网关对接配置

`fibona-agent` 原生采用 OpenAI SDK 的 `client.responses.create(...)` 接口（无状态模式 `store=False`，配合 `ResponseFunctionToolCall` 与 `ResponseFunctionToolCallOutputItem` 重放多轮工具调用）。

本次部署直接对接香港服务器本地运行的 Claude Code Router 网关（`http://127.0.0.1:3456/v1`）：
- **环境变量配置文件**（`/mnt/mixplode/hunter-prod/fibona-agent/.env`，权限 `600`）：
  ```dotenv
  FIBONA_BASE_URL=http://127.0.0.1:3456/v1
  FIBONA_API_KEY=<由 /home/support/.claude-code-router/bin/ccr-claude-code-api-key-default-claude-code 获取>
  FIBONA_MODEL=google/gemini-4-argon
  FIBONA_LOG_DIR=/mnt/mixplode/hunter-prod/fibona-agent/logs
  ```
- **动态密钥兜底**：在 `web_server.py` 的 `get_api_key()` 中内置了自动读取与刷新逻辑，确保长期运行稳定性。
- **兼容性实测结论**：`http://127.0.0.1:3456/v1/responses` 对 `tools=[SET_NEXT_CELL]`、`parallel_tool_calls=False`、`store=False` 及多轮 `function_call_output` 回传 100% 原生兼容，无需任何伪造或降级适配。

---

## 四、全链路测试与真机验收结果

### 1. CLI 模式实测验证
执行命令：
```bash
cd /mnt/mixplode/hunter-prod/fibona-agent
~/.local/bin/uv run --env-file .env fibona.py --boot-mode minimal \
  "Write a Python cell that calculates the first 10 Fibonacci numbers, prints them, and calls quit()."
```
- **实测输出**：`[0, 1, 1, 2, 3, 5, 8, 13, 21, 34]`
- **生成日志**：`logs/20261110-162438-e078ca9c44c0412abc272e7f5e9ee42e.jsonl`（完整记录 `cell #0` Bootstrap、`model_request`、`model_response`、`cell #1` 计算并调用 `quit()`，状态 `completed`）。

### 2. HTTPS 开放 API 接口实测验证
1. **健康检查接口 `GET https://devrsi.agentpit.io/api/health`**：
   ```json
   {
     "status": "ok",
     "service": "fibona-agent-web",
     "domain": "devrsi.agentpit.io",
     "python_version": "3.12.16",
     "model": "google/gemini-4-argon",
     "base_url": "http://127.0.0.1:3456/v1",
     "api_key_configured": true,
     "sessions_total": 1,
     "sessions_active": 0,
     "logs_count": 7
   }
   ```
2. **真实任务触发接口 `POST https://devrsi.agentpit.io/api/runs`**：
   - 提交任务：计算前 12 个斐波那契数及其总和，保存至 `fib_summary.json` 并校验输出后调用 `quit()`。
   - 执行结果：Session `26c83577356c` 真实执行了 2 个 Cell（`Cell #0` 唤醒大脑 → `Cell #1` 生成代码计算 `[0, 1, 1, 2, 3, 5, 8, 13, 21, 34, 55, 89]`、总和 `232`，写入工作区文件并完成断言校验），返回 `status: "completed"`。

### 3. Playwright 无头浏览器真机端到端验收（`test_fibona_e2e.py`）
使用 Playwright Chromium 真机访问 `https://devrsi.agentpit.io` 执行全流程自动化测试：
- **页面加载与零报错验证**：
  - HTTP 状态码：`200 OK`
  - 页面标题：`Fibona Agent · 自演进代码智能体控制台 (devrsi.agentpit.io)`
  - `js_errors`: `[]`（0 错误）
  - `console_errors`: `[]`（0 错误）
  - `failed_requests`: `[]`（0 失败请求）
- **浏览器端真实自演进任务交互验证**：
  - 在输入框填入任务并点击启动按钮，前端实时轮询渲染出 `Cell #0`（Bootstrap Cell）与 `Cell #1`（模型通过 `set_next_cell` 生成的斐波那契与黄金分割率计算及 `golden_card.html` 生成代码），状态变为 `✓ 执行完成 (COMPLETED)`，右侧同步展示 `globals()` 变量快照并在预览窗内直接渲染生成的 `golden_card.html` 卡片。
- **验收高清截图存档路径**（位于 `/mnt/mixplode/hunter-prod/fibona-agent/screenshots/`）：
  1. `/mnt/mixplode/hunter-prod/fibona-agent/screenshots/01_workspace.png`：初始在线自演进工作台视图
  2. `/mnt/mixplode/hunter-prod/fibona-agent/screenshots/02_task_execution.png`：真实任务执行完成后的细胞链、`globals()` 变量与 HTML 实时预览视图
  3. `/mnt/mixplode/hunter-prod/fibona-agent/screenshots/03_trajectory_logs.png`：`logs/*.jsonl` 运行日志与轨迹审查器视图
  4. `/mnt/mixplode/hunter-prod/fibona-agent/screenshots/04_architecture_demos.png`：核心架构原理、实验项目矩阵与五子棋 Demo 视图

---

## 五、日常运维常用命令速查

```bash
# 1. 查看服务运行状态
sudo systemctl status fibona-agent.service

# 2. 重启 / 停止 / 启动 Fibona Agent Web 服务
sudo systemctl restart fibona-agent.service
sudo systemctl stop fibona-agent.service
sudo systemctl start fibona-agent.service

# 3. 查看实时服务日志
sudo journalctl -u fibona-agent.service -f

# 4. 查看 Agent 运行生成的 JSONL 轨迹日志
ls -lh /mnt/mixplode/hunter-prod/fibona-agent/logs/
tail -n 20 /mnt/mixplode/hunter-prod/fibona-agent/logs/*.jsonl

# 5. 重新运行 Playwright 真机端到端验收测试
cd /mnt/mixplode/hunter-prod/fibona-agent
~/.local/bin/uv run python test_fibona_e2e.py

# 6. 检查 Nginx 配置与重载
sudo nginx -t && sudo systemctl reload nginx
```
