"""浏览器工具层的共享低层工具。

`_repair_json_object` 同时被两处使用：
  - `browser_use_tool.py` 的 `execute()`（extract_content 分支）
  - `app/tool/browser/vision.py` 的视觉层（解析 GUI-Plus 返回的 JSON）

GUI-Plus 相关的几个低层工具也在这里（`vision.py` 与 `browser_use_tool.py` 共用）：
  - 坐标换算：`_gui_plus_to_page_coords`（基础版 gui-plus，缩图坐标系）、
    `_snapshot_to_page_coords`（gui-plus-2026-02-26，0–1000 归一化）、`_png_size`
  - 键盘：`_select_all_active_input`（清空输入框）、`_normalize_key_combo`（按键名规范化）、
    `_read_focused_text_field`（当前聚焦的文本框）

放在这里是为了打断"视觉模块 import 主模块"的环。本模块**只依赖标准库**，
不得 import 任何 app.tool 下的模块，否则会把环重新引入。
"""

import json
import math
import re
import struct
import sys
from typing import Optional


def _repair_json_object(raw: str) -> Optional[dict]:
    """尝试修复 LLM 返回的畸形 JSON 对象（针对 extract_content 的 tool_call 参数结构）。

    返回解析后的 dict；无法修复时返回 None，由调用方决定回退策略。
    """
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        pass

    # 修复1: 相邻字符串之间缺逗号 → "text": "..." "metadata" → "text": "...", "metadata"
    s = re.sub(r'"\s+"', '", "', s)
    # 修复2: 值后紧跟对象/数组缺逗号 → "text": "..." {"x":1} → "text": "...", {"x":1}
    s = re.sub(r'"\s*([\[{])', '",\\1', s)
    # 修复3: 数字/括号值后紧跟字符串缺逗号 → ...:1 "key" → ...:1, "key"
    s = re.sub(r'([0-9}\]])\s*(")', r"\1,\2", s)

    try:
        return json.loads(s)
    except json.JSONDecodeError:
        # 补全缺失的右花括号
        open_b = s.count("{")
        close_b = s.count("}")
        if open_b > close_b:
            s = s + "}" * (open_b - close_b)
            try:
                return json.loads(s)
            except json.JSONDecodeError:
                return None
        return None


# ========== GUI-Plus 坐标换算 ==========
# 百炼 GUI-Plus 会先把截图缩到像素上限以内再识别，返回的坐标基于**缩放后**的图
# （文档：https://help.aliyun.com/zh/model-studio/gui-automation 「解析模型输出」）。
# 项目的视口截图是 1280×1100，默认上限下被缩成 1064×924，模型给的坐标只有真实位置的
# 约 0.83 / 0.84 倍；不换算直接点，会整体落在目标的左上方（2026-12-16 实测复现）。
GUI_PLUS_TOKEN_PIXELS = 28  # 每个视觉 token 对应 28×28 像素
_GUI_PLUS_MAX_PIXELS_HIGH_RES = 12845056  # vl_high_resolution_images=True 时的像素上限


def _gui_plus_smart_resize(
    height: int, width: int, max_pixels: int = _GUI_PLUS_MAX_PIXELS_HIGH_RES
) -> tuple:
    """按文档的 smart_resize 算出 GUI-Plus 实际处理的图像尺寸，返回 (h_bar, w_bar)。

    只处理"超过像素上限则等比缩小"这一种情况：真实截图不会小到触发放大分支。
    """
    factor = GUI_PLUS_TOKEN_PIXELS
    h_bar = round(height / factor) * factor
    w_bar = round(width / factor) * factor
    if h_bar * w_bar > max_pixels:
        beta = math.sqrt((height * width) / max_pixels)
        h_bar = math.floor(height / beta / factor) * factor
        w_bar = math.floor(width / beta / factor) * factor
    return h_bar, w_bar


def _gui_plus_to_page_coords(
    x, y, width: int, height: int, max_pixels: int = _GUI_PLUS_MAX_PIXELS_HIGH_RES
) -> tuple:
    """把 GUI-Plus 返回的坐标换算回页面（截图）像素坐标。

    vision.py 的调用一律带 vl_high_resolution_images=True，所以默认按高清上限算；
    传 max_pixels=1003520 可复现默认（缩图）行为，供测试对照。
    """
    h_bar, w_bar = _gui_plus_smart_resize(height, width, max_pixels)
    if h_bar <= 0 or w_bar <= 0:
        return int(x), int(y)
    return int(round(x * width / w_bar)), int(round(y * height / h_bar))


def _png_size(png_bytes: bytes) -> tuple:
    """从 PNG 的 IHDR 块读出图像尺寸 (width, height)，不依赖 Pillow。"""
    is_png = png_bytes[:8] == b"\x89PNG\r\n\x1a\n" and png_bytes[12:16] == b"IHDR"
    if len(png_bytes) < 24 or not is_png:
        raise ValueError("不是 PNG 数据，读不出图像尺寸")
    return struct.unpack(">II", png_bytes[16:24])


async def _select_all_active_input(page) -> None:
    """全选并清空当前聚焦的输入框，供随后输入覆盖。

    macOS 上 Chromium 的全选是 Cmd+A，Ctrl+A 只是把光标移到行首：实测
    （Chromium 134 / Darwin）在预填"上海"的输入框里 Control+a 后输入"北京"，得到
    "北京上海"而不是"北京"。所以按平台选修饰键，并在全选后补一个 Backspace，
    保证旧值一定被清掉。
    """
    modifier = "Meta" if sys.platform == "darwin" else "Control"
    await page.keyboard.press(f"{modifier}+a")
    await page.keyboard.press("Backspace")


# ========== gui-plus-2026-02-26（官方电脑端 computer_use 协议） ==========
# 快照模型在官方系统提示词下把屏幕当成 1000x1000，返回归一化到 0–1000 的相对坐标
# （2026-12-16 实测：1280×1100 截图上"机票"卡片中心 (616, 743) 返回 [478, 675]；
# 3008×1758 的截图同样落在 0–1000）。官方示例按"截图宽高补齐到 16 的倍数"后的尺寸映射回去。
GUI_PLUS_SNAPSHOT_MODEL = "gui-plus-2026-02-26"
_SNAPSHOT_MAX_LONG_SIDE = 8192


def _snapshot_frame_size(width: int, height: int) -> tuple:
    """官方示例里模型眼中的"屏幕分辨率"：长边超过 8192 先等比缩小，再把宽高补齐到 16 的倍数。"""
    if max(width, height) > _SNAPSHOT_MAX_LONG_SIDE:
        beta = max(width, height) / _SNAPSHOT_MAX_LONG_SIDE
        width, height = int(width / beta), int(height / beta)
    return max(16, round(width / 16) * 16), max(16, round(height / 16) * 16)


def _snapshot_to_page_coords(x, y, width: int, height: int) -> tuple:
    """把快照模型的坐标换算回页面像素。

    模型按 1000x1000 归一化输出；文档示例里出现过大于 1000 的值，遇到时当作已经是页面像素。
    """
    if x > 1000 or y > 1000:
        return int(x), int(y)
    frame_w, frame_h = _snapshot_frame_size(width, height)
    return int(x / 1000 * frame_w), int(y / 1000 * frame_h)


# 模型给的按键名 → Playwright 按键名
_KEY_NAMES = {
    "ctrl": "Control",
    "control": "Control",
    "cmd": "Meta",
    "command": "Meta",
    "super": "Meta",
    "meta": "Meta",
    "win": "Meta",
    "windows": "Meta",
    "alt": "Alt",
    "option": "Alt",
    "opt": "Alt",
    "shift": "Shift",
    "enter": "Enter",
    "return": "Enter",
    "cr": "Enter",
    "esc": "Escape",
    "escape": "Escape",
    "tab": "Tab",
    "space": "Space",
    "backspace": "Backspace",
    "delete": "Delete",
    "del": "Delete",
    "insert": "Insert",
    "home": "Home",
    "end": "End",
    "pageup": "PageUp",
    "pagedown": "PageDown",
    "page up": "PageUp",
    "page down": "PageDown",
    "up": "ArrowUp",
    "down": "ArrowDown",
    "left": "ArrowLeft",
    "right": "ArrowRight",
    "arrowup": "ArrowUp",
    "arrowdown": "ArrowDown",
    "arrowleft": "ArrowLeft",
    "arrowright": "ArrowRight",
    "capslock": "CapsLock",
}
_KEY_NAMES.update({f"f{n}": f"F{n}" for n in range(1, 13)})


def _normalize_key_combo(keys) -> str:
    """把模型给的按键规范成 Playwright 的按键串，例如 ['ctrl', 'a'] → 'Meta+a'、'Return' → 'Enter'。

    实测快照模型清空输入框时给的是 ['ctrl', 'a']，而 Playwright 只认 'Control' 不认 'ctrl'；
    macOS 上 Chromium 的全选/复制/粘贴又是 Cmd（Meta）而不是 Ctrl，所以这里一并换好。
    """
    if isinstance(keys, str):
        parts = [k.strip() for k in keys.split("+")]
    else:
        parts = [str(k).strip() for k in (keys or [])]
    out = []
    for part in parts:
        if not part:
            continue
        name = _KEY_NAMES.get(part.lower()) or _KEY_NAMES.get(
            part.lower().replace(" ", "")
        )
        if name is None:
            # 单个字符保持原样（字母转小写，避免 'A' 被当成 Shift+A），其余首字母大写
            name = part.lower() if len(part) == 1 else part[:1].upper() + part[1:]
        out.append(name)
    if sys.platform == "darwin" and len(out) > 1:
        out = ["Meta" if k == "Control" else k for k in out]
    return "+".join(out)


async def _read_focused_text_field(page) -> Optional[dict]:
    """当前聚焦的文本输入位置：{"kind": "input"|"editable", "value": 现有内容}；没聚焦在可输入处返回 None。"""
    try:
        return await page.evaluate(
            """() => {
                const el = document.activeElement;
                if (!el) return null;
                if (el.value !== undefined) return { kind: 'input', value: el.value || '' };
                if (el.isContentEditable) return { kind: 'editable', value: el.textContent || '' };
                return null;
            }"""
        )
    except Exception:
        return None
