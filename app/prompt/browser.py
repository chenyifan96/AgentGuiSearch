from app.prompt.loader import load_prompts

_prompts = load_prompts("browser")

# 注意：SYSTEM_PROMPT 里的 {{...}} 双花括号是字面量（给 LLM 看的 JSON 模板），不 format，保持原样
SYSTEM_PROMPT = _prompts["system_prompt"]

# 含 {url_placeholder} 等 6 个占位符，由 agent/browser.py 调用 .format() 注入
NEXT_STEP_PROMPT = _prompts["next_step_prompt"]
