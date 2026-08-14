from app.prompt.loader import load_prompts

_prompts = load_prompts("planning")

PLANNING_SYSTEM_PROMPT = _prompts["planning_system_prompt"]

NEXT_STEP_PROMPT = _prompts["next_step_prompt"]
