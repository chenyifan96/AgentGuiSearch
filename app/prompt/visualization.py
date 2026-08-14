from app.prompt.loader import load_prompts

_prompts = load_prompts("visualization")

# 含 {directory} 占位符，由 agent/data_analysis.py 调用 .format() 注入
SYSTEM_PROMPT = _prompts["system_prompt"]

NEXT_STEP_PROMPT = _prompts["next_step_prompt"]
