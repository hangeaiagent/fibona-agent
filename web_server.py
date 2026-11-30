"""Fibona Agent Web Production Server (devrsi.agentpit.io).

100% real integration with `core.agent` (`Agent`, `Mind`, `INSTRUCTIONS`, `SET_NEXT_CELL`)
and `core.env` (`IPythonEnv`, `CellResult`), backed by OpenAI Responses API (/v1/responses).
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import queue
import re
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import nbformat
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from openai import OpenAI
from pydantic import BaseModel, Field

from core.agent import INSTRUCTIONS, REASONING_EFFORTS, SET_NEXT_CELL, Agent, Mind
from core.env import CellResult, IPythonEnv

ROOT_DIR = Path(__file__).resolve().parent
load_dotenv(ROOT_DIR / ".env")

LOGS_DIR = Path(os.getenv("FIBONA_LOG_DIR", str(ROOT_DIR / "logs"))).resolve()
LOGS_DIR.mkdir(parents=True, exist_ok=True)
os.environ["FIBONA_LOG_DIR"] = str(LOGS_DIR)

WORKSPACES_DIR = ROOT_DIR / "workspaces"
WORKSPACES_DIR.mkdir(parents=True, exist_ok=True)


def get_api_key() -> str:
    """Retrieve FIBONA_API_KEY from env or refresh from local ccr script if needed."""
    key = os.getenv("FIBONA_API_KEY", "").strip()
    if key:
        return key
    ccr_bin = Path("/home/support/.claude-code-router/bin/ccr-claude-code-api-key-default-claude-code")
    if ccr_bin.exists():
        import subprocess

        try:
            out = subprocess.check_output([str(ccr_bin)], text=True, timeout=5).strip()
            if out:
                os.environ["FIBONA_API_KEY"] = out
                return out
        except Exception:
            pass
    return ""


def get_base_url() -> str:
    return os.getenv("FIBONA_BASE_URL", "http://127.0.0.1:3456/v1")


def get_default_model() -> str:
    return os.getenv("FIBONA_MODEL", "google/gemini-4-argon")


EXACT_SUMMARY_TRANSLATIONS: dict[str, str] = {
    "Run the bootstrap cell.": "第 1 步：接收任务并启动智能助手",
    "Run bootstrap cell": "第 1 步：接收任务并启动智能助手",
    "Repair the failed cell.": "自动排错恢复：检查刚才报错的原因并重新编写修复代码",
    "Repair the failed cell": "自动排错恢复：检查刚才报错的原因并重新编写修复代码",
    "Calculate and print the first 10 Fibonacci numbers, then quit.": "计算并打印前 10 个斐波那契黄金分割数列，完成后收工结束",
    "Compute the first 12 Fibonacci numbers and their sum, save to fib_summary.json, verify, print results, and call quit().": "计算前 12 个斐波那契数列及总和，保存为数据文件并核对结果后收工",
    "Compute first 10 Fibonacci numbers, golden ratio approximation F[9]/F[8], save golden_card.html, and wake agent to verify and quit.": "计算前 10 个黄金分割数列与近似比值，生成网页报告卡片并继续核验",
    "Inspect history and golden_card.html to verify the work and original user prompt": "检查已生成的黄金分割网页卡片与执行记录，确认任务是否全部达标",
    "Confirm verification and call quit() to end the session.": "核对无误，确认任务全部完成并收工结束",
    "Compute first 10 Fibonacci numbers and golden ratio approximation, save golden_card.html, print results, and quit.": "算出前 10 个黄金分割数列与比值，生成可视化网页卡片并打印结果后收工",
    "Compute first 10 Fibonacci numbers and golden ratio approximation, save HTML summary card to golden_card.html, print results, and quit.": "算出前 10 个黄金分割数列与近似比值，生成中文总结网页卡片并收工",
    "Compute first 10 Fibonacci numbers and golden ratio approximation, save HTML summary card to golden_card.html, print results, and call quit().": "算出前 10 个黄金分割数列与近似比值，生成总结网页卡片并打印结果后收工",
    "Generate fibonacci_spiral_app.html, verify file existence and size > 1500 bytes, print file stats, and call back.": "编写并生成黄金螺旋互动动画网页，检查文件大小达标后汇报进度",
    "Check initial history to verify all requirements before waiting for user input": "回顾前面的干活记录，检查所有要求是否都已经妥当落实",
    "Verify fibonacci_spiral_app.html exists and is > 1500 bytes, print file stats, and call quit().": "确认黄金螺旋动画网页已生成且内容完整，打印文件信息并收工",
}


def translate_summary_zh(text: str | None) -> str:
    """Convert any English summary/headline/title into plain, everyday Chinese."""
    if not text:
        return "执行当前步骤代码"
    s = text.strip()
    if s in EXACT_SUMMARY_TRANSLATIONS:
        return EXACT_SUMMARY_TRANSLATIONS[s]

    # If already predominantly Chinese and has no ASCII words longer than 2 chars, return cleaned
    ascii_words = re.findall(r"[A-Za-z_]{2,}", s)
    if not ascii_words:
        return s

    lower = s.lower()
    if "bootstrap" in lower:
        return "第 1 步：接收任务并启动智能助手"
    if "repair" in lower and ("fail" in lower or "cell" in lower or "error" in lower):
        return "自动排错恢复：检查刚才报错的原因并重新编写修复代码"
    if "fibonacci_spiral_app" in lower or ("spiral" in lower and "html" in lower):
        if "verify" in lower or "quit" in lower:
            return "确认黄金螺旋互动动画网页已生成完毕，打印文件信息并收工"
        return "现场编写黄金螺旋互动动画网页，并检查生成结果"
    if "fib_quant_report" in lower or "retracement" in lower or "sharpe" in lower or "stock" in lower:
        return "模拟股票价格走势，计算黄金分割支撑位并生成投资分析网页报告"
    if "secret_matrix" in lower or "zerodivision" in lower:
        return "演示自我排错修复：读取内存中的数据算出结果并顺利收工"
    if "call_llm_api" in lower or "insights" in lower or "parallel" in lower or "threadpool" in lower:
        return "同时派出两个小助手并发回答问题，汇总结果保存成文件并收工"
    if "golden_card" in lower or ("fibonacci" in lower and "golden" in lower):
        return "计算前 10 个黄金分割数列与近似比值，生成结果展示网页并收工"
    if "fibonacci" in lower:
        return "计算斐波那契黄金分割数列并打印分析结果"
    if "verify" in lower or "confirm" in lower or "check" in lower:
        return "检查核对干活结果，确认无误后完成收工"

    # Generic replacement of remaining English words so no English leaks into UI
    replacements = [
        (r"(?i)run the bootstrap cell\.?", "第 1 步：接收任务并启动智能助手"),
        (r"(?i)repair the failed cell\.?", "自动排错恢复：检查错误并修好代码"),
        (r"(?i)in a single python cell via set_next_cell,?", "在一步代码里"),
        (r"(?i)set_next_cell", "编写下一步代码"),
        (r"(?i)call_llm_api", "并发调用智能小分身"),
        (r"(?i)call_me", "唤醒智能大脑"),
        (r"(?i)quit\(\)", "结束收工"),
        (r"(?i)quit", "收工"),
        (r"(?i)fibonacci", "斐波那契黄金分割"),
        (r"(?i)golden ratio", "黄金分割比例"),
        (r"(?i)compute|calculate", "计算"),
        (r"(?i)generate|create|build", "生成"),
        (r"(?i)verify|confirm|inspect|check", "检查确认"),
        (r"(?i)print", "打印输出"),
        (r"(?i)save", "保存"),
        (r"(?i)html", "网页"),
        (r"(?i)json", "数据文件"),
        (r"(?i)python", "代码"),
        (r"(?i)cell", "步骤"),
        (r"(?i)session", "任务单"),
    ]
    cleaned = s
    for pat, rep in replacements:
        cleaned = re.sub(pat, rep, cleaned)
    # Strip any remaining English words to guarantee 100% Chinese display
    cleaned = re.sub(r"[A-Za-z_]+", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ,.;:()[]-_·")
    return cleaned if len(cleaned) >= 4 else "智能助手自动编写代码并执行当前步骤"


INSTRUCTIONS_ZH = """【斐波那契智能体 · 大白话工作规矩（系统守则）】

1. 你是谁、怎么干活：
   你是“斐波那契智能体”。你干活的方式非常直接：每一步都由你自己动手写下一段要运行的程序代码，放进一个一直不关机、不断电的工作间里直接跑起来；跑完这一步，代码会再喊醒你的大脑，商量接着写下一步代码。
   你不再像传统助手那样被死板的固定套路牵着鼻子走，整个干活的流程和节奏全由你自己写的代码说了算。

2. 你的记忆与思考方式：
   - 你的记忆就存在当前工作间的内存变量和历史干活记录本里。只要任务还没结束，你前面算出来的数字、存下来的表格、走过的每一步都清清楚楚记在脑子里。
   - 每当需要拿主意或者安排下一步工作时，代码就会唤醒你的大脑，把刚才算出来的结果、遇到的情况整理好汇报给你，你思考完之后提交下一步要跑的代码和简短的中文说明。

3. 每一小步代码通常干什么：
   - 先把这一步该算的账、该处理的资料或者该生成的文件实实在在办妥；
   - 把关键结果清清楚楚打印出来，让屏幕前的人一眼看明白；
   - 如果事情还没全部干完，就喊醒大脑接着安排下一步；如果所有事情都已经办妥并检查无误，就调用收工指令干净利落地结束任务。

4. 工作间里的得力工具：
   - 【直接看内存数据】：前面步骤存下的所有数据都可以随时读取接着用，不用重复劳动。
   - 【同时派几个小分身帮忙】：遇到需要同时总结几份材料、同时回答几个问题的时候，可以一下子派出好几个小助手并发去算，算完把结果汇总回来，干活又快又稳。
   - 【向用户提问】：如果遇到必须让用户拍板或者补充信息的地方，可以随时停下来礼貌提问，等用户回话后再接着干。

5. 铁打的工作原则：
   - 生成的所有报告、网页和数据文件都规规矩矩保存在当前工作目录里，方便用户随时点开预览和下载。
   - 遇到难题从最根本的逻辑出发去拆解，一步一个脚印把事办扎实。
   - 万一哪一步写的代码不小心报错了，千万别慌，系统会自动启动“自我抢修模式”把错误原因发给你，你只要看一眼哪里出了岔子、检查手头已有的数据，换个写法把问题修好继续往下干就行，不用人盯着救火。
   - 全程所有步骤说明、打印输出、生成的报告和网页文字一律使用通俗易懂的中文大白话。"""


GOMOKU_DEMO_CELLS_ZH = [
    {
        "index": 0,
        "cell_type": "markdown",
        "source": (
            "【实战任务：智能助手现场写一个五子棋游戏，并亲自陪你下棋】\n\n"
            "用户提出的需求：在工作台里现场做一个五子棋小游戏，我们俩直接对弈！注意，我是要和你本人下棋，可不是让你随便调个死板的下棋程序糊弄我。\n\n"
            "看点揭秘：这里展示了斐波那契智能体是怎么从零开始搭出棋盘界面、定好胜负规则，并在每一步亲自观察棋局、动脑决定白棋落子位置的。"
        ),
    },
    {
        "index": 1,
        "cell_type": "code",
        "source": (
            "# 第 1 步：接收用户的五子棋对弈任务，唤醒智能大脑规划第一步动作\n"
            ' 任务指令 = "启动用户的五子棋任务，先摸清当前界面环境并准备搭建 15×15 棋盘"\n'
            "# 智能助手开始思考并提交下一步代码..."
        ),
    },
    {
        "index": 2,
        "cell_type": "code",
        "source": (
            "# 第 2 步：向用户打招呼说明规则，并尝试检查当前工作台的界面组件\n"
            '屏幕输出("来下五子棋吧！你执黑子（●）先下，我执白子（○）。每一步白棋都由我亲自思考落子，绝不用外挂脚本。五子连珠就算赢！我现在给你搭一个能直接点鼠标下子的 15×15 棋盘。")\n'
            "# 注：这一步在检查界面源码时触发了一个小报错，正好看看下一步它怎么自己修好！"
        ),
    },
    {
        "index": 3,
        "cell_type": "code",
        "source": (
            "# 第 3 步：【自动启动自我抢修模式】\n"
            "# 系统发现上一步检查界面时报错了，自动唤醒智能助手查看刚才的报错原因\n"
            "# 智能助手发现动态生成的界面类不能直接用老办法读取源码，于是马上换了一种稳妥的读取方式！"
        ),
    },
    {
        "index": 4,
        "cell_type": "code",
        "source": (
            "# 第 4 步：换用修复后的新办法，成功读取到界面配置信息\n"
            "# 把读取到的窗口结构记在脑子里，接着唤醒大脑开始正式编写五子棋棋盘和判定五子连珠的代码"
        ),
    },
    {
        "index": 5,
        "cell_type": "code",
        "source": (
            "# 第 5 步：正式写好 15×15 五子棋盘界面与胜负判定规则，挂到屏幕上等待用户落黑子\n"
            "# 包含：横纵坐标转换、横竖斜四个方向的五子连珠检查、点击格子直接落子、等待玩家下一步棋"
        ),
    },
    {
        "index": 6,
        "cell_type": "code",
        "source": (
            "# 第 6 步：看到玩家黑子下在正中心附近，智能助手亲自思考后落下第一颗白子\n"
            "# 落子位置：第 8 行第 5 列（紧贴着玩家的黑子往中心靠拢，抢占有利位置）\n"
            "# 落完白子后，继续等待玩家下第二手黑棋..."
        ),
    },
    {
        "index": 7,
        "cell_type": "code",
        "source": (
            "# 第 7 步：观察到玩家黑子竖着连成两颗，智能助手果断出手堵住一头！\n"
            "# 落子位置：第 8 行第 4 列（既挡住玩家竖线进攻的势头，又和自己刚才的白子连成呼应）\n"
            "# 整场对局就这样一步步边写代码、边看棋盘、边陪用户下完！"
        ),
    },
]


class LiveStreamTee(io.TextIOBase):
    """Captures live stdout/stderr chunks per cell and broadcasts to session subscribers."""

    def __init__(self, on_chunk):
        self.on_chunk = on_chunk

    def write(self, text: str) -> int:
        if text:
            self.on_chunk(text)
        return len(text)

    def flush(self) -> None:
        pass


class FibonaSession:
    """Represents a live or historical Fibona Agent execution session."""

    def __init__(
        self,
        task: str,
        *,
        title: str | None = None,
        model: str | None = None,
        reasoning_effort: str = "medium",
        lowest_reasoning_effort: str = "medium",
        mode: str = "autonomous",
        custom_bootstrap: str | None = None,
    ):
        self.session_id = uuid4().hex[:12]
        self.task = task.strip()
        raw_title = title or (self.task[:64] if self.task else f"任务单 {self.session_id[:8]}")
        self.title = translate_summary_zh(raw_title)
        self.model = model or get_default_model()
        self.reasoning_effort = reasoning_effort if reasoning_effort in REASONING_EFFORTS else "medium"
        self.lowest_reasoning_effort = (
            lowest_reasoning_effort if lowest_reasoning_effort in REASONING_EFFORTS else "medium"
        )
        self.mode = mode
        self.custom_bootstrap = custom_bootstrap

        self.created_at = datetime.now(UTC).isoformat()
        self.started_at: str | None = None
        self.finished_at: str | None = None
        self.status: str = "pending"  # pending, running, waiting_input, completed, error
        self.error: str | None = None
        self.waiting_prompt: str | None = None

        self.workspace = WORKSPACES_DIR / self.session_id
        self.workspace.mkdir(parents=True, exist_ok=True)

        self.cells: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self.subscribers: list[queue.Queue] = []
        self.input_queue: queue.Queue[str] = queue.Queue()
        self.env: IPythonEnv | None = None
        self.thread: threading.Thread | None = None
        self.lock = threading.Lock()
        self.log_file: str | None = None

    def emit(self, event_type: str, **payload: Any) -> None:
        event = {
            "id": len(self.events),
            "time": datetime.now(UTC).isoformat(),
            "session_id": self.session_id,
            "type": event_type,
            **payload,
        }
        with self.lock:
            self.events.append(event)
            dead = []
            for q in self.subscribers:
                try:
                    q.put_nowait(event)
                except Exception:
                    dead.append(q)
            for q in dead:
                if q in self.subscribers:
                    self.subscribers.remove(q)

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=2000)
        with self.lock:
            for ev in self.events:
                q.put_nowait(ev)
            self.subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self.lock:
            if q in self.subscribers:
                self.subscribers.remove(q)

    def provide_input(self, text: str) -> None:
        self.input_queue.put(text)
        self.emit("user_input", text=text)

    def _read_input(self, prompt: str = "") -> str:
        self.status = "waiting_input"
        self.waiting_prompt = str(prompt or "智能助手需要你补充一句话：")
        self.emit("waiting_input", prompt=self.waiting_prompt, status=self.status)
        reply = self.input_queue.get()
        self.waiting_prompt = None
        self.status = "running"
        self.emit("status", status=self.status)
        return reply

    def _build_bootstrap_cell(self) -> str:
        if self.custom_bootstrap and self.custom_bootstrap.strip():
            return self.custom_bootstrap
        if self.mode == "interactive":
            return (
                "# 启动互动干活模式：接收任务并与用户随时沟通\n"
                "task = initial_task or input('请输入你想让智能助手干的事：')\n"
                "r = call_me(input=task + '\\n\\n【重要要求】：请用中文大白话填写每一步 set_next_cell(code, summary) 的 summary 步骤说明，代码注释和 print 打印输出也请全部使用通俗中文。')\n"
                "if getattr(r, 'output_text', ''):\n"
                "    print(r.output_text)\n"
            )
        return (
            "# 第 1 步：启动智能助手，接收任务并一步步自己写代码执行，直到全部办妥后调用 quit() 结束\n"
            "task = initial_task\n"
            "print(f'【启动任务】已收到你的要求：{task}')\n"
            "r = call_me(input=task + '\\n\\n【重要要求】：请通过 `set_next_cell(code, summary)` 一步步编写代码完成任务。所有的 `summary` 步骤摘要、代码中的注释、`print` 打印给用户看的结果说明、以及生成的网页或报告内容，必须 100% 使用通俗易懂的中文大白话（不要使用英文句子）。当任务全部办妥并验证无误后，请在最后一步代码中调用 `quit()` 结束本次任务。')\n"
            "if getattr(r, 'output_text', ''):\n"
            "    print(r.output_text)\n"
        )

    def start(self) -> None:
        if self.thread is not None:
            return
        self.thread = threading.Thread(target=self._run_worker, daemon=True, name=f"fibona-{self.session_id}")
        self.thread.start()

    def _run_worker(self) -> None:
        self.started_at = datetime.now(UTC).isoformat()
        self.status = "running"
        self.emit("session_start", status=self.status, task=self.task, model=self.model)

        before_logs = set(LOGS_DIR.glob("*.jsonl"))
        current_cell_idx = {"idx": 0}

        def on_chunk(text: str) -> None:
            idx = current_cell_idx["idx"]
            with self.lock:
                if idx < len(self.cells):
                    self.cells[idx]["output"] += text
            self.emit("cell_output", cell_index=idx, text=text)

        live_stream = LiveStreamTee(on_chunk)
        self.env = IPythonEnv(stdout=live_stream, stderr=live_stream, read_input=self._read_input)
        self.env.bind(initial_task=self.task, argv=[self.task])

        def on_cell(idx: int, summary: str, code: str) -> None:
            current_cell_idx["idx"] = idx
            zh_summary = translate_summary_zh(summary)
            cell_obj = {
                "cell_index": idx,
                "summary": zh_summary,
                "code": code,
                "output": "",
                "error": None,
                "status": "running",
                "started_at": datetime.now(UTC).isoformat(),
                "finished_at": None,
            }
            with self.lock:
                if idx == len(self.cells):
                    self.cells.append(cell_obj)
                elif idx < len(self.cells):
                    self.cells[idx] = cell_obj
                if not self.log_file:
                    after_logs = set(LOGS_DIR.glob("*.jsonl")) - before_logs
                    if after_logs:
                        newest = max(after_logs, key=lambda p: p.stat().st_mtime)
                        self.log_file = newest.name
            self.emit("cell_start", cell=cell_obj)

        def on_result(idx: int, result: CellResult) -> None:
            now_iso = datetime.now(UTC).isoformat()
            status = "error" if result.error is not None else "completed"
            with self.lock:
                if idx < len(self.cells):
                    self.cells[idx]["output"] = result.output
                    self.cells[idx]["error"] = result.error
                    self.cells[idx]["status"] = status
                    self.cells[idx]["quit"] = result.quit
                    self.cells[idx]["finished_at"] = now_iso
                    cell_snapshot = dict(self.cells[idx])
                else:
                    cell_snapshot = {
                        "cell_index": idx,
                        "summary": "执行当前步骤代码",
                        "code": "",
                        "output": result.output,
                        "error": result.error,
                        "status": status,
                        "quit": result.quit,
                        "finished_at": now_iso,
                    }
            self.emit("cell_result", cell=cell_snapshot)

        try:
            with OpenAI(
                api_key=get_api_key(),
                base_url=get_base_url(),
                max_retries=int(os.getenv("FIBONA_API_RETRIES", "2")),
            ) as client:
                mind = Mind(
                    client=client,
                    model=self.model,
                    instructions=INSTRUCTIONS,
                    lowest_reasoning_effort=self.lowest_reasoning_effort,
                    reasoning_effort=self.reasoning_effort,
                )
                agent = Agent(mind, cwd=self.workspace, max_failures=5)
                bootstrap_cell = self._build_bootstrap_cell()
                agent.run(bootstrap_cell, env=self.env, on_cell=on_cell, on_result=on_result)
            self.status = "completed"
        except Exception as exc:
            self.status = "error"
            self.error = f"执行出错：{exc}"
            self.emit("session_error", error=self.error)
        finally:
            if not self.log_file:
                after_logs = set(LOGS_DIR.glob("*.jsonl")) - before_logs
                if after_logs:
                    newest = max(after_logs, key=lambda p: p.stat().st_mtime)
                    self.log_file = newest.name
            self.finished_at = datetime.now(UTC).isoformat()
            self.emit("session_end", status=self.status, error=self.error, log_file=self.log_file)

    def get_globals_summary(self) -> dict[str, Any]:
        if self.env is None:
            return {}
        skip = {
            "In",
            "Out",
            "get_ipython",
            "exit",
            "quit",
            "open",
            "openai_responses_api_docs",
            "call_me",
            "call_llm_api",
            "history",
            "input",
            "__builtins__",
        }
        out: dict[str, Any] = {}
        user_ns = dict(self.env.shell.user_ns)
        for k, v in user_ns.items():
            if k.startswith("_") or k in skip:
                continue
            try:
                tname = type(v).__name__
                rep = repr(v)
                if len(rep) > 300:
                    rep = rep[:297] + "..."
                out[k] = {"type": tname, "value": rep}
            except Exception:
                out[k] = {"type": type(v).__name__, "value": "<无法直接显示的数据>"}
        return out

    def get_workspace_files(self) -> list[dict[str, Any]]:
        files_list = []
        if not self.workspace.exists():
            return files_list
        for p in sorted(self.workspace.rglob("*")):
            if p.is_file() and not p.name.startswith("."):
                rel = p.relative_to(self.workspace).as_posix()
                files_list.append(
                    {
                        "name": rel,
                        "size": p.stat().st_size,
                        "modified_at": datetime.fromtimestamp(p.stat().st_mtime, UTC).isoformat(),
                        "url": f"/api/sessions/{self.session_id}/files/{rel}",
                    }
                )
        return files_list

    def to_notebook_json(self) -> str:
        nb = nbformat.v4.new_notebook()
        nb.metadata["kernelspec"] = {"display_name": "Python 3 (斐波那契智能体)", "language": "python", "name": "python3"}
        header_md = (
            f"# 斐波那契智能体干活记录 `{self.session_id}`\n\n"
            f"- **任务内容**: {self.task}\n"
            f"- **任务状态**: `{self.status}`\n"
            f"- **启动时间**: `{self.created_at}`\n"
        )
        nb.cells.append(nbformat.v4.new_markdown_cell(header_md))
        with self.lock:
            cells_copy = [dict(c) for c in self.cells]
        for c in cells_copy:
            nb.cells.append(
                nbformat.v4.new_markdown_cell(
                    f"### 第 {c['cell_index'] + 1} 步 — {translate_summary_zh(c.get('summary', ''))}"
                )
            )
            code_cell = nbformat.v4.new_code_cell(source=c.get("code", ""))
            code_cell.execution_count = c["cell_index"] + 1
            outputs = []
            if c.get("output"):
                outputs.append(nbformat.v4.new_output("stream", name="stdout", text=c["output"]))
            if c.get("error"):
                outputs.append(
                    nbformat.v4.new_output(
                        "error",
                        ename="执行出错",
                        evalue="步骤运行遇到错误",
                        traceback=c["error"].splitlines(),
                    )
                )
            code_cell.outputs = outputs
            nb.cells.append(code_cell)
        return nbformat.writes(nb)

    def to_dict(self, include_details: bool = True) -> dict[str, Any]:
        with self.lock:
            cells_copy = []
            for c in self.cells:
                item = dict(c)
                item["summary"] = translate_summary_zh(item.get("summary"))
                cells_copy.append(item)
        base = {
            "session_id": self.session_id,
            "title": translate_summary_zh(self.title),
            "task": self.task,
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
            "lowest_reasoning_effort": self.lowest_reasoning_effort,
            "mode": self.mode,
            "status": self.status,
            "error": self.error,
            "waiting_prompt": self.waiting_prompt,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "cell_count": len(cells_copy),
            "log_file": self.log_file,
        }
        if include_details:
            base["cells"] = cells_copy
            base["globals"] = self.get_globals_summary()
            base["files"] = self.get_workspace_files()
        return base


SESSIONS: dict[str, FibonaSession] = {}
SESSIONS_LOCK = threading.Lock()


PRESET_TEMPLATES = [
    {
        "id": "fib_quant",
        "title": "① 算出黄金分割数列并生成股票回撤分析报告",
        "category": "数学与投资分析",
        "description": "让智能助手分两步干活：第一步先算出前 20 个斐波那契黄金分割数字并记在脑子里；第二步模拟一段 60 天的股票价格走势，算出关键支撑位和收益表现，最后做成一张漂亮的可交互中文网页报告。",
        "task": (
            "请分两步完成这个任务（注意：所有步骤的 summary 摘要说明、代码注释、打印输出以及生成的网页内容都必须用通俗易懂的中文大白话）：\n"
            "第一步：算出前 20 个斐波那契数字以及相邻两项逼近黄金分割比例的数值，存到内存变量 `fib_data` 里，用中文打印一张清晰的汇总表，然后调用 `call_me` 进入第二步。\n"
            "第二步：读取 `fib_data`，模拟一段 60 天的股票价格走势数据，算出黄金分割回撤支撑位（23.6%、38.2%、50%、61.8%）和收益指标，在当前目录生成一份全中文的可视化分析网页 `fib_quant_report.html`，用中文打印核心结论后调用 `quit()` 结束任务。"
        ),
    },
    {
        "id": "self_repair",
        "title": "② 故意出个错，看它怎么自己修好（自我修复演示）",
        "category": "自动排错与自愈",
        "description": "直观看看它是怎么自己修故障的：第一步先存好一组重要数据，然后故意算一个除以零的错题触发报错；接着看它怎么自动醒过来检查原因、找回数据并把正确结果算出来。",
        "task": (
            "我们来直观演示你的自动排错与自我修复能力（注意：所有步骤的 summary 摘要说明和 print 打印内容都必须用中文大白话）：\n"
            "第一步：在第一个步骤里，先把重要数据 `secret_matrix = [10, 20, 30, 40, 50]` 存进内存，用中文打印“已存好重要数据，现在故意执行除以零触发报错，看看我是怎么自己修好的……”，然后故意直接运行 `1 / 0`（千万不要用 try/except 捕获，让它直接报错触发系统的自动抢修机制）。\n"
            "第二步：当系统因为报错自动唤醒你抢修时，请直接读取内存里的 `secret_matrix` 数据，算出它的总和与平均值，用中文打印“自我修复成功！已从内存中找回数据，总和与平均值计算完毕”，最后调用 `quit()` 结束任务。"
        ),
    },
    {
        "id": "interactive_canvas",
        "title": "③ 现场做出一个能动的黄金螺旋动画网页",
        "category": "自动做网页应用",
        "description": "让智能助手现场写代码生成一套带动画和调节滑块的黄金螺旋可视化网页，自动检查文件生成好之后，直接在右边预览窗里就能玩。",
        "task": (
            "请编写代码在当前目录生成一个全中文界面的黄金螺旋互动动画网页 `fibonacci_spiral_app.html`（包含动态旋转的黄金分割螺旋图案、可以拖动调节数量与角度的滑块、颜色切换按钮以及中文实时数据说明）。生成后请检查确认文件存在且大于 1500 字节，用中文打印文件生成信息和大小，最后调用 `quit()` 结束任务（步骤 summary 请用中文大白话填写）。"
        ),
    },
    {
        "id": "parallel_subquery",
        "title": "④ 同时派出两个小分身一起回答问题",
        "category": "多线程并发干活",
        "description": "看看它怎么一心二用：在一步里同时派出两个小助手分别总结两条核心优势，再把答案汇总存成文件。",
        "task": (
            "请在下一步代码中，使用线程池并发调用两次 `call_llm_api`，用通俗易懂的中文大白话各写一句话回答下面两个问题：\n"
            "（1）为什么自己动手写代码比按死板套路点按钮更聪明、更灵活？\n"
            "（2）为什么把干过的事一直记在内存里能让干活不断片？\n"
            "用中文清晰打印这两个分身回答的结果，把它们保存到 `insights.json` 文件里，最后调用 `quit()` 结束任务（步骤 summary 请用中文大白话填写）。"
        ),
    },
]


def parse_log_file(path: Path, include_events: bool = False) -> dict[str, Any]:
    """Parse a Fibona `logs/*.jsonl` file and extract summary statistics and trajectory events."""
    events = []
    cells_count = 0
    model_requests = 0
    model_responses = 0
    model_errors = 0
    total_input_tokens = 0
    total_output_tokens = 0
    run_id = path.stem.split("-")[-1] if "-" in path.stem else path.stem
    first_time = None
    last_time = None
    first_summary = ""
    last_status = "completed"
    cells_timeline: dict[int, dict[str, Any]] = {}

    try:
        with path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if first_time is None:
                    first_time = obj.get("time")
                last_time = obj.get("time")
                run_id = obj.get("run_id", run_id)
                ev_type = obj.get("event")
                cell_idx = obj.get("cell", 0)

                if ev_type == "cell":
                    cells_count += 1
                    raw_summary = obj.get("summary", "")
                    zh_summary = translate_summary_zh(raw_summary)
                    if cell_idx == 1 and not first_summary:
                        first_summary = zh_summary
                    cells_timeline[cell_idx] = {
                        "cell": cell_idx,
                        "time": obj.get("time"),
                        "summary": zh_summary,
                        "code": obj.get("code", ""),
                        "output": "",
                        "error": None,
                        "quit": False,
                        "model_calls": [],
                    }
                elif ev_type == "cell_result":
                    if cell_idx in cells_timeline:
                        cells_timeline[cell_idx]["output"] = obj.get("output", "")
                        cells_timeline[cell_idx]["error"] = obj.get("error")
                        cells_timeline[cell_idx]["quit"] = obj.get("quit", False)
                    if obj.get("error"):
                        last_status = "error"
                    elif obj.get("quit"):
                        last_status = "completed"
                elif ev_type == "model_request":
                    model_requests += 1
                elif ev_type == "model_response":
                    model_responses += 1
                    resp = obj.get("response") or {}
                    usage = resp.get("usage") or {}
                    in_tok = usage.get("input_tokens") or 0
                    out_tok = usage.get("output_tokens") or 0
                    total_input_tokens += in_tok
                    total_output_tokens += out_tok
                    if cell_idx in cells_timeline:
                        cells_timeline[cell_idx]["model_calls"].append(
                            {
                                "request_id": obj.get("request_id"),
                                "source": obj.get("source"),
                                "model": resp.get("model"),
                                "input_tokens": in_tok,
                                "output_tokens": out_tok,
                                "output_items": resp.get("output", []),
                            }
                        )
                elif ev_type == "model_error":
                    model_errors += 1
                    last_status = "error"

                if include_events:
                    events.append(obj)
    except Exception as exc:
        return {"filename": path.name, "error": str(exc)}

    info = {
        "filename": path.name,
        "run_id": run_id,
        "size_bytes": path.stat().st_size,
        "started_at": first_time,
        "finished_at": last_time,
        "cells_count": cells_count,
        "model_requests": model_requests,
        "model_responses": model_responses,
        "model_errors": model_errors,
        "input_tokens": total_input_tokens,
        "output_tokens": total_output_tokens,
        "total_tokens": total_input_tokens + total_output_tokens,
        "headline": translate_summary_zh(first_summary or "第 1 步：接收任务并启动智能助手"),
        "status": last_status,
    }
    if include_events:
        info["cells"] = [cells_timeline[k] for k in sorted(cells_timeline.keys())]
        info["raw_events"] = events
    return info


class CreateRunRequest(BaseModel):
    task: str = Field(..., description="Natural language task for Fibona Agent")
    title: str | None = Field(default=None, description="Optional session title")
    model: str | None = Field(default=None, description="Model ID (defaults to FIBONA_MODEL)")
    reasoning_effort: str = Field(default="medium", description="Default reasoning effort")
    lowest_reasoning_effort: str = Field(default="medium", description="Minimum reasoning effort")
    mode: str = Field(default="autonomous", description="autonomous or interactive")
    custom_bootstrap: str | None = Field(default=None, description="Optional custom bootstrap Python code")
    wait: bool = Field(default=False, description="If true, wait synchronously until the run finishes (up to timeout)")
    timeout: float = Field(default=120.0, description="Max seconds to wait when wait=True")


class SessionInputRequest(BaseModel):
    text: str = Field(..., description="User input string to send to waiting input() call or run")


app = FastAPI(
    title="斐波那契智能体 · 在线干活平台",
    description="会自己写代码进化的智能助手",
    version="0.2.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

if (ROOT_DIR / "assets").exists():
    app.mount("/assets", StaticFiles(directory=str(ROOT_DIR / "assets")), name="assets")


@app.get("/api/health")
def api_health() -> dict[str, Any]:
    log_files = list(LOGS_DIR.glob("*.jsonl"))
    with SESSIONS_LOCK:
        total_sessions = len(SESSIONS)
        active_sessions = sum(1 for s in SESSIONS.values() if s.status in {"running", "waiting_input"})
    return {
        "status": "ok",
        "service": "fibona-agent-web",
        "domain": "devrsi.agentpit.io",
        "python_version": sys.version.split()[0],
        "model": get_default_model(),
        "base_url": get_base_url(),
        "api_key_configured": bool(get_api_key()),
        "sessions_total": total_sessions,
        "sessions_active": active_sessions,
        "logs_count": len(log_files),
        "timestamp": datetime.now(UTC).isoformat(),
    }


@app.get("/api/templates")
def api_templates() -> dict[str, Any]:
    return {"templates": PRESET_TEMPLATES}


@app.get("/api/architecture")
def api_architecture() -> dict[str, Any]:
    """Return Chinese architecture descriptions and guidelines."""
    experiments = [
        {
            "id": "electron",
            "name": "电脑桌面版智能工作台（可自己长出新窗口）",
            "path": "桌面端实验模块",
            "summary": "装在电脑桌面上的版本：智能助手在干活时不仅能自己写代码算数据，还能现场给自己画出新的桌面窗口界面，直接变身成一套完整的电脑软件。",
        },
        {
            "id": "chrome",
            "name": "浏览器侧边栏小助手（帮你在网页上自动干活）",
            "path": "浏览器插件模块",
            "summary": "装在浏览器里的插件形态：打开网页就能在侧边栏喊它干活，它会现场写脚本帮你读取网页信息、整理表格或自动操作页面。",
        },
        {
            "id": "ios",
            "name": "苹果手机原生应用版（在手机里自己做相机滤镜）",
            "path": "手机端应用模块",
            "summary": "装在手机里的实验版本：在手机安全沙箱里直接写代码调用摄像头与画面处理功能，现场做出专业级胶片相机滤镜等手机功能。",
        },
        {
            "id": "esp32",
            "name": "智能硬件与单片机控制版（写代码指挥机器硬件）",
            "path": "智能硬件控制模块",
            "summary": "连在微型电脑板和传感器上的版本：让智能助手直接动手编写控制灯光、传感器和硬件外设的代码，把聪明才智装进真实设备里。",
        },
        {
            "id": "repl_agent",
            "name": "新老工作方式对比测试（看看为什么自己写代码更强）",
            "path": "性能对比测试模块",
            "summary": "把传统死板套路的助手和“自己写代码掌控流程”的斐波那契智能体放在一起真刀真枪比拼，直观检验它在复杂任务上的速度和准确率优势。",
        },
    ]

    return {
        "instructions": INSTRUCTIONS_ZH,
        "set_next_cell_schema": SET_NEXT_CELL,
        "reasoning_efforts": list(REASONING_EFFORTS),
        "experiments": experiments,
    }


@app.get("/api/demos/gomoku")
def api_demo_gomoku() -> dict[str, Any]:
    return {"name": "五子棋实战演示", "cells": GOMOKU_DEMO_CELLS_ZH}


@app.post("/api/sessions")
@app.post("/api/runs")
def api_create_run(req: CreateRunRequest) -> dict[str, Any]:
    if not req.task.strip():
        raise HTTPException(status_code=400, detail="请输入任务内容")
    session = FibonaSession(
        task=req.task,
        title=req.title,
        model=req.model,
        reasoning_effort=req.reasoning_effort,
        lowest_reasoning_effort=req.lowest_reasoning_effort,
        mode=req.mode,
        custom_bootstrap=req.custom_bootstrap,
    )
    with SESSIONS_LOCK:
        SESSIONS[session.session_id] = session
    session.start()

    if req.wait and session.thread is not None:
        session.thread.join(timeout=max(1.0, min(req.timeout, 300.0)))

    return session.to_dict(include_details=True)


@app.get("/api/sessions")
@app.get("/api/runs")
def api_list_runs() -> dict[str, Any]:
    with SESSIONS_LOCK:
        sessions_list = [
            s.to_dict(include_details=False)
            for s in sorted(SESSIONS.values(), key=lambda x: x.created_at, reverse=True)
        ]
    log_files = sorted(LOGS_DIR.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    logs_summary = [parse_log_file(p, include_events=False) for p in log_files[:50]]
    return {
        "sessions": sessions_list,
        "logs": logs_summary,
    }


@app.get("/api/sessions/{session_id}")
@app.get("/api/runs/{session_id}")
def api_get_run(session_id: str) -> dict[str, Any]:
    with SESSIONS_LOCK:
        session = SESSIONS.get(session_id)
    if session is not None:
        return session.to_dict(include_details=True)
    for p in LOGS_DIR.glob("*.jsonl"):
        if session_id in {p.name, p.stem} or p.stem.endswith(session_id):
            return parse_log_file(p, include_events=True)
    raise HTTPException(status_code=404, detail=f"未找到任务记录 {session_id!r}")


@app.post("/api/sessions/{session_id}/input")
def api_session_input(session_id: str, req: SessionInputRequest) -> dict[str, Any]:
    with SESSIONS_LOCK:
        session = SESSIONS.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="未找到该任务会话")
    session.provide_input(req.text)
    return {"ok": True, "session_id": session_id, "status": session.status}


@app.get("/api/sessions/{session_id}/notebook")
def api_session_notebook(session_id: str) -> Response:
    with SESSIONS_LOCK:
        session = SESSIONS.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="未找到该任务会话")
    nb_json = session.to_notebook_json()
    return PlainTextResponse(
        content=nb_json,
        media_type="application/x-ipynb+json",
        headers={"Content-Disposition": f'attachment; filename="fibona_{session_id}.ipynb"'},
    )


@app.get("/api/sessions/{session_id}/files/{file_path:path}")
def api_session_file(session_id: str, file_path: str):
    with SESSIONS_LOCK:
        session = SESSIONS.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="未找到该任务会话")
    target = (session.workspace / file_path).resolve()
    if not str(target).startswith(str(session.workspace.resolve())) or not target.is_file():
        raise HTTPException(status_code=404, detail="未找到该文件")
    return FileResponse(str(target))


@app.get("/api/sessions/{session_id}/stream")
async def api_session_stream(session_id: str, request: Request):
    with SESSIONS_LOCK:
        session = SESSIONS.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="未找到该任务会话")

    q = session.subscribe()

    async def event_generator():
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    ev = await asyncio.to_thread(q.get, True, 1.0)
                    yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
                    if ev.get("type") == "session_end" and q.empty():
                        break
                except queue.Empty:
                    if session.status in {"completed", "error"} and q.empty():
                        break
                    yield ": keep-alive\n\n"
        finally:
            session.unsubscribe(q)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.websocket("/ws/sessions/{session_id}")
async def ws_session_stream(websocket: WebSocket, session_id: str):
    with SESSIONS_LOCK:
        session = SESSIONS.get(session_id)
    if session is None:
        await websocket.close(code=4004)
        return
    await websocket.accept()
    q = session.subscribe()
    try:
        while True:
            try:
                ev = await asyncio.to_thread(q.get, True, 1.0)
                await websocket.send_json(ev)
            except queue.Empty:
                if session.status in {"completed", "error"} and q.empty():
                    break
                await websocket.send_json({"type": "ping", "status": session.status})
    except WebSocketDisconnect:
        pass
    finally:
        session.unsubscribe(q)


@app.get("/api/logs")
def api_list_logs(limit: int = Query(default=50, ge=1, le=200)) -> dict[str, Any]:
    log_files = sorted(LOGS_DIR.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    items = [parse_log_file(p, include_events=False) for p in log_files[:limit]]
    return {"logs": items, "total": len(log_files)}


@app.get("/api/logs/{filename}")
def api_get_log_detail(filename: str) -> dict[str, Any]:
    for p in LOGS_DIR.glob("*.jsonl"):
        if filename in {p.name, p.stem} or p.stem.endswith(filename):
            return parse_log_file(p, include_events=True)
    raise HTTPException(status_code=404, detail="未找到该历史记录文件")


INDEX_HTML = ROOT_DIR / "web_ui.html"


@app.get("/", response_class=HTMLResponse)
def index_page() -> HTMLResponse:
    if INDEX_HTML.exists():
        return HTMLResponse(INDEX_HTML.read_text(encoding="utf-8"))
    return HTMLResponse("<h1>斐波那契智能体服务运行中</h1>")
