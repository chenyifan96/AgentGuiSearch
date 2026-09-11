"""场景配置规格：意图卡的字段/绑定/断言声明（app/intent/domains/*.yaml）。

一个场景一份 yaml；load_specs() 带缓存加载全部（模式同 app/prompt/loader.py）。
新场景 = 加一份 yaml，不改代码。
"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

import yaml

_DOMAINS_DIR = Path(__file__).resolve().parent / "domains"
_cache: Optional[List["IntentSpec"]] = None


@dataclass
class FieldSpec:
    """卡字段：提取时的 schema 来源 + 操作描述的绑定规则。"""

    name: str
    label: str  # 注入 prompt / ⚠️ 文案里的中文名
    ftype: str = "text"  # text | date（date 参与提取归一化与 date 匹配策略）
    element_keywords: List[str] = field(default_factory=list)  # 描述含关键词 → 候选绑定
    bind_pattern: Optional[str] = None  # 描述命中正则 → 直接绑定（日期类最强信号）
    bind_priority: int = 10  # 多字段关键词同时命中时，数字小者优先


@dataclass
class UrlAssert:
    """搜索跳转后 URL 参数断言（终闸声明）。"""

    param: str
    match: str


@dataclass
class IntentSpec:
    """一个领域的完整配置。"""

    domain: str
    description: str
    fields: Dict[str, FieldSpec]
    input_asserts: Dict[str, str] = field(default_factory=dict)  # 字段 -> 匹配策略
    url_asserts: Dict[str, UrlAssert] = field(default_factory=dict)  # 字段 -> 参数断言
    # 执行要点：该领域的站点/表单知识，随任务卡一起注入提示词（flight 的既有关键词在 manus.yaml，不迁移）
    execution_notes: List[str] = field(default_factory=list)


def _parse_spec(data: dict) -> Optional[IntentSpec]:
    """解析单份 yaml dict；domain 缺失视为无效配置（跳过并告警）。"""
    domain = data.get("domain")
    if not domain:
        return None
    fields: Dict[str, FieldSpec] = {}
    for name, cfg in (data.get("fields") or {}).items():
        cfg = cfg or {}
        fields[name] = FieldSpec(
            name=name,
            label=cfg.get("label") or name,
            ftype=cfg.get("type") or "text",
            element_keywords=list(cfg.get("element_keywords") or []),
            bind_pattern=cfg.get("bind_pattern"),
            bind_priority=int(cfg.get("bind_priority") or 10),
        )
    input_asserts = {
        k: v.get("match", "eq") for k, v in (data.get("input_asserts") or {}).items()
    }
    url_asserts = {
        k: UrlAssert(param=v.get("param") or k, match=v.get("match", "eq"))
        for k, v in (data.get("url_asserts") or {}).items()
    }
    return IntentSpec(
        domain=domain,
        description=data.get("description") or domain,
        fields=fields,
        input_asserts=input_asserts,
        url_asserts=url_asserts,
        execution_notes=[str(n) for n in (data.get("execution_notes") or [])],
    )


def load_specs(refresh: bool = False) -> List[IntentSpec]:
    """加载 domains/ 下全部场景配置（按文件名排序，结果缓存）。"""
    global _cache
    if _cache is not None and not refresh:
        return _cache
    from app.logger import logger

    specs: List[IntentSpec] = []
    for path in sorted(_DOMAINS_DIR.glob("*.yaml")):
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            spec = _parse_spec(data)
            if spec:
                specs.append(spec)
            else:
                logger.warning(f"[intent] 配置缺少 domain，已跳过: {path.name}")
        except Exception as e:  # 单份配置坏了不影响其余场景
            logger.warning(f"[intent] 配置解析失败 {path.name}: {e}")
    _cache = specs
    return specs


def get_spec(domain: str) -> Optional[IntentSpec]:
    """按 domain 名取配置。"""
    return next((s for s in load_specs() if s.domain == domain), None)
