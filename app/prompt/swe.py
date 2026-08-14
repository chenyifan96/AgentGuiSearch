from app.prompt.loader import load_prompts

# 注意：{{WINDOW}} 双花括号是字面量（未 format），保持原样
SYSTEM_PROMPT = load_prompts("swe")["system_prompt"]
