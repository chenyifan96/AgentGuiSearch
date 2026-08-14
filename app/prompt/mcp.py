"""MCP 代理的提示词。"""

from app.prompt.loader import load_prompts

_prompts = load_prompts("mcp")

SYSTEM_PROMPT = _prompts["system_prompt"]

NEXT_STEP_PROMPT = _prompts["next_step_prompt"]

# 额外的专用提示词
TOOL_ERROR_PROMPT = _prompts["tool_error_prompt"]

MULTIMEDIA_RESPONSE_PROMPT = _prompts["multimedia_response_prompt"]
