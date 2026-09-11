"""意图引擎：配置驱动的结构化意图提取与对卡校验。

对外接口：IntentCard（卡与断言引擎）、build_intent_card（LLM 提取入口）。
场景配置见 domains/*.yaml，新增领域只需加一份配置。
"""

from app.intent.card import IntentCard
from app.intent.extractor import build_intent_card

__all__ = ["IntentCard", "build_intent_card"]
