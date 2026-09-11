"""视觉操作层（GUI-Plus）。

`click` / `type` 在站点配方未命中或失败时回退到这里：截图 → 交给 GUI-Plus
视觉模型 → 解析它返回的动作与像素坐标 → 执行。`vision_task` 则把整个多步
子任务交给它循环驾驶（每步之后重新截图纠偏）。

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

from browser_use.browser.context import BrowserContext

from app.config import config
from app.logger import logger
from app.prompt.loader import load_prompts
from app.tool.base import ToolResult
from app.tool.browser._common import _repair_json_object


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
            from openai import AsyncOpenAI
            import os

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

            # 2. 构建 GUI-Plus 的 system prompt
            # GUI-Plus 操作代理提示词（集中管理于 Prompt/browser_use.yaml）
            gui_plus_system_prompt = load_prompts("browser_use")["gui_plus_op"]

            # 3. 调用 GUI-Plus 模型
            # 使用配置中的 API key 和 base_url
            api_key = os.getenv("DASHSCOPE_API_KEY") or config.llm.get("default", {}).get("api_key", "")
            base_url = "https://dashscope.aliyuncs.com/compatible-mode/v1"

            client = AsyncOpenAI(api_key=api_key, base_url=base_url)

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
                model="gui-plus",
                messages=messages,
            )

            response_content = completion.choices[0].message.content
            logger.info(f"[GUI-Plus] Model response: {response_content}")

            # 空响应检测
            if not response_content or not response_content.strip():
                return ToolResult(error=f"[vision] GUI-Plus 返回了空响应")

            # === 4. 解析 JSON 响应（多轮修复） ===
            fixed_response = response_content.strip()

            # 修复1: "y": 209 缺少前引号 → "y": 209
            fixed_response = re.sub(r'(?<!")(y")(?=\s*:)', r'"\1', fixed_response)

            # 修复2: action值多余空格 " CLICK" → "CLICK"
            fixed_response = re.sub(r'"action":\s*"\s+(\w+)\s*"', r'"action": "\1"', fixed_response)

            # 修复3: "x": [N, M] → "x": N, "y": M（数组两个值就是坐标）
            fixed_response = re.sub(r'"x":\s*\[(\d+),\s*(\d+)\]', r'"x": \1, "y": \2', fixed_response)
            # 修复3b: "y": [P, Q] → "y": P（y单独为数组时取第一个）
            fixed_response = re.sub(r'"y":\s*\[(\d+),\s*(\d+)\]', r'"y": \1', fixed_response)
            # 修复3c: "x": N, M] → "x": N, "y": M}（] 代替 } 且缺 y 键的变体）
            fixed_response = re.sub(
                r'"x":\s*(\d+),\s*(\d+)\s*\]',
                r'"x": \1, "y": \2}',
                fixed_response
            )

            # 修复4: "x": N, M 没有 "y": 键 → "x": N, "y": M
            fixed_response = re.sub(
                r'"x":\s*(\d+),\s*(\d+)\s*([,}])',
                lambda m: f'"x": {m.group(1)}, "y": {m.group(2)}{m.group(3)}',
                fixed_response
            )
            # 修复4b: gui-plus 多坐标 "y": N, P, Q → "y": N（删除多余坐标）
            fixed_response = re.sub(
                r'"y":\s*(\d+),\s*(\d+),\s*(\d+)',
                r'"y": \1',
                fixed_response
            )
            fixed_response = re.sub(
                r'"y":\s*(\d+),\s*(\d+)\s*,',
                r'"y": \1,',
                fixed_response
            )

            # 修复5: 重复的 "y" 键（保留第一个）
            fixed_response = re.sub(
                r'"y":\s*(\d+).*?"y":\s*(\d+)',
                r'"y": \1',
                fixed_response
            )

            # 修复6: "parameters": {"x": N, "y": M, ...} 但 x/y 在最外层
            # 这种不需要修复，后续代码会从 result 直接取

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

            # 修复 GUI-Plus 不规范的响应格式
            action_type = result.get("action", "").strip().upper()
            params = result.get("parameters", {})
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
                            x = int(x)
                            y = int(y)
                        except (ValueError, TypeError):
                            pass
                        logger.info(f"[GUI-Plus] Click+Type: ({x}, {y}) then type '{text_to_type}'")
                        await page.mouse.click(x, y)
                        await asyncio.sleep(0.3)
                        await page.keyboard.press("Control+a")  # 全选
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

                logger.info(f"[GUI-Plus] CLICK at ({x}, {y}): {description}")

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
                    await page.keyboard.press("Control+a")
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

    # ========== Phase 2: GUI-Plus 交互式驾驶（vision_task） ==========

    @staticmethod
    def _parse_vision_response(response: str) -> Optional[dict]:
        """从 GUI-Plus 响应中提取并修复 JSON 对象。失败返回 None。"""
        if not response:
            return None
        m = re.search(r"\{[\s\S]*\}", response.strip())
        if not m:
            return None
        fixed = m.group()
        # 复用坐标修复模式（与 _execute_vision_action 相同）
        fixed = re.sub(r'(?<!")(y")(?=\s*:)', r'"\1', fixed)
        fixed = re.sub(r'"x":\s*\[(\d+),\s*(\d+)\]', r'"x": \1, "y": \2', fixed)
        fixed = re.sub(r'"y":\s*\[(\d+),\s*(\d+)\]', r'"y": \1', fixed)
        fixed = re.sub(
            r'"x":\s*(\d+),\s*(\d+)\s*([,}])',
            lambda m2: f'"x": {m2.group(1)}, "y": {m2.group(2)}{m2.group(3)}',
            fixed,
        )
        parsed = _repair_json_object(fixed)
        if parsed is not None:
            return parsed
        # 兜底：整体解析失败时，单独提取 action 和 parameters
        act = re.search(r'"action"\s*:\s*"([^"]+)"', response)
        par = re.search(r'"parameters"\s*:\s*(\{[\s\S]*?\})\s*[,}]', response)
        if act:
            result = {"action": act.group(1).strip()}
            if par:
                pp = _repair_json_object(par.group(1))
                if pp:
                    result["parameters"] = pp
            return result
        return None

    async def _execute_guiplus_task_action(self, page, action_type: str, params: dict) -> str:
        """执行 GUI-Plus 返回的单个动作，返回结果描述文本。"""
        try:
            if action_type == "CLICK":
                x, y = params.get("x"), params.get("y")
                if isinstance(x, list):
                    x = x[0]
                if isinstance(y, list):
                    y = y[0]
                if x is None or y is None:
                    return f"CLICK 缺少坐标: {params}"
                try:
                    x, y = int(x), int(y)
                except (ValueError, TypeError):
                    return f"CLICK 坐标格式错误"
                await page.mouse.click(x, y)
                await asyncio.sleep(0.5)
                return f"已点击 ({x},{y}) {params.get('description', '')}"
            elif action_type == "TYPE":
                text = params.get("text", "")
                if not text:
                    mm = re.search(r"[''\"](\S+?)[''\"]", params.get("description", ""))
                    if mm:
                        text = mm.group(1)
                if not text:
                    return "TYPE 缺少文本"
                x, y = params.get("x"), params.get("y")
                if isinstance(x, list):
                    x = x[0]
                if isinstance(y, list):
                    y = y[0]
                if x is not None and y is not None:
                    try:
                        await page.mouse.click(int(x), int(y))
                        await asyncio.sleep(0.3)
                    except Exception:
                        pass
                await page.keyboard.press("Control+a")
                await asyncio.sleep(0.1)
                await page.keyboard.type(text)
                if params.get("needs_enter"):
                    await page.keyboard.press("Enter")
                await asyncio.sleep(0.5)
                return f"已输入 '{text}'"
            elif action_type == "SCROLL":
                direction = params.get("direction", "down")
                amount = params.get("amount", "medium")
                delta = {"small": 300, "medium": 600, "large": 1000}.get(amount, 600)
                sign = -1 if direction == "up" else 1
                await page.mouse.wheel(0, sign * delta)
                await asyncio.sleep(0.4)
                return f"已{direction}滚动"
            elif action_type == "KEY_PRESS":
                key = params.get("key", "")
                await page.keyboard.press(key)
                await asyncio.sleep(0.3)
                return f"已按键 {key}"
            else:
                return f"未知动作 {action_type}"
        except Exception as e:
            return f"执行动作失败: {e}"

    async def _verify_form_state(self, page, goal: str) -> tuple:
        """验证机票表单是否已填好目标城市。返回 (是否满足, 当前状态描述)。"""
        dep = re.search(r"出发(?:城市)?\s*[:：]?\s*([一-龥]{2,4})", goal)
        arr = re.search(r"(?:到达|抵达)(?:城市)?\s*[:：]?\s*([一-龥]{2,4})", goal)
        dep_city = dep.group(1) if dep else None
        arr_city = arr.group(1) if arr else None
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
            return True, state  # 无法解析目标城市，信任 FINISH
        vals = " ".join(i["val"] for i in inputs)
        ok = True
        if dep_city and dep_city not in vals:
            ok = False
        if arr_city and arr_city not in vals:
            ok = False

        # 日期验证：goal 中含目标日期时，回读日期输入框比对月日
        # （实测：GUI-Plus 可能带着默认日期报 FINISH，必须打回继续修）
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
            # 读不到日期值 → 不强制（日期框可能是非 input 组件，避免误拦 FINISH）
        return ok, state or "（未检测到城市输入框）"

    @staticmethod
    def _vision_action_signature(action_type: str, params: dict) -> Optional[tuple]:
        """把 GUI-Plus 动作规范化为可比较的签名（用于重复动作检测）。

        只保留"动作语义"相关参数（坐标/按键/文本/方向），忽略 description 等叙述字段，
        使"同一坐标再点一次""同一按键再按一次""同一段文字再输一遍"都能命中同一签名。
        """
        if action_type == "CLICK":
            try:
                return ("CLICK", int(params.get("x", -1)), int(params.get("y", -1)))
            except (TypeError, ValueError):
                return ("CLICK", str(params)[:50])
        if action_type == "TYPE":
            return ("TYPE", str(params.get("text", ""))[:30])
        if action_type == "KEY_PRESS":
            return ("KEY_PRESS", str(params.get("key", "")))
        if action_type == "SCROLL":
            return ("SCROLL", str(params.get("direction", "")), str(params.get("amount", "")))
        return None  # FINISH/FAIL 等非执行动作不参与重复检测

    @staticmethod
    async def _page_state_fingerprint(page) -> tuple:
        """页面状态指纹 (URL, 可见文本hash)，用于检测动作后页面是否真的变化。"""
        try:
            txt = await page.evaluate(
                "() => (document.body ? (document.body.innerText || '').slice(0, 2000) : '')"
            )
            return (page.url, hash(txt))
        except Exception:
            return (page.url, None)

    async def _execute_vision_task(
        self, context, goal: str, max_iterations: int = 8
    ) -> ToolResult:
        """GUI-Plus 交互式驾驶：循环"截图→决策→执行→看新截图"，直到任务完成或失败。

        与一次性 _execute_vision_action 不同，这里 GUI-Plus 能看到每次操作的结果，
        能根据新截图自动纠偏，适合填写整个表单等需要多步操作的子任务。
        """
        page = await context.get_current_page()
        await page.bring_to_front()
        await page.wait_for_load_state()

        api_key = os.getenv("DASHSCOPE_API_KEY") or config.llm.get("default", {}).get("api_key", "")
        from openai import AsyncOpenAI

        client = AsyncOpenAI(
            api_key=api_key, base_url="https://dashscope.aliyuncs.com/compatible-mode/v1"
        )

        # vision_task 驾驶提示词（集中管理于 Prompt/browser_use.yaml）
        driver_prompt = load_prompts("browser_use")["gui_plus_driver"]

        messages = [{"role": "system", "content": driver_prompt}]
        consecutive_scrolls = 0
        last_action_sig = None  # 上一轮动作签名，用于检测任意重复动作（不只 CLICK）
        same_action_count = 0
        prev_page_state = None  # 上一轮页面指纹 (URL, 可见文本hash)，用于反馈页面是否变化

        for i in range(1, max_iterations + 1):
            logger.info(f"[vision_task] 第 {i}/{max_iterations} 轮，截图让 GUI-Plus 决策...")
            try:
                screenshot_bytes = await page.screenshot(type="png", full_page=False)
            except Exception as e:
                return ToolResult(error=f"[vision_task] 截图失败: {e}")
            screenshot_b64 = base64.b64encode(screenshot_bytes).decode()
            image_url = f"data:image/png;base64,{screenshot_b64}"
            try:
                debug_dir = Path("debug_html")
                debug_dir.mkdir(exist_ok=True)
                ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                (debug_dir / f"{ts}_vision_task_{i}.png").write_bytes(screenshot_bytes)
            except Exception:
                pass

            # 页面变化反馈：让 GUI-Plus 自己看到上一轮动作是否无效（治本），守卫只兜底
            page_state = await self._page_state_fingerprint(page)
            change_note = ""
            if prev_page_state is not None and page_state == prev_page_state:
                change_note = (
                    "\n提示：你上一轮动作后页面没有任何变化（URL 和可见文本均未变），该动作很可能无效，"
                    "请改用明显不同的操作（换位置/换动作类型），或确认无法完成时返回 FAIL。"
                )
            prev_page_state = page_state

            messages.append(
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": image_url}},
                        {
                            "type": "text",
                            "text": f"任务：{goal}\n这是第 {i} 轮。观察截图，执行下一步。已完成且表单正确则返回 FINISH。{change_note}",
                        },
                    ],
                }
            )

            try:
                completion = await client.chat.completions.create(
                    model="gui-plus", messages=messages
                )
                response = completion.choices[0].message.content or ""
            except Exception as e:
                return ToolResult(error=f"[vision_task] GUI-Plus 调用失败: {e}")
            if not response.strip():
                return ToolResult(error="[vision_task] GUI-Plus 返回空响应")

            parsed = self._parse_vision_response(response)
            if parsed is None:
                return ToolResult(error=f"[vision_task] 无法解析 GUI-Plus 响应: {response[:120]}")
            action_type = str(parsed.get("action", "")).strip().upper()
            params = parsed.get("parameters", {}) or {}
            if not isinstance(params, dict):
                params = {}
            logger.info(f"[vision_task] 第{i}轮动作: {action_type} {str(params)[:80]}")

            messages.append({"role": "assistant", "content": response})

            # 重复动作死循环保护（任意动作，不只 CLICK）：同一签名动作连续执行无效果
            # → 注入干预；干预后仍重复 → 提前失败。
            # （实测两类踩坑：连续 8 轮点击同一坐标打不开日历；连续 8 轮 KEY_PRESS {} 空转）
            action_sig = self._vision_action_signature(action_type, params)
            if action_sig is not None:
                if action_sig == last_action_sig:
                    same_action_count += 1
                else:
                    last_action_sig = action_sig
                    same_action_count = 1
                if same_action_count >= 3:
                    if same_action_count >= 4:
                        return ToolResult(
                            error=f"[vision_task] 连续 {same_action_count} 次执行同一动作 {action_sig} 均无效，提前终止（建议换整体策略）"
                        )
                    logger.warning(
                        f"[vision_task] GUI-Plus 连续 {same_action_count} 次重复动作 {action_sig} 无效果，介入干预"
                    )
                    messages.append(
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "text",
                                    "text": f"你已连续 {same_action_count} 次执行相同动作 {action_sig}，但页面没有任何变化，说明该动作无效。请仔细重新观察截图：改用明显不同的动作（换位置/换动作类型，如先点击输入框本身展开面板），或返回 FAIL。",
                                }
                            ],
                        }
                    )
                    continue

            # SCROLL 死循环保护（变向滚动等签名不同但同属滚动的情况）：连续滚动过多 → 强制停止
            if action_type == "SCROLL":
                consecutive_scrolls += 1
                if consecutive_scrolls >= 3:
                    logger.warning(
                        f"[vision_task] GUI-Plus 连续滚动 {consecutive_scrolls} 次，疑似死循环，介入干预"
                    )
                    messages.append(
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "text",
                                    "text": "你已经连续滚动多次但页面没有明显变化。请停止滚动，直接点击目标输入框/按钮（即使不在视野中央），或确认无法完成返回 FAIL。",
                                }
                            ],
                        }
                    )
                    continue
            else:
                consecutive_scrolls = 0

            if action_type == "FINISH":
                ok, form_state = await self._verify_form_state(page, goal)
                if ok:
                    return ToolResult(
                        output=f"[vision_task] 任务完成: {goal}\n表单状态: {form_state}"
                    )
                logger.info(f"[vision_task] FINISH 但表单未达要求: {form_state}，继续")
                messages.append(
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "text",
                                "text": f"表单尚未满足任务要求（当前：{form_state}）。请继续操作修正，直到表单正确。",
                            }
                        ],
                    }
                )
                continue

            if action_type == "FAIL":
                reason = params.get("reason", "") if isinstance(params, dict) else ""
                return ToolResult(error=f"[vision_task] GUI-Plus 判定任务失败: {reason}")

            result_text = await self._execute_guiplus_task_action(page, action_type, params)
            messages.append(
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": f"上一步执行结果: {result_text}"}
                    ],
                }
            )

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
            from openai import AsyncOpenAI
            import os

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

            api_key = os.getenv("DASHSCOPE_API_KEY") or config.llm.get("default", {}).get("api_key", "")
            base_url = "https://dashscope.aliyuncs.com/compatible-mode/v1"

            client = AsyncOpenAI(api_key=api_key, base_url=base_url)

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
                model="gui-plus",
                messages=messages,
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
