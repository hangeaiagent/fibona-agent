"""Playwright Real Headless Browser E2E Verification for Fibona Agent (https://devrsi.agentpit.io)."""

import json
import re
import sys
import time
from pathlib import Path
from playwright.sync_api import sync_playwright

BASE_URL = "https://devrsi.agentpit.io"
SCREENSHOTS_DIR = Path("/mnt/mixplode/hunter-prod/fibona-agent/screenshots")
SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)

FORBIDDEN_ENGLISH_TERMS = [
    "Self-Improving Code Agent",
    "Live Console",
    "JSONL Logs",
    "Core & Demos",
    "Quick Templates",
    "Active & Past Sessions",
    "Reasoning Effort",
    "Run Fibona Agent",
    "Cells Stream",
    "Snapshot",
    "Workspace Artifacts",
    "Artifact Preview",
    "Trajectory Inspector",
    "JSONL Filename",
    "Headline Summary",
    "Input Tokens",
    "Output Tokens",
    "Total Tokens",
    "Local Execution",
    "Run the bootstrap cell",
    "Repair the failed cell",
    "You replace the fixed agent loop",
    "Code-as-Agent-Loop",
    "Electron Desktop Console",
    "Fibona Agent in Chrome",
    "Fibona iOS Native App",
    "ESP32 Hardware",
    "REPL Agent Benchmark",
]


def assert_no_forbidden_english(text: str, section_name: str) -> None:
    for term in FORBIDDEN_ENGLISH_TERMS:
        assert term not in text, f"[{section_name}] Found forbidden English term {term!r} in visible text!"


def run_e2e() -> dict:
    js_errors = []
    console_errors = []
    failed_requests = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1600, "height": 1000})
        page = context.new_page()

        page.on("pageerror", lambda err: js_errors.append(str(err)))
        page.on(
            "console",
            lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
        )
        page.on(
            "requestfailed",
            lambda req: failed_requests.append(f"{req.method} {req.url} -> {req.failure}"),
        )

        print(f"[1/4] Navigating to {BASE_URL} ...")
        resp = page.goto(BASE_URL, wait_until="networkidle", timeout=30000)
        assert resp is not None and resp.status == 200, f"Unexpected HTTP status: {resp.status if resp else None}"

        # Wait for templates and health info to populate
        page.wait_for_selector(".template-card", timeout=10000)
        page.wait_for_timeout(1000)
        title = page.title()
        print(f"Page title: {title}")
        assert title == "斐波那契智能体 · 会自己写代码进化的智能助手", f"Unexpected title: {title}"

        # Check visible text on Workspace tab before running task
        ws_initial_text = page.locator("#panel-workspace").inner_text()
        header_text = page.locator("header.topbar").inner_text()
        assert_no_forbidden_english(header_text, "Topbar")
        assert_no_forbidden_english(ws_initial_text, "Workspace Initial")
        assert "1. 在线干活工作台" in header_text
        assert "2. 历史干活记录" in header_text
        assert "3. 它是怎么工作的" in header_text
        assert "系统正常运行中" in header_text
        assert "当前大脑：" in header_text

        s1_path = SCREENSHOTS_DIR / "01_workspace.png"
        page.screenshot(path=str(s1_path), full_page=True)
        print(f"Saved screenshot: {s1_path}")

        print("[2/4] Submitting a real Chinese task in browser UI ...")
        task_prompt = (
            "请一步完成：算出前 10 个斐波那契黄金分割数列以及相邻比值，生成一张全中文的总结网页卡片保存到 `黄金分割卡片.html`，"
            "用中文打印计算结果，然后立刻调用 quit() 结束任务（注意：set_next_cell 的 summary 摘要必须用中文大白话）。"
        )
        page.fill("#task-input", task_prompt)
        page.select_option("#select-effort", "low")
        page.click("#btn-run-task")

        print("Waiting for Fibona Agent to generate and execute steps ...")
        deadline = time.time() + 120
        completed = False
        while time.time() < deadline:
            indicator_text = page.locator("#live-run-indicator").inner_text()
            cells_count = page.locator("#cells-container .cell-card").count()
            print(
                f"  [poll] indicator={indicator_text!r}, cells_count={cells_count}, "
                f"js_errors={js_errors}, console_errors={console_errors}"
            )
            if "✓ 任务已全部完成" in indicator_text and cells_count >= 2:
                completed = True
                break
            if "✕ 执行遇到问题" in indicator_text:
                raise RuntimeError(f"Session failed in UI: {indicator_text}")
            page.wait_for_timeout(2000)

        assert completed, "Timed out waiting for Fibona Agent task to complete in UI"
        cells_count = page.locator("#cells-container .cell-card").count()
        cells_text = page.locator("#cells-container").inner_text()
        print(f"Task completed with {cells_count} steps rendered!")
        assert "第 1 步" in cells_text and "第 2 步" in cells_text
        assert "已完成" in cells_text

        # Check all step summaries in workspace are Chinese
        summaries = [el.inner_text() for el in page.locator("#cells-container .cell-summary").all()]
        print(f"Step summaries: {summaries}")
        for sm in summaries:
            assert not re.search(r"[A-Za-z]{4,}", sm), f"English word found in step summary: {sm!r}"

        s2_path = SCREENSHOTS_DIR / "02_task_execution.png"
        page.screenshot(path=str(s2_path), full_page=True)
        print(f"Saved screenshot: {s2_path}")

        print("[3/4] Switching to Historical Logs tab (#panel-logs) ...")
        page.click("#tab-btn-logs")
        page.wait_for_selector("#logs-tbody tr", timeout=10000)
        page.wait_for_timeout(1500)
        logs_rows = page.locator("#logs-tbody tr").count()
        print(f"Historical logs table rows: {logs_rows}")
        assert logs_rows >= 2

        logs_panel_text = page.locator("#panel-logs").inner_text()
        assert_no_forbidden_english(logs_panel_text, "Logs Panel")
        assert "记录编号" in logs_panel_text
        assert "结果状态" in logs_panel_text
        assert "主要干了什么事" in logs_panel_text
        assert "一共跑了几步" in logs_panel_text

        # Verify every row headline in logs table has no English sentences
        headlines = [el.inner_text() for el in page.locator("#logs-tbody tr td:nth-child(3)").all()]
        print(f"Logs headlines sample: {headlines[:5]}")
        for hl in headlines:
            assert not re.search(r"[A-Za-z]{4,}", hl), f"English found in log headline: {hl!r}"

        s3_path = SCREENSHOTS_DIR / "03_trajectory_logs.png"
        page.screenshot(path=str(s3_path), full_page=True)
        print(f"Saved screenshot: {s3_path}")

        print("[4/4] Switching to How It Works tab (#panel-arch) ...")
        page.click("#tab-btn-arch")
        page.wait_for_selector("#experiments-grid .arch-card", timeout=10000)
        page.wait_for_timeout(1000)

        arch_panel_text = page.locator("#panel-arch").inner_text()
        assert_no_forbidden_english(arch_panel_text, "Arch Panel")
        assert "这个智能助手为什么这么聪明？（大白话讲透它的工作原理）" in arch_panel_text
        assert "1. 自己写代码决定下一步干啥（不当提线木偶）" in arch_panel_text
        assert "给智能助手立下的工作规矩（大白话版系统守则）" in arch_panel_text
        assert "实战演示：智能助手自己写代码陪人下五子棋" in arch_panel_text

        # Ensure no English sentences in instructions or gomoku demo
        assert not re.search(r"[A-Za-z]{4,}", arch_panel_text), (
            f"Unexpected English words in #panel-arch: {re.findall(r'[A-Za-z]{4,}', arch_panel_text)}"
        )

        s4_path = SCREENSHOTS_DIR / "04_architecture_demos.png"
        page.screenshot(path=str(s4_path), full_page=True)
        print(f"Saved screenshot: {s4_path}")

        browser.close()

    result = {
        "url": BASE_URL,
        "title": title,
        "cells_rendered": cells_count,
        "step_summaries": summaries,
        "logs_rows": logs_rows,
        "js_errors": js_errors,
        "console_errors": console_errors,
        "failed_requests": failed_requests,
        "screenshots": [
            str(s1_path),
            str(s2_path),
            str(s3_path),
            str(s4_path),
        ],
    }
    print(json.dumps(result, indent=2, ensure_ascii=False))
    assert len(js_errors) == 0, f"JS errors detected: {js_errors}"
    assert len(console_errors) == 0, f"Console errors detected: {console_errors}"
    return result


if __name__ == "__main__":
    try:
        run_e2e()
    except Exception as exc:
        print(f"E2E Test Failed: {exc}", file=sys.stderr)
        sys.exit(1)
