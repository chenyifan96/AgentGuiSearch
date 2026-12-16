"""视觉操作层（GUI-Plus）。

用到两个型号、两套协议（官方文档写明二者的系统提示词不能共用）：

- 基础版 `gui-plus`，单步动作。`click` / `type` 在站点配方未命中或失败时回退到
  `_execute_vision_action`（截图 → 模型给一个动作和坐标 → 执行）；`_vision_analyze`
  用它读截图内容。它的坐标基于服务端**缩放后**的图，点击前一律经 `_to_page_coords`
  换算回页面像素。
- 快照版 `gui-plus-2026-02-26`，多步驾驶。`vision_task`（`_execute_vision_task`）按官方
  电脑端 computer_use 协议把整个子任务交给它，每步之后重新截图纠偏；它的坐标是 0–1000
  的归一化值，由 `_driver_step` 换算回页面像素。

以 VisionMixin 形式注入 BrowserUseTool：**本模块只提供方法，不声明任何
pydantic 字段或私有属性**——pydantic v2 的 ModelMetaclass 不会从普通 mixin
收集 PrivateAttr（只对 ModelMetaclass 基类做 private_attributes.update），
所以全部 Field / PrivateAttr 一律声明在 browser_use_tool.py 的最终类体内。
同理，本模块类体内除 `def` 外不得有任何赋值或注解语句，否则会被当成
pydantic 字段，污染 model_fields 与 model_dump()。
"""

import asyncio
import base64
import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Optional
from urllib.parse import unquote

from browser_use.browser.context import BrowserContext

from app.config import config
from app.logger import logger
from app.prompt.loader import load_prompts
from app.tool.base import ToolResult
from app.tool.browser._common import (
    GUI_PLUS_SNAPSHOT_MODEL,
    _gui_plus_to_page_coords,
    _normalize_key_combo,
    _png_size,
    _read_focused_text_field,
    _repair_json_object,
    _select_all_active_input,
    _snapshot_to_page_coords,
)


# GUI-Plus 的调用参数（模型名与地址在百炼文档里是固定的，且仅北京地域提供）。
GUI_PLUS_MODEL = "gui-plus"
GUI_PLUS_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
# 不开高清时截图会被缩到 1,003,520 像素以内（1280×1100 → 1064×924），小字和密集控件
# 容易看不清；开启后上限是 12,845,056 像素，本项目的截图不再缩放。
GUI_PLUS_EXTRA_BODY = {"vl_high_resolution_images": True}

# 多步驾驶（vision_task）用官方推荐的快照版：跨应用、多步任务比 gui-plus 强得多，但输出协议不同
# （computer_use 工具调用 + 0–1000 归一化坐标），所以提示词、解析、坐标换算都是单独的一套。
GUI_PLUS_DRIVER_MODEL = GUI_PLUS_SNAPSHOT_MODEL
# 思考模式默认关闭，与官方手机端示例一致（实测同一任务开/关都能完成）；要开就把这里改成 True
GUI_PLUS_DRIVER_EXTRA_BODY = {
    "vl_high_resolution_images": True,
    "enable_thinking": False,
}
GUI_PLUS_DRIVER_HISTORY_ROUNDS = 4  # 请求里只带最近 N 轮截图，更早的轮次压缩成一句动作文字


def _gui_plus_client():
    """新建 GUI-Plus 客户端：key 取环境变量 DASHSCOPE_API_KEY，未设置时退回 config.toml 的 [llm] api_key。"""
    from openai import AsyncOpenAI

    api_key = os.getenv("DASHSCOPE_API_KEY") or config.llm.get("default", {}).get(
        "api_key", ""
    )
    return AsyncOpenAI(api_key=api_key, base_url=GUI_PLUS_BASE_URL)


def _to_page_coords(x, y, img_size: Optional[tuple]):
    """GUI-Plus 坐标 → 页面像素坐标。img_size 是本轮截图的 (width, height)，未知时原样返回。"""
    if not img_size:
        return x, y
    return _gui_plus_to_page_coords(x, y, *img_size)


def _action_and_params(result: dict) -> tuple:
    """从 GUI-Plus 的解析结果里取 (action_type, params)。

    提示词里的格式是 {"action": ..., "parameters": {...}}，但模型经常把参数**平铺**在最外层：
    {"action": "TYPE", "x": [532, 338], "text": "北京"}。没有 "parameters" 这一层时整份结果
    就是参数——否则 TYPE 没有文本、CLICK 没有坐标，动作全部空转（历史日志里 vision_task
    约 39% 的动作是 `KEY_PRESS {}` / `CLICK {}` 这种空参数，原因就在这里）。
    """
    params = result.get("parameters")
    if not isinstance(params, dict) or not params:
        params = result
    return str(result.get("action", "")).strip().upper(), params


def _repair_gui_plus_json(text: str) -> str:
    """修补基础版 gui-plus 单步返回里常见的 JSON 格式毛病（只做文本替换，解析交给调用方）。

    每条规则对应一种实测见过的返回，先后顺序不能随意调换。
    """
    # 修复1: "y": 209 缺少前引号 → "y": 209
    # y 前面不能是字母数字：否则 "key": "enter" 会被改成 "ke"y": ...，整段 JSON 解析失败，
    # KEY_PRESS 的按键参数就这么丢掉了（历史日志里反复出现的 `KEY_PRESS {}` 空转）。
    text = re.sub(r'(?<![\w"])(y")(?=\s*:)', r'"\1', text)

    # 修复2: action值多余空格 " CLICK" → "CLICK"
    text = re.sub(r'"action":\s*"\s+(\w+)\s*"', r'"action": "\1"', text)

    # 修复3: "x": [N, M] → "x": N, "y": M（数组两个值就是坐标）
    text = re.sub(r'"x":\s*\[(\d+),\s*(\d+)\]', r'"x": \1, "y": \2', text)
    # 修复3b: "y": [P, Q] → "y": P（y单独为数组时取第一个）
    text = re.sub(r'"y":\s*\[(\d+),\s*(\d+)\]', r'"y": \1', text)
    # 修复3c: "x": N, M] → "x": N, "y": M}（] 代替 } 且缺 y 键的变体）
    text = re.sub(r'"x":\s*(\d+),\s*(\d+)\s*\]', r'"x": \1, "y": \2}', text)

    # 修复4: "x": N, M 没有 "y": 键 → "x": N, "y": M
    text = re.sub(
        r'"x":\s*(\d+),\s*(\d+)\s*([,}])',
        lambda m: f'"x": {m.group(1)}, "y": {m.group(2)}{m.group(3)}',
        text,
    )
    # 修复4b: gui-plus 多坐标 "y": N, P, Q → "y": N（删除多余坐标）
    text = re.sub(r'"y":\s*(\d+),\s*(\d+),\s*(\d+)', r'"y": \1', text)
    text = re.sub(r'"y":\s*(\d+),\s*(\d+)\s*,', r'"y": \1,', text)

    # 修复5: 重复的 "y" 键（保留第一个）——"x": [N, M], "y": [N, M] 这种返回经上面几步会
    # 出现两个 "y"，而 json.loads 只认最后一个（y 会取成 N）
    text = re.sub(r'"y":\s*(\d+).*?"y":\s*(\d+)', r'"y": \1', text)

    # 修复6: "parameters": {"x": N, "y": M, ...} 但 x/y 在最外层——不需要修补，
    # 解析时由 _action_and_params 兜住（没有 parameters 层就把整份结果当参数）
    return text


def _action_text(output: str) -> str:
    """取驾驶回复里 "Action:" 后面那一句（模型对这一步的说明）。"""
    first_line = (output or "").strip().split("\n", 1)[0]
    return re.sub(r"^\s*Action\s*[:：]\s*", "", first_line).strip() or first_line


def _extract_driver_tool_call(response: str) -> Optional[dict]:
    """从快照模型的回复里取出 <tool_call> 里的 JSON（{"name": …, "arguments": {…}}）。

    取不到或修不好时返回 None，由调用方把"没看懂"反馈给模型重来。
    """
    m = re.search(r"<tool_call>\s*([\s\S]*?)\s*</tool_call>", response or "")
    if not m:
        # 没写闭合标签：退一步取 <tool_call> 之后的第一段 JSON
        m = re.search(r"<tool_call>\s*(\{[\s\S]*\})", response or "")
    if not m:
        return None
    call = _repair_json_object(m.group(1))
    return call if isinstance(call, dict) else None


# computer_use 的动作名 → 内部动作词表（统一大写）。没列在里面的是本项目用不上的动作。
_DRIVER_ACTION_NAMES = {
    "click": "CLICK",
    "left_click": "CLICK",
    "double_click": "DOUBLE_CLICK",
    "triple_click": "DOUBLE_CLICK",  # 官方定义：按双击处理
    "right_click": "RIGHT_CLICK",
    "middle_click": "MIDDLE_CLICK",
    "mouse_move": "MOUSE_MOVE",
    "left_click_drag": "DRAG",
    "drag": "DRAG",
}
# 带坐标的动作：重复动作保护、"页面没变化"提示只对它们生效
_DRIVER_COORD_ACTIONS = frozenset(
    {"CLICK", "DOUBLE_CLICK", "RIGHT_CLICK", "MIDDLE_CLICK", "MOUSE_MOVE", "DRAG"}
)
# scroll 的 pixels 是"滚几格"，一格按这么多像素滚
_DRIVER_SCROLL_STEP = 300


def _driver_step(response: str, img_size: Optional[tuple]) -> Optional[tuple]:
    """把快照模型的一轮回复规范成 (action_type, params)，坐标已换算成页面像素。

    动作词表：CLICK / DOUBLE_CLICK / RIGHT_CLICK / MIDDLE_CLICK / MOUSE_MOVE / DRAG / TYPE /
    KEY_PRESS / SCROLL / WAIT / FINISH / FAIL。回复里没有可解析的 tool_call 时返回 None。
    """
    call = _extract_driver_tool_call(response)
    if not call:
        return None
    args = call.get("arguments")
    args = args if isinstance(args, dict) else {}
    action = str(args.get("action", "")).strip().lower()
    action_text = _action_text(response)

    def point(*keys):
        """按顺序找第一个形如 [x, y] 的坐标并换算成页面像素；没有就返回 None。"""
        for key in keys:
            c = args.get(key)
            if isinstance(c, (list, tuple)) and len(c) >= 2:
                try:
                    x, y = float(c[0]), float(c[1])
                except (TypeError, ValueError):
                    return None
                if img_size:
                    return _snapshot_to_page_coords(x, y, *img_size)
                return int(x), int(y)
        return None

    if action == "type":
        return "TYPE", {"text": str(args.get("text", "") or "")}
    if action == "key":
        keys = args.get("keys") if args.get("keys") is not None else args.get("key")
        return "KEY_PRESS", {"key": _normalize_key_combo(keys)}
    if action in ("scroll", "hscroll"):
        try:
            amount = float(args.get("pixels") or 0)
        except (TypeError, ValueError):
            amount = 0.0
        return "SCROLL", {"axis": "x" if action == "hscroll" else "y", "amount": amount}
    if action == "wait":
        try:
            seconds = float(args.get("time") or 1)
        except (TypeError, ValueError):
            seconds = 1.0
        return "WAIT", {"time": seconds}
    if action == "terminate":
        status = str(args.get("status", "success")).strip().lower()
        return ("FINISH" if status != "failure" else "FAIL"), {"reason": action_text}
    if action == "answer":
        return "FINISH", {"reason": str(args.get("text", "") or "") or action_text}
    if action == "interact":
        return "FAIL", {"reason": f"需要用户介入: {args.get('text', '') or action_text}"}

    name = _DRIVER_ACTION_NAMES.get(action)
    if not name:
        return "UNKNOWN", {"action": action}
    if name == "DRAG":
        params = dict(zip(("x", "y"), point("coordinate") or ()))
        params.update(zip(("x2", "y2"), point("coordinate2") or ()))
        return "DRAG", params
    pos = point("coordinate")
    return name, dict(zip(("x", "y"), pos or ()))


def _driver_messages(
    system_prompt: str,
    goal: str,
    rounds: list,
    feedback: str,
    image_url: str,
    keep: int,
) -> list:
    """按官方多轮格式拼一次驾驶请求。

    rounds 的每一项是 {"output": 模型原始回复, "image_url": 那一轮看到的截图}。只保留最近 keep 轮的
    截图，更早的轮次压缩成一句动作文字放进 "Previous actions"——否则每轮都把之前的全部截图重发，
    请求会随轮数平方增长（官方示例也是只留最近 4 轮）。feedback 是上一轮动作的执行结果（或没执行的
    原因），随当前截图一起放进 <tool_response>。
    """
    instruction = (
        "Please generate the next move according to the UI screenshot, "
        "instruction and previous actions."
    )
    shown = rounds[-keep:] if keep > 0 else []
    older = rounds[: len(rounds) - len(shown)]
    previous = "\n".join(
        f"Step {n}: {_action_text(r.get('output', ''))}" for n, r in enumerate(older, 1)
    )
    messages = [{"role": "system", "content": system_prompt}]
    for n, round_ in enumerate(shown):
        content = []
        if n == 0:
            content.append(
                {
                    "type": "text",
                    "text": f"{instruction}\n\nInstruction: {goal}\n\nPrevious actions:\n{previous or 'None'}",
                }
            )
        content.append({"type": "image_url", "image_url": {"url": round_["image_url"]}})
        messages.append({"role": "user", "content": content})
        messages.append({"role": "assistant", "content": round_["output"]})
    image = {"type": "image_url", "image_url": {"url": image_url}}
    if shown:
        content = [
            {"type": "text", "text": "<tool_response>\n"},
            {"type": "text", "text": feedback},
            image,
            {"type": "text", "text": "\n</tool_response>"},
        ]
    else:
        content = [
            {
                "type": "text",
                "text": f"{instruction}\n\nInstruction: {goal}\n\nPrevious actions:\nNone",
            },
            image,
        ]
    messages.append({"role": "user", "content": content})
    return messages


# 城市名前面允许出现的成分："出发城市输入框改成北京" 这类说法里的框、动词等
_CITY_FILLERS = (
    r"(?:输入框|选择框|文本框|框|栏)?\s*[:：]?\s*"
    r"(?:改成|改为|修改为|更改成|更改为|换成|替换成|替换为|设为|设置成|设置为|填成|填入|填写|填|输入|选择|选)*\s*"
)
# 城市名后面必须紧跟的东西：标点、另一个标签、常见连接词或结尾（防止"北京到达城市"被连着读）
_CITY_BOUNDARY = r"(?=$|[，,。；;、\s]|到达|抵达|目的|出发|返程|日期|时间|机票|航班|的|和|与|及|\d)"


def _goal_cities(goal: str) -> tuple:
    """从任务描述里解析 (出发城市, 到达城市)，解析不出来的那一项是 None。

    "出发城市北京" / "出发: 北京" / "把出发城市输入框改成北京" 都能认；"出发日期…" 不会被当成城市。
    """
    dep = re.search(
        r"出发(?:城市|地)?" + _CITY_FILLERS + r"(?!日期|时间)([一-龥]{2,4})" + _CITY_BOUNDARY,
        goal or "",
    )
    arr = re.search(
        r"(?:到达|抵达|目的)(?:城市|地)?"
        + _CITY_FILLERS
        + r"(?!日期|时间)([一-龥]{2,4})"
        + _CITY_BOUNDARY,
        goal or "",
    )
    return (dep.group(1) if dep else None, arr.group(1) if arr else None)


def _rounded(*values) -> tuple:
    """把坐标值转成整数元组；转不了就退化成字符串，签名照样可比。"""
    try:
        return tuple(int(v) for v in values)
    except (TypeError, ValueError):
        return (str(values)[:60],)


class VisionMixin:
    async def _execute_vision_action(
        self, context: BrowserContext, vision_instruction: str, action_hint: str = "click"
    ) -> ToolResult:
        """
        使用 GUI-Plus 视觉模型执行浏览器操作。

        工作流程：
        1. 截取当前页面的截图
        2. 将截图发送给 GUI-Plus 模型，附带用户指令
        3. 解析模型返回的 JSON（包含 action 和参数）
        4. 执行相应的操作（点击、输入、滚动等）

        Args:
            context: 浏览器上下文
            vision_instruction: 用户的视觉指令（如"点击搜索按钮"、"在出发地输入框输入上海"）
            action_hint: 操作提示（"click" 或 "type"），帮助模型理解意图

        Returns:
            包含操作结果的 ToolResult
        """
        try:
            page = await context.get_current_page()
            await page.bring_to_front()
            await page.wait_for_load_state()

            # 1. 截取当前页面截图（使用 viewport 截图，不是 full_page）
            screenshot_bytes = await page.screenshot(
                type="png",
                full_page=False,  # 只截取可见区域，确保坐标对齐
            )
            screenshot_base64 = base64.b64encode(screenshot_bytes).decode("utf-8")
            image_data_url = f"data:image/png;base64,{screenshot_base64}"

            logger.info(f"[GUI-Plus] Taking screenshot for vision_{action_hint}...")

            # 保存截图用于调试
            debug_dir = Path("debug_html")
            debug_dir.mkdir(exist_ok=True)
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            screenshot_path = debug_dir / f"{timestamp}_vision_{action_hint}.png"
            with open(screenshot_path, "wb") as f:
                f.write(screenshot_bytes)
            logger.info(f"[GUI-Plus] Screenshot saved: {screenshot_path}")
            # 截图的原始尺寸：GUI-Plus 的坐标要按它换算回页面像素
            img_size = _png_size(screenshot_bytes)

            # 2. 构建 GUI-Plus 的 system prompt
            # GUI-Plus 操作代理提示词（集中管理于 Prompt/browser_use.yaml）
            gui_plus_system_prompt = load_prompts("browser_use")["gui_plus_op"]

            # 模型名 / 地址 / key 统一由 _gui_plus_client 管理
            client = _gui_plus_client()
            messages = [
                {"role": "system", "content": gui_plus_system_prompt},
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": image_data_url}},
                        {"type": "text", "text": vision_instruction},
                    ],
                },
            ]

            logger.info(f"[GUI-Plus] Calling model with instruction: {vision_instruction}")

            completion = await client.chat.completions.create(
                model=GUI_PLUS_MODEL,
                messages=messages,
                extra_body=GUI_PLUS_EXTRA_BODY,
            )
            response_content = completion.choices[0].message.content
            logger.info(f"[GUI-Plus] Model response: {response_content}")

            # 空响应检测
            if not response_content or not response_content.strip():
                return ToolResult(error=f"[vision] GUI-Plus 返回了空响应")

            # === 4. 解析 JSON 响应（先用正则修补常见格式毛病，再多轮回退解析） ===
            fixed_response = _repair_gui_plus_json(response_content.strip())
            if fixed_response != response_content:
                logger.warning(f"[GUI-Plus] Fixed JSON format: {fixed_response[:200]}")

            # 尝试提取 JSON
            json_match = re.search(r'\{[\s\S]*\}', fixed_response)
            if not json_match:
                # 尝试修复不完整的 JSON（补缺失的 }）
                incomplete_match = re.search(r'\{[\s\S]*', fixed_response)
                if incomplete_match:
                    incomplete_json = incomplete_match.group()
                    open_braces = incomplete_json.count('{')
                    close_braces = incomplete_json.count('}')
                    missing_braces = open_braces - close_braces
                    if missing_braces > 0:
                        fixed_json = incomplete_json + '}' * missing_braces
                        try:
                            result = json.loads(fixed_json)
                            logger.warning(f"[GUI-Plus] Fixed incomplete JSON response")
                        except json.JSONDecodeError:
                            return ToolResult(error=f"无法从模型响应中解析 JSON: {fixed_response}")
                    else:
                        return ToolResult(error=f"无法从模型响应中解析 JSON: {fixed_response}")
                else:
                    return ToolResult(error=f"无法从模型响应中解析 JSON: {fixed_response}")
            else:
                json_str = json_match.group()
                result = None
                try:
                    result = json.loads(json_str)
                except json.JSONDecodeError as e:
                    # GUI-Plus 偶发返回两个拼接的 JSON 对象（上面的正则贪婪匹配会把它们
                    # 整体捕获成一个串），json.loads 抛 Extra data。取第一个完整对象即可，
                    # 不必因此作废整个视觉动作（2026-09-11 火车票日期填写实测踩坑：
                    # 一次双对象响应让整个 vision_type 报废，日期完全没填上）。
                    if "Extra data" in str(e):
                        try:
                            result, _ = json.JSONDecoder().raw_decode(json_str.lstrip())
                            logger.warning(
                                f"[GUI-Plus] 响应含多个 JSON 对象，取第一个: {json_str[:100]}"
                            )
                        except json.JSONDecodeError:
                            return ToolResult(
                                error=f"JSON 解析失败: {e}, 原始响应: {json_str}"
                            )
                    if result is None:
                        # 尝试补缺失的 }
                        open_braces = json_str.count('{')
                        close_braces = json_str.count('}')
                        if open_braces > close_braces:
                            fixed_json = json_str + '}' * (open_braces - close_braces)
                            try:
                                result = json.loads(fixed_json)
                                logger.warning(
                                    f"[GUI-Plus] Fixed incomplete JSON response"
                                )
                            except json.JSONDecodeError:
                                return ToolResult(
                                    error=f"JSON 解析失败: {e}, 原始响应: {json_str}"
                                )
                        else:
                            # 最后尝试：去除尾部多余字符后再补 }
                            clean_json = re.sub(r'[^}]+$', '', json_str)
                            open_b = clean_json.count('{')
                            close_b = clean_json.count('}')
                            if open_b > close_b:
                                clean_json += '}' * (open_b - close_b)
                            try:
                                result = json.loads(clean_json)
                                logger.warning(
                                    f"[GUI-Plus] Fixed malformed JSON by truncating"
                                )
                            except json.JSONDecodeError:
                                return ToolResult(
                                    error=f"JSON 解析失败: {e}, 原始响应: {json_str}"
                                )

            # 修复 GUI-Plus 不规范的响应格式（参数可能嵌套在 parameters 里，也可能平铺在外层）
            action_type, params = _action_and_params(result)
            thought = result.get("thought", "")

            # 如果没有 action 但有坐标，推断 action 类型
            if not action_type:
                if result.get("x") is not None or params.get("x") is not None:
                    if result.get("text") or params.get("text"):
                        action_type = "TYPE"
                        if not params:
                            params = result
                    else:
                        action_type = "CLICK"
                        if not params:
                            params = result
                    logger.warning(f"[GUI-Plus] Inferred action type: {action_type}")

            # 如果 params 直接包含 x 但 y 在外面或格式错误，尝试修复
            if isinstance(params, dict):
                # 检查 params 中是否有裸的数字（如 {"x": 139, 675} 中的 675）
                # 这种情况下 JSON 解析会失败，所以需要在 JSON 解析前处理
                pass

            logger.info(f"[GUI-Plus] Decision: action={action_type}, thought={thought}")

            # 如果期望的是 type 操作，但模型只返回了 CLICK，需要先点击再输入
            if action_hint == "type" and action_type == "CLICK":
                # 从 vision_instruction 中提取引号内的文本（如 输入'上海' 中的 上海）
                text_match = re.search(r"(?:输入|填入|写入)['\"]([^'\"]+)['\"]", vision_instruction)
                if text_match:
                    text_to_type = text_match.group(1)
                    x = params.get("x")
                    y = params.get("y")
                    if x is not None and y is not None:
                        # 处理坐标格式
                        if isinstance(x, list) and len(x) >= 2:
                            x, y = x[0], x[1]
                        elif isinstance(x, list):
                            x = x[0]
                        if isinstance(y, list):
                            y = y[0]
                        try:
                            x, y = _to_page_coords(int(x), int(y), img_size)
                        except (ValueError, TypeError):
                            pass
                        logger.info(f"[GUI-Plus] Click+Type: ({x}, {y}) then type '{text_to_type}'")
                        await page.mouse.click(x, y)
                        await asyncio.sleep(0.3)
                        await _select_all_active_input(page)  # 全选并清空旧值
                        await asyncio.sleep(0.1)
                        await page.keyboard.type(text_to_type)
                        await asyncio.sleep(0.3)
                        return ToolResult(
                            output=f"[vision] 成功在 ({x}, {y}) 点击并输入: {text_to_type}\n思考过程: {thought}"
                        )

            # 5. 执行操作
            if action_type == "CLICK":
                x = params.get("x")
                y = params.get("y")
                description = params.get("description", "")

                # 处理坐标格式错误的情况
                # 情况1: {"x": [590, 206]} - x 是一个包含两个值的列表
                if isinstance(x, list) and len(x) >= 2:
                    x, y = x[0], x[1]
                elif isinstance(x, list) and len(x) == 1:
                    x = x[0]

                # 情况2: y 也可能是列表
                if isinstance(y, list) and len(y) >= 1:
                    y = y[0]

                if x is None or y is None:
                    return ToolResult(error=f"CLICK 操作缺少坐标: {params}")

                # 确保坐标是数值
                try:
                    x = int(x)
                    y = int(y)
                except (ValueError, TypeError):
                    return ToolResult(error=f"CLICK 坐标格式错误: x={x}, y={y}")

                # 模型坐标基于服务端缩放后的图，换算回页面像素再点
                raw_x, raw_y = x, y
                x, y = _to_page_coords(x, y, img_size)
                logger.info(
                    f"[GUI-Plus] CLICK at ({x}, {y}): {description}"
                    f"（模型返回 ({raw_x}, {raw_y})，截图 {img_size[0]}x{img_size[1]}）"
                )

                # 调试：在截图上标记点击位置
                try:
                    from PIL import Image, ImageDraw
                    debug_screenshot = Image.open(screenshot_path)
                    draw = ImageDraw.Draw(debug_screenshot)
                    # 画一个红色十字标记点击位置
                    draw.ellipse([x-10, y-10, x+10, y+10], outline="red", width=3)
                    draw.line([x-15, y, x+15, y], fill="red", width=2)
                    draw.line([x, y-15, x, y+15], fill="red", width=2)
                    debug_path = screenshot_path.with_name(f"{screenshot_path.stem}_clicked.png")
                    debug_screenshot.save(debug_path)
                    logger.info(f"[GUI-Plus] Debug screenshot with click marker saved: {debug_path}")
                except Exception as debug_err:
                    logger.debug(f"[GUI-Plus] Failed to save debug screenshot: {debug_err}")

                await page.mouse.click(x, y)
                await asyncio.sleep(0.5)  # 等待点击生效

                return ToolResult(
                    output=f"[vision] 成功点击 ({x}, {y}): {description}\n思考过程: {thought}"
                )

            elif action_type == "TYPE":
                text_to_type = params.get("text", "")
                needs_enter = params.get("needs_enter", False)
                description = params.get("description", "输入框")

                # 修复：gui-plus 有时把 text 写在 description 里而不是 text 字段
                if not text_to_type and description:
                    # 尝试从 description 提取引号内的文本，如 "在xxx输入'北京'"
                    text_match = re.search(r"[''\"](\S+?)[''\"]", description)
                    if text_match:
                        text_to_type = text_match.group(1)
                        logger.info(f"[GUI-Plus] 从 description 中提取到文本: {text_to_type}")
                    else:
                        # 尝试匹配 "输入xxx" 模式
                        text_match = re.search(r"输入['\"]?(\S+?)['\"]?$", description)
                        if text_match:
                            text_to_type = text_match.group(1)

                if not text_to_type:
                    # 回退：尝试从原始指令中提取文本（vision_instruction 中有类似 "在xxx输入'yyy'" 的格式）
                    text_match = re.search(r"输入['\"](\S+?)['\"]", vision_instruction)
                    if text_match:
                        text_to_type = text_match.group(1)
                        logger.info(f"[GUI-Plus] 从原始指令中提取到文本: {text_to_type}")

                if not text_to_type:
                    return ToolResult(error="TYPE 操作缺少文本")

                # 获取坐标（必须有坐标才能正确点击输入框）
                x = params.get("x")
                y = params.get("y")

                # 处理 x 或 y 是列表的情况
                if isinstance(x, list) and len(x) >= 2:
                    x, y = x[0], x[1]
                elif isinstance(x, list) and len(x) == 1:
                    x = x[0]
                if isinstance(y, list) and len(y) >= 1:
                    y = y[0]

                if x is not None and y is not None:
                    try:
                        x = int(x)
                        y = int(y)
                    except (ValueError, TypeError):
                        return ToolResult(error=f"TYPE 坐标格式错误: x={x}, y={y}")
                    x, y = _to_page_coords(x, y, img_size)

                    logger.info(f"[GUI-Plus] TYPE: click ({x}, {y}) then type '{text_to_type}'")

                    # 调试：在截图上标记输入位置
                    try:
                        from PIL import Image, ImageDraw
                        debug_screenshot = Image.open(screenshot_path)
                        draw = ImageDraw.Draw(debug_screenshot)
                        # 画一个绿色方框标记输入位置
                        draw.rectangle([x-15, y-10, x+15, y+10], outline="green", width=3)
                        draw.text((x+20, y-5), text_to_type, fill="green")
                        debug_path = screenshot_path.with_name(f"{screenshot_path.stem}_typed.png")
                        debug_screenshot.save(debug_path)
                        logger.info(f"[GUI-Plus] Debug screenshot with type marker saved: {debug_path}")
                    except Exception as debug_err:
                        logger.debug(f"[GUI-Plus] Failed to save debug screenshot: {debug_err}")

                    # 先点击输入框
                    await page.mouse.click(x, y)
                    await asyncio.sleep(0.3)
                    # 全选并删除现有内容
                    await _select_all_active_input(page)
                    await asyncio.sleep(0.1)
                else:
                    logger.warning(f"[GUI-Plus] TYPE: no coordinates, typing at current focus")

                # 输入文本
                await page.keyboard.type(text_to_type)
                if needs_enter:
                    await page.keyboard.press("Enter")

                # 城市类输入多等 0.7s 让下拉列表渲染
                extra_wait = 0.7 if self._is_city_like(description) else 0
                await asyncio.sleep(0.3 + extra_wait)  # 等待输入生效（城市类额外等待下拉）

                # 回读验证
                readback = await self._readback_active_input(page)
                verify_msg = ""
                if readback:
                    if text_to_type in readback:
                        verify_msg = f" | ✓ 已验证当前值: '{readback}'"
                        self._record_finding(f"已成功输入 {description} = {text_to_type}")
                        self._reset_url_counter(page.url)
                    else:
                        is_city = "下拉" if self._is_city_like(description) else ""
                        verify_msg = f" | ⚠️⚠️ 输入框值仍为'{readback}'而非'{text_to_type}'（{is_city}选择器需要点击下拉选项！下一步请：click 下拉列表中的{text_to_type}"

                return ToolResult(
                    output=f"[vision] 成功在 ({x}, {y}) {description} 输入: {text_to_type}{verify_msg}\n思考过程: {thought}"
                )

            elif action_type == "SCROLL":
                direction = params.get("direction", "down")
                amount = params.get("amount", "medium")

                scroll_amounts = {"small": 100, "medium": 300, "large": 600}
                pixels = scroll_amounts.get(amount, 300)
                if direction == "up":
                    pixels = -pixels

                await page.mouse.wheel(0, pixels)
                return ToolResult(output=f"[vision] 成功滚动 {direction} {amount}")

            elif action_type == "KEY_PRESS":
                key = params.get("key", "")
                if key:
                    await page.keyboard.press(key)
                    return ToolResult(output=f"[vision] 成功按下按键: {key}")
                return ToolResult(error="KEY_PRESS 操作缺少按键")

            elif action_type == "FINISH":
                message = params.get("message", "任务完成")
                return ToolResult(output=f"[vision] 任务完成: {message}")

            elif action_type == "FAIL":
                reason = params.get("reason", "未知原因")
                return ToolResult(error=f"[vision] 任务失败: {reason}")

            else:
                return ToolResult(error=f"未知的操作类型: {action_type}")

        except Exception as e:
            logger.error(f"[GUI-Plus] Execution failed: {e}")
            import traceback
            traceback.print_exc()
            return ToolResult(error=f"[vision] 执行失败: {str(e)}")

    # ========== Phase 2: GUI-Plus 多步驾驶（vision_task：快照版 + 官方 computer_use 协议） ==========

    async def _execute_driver_action(
        self, page, action_type: str, params: dict, scroll_at: Optional[tuple] = None
    ) -> str:
        """执行一个已规范化的驾驶动作（坐标已是页面像素），返回给模型看的执行结果。

        scroll_at 是滚动时鼠标所在位置：滚轮事件发给指针底下的元素，所以沿用上一次点击的位置，
        还没点过就放在视口中央。
        """
        try:
            if action_type in ("CLICK", "DOUBLE_CLICK", "RIGHT_CLICK", "MIDDLE_CLICK"):
                x, y = int(params["x"]), int(params["y"])
                button = {"RIGHT_CLICK": "right", "MIDDLE_CLICK": "middle"}.get(
                    action_type, "left"
                )
                await page.mouse.click(
                    x,
                    y,
                    button=button,
                    click_count=2 if action_type == "DOUBLE_CLICK" else 1,
                )
                await asyncio.sleep(0.5)
                return f"已点击 ({x},{y})"

            if action_type == "MOUSE_MOVE":
                x, y = int(params["x"]), int(params["y"])
                await page.mouse.move(x, y)
                await asyncio.sleep(0.2)
                return f"鼠标已移动到 ({x},{y})"

            if action_type == "DRAG":
                x, y, x2, y2 = (int(params[k]) for k in ("x", "y", "x2", "y2"))
                await page.mouse.move(x, y)
                await page.mouse.down()
                await page.mouse.move(x2, y2, steps=12)
                await page.mouse.up()
                await asyncio.sleep(0.3)
                return f"已从 ({x},{y}) 拖到 ({x2},{y2})"

            if action_type == "TYPE":
                text = str(params.get("text", ""))
                if not text:
                    return "执行动作失败: type 动作缺少 text"
                focused = await _read_focused_text_field(page)
                if focused is None:
                    return "执行动作失败: 当前没有聚焦的输入框，请先点击要输入的输入框再 type"
                # 输入即覆盖：模型常常按一下 ctrl+a 就直接输入，而 macOS 上那不是全选，统一先清空
                if focused.get("value"):
                    await _select_all_active_input(page)
                await page.keyboard.type(text)
                await asyncio.sleep(0.4)
                value = await self._readback_active_input(page)
                return f"已输入 '{text}'，输入框当前值 '{value}'"

            if action_type == "KEY_PRESS":
                key = str(params.get("key", ""))
                if not key:
                    return "执行动作失败: key 动作缺少 keys"
                await page.keyboard.press(key)
                await asyncio.sleep(0.3)
                return f"已按键 {key}"

            if action_type == "SCROLL":
                try:
                    amount = max(-10.0, min(10.0, float(params.get("amount") or 0)))
                except (TypeError, ValueError):
                    amount = 0.0
                if not amount:
                    return "执行动作失败: scroll 动作缺少有效的 pixels"
                if scroll_at is not None:
                    await page.mouse.move(*scroll_at)
                step = int(abs(amount) * _DRIVER_SCROLL_STEP)
                horizontal = params.get("axis") == "x"
                # 官方定义：pixels 为正往上（左）滚，为负往下（右）滚；滚轮 delta 的方向与之相反
                delta = -step if amount > 0 else step
                await page.mouse.wheel(
                    delta if horizontal else 0, 0 if horizontal else delta
                )
                await asyncio.sleep(0.4)
                return f"已{'水平' if horizontal else '垂直'}滚动 {abs(amount):g} 格"

            if action_type == "WAIT":
                seconds = min(10.0, max(0.0, float(params.get("time") or 1)))
                await asyncio.sleep(seconds)
                return f"已等待 {seconds:g} 秒"

            return f"执行动作失败: 不支持的动作 {action_type}"
        except (KeyError, TypeError, ValueError) as e:
            return f"执行动作失败: 动作参数不完整（{e}）"
        except Exception as e:
            return f"执行动作失败: {e}"

    async def _verify_form_state(self, page, goal: str) -> tuple:
        """验证机票表单是否已填好目标城市/日期。返回 (是否满足, 当前状态描述)。"""
        dep_city, arr_city = _goal_cities(goal)
        inputs = []
        try:
            inputs = await page.evaluate(
                """() => {
                    const out = [];
                    document.querySelectorAll('input').forEach(el => {
                        const v = (el.value || '').trim();
                        const rect = el.getBoundingClientRect();
                        if (v && rect.width > 0) {
                            const id = (el.id || '').toLowerCase();
                            const name = (el.name || '').toLowerCase();
                            if (id.includes('city') || name.includes('city') || id.includes('dep') ||
                                name.includes('dep') || id.includes('arr') || name.includes('arr')) {
                                out.push({ key: id || name, val: v });
                            }
                        }
                    });
                    return out;
                }"""
            )
        except Exception:
            inputs = []
        state = "; ".join(f"{i['key']}={i['val']}" for i in inputs)
        if not dep_city and not arr_city:
            return True, state  # 无法解析目标城市，信任模型的判断
        vals = " ".join(i["val"] for i in inputs)
        ok = True
        if dep_city and dep_city not in vals:
            ok = False
        if arr_city and arr_city not in vals:
            ok = False

        # 日期验证：goal 中含目标日期时，回读日期输入框比对月日
        # （实测：GUI-Plus 可能带着默认日期报完成，必须打回继续修）
        tgt = self._extract_target_date(goal)
        if tgt:
            t_month, t_day = tgt
            date_val = await self._read_date_input_value(page)
            m = re.search(r"\d{4}[-/](\d{1,2})[-/](\d{1,2})", date_val)
            if m:
                g_month, g_day = int(m.group(1)), int(m.group(2))
                if g_day == t_day and (t_month is None or g_month == t_month):
                    state += f"; 日期={date_val}✓"
                else:
                    ok = False
                    state += f"; 日期={date_val}≠目标{t_month}月{t_day}日"
            # 读不到日期值 → 不强制（日期框可能是非 input 组件，避免误拦）
        return ok, state or "（未检测到城市输入框）"

    async def _verify_task_result(self, page, goal: str, start_url: str) -> tuple:
        """vision_task 的收尾校验，返回 (是否满足, 状态描述)。

        页面没跳转：回读表单里的城市和日期。
        页面跳转过（通常是已经点了搜索）：表单不在了，改为核对结果页 URL 里的城市和日期——
        否则结果页上没有输入框，_verify_form_state 会把一次成功的搜索判成"表单没填对"。
        """
        if page.url.split("#", 1)[0] == start_url.split("#", 1)[0]:
            return await self._verify_form_state(page, goal)
        decoded = unquote(page.url)
        problems = []
        for city in _goal_cities(goal):
            if city and city not in decoded:
                problems.append(f"结果页 URL 里没有 {city}")
        target = self._extract_target_date(goal)
        if target:
            t_month, t_day = target
            m = re.search(r"[?&]date=(\d{4})-(\d{1,2})-(\d{1,2})", decoded)
            if not m:
                problems.append("结果页 URL 里没有出发日期")
            elif not (
                int(m.group(3)) == t_day
                and (t_month is None or int(m.group(2)) == t_month)
            ):
                problems.append(
                    f"结果页日期是 {m.group(2)}月{m.group(3)}日，目标是 {t_month}月{t_day}日"
                )
        state = f"页面已跳转: {page.url[:160]}"
        return not problems, state + "".join(f"；{p}" for p in problems)

    @staticmethod
    def _vision_action_signature(action_type: str, params: dict) -> Optional[tuple]:
        """把一个驾驶动作规范化成可比较的签名（用于重复动作检测）。

        只保留"动作语义"相关的参数（坐标/按键/文本/滚动量），使"同一坐标再点一次""同一段文字
        再输一遍""同样滚一下"都能命中同一签名。终止类动作不参与检测。
        """
        if action_type in _DRIVER_COORD_ACTIONS:
            keys = ("x", "y", "x2", "y2") if action_type == "DRAG" else ("x", "y")
            return (action_type,) + _rounded(*(params.get(k) for k in keys))
        if action_type == "TYPE":
            return ("TYPE", str(params.get("text", ""))[:30])
        if action_type == "KEY_PRESS":
            return ("KEY_PRESS", str(params.get("key", "")))
        if action_type == "SCROLL":
            return (
                "SCROLL",
                str(params.get("axis", "")),
                str(params.get("amount", "")),
            )
        return None

    @staticmethod
    async def _page_state_fingerprint(page) -> tuple:
        """页面状态指纹 (URL, 可见文本hash)，用于检测动作后页面是否真的变化。

        注意：滚动、把焦点移到别的输入框、选中文本都不会改变它。
        """
        try:
            txt = await page.evaluate(
                "() => (document.body ? (document.body.innerText || '').slice(0, 2000) : '')"
            )
            return (page.url, hash(txt))
        except Exception:
            return (page.url, None)

    async def _execute_vision_task(
        self, context, goal: str, max_iterations: int = 16
    ) -> ToolResult:
        """GUI-Plus 多步驾驶：循环"截图 → 模型给下一步 → 执行 → 再截图"，直到任务完成或失败。

        用的是快照版 gui-plus-2026-02-26 和官方电脑端 computer_use 协议（见 GUI_PLUS_DRIVER_MODEL）。
        与一次性的 _execute_vision_action 不同，这里模型能看到每一步之后的新截图，适合填写整张表单。
        """
        page = await context.get_current_page()
        await page.bring_to_front()
        await page.wait_for_load_state()

        client = _gui_plus_client()
        # 驾驶提示词：官方给快照版推荐的电脑端系统提示词（集中管理于 Prompt/browser_use.yaml）
        driver_prompt = load_prompts("browser_use")["gui_plus_driver_pc"]
        start_url = page.url

        rounds = []  # 已走过的轮次：{"output": 模型原始回复, "image_url": 那一轮看到的截图}
        feedback = ""  # 上一轮动作的执行结果（或没执行的原因），随下一张截图一起发给模型
        prev_page_state = None  # 上一轮开始时的页面指纹，用来判断上一轮动作有没有让页面变化
        last_sig = None
        same_count = 0
        consecutive_scrolls = 0
        last_executed = None  # 上一轮实际执行的动作类型
        pointer = None  # 鼠标最后所在位置，滚动时沿用

        for i in range(1, max_iterations + 1):
            logger.info(f"[vision_task] 第 {i}/{max_iterations} 轮，截图让 GUI-Plus 决策...")
            try:
                screenshot_bytes = await page.screenshot(type="png", full_page=False)
                img_size = _png_size(screenshot_bytes)
            except Exception as e:
                return ToolResult(error=f"[vision_task] 截图失败: {e}")
            image_url = (
                f"data:image/png;base64,{base64.b64encode(screenshot_bytes).decode()}"
            )
            try:
                debug_dir = Path("debug_html")
                debug_dir.mkdir(exist_ok=True)
                ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                (debug_dir / f"{ts}_vision_task_{i}.png").write_bytes(screenshot_bytes)
            except Exception:
                pass

            page_state = await self._page_state_fingerprint(page)
            unchanged = prev_page_state is not None and page_state == prev_page_state
            prev_page_state = page_state
            if unchanged and last_executed in _DRIVER_COORD_ACTIONS:
                feedback += "注意：页面在你上一步动作后没有任何变化，这个动作很可能没有生效。"

            messages = _driver_messages(
                driver_prompt,
                goal,
                rounds,
                feedback,
                image_url,
                GUI_PLUS_DRIVER_HISTORY_ROUNDS,
            )
            try:
                completion = await client.chat.completions.create(
                    model=GUI_PLUS_DRIVER_MODEL,
                    messages=messages,
                    extra_body=GUI_PLUS_DRIVER_EXTRA_BODY,
                )
                response = completion.choices[0].message.content or ""
            except Exception as e:
                return ToolResult(error=f"[vision_task] GUI-Plus 调用失败: {e}")
            logger.info(f"[vision_task] 第{i}轮原始返回: {response[:300]}")

            step = _driver_step(response, img_size)
            rounds.append({"output": response, "image_url": image_url})
            last_executed = None
            if step is None:
                feedback = (
                    "上一步没有执行：回复里找不到 <tool_call>…</tool_call>，" "请严格按格式输出一个 tool_call。"
                )
                continue
            action_type, params = step
            logger.info(f"[vision_task] 第{i}轮动作: {action_type} {str(params)[:120]}")

            # 重复动作保护：同一个带坐标的动作/滚动连续给出且页面一直没变 → 第 3 次不执行、提醒换招；
            # 第 4 次还一样 → 提前终止。页面变了就不算重复（同样的点击可能在推进流程）。
            sig = (
                self._vision_action_signature(action_type, params)
                if action_type in _DRIVER_COORD_ACTIONS or action_type == "SCROLL"
                else None
            )
            if sig is not None:
                same_count = same_count + 1 if sig == last_sig and unchanged else 1
                if same_count >= 4:
                    return ToolResult(
                        error=f"[vision_task] 连续 {same_count} 次重复同一动作 {sig} 且页面没有变化，"
                        f"提前终止（建议换整体策略）"
                    )
                if same_count == 3:
                    logger.warning(
                        f"[vision_task] 同一动作 {sig} 已重复 {same_count} 次且无效果，介入提醒"
                    )
                    feedback = (
                        f"上一步没有执行：你已经连续 {same_count} 次给出相同的动作 {sig}，"
                        "但页面没有变化。请换一种明显不同的操作（换位置 / 换动作类型）；"
                        "确定无法完成就用 terminate（status 为 failure）结束。"
                    )
                    continue
            last_sig = sig
            consecutive_scrolls = (
                consecutive_scrolls + 1 if action_type == "SCROLL" else 0
            )
            if consecutive_scrolls >= 4:
                logger.warning(f"[vision_task] 已连续滚动 {consecutive_scrolls} 次，介入提醒")
                feedback = (
                    "上一步没有执行：你已经连续滚动多次。请停止滚动，直接操作目标元素"
                    "（即使它不在视野中央）；确定无法完成就用 terminate（status 为 failure）结束。"
                )
                continue

            if action_type == "FINISH":
                ok, state = await self._verify_task_result(page, goal, start_url)
                if ok:
                    return ToolResult(output=f"[vision_task] 任务完成: {goal}\n{state}")
                logger.info(f"[vision_task] 模型报告完成但校验未通过: {state}，继续")
                feedback = (
                    f"任务还没有完成（当前：{state}）。请继续操作修正，"
                    "全部达成后再用 terminate（status 为 success）结束。"
                )
                continue

            if action_type == "FAIL":
                reason = params.get("reason", "")
                return ToolResult(error=f"[vision_task] GUI-Plus 判定任务失败: {reason}")

            center = (img_size[0] // 2, img_size[1] // 2)
            scroll_at = pointer or center
            result_text = await self._execute_driver_action(
                page, action_type, params, scroll_at
            )
            last_executed = action_type
            if action_type == "SCROLL":
                pointer = scroll_at
            elif action_type in _DRIVER_COORD_ACTIONS and params.get("x") is not None:
                pointer = (
                    int(params.get("x2", params.get("x"))),
                    int(params.get("y2", params.get("y"))),
                )
            feedback = f"上一步执行结果: {result_text}"

        return ToolResult(error=f"[vision_task] 超过最大轮数 {max_iterations} 仍未完成任务")

    async def _vision_analyze(
        self, context: BrowserContext, goal: str
    ) -> ToolResult:
        """
        使用 GUI-Plus 视觉模型分析页面截图内容。
        用于当文本提取无结果时，通过视觉方式理解页面。

        Args:
            context: 浏览器上下文
            goal: 分析目标（如"提取航班列表"、"检查页面状态"）

        Returns:
            包含视觉分析结果的 ToolResult
        """
        try:
            page = await context.get_current_page()
            await page.bring_to_front()
            await page.wait_for_load_state()

            # 截取视窗截图
            screenshot_bytes = await page.screenshot(type="png", full_page=False)
            screenshot_base64 = base64.b64encode(screenshot_bytes).decode("utf-8")
            image_data_url = f"data:image/png;base64,{screenshot_base64}"

            # === 缓存检查：同一URL+goal 60秒内不重复分析 ===
            page_url = page.url
            cache_key = f"{page_url}|||{goal}"
            now = datetime.now()
            if cache_key in self._vision_cache:
                cached_time, cached_result = self._vision_cache[cache_key]
                if (now - cached_time).total_seconds() < 60:
                    logger.info(f"[GUI-Plus Vision] 命中缓存，跳过重复分析")
                    return ToolResult(output=cached_result)

            logger.info(f"[GUI-Plus Vision] Taking screenshot for analysis...")

            # 保存截图用于调试
            debug_dir = Path("debug_html")
            debug_dir.mkdir(exist_ok=True)
            timestamp = now.strftime("%Y%m%d_%H%M%S")
            screenshot_path = debug_dir / f"{timestamp}_vision_analyze.png"
            with open(screenshot_path, "wb") as f:
                f.write(screenshot_bytes)
            logger.info(f"[GUI-Plus Vision] Screenshot saved: {screenshot_path}")

            # 构建视觉分析专用 system prompt
            # GUI-Plus 视觉分析提示词（集中管理于 Prompt/browser_use.yaml）
            analysis_system_prompt = load_prompts("browser_use")["gui_plus_analyze"]

            # 模型名 / 地址 / key 统一由 _gui_plus_client 管理
            client = _gui_plus_client()
            messages = [
                {"role": "system", "content": analysis_system_prompt},
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": image_data_url}},
                        {"type": "text", "text": f"请分析这个页面，提取以下信息: {goal}"},
                    ],
                },
            ]

            logger.info(f"[GUI-Plus Vision] Calling gui-plus for analysis: {goal}")

            completion = await client.chat.completions.create(
                model=GUI_PLUS_MODEL,
                messages=messages,
                extra_body=GUI_PLUS_EXTRA_BODY,
            )
            response_content = completion.choices[0].message.content
            logger.info(f"[GUI-Plus Vision] Response: {response_content[:300]}...")

            # 存入缓存
            result_text = f"[vision] GUI-Plus 视觉分析结果:\n{response_content}"
            self._vision_cache[cache_key] = (now, result_text)
            # 限制缓存大小，保留最近20条
            if len(self._vision_cache) > 20:
                oldest_key = min(self._vision_cache.keys(), key=lambda k: self._vision_cache[k][0])
                del self._vision_cache[oldest_key]

            # 记录价格发现
            self._maybe_record_prices(response_content, page_url)

            return ToolResult(output=result_text)

        except Exception as e:
            logger.error(f"[GUI-Plus Vision] Failed: {e}")
            import traceback
            traceback.print_exc()
            return ToolResult(error=f"[vision] GUI-Plus 视觉分析失败: {str(e)}")
