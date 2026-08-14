from app.prompt.loader import load_prompts

_prompts = load_prompts("toolcall")

SYSTEM_PROMPT = _prompts["system_prompt"]

NEXT_STEP_PROMPT = _prompts["next_step_prompt"]
