"""从 Prompt/ 目录加载 YAML 提示词。

所有提示词集中在项目根目录的 Prompt/ 目录，按模块分文件（如 manus.yaml、browser_use.yaml）。
本模块提供带缓存的加载接口，供 app/prompt/*.py 及各工具引用。
"""

from pathlib import Path
from typing import Any, Dict

import yaml

_PROMPT_DIR = Path(__file__).resolve().parent.parent.parent / "Prompt"
_cache: Dict[str, Dict[str, Any]] = {}


def load_prompts(module: str) -> Dict[str, Any]:
    """加载指定模块的提示词字典。首次读取后缓存。

    Args:
        module: 模块名，对应 Prompt/<module>.yaml

    Returns:
        提示词字典，键为提示词名，值为字符串。
    """
    if module not in _cache:
        path = _PROMPT_DIR / f"{module}.yaml"
        with open(path, "r", encoding="utf-8") as f:
            _cache[module] = yaml.safe_load(f) or {}
    return _cache[module]


def reload(module: str) -> Dict[str, Any]:
    """强制重新加载指定模块（调试用）。"""
    _cache.pop(module, None)
    return load_prompts(module)
