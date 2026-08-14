import datetime

from app.prompt.loader import load_prompts

# 获取当前时间信息
_now = datetime.datetime.now()
_current_year = _now.year
_current_date_str = _now.strftime('%Y年%m月%d日 %H:%M')

_prompts = load_prompts("manus")

# system_prompt 模板含 {directory}（agent 创建时注入）与 {current_date_str}/{current_year}（此处注入）
# 注意：format 时把 {directory} 保留为字面量，供 agent/manus.py 后续 .format(directory=...) 注入
SYSTEM_PROMPT = _prompts["system_prompt"].format(
    current_date_str=_current_date_str,
    current_year=_current_year,
    directory="{directory}",
)

NEXT_STEP_PROMPT = _prompts["next_step_prompt"]
