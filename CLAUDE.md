# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A heavily customized fork of **OpenManus** (a general-purpose LLM agent framework) oriented around **GUI/browser search automation** — specifically booking/flight queries on Chinese travel sites (Ctrip/Qunar). The stock OpenManus agent loop (LLM → tool-call → observe) is preserved, but the browser tool, the Manus agent, and the config system have been deeply modified for vision-based GUI operation. Code comments, agent system prompts, and log messages are written in **Chinese** — match that convention when editing.

## Entry points

- `python main.py [--prompt "…"]` — CLI agent (interactive prompt if `--prompt` omitted)
- `python app.py` — FastAPI web UI (runs Manus with SSE streaming to `static/` + `templates/`, opens `http://localhost:5172`)
- `python run_flow.py` — multi-agent planning flow (`app/flow/planning.py`)
- `python run_mcp.py` — MCP-agent variant; `python run_mcp_server.py` / `app/mcp/` are the MCP server
- `python eval/run_eval.py [--cases id1,id2] [--dry-run]` — end-to-end eval harness: runs real flight-query cases from `eval/cases.yaml`, auto-scores them (`eval/judge.py`, unit-tested in `tests/eval/`), writes reports to `eval/reports/` (gitignored). See `eval/README.md`
- `python sandbox_main.py` — SandboxManus variant (`app/agent/sandbox_agent.py`, Docker sandbox)
- Root-level `test_*.py` scripts (`test_simple_actions.py`, `test_date_picker.py`) are **standalone asyncio scripts**, not pytest tests — run directly with `python test_<name>.py`. They exercise `BrowserUseTool` actions.
- Real pytest tests live in `tests/` (`tests/sandbox/` and the eval-judge unit tests in `tests/eval/`): `pytest tests/`

## Setup

1. `pip install -r requirements.txt` (or `uv pip install -r requirements.txt`); `playwright install` for browser automation.
2. `cp config/config.example.toml config/config.toml`, then set LLM keys. `config/config.toml` is gitignored; do not commit it.
3. LLM API keys default to the `DASHSCOPE_API_KEY` env var when absent from the config file.

## Architecture

### Agent core (upstream OpenManus)

`app/agent/base.py` is the agent loop (`run` → `think`/`act`). `toolcall.py` (`ToolCallAgent`) is the function-calling loop used by most agents. `app/llm.py` wraps the OpenAI-compatible client and gates image support on `MULTIMODAL_MODELS`/`REASONING_MODELS` lists. `app/schema.py` defines `Message`/`ToolCall`/`ToolResult`. Prompt **content** lives in root-level `Prompt/*.yaml` (see `Prompt/README.md`); `app/prompt/*.py` are thin wrappers that load it via `app/prompt/loader.py` (cached per process — restart to pick up edits).

### The GUI automation layer (the point of this fork)

`app/tool/browser_use_tool.py` (≈3.4 kLOC) wraps `browser-use`'s `BrowserUseTool` with custom actions. This is the most-changed file; new actions are dispatched inside `execute()` and fall into three tiers:

- **`click` / `type`** — a natural-language target description, resolved in **two** tiers (`_click`/`_type`): ① **site/common recipe** — hardcoded DOM strategies measured against real sites (12306: real-`page.mouse.click` on the `div[id^="citem_"]` station candidate, then verify the hidden 电码 field is non-empty; qunar: `_select_date_from_calendar` day-cell DOM click; `_click_submit_button` for search buttons); ② **vision fallback** — `_execute_vision_action`, which screenshots and asks GUI-Plus for pixel coordinates. The recipe tier is per-element and site-gated, so an unrecognized element goes straight to vision. (Playwright's partial text match is unreliable on calendars, which is why dates have their own recipes.)
- **`vision_task`** — hands a multi-step sub-goal to the Alibaba **GUI-Plus** vision model (`model="gui-plus"` at `https://dashscope.aliyuncs.com/compatible-mode/v1`, via `AsyncOpenAI`), which drives the page screenshot-by-screenshot: each viewport screenshot goes to the model with the instruction, the returned JSON action (`CLICK`/`TYPE`/`SCROLL`/`KEY_PRESS`/`FINISH`/`FAIL` with pixel coordinates) is parsed (with regex repair for malformed JSON) and executed. This is the mechanism for complex widgets like date pickers, which HTML extraction can't handle.
- **Standard browser-use actions** — `go_to_url`, `click_element`, `input_text`, `extract_content`, `scroll_*`, `send_keys`, `select_dropdown_option`, `switch_tab`, etc.

Important behaviors in `browser_use_tool.py`:

- **Anti-loop guards**: the same (URL, action, description) repeated ≥3× in the last 8 actions is refused; `go_to_url`/`open_tab` to the same URL ≥3× is refused; >15 operations on one URL is refused. When tests/agents seem "stuck," this is usually why.
- `get_current_state(lightweight=True)` is the default state feed — returns URL/title/interactive elements **without** full-page screenshot (fast). Screenshots are taken on demand by vision actions.
- Screenshots and HTML dumps are written to `debug_html/` (thousands of files — ignore it; it's generated output).

### Vision-model usage

`app/agent/manus.py` overrides `think()`: while the browser tool is available it injects current browser state into the next-step prompt via `BrowserContextHelper` (`app/agent/browser.py`) — URL/title and a progress note only; the helper deliberately drops screenshots and element indices from the prompt. Vision is NOT done by swapping the agent's `self.llm` to the `vision` LLM anymore: `browser_use_tool.py` calls GUI-Plus directly through its own `AsyncOpenAI` client, and the agent always runs on the fast model. (Some legacy swap/restore code remains in `think()` but never triggers.)

### Config

`app/config.py` is a singleton `Config` loaded from `config/config.toml` (`tomllib`). Section layout: `[llm]` (default model), `[llm.vision]` (vision model, e.g. `qwen-vl-plus`), `[browser]` (headless, proxy, CDP/wss), `[search]`, `[sandbox]`, `[mcp]` (+ `config/mcp.json`), `[runflow]`, `[daytona]`. `config` is imported globally (`from app.config import config`) throughout the codebase.

## Conventions

- Comments/docstrings and agent-facing prompt strings are in Chinese; new code should follow.
- Formatting is enforced by pre-commit (`black`, `isort`, `autoflake`, `trailing-whitespace`, `end-of-file-fixer`): `pre-commit run --all-files`.
- Target Python 3.12 (`.python-version`); macOS environment, browsers run headed (`headless = false`).
- `workspace/` is the agent's working directory for generated files.
- This directory is a git repo (GitHub remote `chenyifan96/AgentGuiSearch`); day-to-day work happens on `main`.
