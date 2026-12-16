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

`app/tool/browser_use_tool.py` (≈1.6 kLOC; the split is complete — down from 3725 lines) wraps `browser-use`'s `BrowserUseTool` with custom actions and is split by responsibility into `app/tool/browser/*` mixins: `vision.py` (`VisionMixin`), `form_date.py` (`DateMixin`), `form_city.py` (`CityMixin`), `sites/kyfw12306.py` (`Kyfw12306Mixin`), `sites/ly.py` (`LyMixin` — reads Tongcheng flight results straight from the DOM), `cards.py` (`CardsMixin` — intent-card/findings state accessors). `BrowserUseTool` inherits them, so all call sites and `self.`-based state access are unchanged. **Mixin constraint (pydantic v2, empirically verified): mixins hold methods only** — a plain mixin's `Field`/`PrivateAttr` is silently dropped (`ModelMetaclass` only collects private attrs from bases that are themselves pydantic models, so `self._x["k"]=1` fails with `TypeError: 'ModelPrivateAttr' object does not support item assignment`), and a bare annotation becomes a real field. All pydantic declarations stay in the final class body; `tests/test_browser_split_integrity.py` guards this. New actions are dispatched inside `execute()` and fall into these tiers:

- **`click`** — a natural-language target description, resolved in **two** tiers (`_click`): ① **site/common recipe** — hardcoded DOM strategies measured against real sites (date descriptions: 12306's `_select_date_12306` quick-pick bar, else `_select_date_from_calendar` day-cell DOM click; search buttons: `_click_submit_button`, where 12306 is polled for its in-place AJAX result table since its URL never changes, while other sites are judged by URL change; anything else: Playwright `get_by_text` exact-then-contains match); ② **vision fallback** — `_execute_vision_action`, which screenshots and asks GUI-Plus for pixel coordinates. Recipes are per-element and site-gated, so an unrecognized element goes straight to Playwright text match, then to vision. (Playwright's partial text match is unreliable on calendars, which is why dates have their own recipes.)
- **`type`** — resolved in **three** tiers (`_type`): ① the same date recipes, plus `_select_city_from_dropdown` for city/destination descriptions (open the dropdown, click the target city — keyboard nav triggers wrong jumps on OTA sites; on Tongcheng the panel's first page lists only 12 hot cities and typing produces no suggestions, so `_click_city_option` first tries `_click_ly_panel_city` in `sites/ly.py`, which searches the current panel page and then each pinyin tab — the generic fallback would hit a same-named link in the page footer); ② **JS-collected input matching** — for ordinary text, JS collects visible input/textarea/textbox elements (placeholder/label/aria/value), the **main LLM** picks an index, and its center is mouse-clicked; `_last_typed_index` forces vision if the same box would be reused for a different description. This tier is skipped entirely when the main model isn't in `MULTIMODAL_MODELS`; ③ **vision fallback** with `_readback_active_input` verification. The ① recipes are the project's own; tier ② is upstream-style generic matching.
- **`vision_task`** — the last resort after `click`/`type` (the tool description in `Prompt/browser_use.yaml` says so). It hands a multi-step sub-goal to the GUI-Plus **snapshot** `gui-plus-2026-02-26` (`GUI_PLUS_DRIVER_MODEL`) using the vendor's desktop **computer_use** protocol: the system prompt (`gui_plus_driver_pc` in `Prompt/browser_use.yaml`) is the officially recommended text **verbatim** — the docs say the two models' prompts are not interchangeable and that rewriting it degrades output. The model replies `Action: …` plus `<tool_call>{"name":"computer_use","arguments":{"action":…}}</tool_call>`; `_driver_step` turns that into a normalized action with page-pixel coordinates (the model reports 0–1000 normalized), `_execute_driver_action` runs it, and a `terminate` is accepted only after `_verify_task_result` re-reads the form (or the result-page URL, once the page has navigated). Only the last 4 rounds keep their screenshots (`GUI_PLUS_DRIVER_HISTORY_ROUNDS`). On the Tongcheng form it fills and submits the whole search in about 8 rounds.
- **Single-step vision and screenshot reading** stay on the base `gui-plus`: `_execute_vision_action` (prompt `gui_plus_op`) for one click/type, `_vision_analyze` (`gui_plus_analyze`) for reading a screenshot. Both go through `_gui_plus_client()` at `https://dashscope.aliyuncs.com/compatible-mode/v1` with `vl_high_resolution_images`. This model reports coordinates in the frame of the screenshot **as the server downscaled it**, so every click goes through `_gui_plus_to_page_coords` first (`_common.py`); its reply is repaired by `_repair_gui_plus_json` and parameters may be nested or flat (`_action_and_params`). Clearing an input must use `_select_all_active_input` — Ctrl+A is not select-all on macOS.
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
