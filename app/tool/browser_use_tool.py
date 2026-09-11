import asyncio
import base64
import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Generic, Optional, TypeVar

from browser_use import Browser as BrowserUseBrowser
from browser_use import BrowserConfig
from browser_use.browser.context import BrowserContext, BrowserContextConfig
from browser_use.dom.service import DomService
from pydantic import Field, PrivateAttr, field_validator
from pydantic_core.core_schema import ValidationInfo

from app.config import config
from app.llm import LLM
from app.logger import logger
from app.prompt.loader import load_prompts
from app.tool.base import BaseTool, ToolResult
from app.tool.web_search import WebSearch


# 工具描述（集中管理于 Prompt/browser_use.yaml）
_BROWSER_DESCRIPTION = load_prompts("browser_use")["browser_description"]

Context = TypeVar("Context")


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
    s = re.sub(r'([0-9}\]])\s*(")', r'\1,\2', s)

    try:
        return json.loads(s)
    except json.JSONDecodeError:
        # 补全缺失的右花括号
        open_b = s.count('{')
        close_b = s.count('}')
        if open_b > close_b:
            s = s + '}' * (open_b - close_b)
            try:
                return json.loads(s)
            except json.JSONDecodeError:
                return None
        return None


class BrowserUseTool(BaseTool, Generic[Context]):
    name: str = "browser_use"
    description: str = _BROWSER_DESCRIPTION
    parameters: dict = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": [
                    "go_to_url",
                    "click",
                    "type",
                    "scroll_down",
                    "scroll_up",
                    "send_keys",
                    "go_back",
                    "wait",
                    "extract_content",
                    "switch_tab",
                    "open_tab",
                    "close_tab",
                ],
                "description": "要执行的浏览器操作。推荐使用 click（点击元素）和 type（输入文本）",
            },
            "url": {
                "type": "string",
                "description": "用于 'go_to_url' 或 'open_tab' 操作的 URL",
            },
            "element_description": {
                "type": "string",
                "description": "用于 'click' 或 'type' 的元素描述（如：'搜索按钮'、'出发城市'、'1月30日'）",
            },
            "text": {
                "type": "string",
                "description": "用于 'type' 操作的输入文本",
            },
            "scroll_amount": {
                "type": "integer",
                "description": "用于 'scroll_down' 或 'scroll_up' 操作的滚动像素数",
            },
            "tab_id": {
                "type": "integer",
                "description": "用于 'switch_tab' 操作的标签页 ID",
            },
            "keys": {
                "type": "string",
                "description": "用于 'send_keys' 操作要发送的按键（如 Enter、Escape）",
            },
            "seconds": {
                "type": "integer",
                "description": "用于 'wait' 操作要等待的秒数",
            },
            "goal": {
                "type": "string",
                "description": "用于 'extract_content' 操作的提取目标",
            },
        },
        "required": ["action"],
        "dependencies": {
            "go_to_url": ["url"],
            "click": ["element_description"],
            "type": ["element_description", "text"],
            "scroll_down": ["scroll_amount"],
            "scroll_up": ["scroll_amount"],
            "send_keys": ["keys"],
            "go_back": [],
            "wait": ["seconds"],
            "extract_content": ["goal"],
            "switch_tab": ["tab_id"],
            "open_tab": ["url"],
            "close_tab": [],
        },
    }

    lock: asyncio.Lock = Field(default_factory=asyncio.Lock)
    browser: Optional[BrowserUseBrowser] = Field(default=None, exclude=True)
    context: Optional[BrowserContext] = Field(default=None, exclude=True)
    dom_service: Optional[DomService] = Field(default=None, exclude=True)
    web_search_tool: WebSearch = Field(default_factory=WebSearch, exclude=True)

    # Context for generic functionality
    tool_context: Optional[Context] = Field(default=None, exclude=True)

    llm: Optional[LLM] = Field(default_factory=LLM)

    # 跟踪上一次 type 操作的索引，防止同一个输入框被重复使用
    _last_typed_index: Optional[int] = PrivateAttr(default=None)
    _last_typed_desc: str = PrivateAttr(default="")

    # GUI-Plus 视觉分析缓存，避免同一页面重复截屏分析
    _vision_cache: dict = PrivateAttr(default_factory=dict)

    # 被反爬拦截的网站黑名单，避免重复访问
    _blocked_sites: set = PrivateAttr(default_factory=set)

    # 循环检测：跟踪最近的操作，防止死循环
    _recent_actions: list = PrivateAttr(default_factory=list)

    # 进度便签：记录已成功的输入、已发现的信息，注入 prompt 避免重复尝试
    _findings: list = PrivateAttr(default_factory=list)
    # URL 访问计数：检测网站级循环
    _url_visits: dict = PrivateAttr(default_factory=dict)
    # 跟踪"搜索刚被点击"，防止搜索后立即跳站
    _just_clicked_search: bool = PrivateAttr(default=False)
    # 意图卡：配置驱动的结构化用户意图（app/intent），城市/日期/搜索三处对卡校验用
    _intent_card = PrivateAttr(default=None)
    # 本次 type/click 操作已知的页面实际值（各策略分支记录，分发层统一对卡校验）
    _last_card_actual = PrivateAttr(default=None)

    def _reset_url_counter(self, page_url: str = None):
        """重置 URL 计数器，表示在该页面取得了实质进展。"""
        if page_url and page_url in self._url_visits:
            self._url_visits[page_url] = 0

    @field_validator("parameters", mode="before")
    def validate_parameters(cls, v: dict, info: ValidationInfo) -> dict:
        if not v:
            raise ValueError("Parameters cannot be empty")
        return v

    # 注意：日期选择器元素提取已移除，现在使用视觉模式处理
    # 所有动态元素（日期选择器、弹窗等）都通过 GUI-Plus 视觉模型来识别和点击

    async def _ensure_browser_initialized(self) -> BrowserContext:
        """确保浏览器和上下文已初始化。"""
        if self.browser is None:
            browser_config_kwargs = {"headless": False, "disable_security": True}

            if config.browser_config:
                from browser_use.browser.browser import ProxySettings

                # 处理代理设置。
                if config.browser_config.proxy and config.browser_config.proxy.server:
                    browser_config_kwargs["proxy"] = ProxySettings(
                        server=config.browser_config.proxy.server,
                        username=config.browser_config.proxy.username,
                        password=config.browser_config.proxy.password,
                    )

                browser_attrs = [
                    "headless",
                    "disable_security",
                    "extra_chromium_args",
                    "chrome_instance_path",
                    "wss_url",
                    "cdp_url",
                ]

                for attr in browser_attrs:
                    value = getattr(config.browser_config, attr, None)
                    if value is not None:
                        if not isinstance(value, list) or value:
                            browser_config_kwargs[attr] = value

            self.browser = BrowserUseBrowser(BrowserConfig(**browser_config_kwargs))

        if self.context is None:
            context_config = BrowserContextConfig()

            # 如果配置中有上下文配置，则使用它。
            if (
                config.browser_config
                and hasattr(config.browser_config, "new_context_config")
                and config.browser_config.new_context_config
            ):
                context_config = config.browser_config.new_context_config

            self.context = await self.browser.new_context(context_config)
            self.dom_service = DomService(await self.context.get_current_page())

        return self.context

    async def execute(
        self,
        action: str,
        url: Optional[str] = None,
        index: Optional[int] = None,
        text: Optional[str] = None,
        scroll_amount: Optional[int] = None,
        tab_id: Optional[int] = None,
        query: Optional[str] = None,
        goal: Optional[str] = None,
        keys: Optional[str] = None,
        seconds: Optional[int] = None,
        vision_instruction: Optional[str] = None,
        element_description: Optional[str] = None,
        **kwargs,
    ) -> ToolResult:
        """
        执行指定的浏览器操作。

        Args:
            action: 要执行的浏览器操作
            url: 用于导航或新标签页的 URL
            index: 用于点击或输入操作的元素索引
            text: 用于输入操作或搜索查询的文本
            scroll_amount: 用于滚动操作的滚动像素数
            tab_id: 用于 switch_tab 操作的标签页 ID
            query: 用于 Google 搜索的搜索查询
            goal: 用于内容提取的提取目标
            keys: 用于键盘操作要发送的按键
            seconds: 要等待的秒数
            vision_instruction: 遗留参数，当前未使用（视觉操作由 click/type 内部触发）
            element_description: 用于 click/type 的元素描述
            **kwargs: 其他参数

        Returns:
            包含操作输出或错误的 ToolResult
        """
        async with self.lock:
            try:
                context = await self._ensure_browser_initialized()

                # === 循环检测：同一URL+同一操作重复3次以上 → 拒绝执行 ===
                current_url = ""
                try:
                    page = await context.get_current_page()
                    current_url = page.url
                except Exception:
                    pass

                action_key = f"{current_url}|{action}|{element_description or goal or ''}"
                self._recent_actions.append(action_key)
                if len(self._recent_actions) > 10:
                    self._recent_actions.pop(0)

                # 统计最近操作中相同动作的出现次数
                same_count = sum(1 for a in self._recent_actions[-8:] if a == action_key)
                if same_count >= 3:
                    logger.warning(f"[browser] 循环检测: 操作 '{action}' on '{current_url}' 已重复 {same_count} 次，拒绝执行")
                    return ToolResult(
                        error=f"检测到死循环！操作 '{action}' 在同一页面({current_url})已执行 {same_count} 次无效果。请立即切换策略或整理已有结果调用 terminate 结束。"
                    )

                # === URL 访问计数：检测网站级循环（同一URL反复访问无新发现） ===
                if action in ("go_to_url", "open_tab") and url:
                    self._url_visits[url] = self._url_visits.get(url, 0) + 1
                    if self._url_visits[url] >= 3:
                        logger.warning(f"[browser] URL 级循环检测: {url} 已访问 {self._url_visits[url]} 次")
                        return ToolResult(
                            error=f"该页面已访问 {self._url_visits[url]} 次仍无进展，禁止再次访问。请立即换用其他策略：换网站、或整理已收集的信息调用 terminate。"
                        )
                elif current_url:
                    self._url_visits[current_url] = self._url_visits.get(current_url, 0) + 1
                    if self._url_visits[current_url] >= 15:
                        logger.warning(f"[browser] URL 级循环检测: 在 {current_url} 上已操作 {self._url_visits[current_url]} 次")
                        return ToolResult(
                            error=f"在当前页面已连续操作 {self._url_visits[current_url]} 次仍无进展。请立即停止当前网站的操作，整理已收集的信息（如有）调用 terminate，或换用其他平台。"
                        )

                # 从配置中获取最大内容长度
                max_content_length = getattr(
                    config.browser_config, "max_content_length", 2000
                )

                # 导航操作
                if action == "go_to_url":
                    if not url:
                        return ToolResult(
                            error="URL is required for 'go_to_url' action"
                        )

                    # 表单就绪检测：两个城市都填好了但还没搜索 → 禁止跳站
                    if self._is_form_ready() and not self._has_price_data():
                        logger.warning(f"[browser] 表单已就绪但未搜索，拦截 go_to_url: {url}")
                        return ToolResult(
                            error="⚠️ 表单中的出发城市和到达城市均已输入完毕，但尚未点击搜索按钮提取结果！请先：1) click 搜索按钮 2) wait 3-5秒 3) extract_content 提取航班价格。至少要拿到一条价格数据后才能换站。"
                        )
                    # 搜索刚被点击但还没有提取结果 → 禁止跳站（防止搜索完就跑）
                    if self._just_clicked_search and not self._has_price_data():
                        logger.warning(f"[browser] 搜索后尚未提取结果，拦截 go_to_url: {url}")
                        return ToolResult(
                            error="⚠️ 搜索按钮已被点击，但尚未提取搜索结果！请立即：1) wait 3秒让结果加载 2) extract_content 提取航班信息。在拿到价格数据之前禁止换站！"
                        )

                    # 黑名单检查：禁止访问已被反爬拦截的网站
                    from urllib.parse import urlparse as _urlparse
                    target_domain = _urlparse(url).netloc
                    if target_domain in self._blocked_sites:
                        logger.warning(f"[browser] 拒绝访问黑名单网站: {target_domain}")
                        return ToolResult(
                            error=f"网站 {target_domain} 已被反爬拦截，请换用其他平台查询"
                        )

                    # 检测并修正携程机票 URL 中的过期日期
                    original_url = url
                    if "flights.ctrip.com" in url and "date=" in url:
                        date_match = re.search(r'date=(\d{4})-(\d{2})-(\d{2})', url)
                        if date_match:
                            try:
                                url_date = datetime.strptime(date_match.group(0)[5:], '%Y-%m-%d').date()
                                today = datetime.now().date()
                                if url_date < today:
                                    # 日期在过去，自动修正为当前年份
                                    corrected_date = url_date.replace(year=today.year)
                                    # 如果修正后仍在过去，使用明年
                                    if corrected_date < today:
                                        corrected_date = corrected_date.replace(year=today.year + 1)
                                    url = url.replace(date_match.group(0), f"date={corrected_date.strftime('%Y-%m-%d')}")
                                    logger.warning(f"[browser] 自动修正过期日期: {date_match.group(0)[5:]} -> {corrected_date.strftime('%Y-%m-%d')}")
                            except ValueError:
                                pass  # 日期解析失败，保持原 URL

                    page = await context.get_current_page()
                    # domcontentloaded：不等全量资源（load 模式下 qunar 间歇 30s 超时）；
                    # 首次失败自动重试 1 次（限流/网络抖动多为一次性）
                    try:
                        await page.goto(url, wait_until="domcontentloaded")
                    except Exception:
                        logger.warning(f"[browser] 导航失败，3秒后重试一次: {url}")
                        await asyncio.sleep(3)
                        await page.goto(url, wait_until="domcontentloaded")

                    # 意图卡终闸同样覆盖直达 URL：agent 按执行要点构造结果页 URL
                    # （如火车票 stationToStation.htm）时，城市/日期笔误在这里对卡暴露
                    card_notes = (
                        self._intent_card.verify_url(url)
                        if self._intent_card
                        else []
                    )
                    output = f"Navigated to {url}"
                    if url != original_url:
                        output += " (日期已自动修正)"
                    if card_notes:
                        output += "\n" + "\n".join(card_notes)
                    return ToolResult(output=output)

                elif action == "go_back":
                    await context.go_back()
                    return ToolResult(output="Navigated back")

                elif action == "refresh":
                    await context.refresh_page()
                    return ToolResult(output="Refreshed current page")

                elif action == "web_search":
                    if not query:
                        return ToolResult(
                            error="Query is required for 'web_search' action"
                        )
                    # 执行网页搜索并直接返回结果，无需浏览器导航
                    search_response = await self.web_search_tool.execute(
                        query=query, fetch_content=True, num_results=1
                    )
                    # 导航到第一个搜索结果
                    first_search_result = search_response.results[0]
                    url_to_navigate = first_search_result.url

                    page = await context.get_current_page()
                    await page.goto(url_to_navigate)
                    await page.wait_for_load_state()

                    return search_response

                # 元素交互操作
                elif action == "click_element":
                    if index is None:
                        return ToolResult(
                            error="Index is required for 'click_element' action"
                        )

                    page = await context.get_current_page()

                    # 检查是否是日期选择器中的日期元素
                    if hasattr(self, '_date_picker_element_map') and index in self._date_picker_element_map:
                        # 这是日期选择器中的日期元素，使用坐标或 JavaScript 点击
                        date_info = self._date_picker_element_map[index]
                        rect = date_info.get('rect', {})
                        date_text = date_info.get('text', '')
                        logger.info(f"📅 点击日期选择器中的日期元素 (index {index}, 日期: {date_text})")

                        if rect and rect.get('width', 0) > 0 and rect.get('height', 0) > 0:
                            # 使用坐标点击
                            x = rect.get('x', 0) + rect.get('width', 0) / 2
                            y = rect.get('y', 0) + rect.get('height', 0) / 2
                            await page.mouse.click(x, y)
                            await asyncio.sleep(0.5)
                            return ToolResult(output=f"Clicked date picker element at index {index} (date: {date_text})")
                        else:
                            # 使用 JavaScript 点击
                            click_js = f"""
                            (function() {{
                                const calendarModal = document.querySelector('.calendar-modal, .date-picker-wrapper');
                                if (!calendarModal) return false;

                                const dateElements = calendarModal.querySelectorAll('.date-day:not(.date-disabled):not(.disabled)');
                                const targetDate = '{date_text}';

                                for (let el of dateElements) {{
                                    const dateSpan = el.querySelector('.date-d, [class*="date-d"]');
                                    const dateText = dateSpan ? dateSpan.textContent.trim() : el.textContent.trim();
                                    if (dateText === targetDate) {{
                                        el.click();
                                        return true;
                                    }}
                                }}
                                return false;
                            }})();
                            """
                            clicked = await page.evaluate(click_js)
                            if clicked:
                                await asyncio.sleep(0.5)
                                return ToolResult(output=f"Clicked date picker element at index {index} (date: {date_text})")
                            else:
                                return ToolResult(error=f"Failed to click date picker element at index {index}")

                    # 获取点击前的状态（用于调试日期选择器）
                    try:
                        state_before = await context.get_state()
                        if state_before.element_tree:
                            elements_before = state_before.element_tree.clickable_elements_to_string()
                            # 检查是否点击的是日期相关的元素
                            if elements_before:
                                element_lines = elements_before.split("\n")
                                if index < len(element_lines):
                                    element_line = element_lines[index]
                                    if any(keyword in element_line.lower() for keyword in ["日期", "date", "出发", "departure", "calendar", "日历"]):
                                        logger.info(f"📅 检测到点击日期相关元素 (index {index}): {element_line[:100]}")
                    except Exception as e:
                        logger.debug(f"获取点击前状态失败: {e}")

                    element = await context.get_dom_element_by_index(index)
                    if not element:
                        return ToolResult(error=f"Element with index {index} not found")
                    download_path = await context._click_element_node(element)

                    # 等待页面稳定
                    page = await context.get_current_page()
                    try:
                        await page.wait_for_load_state("networkidle", timeout=5000)
                    except:
                        pass

                    # 如果是日期相关元素，等待一下让日期选择器完全加载
                    try:
                        await asyncio.sleep(1)  # 等待日期选择器动画完成
                        state_after = await context.get_state()
                        if state_after.element_tree:
                            elements_after = state_after.element_tree.clickable_elements_to_string()
                            # 检查元素数量变化（日期选择器打开后元素数量可能会变化）
                            element_count_before = elements_before.count("[") if 'elements_before' in locals() else 0
                            element_count_after = elements_after.count("[") if elements_after else 0

                            if abs(element_count_after - element_count_before) > 10:
                                logger.info(f"📅 点击后元素数量变化: {element_count_before} -> {element_count_after}，可能是日期选择器打开")
                                # 额外等待并重新获取状态
                                await asyncio.sleep(1)
                                state_after = await context.get_state()

                                # 保存日期选择器打开后的 HTML
                                html_content = await page.content()
                                debug_dir = Path("debug_html")
                                debug_dir.mkdir(exist_ok=True)
                                timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                                filename = f"{timestamp}_date_picker_opened.html"
                                filepath = debug_dir / filename
                                with open(filepath, "w", encoding="utf-8") as f:
                                    f.write(html_content)
                                logger.info(f"💾 已保存日期选择器打开后的 HTML 到: {filepath}")

                                # 保存元素信息
                                if elements_after:
                                    elements_file = debug_dir / f"{timestamp}_date_picker_elements.txt"
                                    with open(elements_file, "w", encoding="utf-8") as f:
                                        f.write(f"URL: {state_after.url}\n")
                                        f.write(f"Title: {state_after.title}\n")
                                        f.write(f"Element Count Before: {element_count_before}\n")
                                        f.write(f"Element Count After: {element_count_after}\n")
                                        f.write(f"\n=== All Interactive Elements After Click ===\n")
                                        f.write(elements_after)
                                    logger.info(f"💾 已保存日期选择器元素信息到: {elements_file}")
                    except Exception as e:
                        logger.debug(f"检查日期选择器状态失败: {e}")

                    output = f"Clicked element at index {index}"
                    if download_path:
                        output += f" - Downloaded file to {download_path}"
                    return ToolResult(output=output)

                elif action == "input_text":
                    if index is None or not text:
                        return ToolResult(
                            error="Index and text are required for 'input_text' action"
                        )
                    element = await context.get_dom_element_by_index(index)
                    if not element:
                        return ToolResult(error=f"Element with index {index} not found")
                    await context._input_text_element_node(element, text)
                    return ToolResult(
                        output=f"Input '{text}' into element at index {index}"
                    )

                elif action == "scroll_down" or action == "scroll_up":
                    direction = 1 if action == "scroll_down" else -1
                    amount = (
                        scroll_amount
                        if scroll_amount is not None
                        else context.config.browser_window_size["height"]
                    )
                    await context.execute_javascript(
                        f"window.scrollBy(0, {direction * amount});"
                    )
                    return ToolResult(
                        output=f"Scrolled {'down' if direction > 0 else 'up'} by {amount} pixels"
                    )

                elif action == "scroll_to_text":
                    if not text:
                        return ToolResult(
                            error="Text is required for 'scroll_to_text' action"
                        )
                    page = await context.get_current_page()
                    try:
                        locator = page.get_by_text(text, exact=False)
                        await locator.scroll_into_view_if_needed()
                        return ToolResult(output=f"Scrolled to text: '{text}'")
                    except Exception as e:
                        return ToolResult(error=f"Failed to scroll to text: {str(e)}")

                elif action == "send_keys":
                    if not keys:
                        return ToolResult(
                            error="Keys are required for 'send_keys' action"
                        )
                    page = await context.get_current_page()
                    await page.keyboard.press(keys)
                    return ToolResult(output=f"Sent keys: {keys}")

                elif action == "get_dropdown_options":
                    if index is None:
                        return ToolResult(
                            error="Index is required for 'get_dropdown_options' action"
                        )
                    element = await context.get_dom_element_by_index(index)
                    if not element:
                        return ToolResult(error=f"Element with index {index} not found")
                    page = await context.get_current_page()
                    options = await page.evaluate(
                        """
                        (xpath) => {
                            const select = document.evaluate(xpath, document, null,
                                XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue;
                            if (!select) return null;
                            return Array.from(select.options).map(opt => ({
                                text: opt.text,
                                value: opt.value,
                                index: opt.index
                            }));
                        }
                    """,
                        element.xpath,
                    )
                    return ToolResult(output=f"Dropdown options: {options}")

                elif action == "select_dropdown_option":
                    if index is None or not text:
                        return ToolResult(
                            error="Index and text are required for 'select_dropdown_option' action"
                        )
                    element = await context.get_dom_element_by_index(index)
                    if not element:
                        return ToolResult(error=f"Element with index {index} not found")
                    page = await context.get_current_page()
                    await page.select_option(element.xpath, label=text)
                    return ToolResult(
                        output=f"Selected option '{text}' from dropdown at index {index}"
                    )

                # 内容提取操作
                elif action == "extract_content":
                    self._just_clicked_search = False  # 提取内容时清除搜索标记
                    if not goal:
                        return ToolResult(
                            error="Goal is required for 'extract_content' action"
                        )

                    page = await context.get_current_page()

                    # === 空页面/404 检测：页面内容太少时不进入 LLM，防止幻觉编造 ===
                    raw_html = await page.content()
                    page_title = await page.title()
                    text_len = len(re.sub(r'<[^>]+>|\s', '', raw_html))
                    if text_len < 300:
                        logger.warning(f"[extract] 页面内容过少({text_len}字符)，可能是空白页/404/被拦截，跳过 LLM 提取")
                        return ToolResult(
                            output=f"页面无有效内容（文本仅{text_len}字符，标题: {page_title or '无'}）。可能是404错误页、空白页或被反爬拦截。请停止在当前网站重试，换用其他平台。"
                        )

                    import markdownify

                    content = markdownify.markdownify(raw_html)

                    # 提取 prompt（集中管理于 Prompt/browser_use.yaml）；用 replace 避免页面内容含 {} 时 format 崩溃
                    _extract_tpl = load_prompts("browser_use")["extract_prompt"]
                    prompt = (
                        _extract_tpl.replace("{page_url}", page.url)
                        .replace("{page_title}", page_title)
                        .replace("{goal}", goal)
                        .replace("{page_content}", content[:max_content_length])
                    )
                    messages = [{"role": "system", "content": prompt}]

                    # 定义提取函数模式
                    extraction_function = {
                        "type": "function",
                        "function": {
                            "name": "extract_content",
                            "description": "Extract specific information from a webpage based on a goal",
                            "parameters": {
                                "type": "object",
                                "properties": {
                                    "extracted_content": {
                                        "type": "object",
                                        "description": "The content extracted from the page according to the goal",
                                        "properties": {
                                            "text": {
                                                "type": "string",
                                                "description": "Text content extracted from the page",
                                            },
                                            "metadata": {
                                                "type": "object",
                                                "description": "Additional metadata about the extracted content",
                                                "properties": {
                                                    "source": {
                                                        "type": "string",
                                                        "description": "Source of the extracted content",
                                                    }
                                                },
                                            },
                                        },
                                    }
                                },
                                "required": ["extracted_content"],
                            },
                        },
                    }

                    # 使用 LLM 通过必需的函数调用来提取内容
                    response = await self.llm.ask_tool(
                        messages,
                        tools=[extraction_function],
                        tool_choice="auto",
                    )

                    if response and response.tool_calls:
                        try:
                            args = json.loads(response.tool_calls[0].function.arguments)
                        except (json.JSONDecodeError, TypeError) as e:
                            logger.warning(f"[extract] LLM 返回的 JSON 解析失败({e})，尝试修复...")
                            args = _repair_json_object(
                                response.tool_calls[0].function.arguments
                            )
                            if args is None:
                                logger.info(
                                    "[extract] JSON 修复失败，回退 GUI-Plus 视觉分析..."
                                )
                                vision_result = await self._vision_analyze(context, goal)
                                if vision_result and not vision_result.error:
                                    return vision_result
                                return ToolResult(
                                    output="无法解析 LLM 提取结果且视觉分析失败，请重试 extract_content。"
                                )
                        extracted_content = args.get("extracted_content", {})
                        extracted_text = extracted_content.get("text", "") if isinstance(extracted_content, dict) else str(extracted_content)

                        # === 日期合理性校验：只有疑似"价格/航班"数据时才把旧年份当作"编造" ===
                        if extracted_text:
                            from datetime import datetime as _dt
                            current_year = _dt.now().year
                            found_years = re.findall(r'(20\d{2})[-/年]', str(extracted_content))
                            # 页面正常内容（版权、历史数据、表单默认值）常含旧年份，
                            # 只有同时出现价格/航班等可编造数据时才值得标记不可信
                            looks_like_flight_data = any(kw in str(extracted_content) for kw in
                                ["价格", "票价", "元", "¥", "航班", "往返", "单程", "起售", "特价"])
                            for y in found_years:
                                if abs(int(y) - current_year) > 1:
                                    if looks_like_flight_data:
                                        logger.warning(f"[extract] 提取内容含疑似编造的年份 {y}（当前 {current_year}），标记为不可信")
                                        extracted_content = {
                                            "text": f"⚠️ 提取结果包含异常年份({y})，可能是模型编造的数据，不可信。页面实际内容不可靠，请换用其他方式或网站。",
                                            "metadata": {"source": page.url, "untrusted": True}
                                        }
                                        extracted_text = extracted_content["text"]
                                    else:
                                        logger.info(f"[extract] 提取内容含年份 {y}（无价格/航班数据，保留原文，可能为页面正常内容）")
                                    break

                        # 检测文本提取结果是否有效
                        # 关键词：页面被拦截、无内容、或无有效数据
                        blocked_keywords = [
                            "whaleguard", "block", "访问被拒绝", "access denied",
                            "页面中没有", "页面内容为空", "没有找到", "no content",
                            "page is empty", "not found", "does not contain",
                            "没有提供", "未找到", "无法提取", "暂无", "无相关",
                            "没有显示", "未显示", "不包含", "没有具体的",
                            "没有加载", "未加载", "无符合条件的", "请重新搜索",
                            "没有航班", "没有机票", "无航班", "无机票",
                        ]
                        extracted_str = str(extracted_content).lower()
                        is_blocked = any(kw in extracted_str for kw in blocked_keywords)

                        # 文本过短也视为无有效数据
                        text_len = len(str(extracted_text).strip()) if extracted_text else 0
                        is_too_short = text_len < 30

                        # 包含否定语义：只有文本明确表示"无结果/查询失败"时才触发视觉。
                        # ⚠️ 不能用单字"无"/"未"——结果页正常航班文本常含"无票/无餐食/未显示"，
                        # 会导致含具体价格的提取被整条误杀。
                        has_negation = any(kw in extracted_str for kw in [
                            "没有查询到", "未查询到", "没有找到任何", "未找到任何",
                            "没有航班信息", "无航班信息", "没有搜索结果", "暂无结果",
                            "无法获取", "未能获取", "查询失败", "没有显示结果"
                        ])

                        if is_blocked or is_too_short or has_negation:
                            logger.info(f"[extract] 文本提取结果无效（blocked={is_blocked}, short={is_too_short}, negation={has_negation}），切换到 GUI-Plus 视觉分析...")
                            vision_result = await self._vision_analyze(context, goal)
                            if vision_result and not vision_result.error:
                                # 视觉分析结果上也附加已发现的价格（_maybe_record_prices 在 _vision_analyze 内已调用）
                                price_notes = [f for f in self._findings if "发现价格" in f or "¥" in f]
                                if price_notes and vision_result.output:
                                    vision_result.output = (
                                        vision_result.output
                                        + "\n\n已提取到的价格信息：\n"
                                        + "\n".join(f"- {f}" for f in price_notes)
                                    )
                                return vision_result
                            logger.warning(f"[extract] GUI-Plus 视觉分析也失败，返回原始文本提取结果")

                        # 有效提取：记录价格发现
                        self._maybe_record_prices(str(extracted_content), page.url)

                        # 附加已发现的价格（让 agent 明确看到具体价格，避免最终答案空洞）
                        price_notes = [f for f in self._findings if "发现价格" in f or "¥" in f]
                        extra = ""
                        if price_notes:
                            extra = "\n\n已提取到的价格信息：\n" + "\n".join(f"- {f}" for f in price_notes)
                        return ToolResult(
                            output=f"Extracted from page:\n{extracted_content}\n{extra}"
                        )

                    # LLM 没有返回 tool_calls，也尝试视觉分析
                    logger.info(f"[extract] LLM 无法提取内容，尝试 GUI-Plus 视觉分析...")
                    vision_result = await self._vision_analyze(context, goal)
                    if vision_result and not vision_result.error:
                        return vision_result
                    return ToolResult(output="No content was extracted from the page.")

                # 标签页管理操作
                elif action == "switch_tab":
                    if tab_id is None:
                        return ToolResult(
                            error="Tab ID is required for 'switch_tab' action"
                        )
                    await context.switch_to_tab(tab_id)
                    page = await context.get_current_page()
                    await page.wait_for_load_state()
                    return ToolResult(output=f"Switched to tab {tab_id}")

                elif action == "open_tab":
                    if not url:
                        return ToolResult(error="URL is required for 'open_tab' action")
                    await context.create_new_tab(url)
                    return ToolResult(output=f"Opened new tab with {url}")

                elif action == "close_tab":
                    await context.close_current_tab()
                    return ToolResult(output="Closed current tab")

                # 实用操作
                elif action == "wait":
                    seconds_to_wait = seconds if seconds is not None else 3
                    await asyncio.sleep(seconds_to_wait)
                    return ToolResult(output=f"Waited for {seconds_to_wait} seconds")

                # 简化的 click 操作：智能路由（JavaScript -> 视觉模型）
                # GUI-Plus 交互式驾驶：完成需要多步操作的子任务（如填写整个机票表单）
                elif action == "vision_task":
                    if not goal:
                        return ToolResult(
                            error="goal is required for 'vision_task' action"
                        )
                    return await self._execute_vision_task(context, goal)

                elif action == "click":
                    if not element_description:
                        return ToolResult(
                            error="element_description is required for 'click' action"
                        )
                    result = await self._click(context, element_description)
                    # 记录城市下拉选择（让 _is_form_ready 能检测到）
                    self._maybe_record_city_click(element_description, result)
                    # 检测搜索按钮点击
                    if any(kw in (element_description or "") for kw in ["搜索", "查询", "search"]):
                        self._just_clicked_search = True
                    # 意图卡回执统一挂载：日期等有页面回读值的点击在此对卡校验
                    self._append_card_note(result, element_description, self._last_card_actual)
                    return result

                # 简化的 type 操作：智能路由（JavaScript -> 视觉模型）
                elif action == "type":
                    if not element_description:
                        return ToolResult(
                            error="element_description is required for 'type' action"
                        )
                    if not text:
                        return ToolResult(
                            error="text is required for 'type' action"
                        )
                    result = await self._type(context, element_description, text)
                    # 意图卡回执统一挂载：城市/日期/普通文本所有策略路径在此对卡校验；
                    # 无回读值时只报"未能确认"，不可退回 text 自证 ✓（见 _append_card_note）
                    self._append_card_note(
                        result,
                        element_description,
                        self._last_card_actual,
                        requested=text,
                    )
                    return result

                else:
                    return ToolResult(error=f"Unknown action: {action}")

            except Exception as e:
                return ToolResult(error=f"Browser action '{action}' failed: {str(e)}")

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

    async def _execute_smart_click(
        self, context: BrowserContext, element_description: str
    ) -> ToolResult:
        """
        智能点击：通过分析页面 HTML 找到匹配的元素并点击。
        结合 LLM 理解和 JavaScript 执行，比纯视觉坐标更精确。
        """
        try:
            page = await context.get_current_page()
            await page.bring_to_front()
            await page.wait_for_load_state()

            # 1. 获取页面的可交互元素信息（只获取视窗内可见的）
            viewport_height = await page.evaluate("window.innerHeight")
            viewport_width = await page.evaluate("window.innerWidth")

            elements_info = await page.evaluate("""
                (viewportInfo) => {
                    const elements = [];
                    const { height: vh, width: vw } = viewportInfo;

                    // 收集所有可点击元素（只在视窗内的）
                    const clickables = document.querySelectorAll('button, a, [onclick], [role="button"], input[type="submit"], input[type="button"], [class*="btn"], [class*="button"], [class*="search"]');
                    clickables.forEach((el, idx) => {
                        const rect = el.getBoundingClientRect();
                        // 只收集在视窗内的元素
                        if (rect.width > 0 && rect.height > 0 &&
                            rect.y >= 0 && rect.y < vh &&
                            rect.x >= 0 && rect.x < vw) {
                            elements.push({
                                index: idx,
                                tag: el.tagName.toLowerCase(),
                                text: (el.innerText || el.value || el.placeholder || '').trim().substring(0, 100),
                                className: el.className,
                                id: el.id,
                                type: el.type || '',
                                ariaLabel: el.getAttribute('aria-label') || '',
                                title: el.title || '',
                                href: el.href || '',
                                rect: { x: rect.x, y: rect.y, width: rect.width, height: rect.height }
                            });
                        }
                    });
                    // 收集所有 div/span 可能是按钮的元素（日期、日历等）
                    const divButtons = document.querySelectorAll('div[class*="date"], div[class*="day"], span[class*="date"], span[class*="day"], td[class*="date"], td[class*="day"]');
                    divButtons.forEach((el, idx) => {
                        const rect = el.getBoundingClientRect();
                        if (rect.width > 0 && rect.height > 0 &&
                            rect.y >= 0 && rect.y < vh &&
                            rect.x >= 0 && rect.x < vw) {
                            elements.push({
                                index: clickables.length + idx,
                                tag: el.tagName.toLowerCase(),
                                text: (el.innerText || '').trim().substring(0, 50),
                                className: el.className,
                                id: el.id,
                                rect: { x: rect.x, y: rect.y, width: rect.width, height: rect.height }
                            });
                        }
                    });
                    return elements.slice(0, 100); // 限制数量
                }
            """, {"height": viewport_height, "width": viewport_width})

            if not elements_info:
                return ToolResult(error="[smart] 未找到可点击元素")

            # 2. 使用 LLM 找到最匹配的元素
            elements_text = "\n".join([
                f"[{e['index']}] <{e['tag']}> text='{e['text']}' class='{e.get('className', '')[:50]}' id='{e.get('id', '')}' aria='{e.get('ariaLabel', '')}'"
                for e in elements_info
            ])

            # 元素匹配 prompt（集中管理于 Prompt/browser_use.yaml）；用 replace 避免元素文本含 {} 时 format 崩溃
            _match_tpl = load_prompts("browser_use")["element_matcher_prompt"]
            prompt = (
                _match_tpl.replace("{element_description}", element_description)
                .replace("{elements_text}", elements_text)
            )

            response = await self.llm.ask(
                messages=[{"role": "user", "content": prompt}],
                system_msgs=[{"role": "system", "content": load_prompts("browser_use")["element_matcher_system"]}]
            )

            # 解析索引
            try:
                match = re.search(r'-?\d+', response)
                if not match:
                    return ToolResult(error=f"[smart] 无法解析元素索引: {response}")
                element_idx = int(match.group())
            except ValueError:
                return ToolResult(error=f"[smart] 无法解析元素索引: {response}")

            if element_idx < 0 or element_idx >= len(elements_info):
                # 尝试使用视觉模型作为备选
                logger.warning(f"[smart] LLM 未找到匹配元素，尝试使用视觉模型")
                return await self._execute_vision_action(context, f"点击{element_description}", "click")

            # 3. 使用 JavaScript 点击元素
            target = elements_info[element_idx]
            click_x = target['rect']['x'] + target['rect']['width'] / 2
            click_y = target['rect']['y'] + target['rect']['height'] / 2

            logger.info(f"[smart] 找到元素: [{element_idx}] {target['tag']} '{target['text'][:30]}' at ({click_x:.0f}, {click_y:.0f})")

            await page.mouse.click(click_x, click_y)
            await asyncio.sleep(0.5)

            return ToolResult(
                output=f"[smart] 成功点击元素: {target['tag']} '{target['text'][:50]}' at ({click_x:.0f}, {click_y:.0f})"
            )

        except Exception as e:
            logger.error(f"[smart] 点击失败: {e}")
            # 回退到视觉模型
            return await self._execute_vision_action(context, f"点击{element_description}", "click")

    async def _execute_smart_input(
        self, context: BrowserContext, element_description: str, text: str
    ) -> ToolResult:
        """
        智能输入：通过分析页面 HTML 找到输入框并输入文本。
        结合 LLM 理解和 JavaScript 执行，比纯视觉坐标更精确。
        """
        try:
            page = await context.get_current_page()
            await page.bring_to_front()
            await page.wait_for_load_state()

            # 1. 获取页面的所有输入元素（只获取视窗内可见的）
            viewport_height = await page.evaluate("window.innerHeight")
            viewport_width = await page.evaluate("window.innerWidth")

            inputs_info = await page.evaluate("""
                (viewportInfo) => {
                    const inputs = [];
                    const { height: vh, width: vw } = viewportInfo;

                    // 收集所有输入元素
                    const inputElements = document.querySelectorAll('input[type="text"], input[type="search"], input:not([type]), textarea, [contenteditable="true"], [role="textbox"], [role="combobox"]');
                    inputElements.forEach((el, idx) => {
                        const rect = el.getBoundingClientRect();
                        // 只收集在视窗内的元素
                        if (rect.width > 0 && rect.height > 0 &&
                            rect.y >= 0 && rect.y < vh &&
                            rect.x >= 0 && rect.x < vw) {
                            // 尝试获取关联的 label
                            let labelText = '';
                            if (el.id) {
                                const label = document.querySelector(`label[for="${el.id}"]`);
                                if (label) labelText = label.innerText;
                            }
                            // 检查父元素的文本
                            const parentText = el.parentElement ? (el.parentElement.innerText || '').split('\\n')[0] : '';

                            inputs.push({
                                index: idx,
                                tag: el.tagName.toLowerCase(),
                                placeholder: el.placeholder || '',
                                value: el.value || '',
                                name: el.name || '',
                                id: el.id || '',
                                className: el.className || '',
                                ariaLabel: el.getAttribute('aria-label') || '',
                                labelText: labelText,
                                parentText: parentText.substring(0, 50),
                                rect: { x: rect.x, y: rect.y, width: rect.width, height: rect.height }
                            });
                        }
                    });
                    return inputs;
                }
            """, {"height": viewport_height, "width": viewport_width})

            if not inputs_info:
                return ToolResult(error="[smart] 未找到输入框元素")

            # 2. 使用 LLM 找到最匹配的输入框
            inputs_text = "\n".join([
                f"[{i['index']}] <{i['tag']}> placeholder='{i['placeholder']}' value='{i['value'][:20]}' label='{i['labelText']}' parent='{i['parentText']}' aria='{i['ariaLabel']}'"
                for i in inputs_info
            ])

            # 输入框匹配 prompt（集中管理于 Prompt/browser_use.yaml）；用 replace 避免输入框列表含 {} 时 format 崩溃
            _input_tpl = load_prompts("browser_use")["input_matcher_prompt"]
            prompt = (
                _input_tpl.replace("{element_description}", element_description)
                .replace("{inputs_text}", inputs_text)
            )

            response = await self.llm.ask(
                messages=[{"role": "user", "content": prompt}],
                system_msgs=[{"role": "system", "content": load_prompts("browser_use")["element_matcher_system"]}]
            )

            # 解析索引
            try:
                match = re.search(r'-?\d+', response)
                if not match:
                    return ToolResult(error=f"[smart] 无法解析输入框索引: {response}")
                input_idx = int(match.group())
            except ValueError:
                return ToolResult(error=f"[smart] 无法解析输入框索引: {response}")

            if input_idx < 0 or input_idx >= len(inputs_info):
                # 尝试使用视觉模型作为备选
                logger.warning(f"[smart] LLM 未找到匹配输入框，尝试使用视觉模型")
                return await self._execute_vision_action(context, f"在{element_description}输入'{text}'", "type")

            # 3. 使用 JavaScript 直接聚焦并输入
            target = inputs_info[input_idx]
            click_x = target['rect']['x'] + target['rect']['width'] / 2
            click_y = target['rect']['y'] + target['rect']['height'] / 2

            logger.info(f"[smart] 找到输入框: [{input_idx}] placeholder='{target['placeholder']}' at ({click_x:.0f}, {click_y:.0f})")

            # 使用 JavaScript 找到并聚焦输入框
            # 这比坐标点击更可靠，特别是对于动态出现的输入框
            await page.evaluate(f"""
                () => {{
                    const inputs = document.querySelectorAll('input[type="text"], input[type="search"], input:not([type]), textarea, [contenteditable="true"], [role="textbox"], [role="combobox"]');
                    const visibleInputs = Array.from(inputs).filter(el => {{
                        const rect = el.getBoundingClientRect();
                        return rect.width > 0 && rect.height > 0 && rect.y >= 0 && rect.y < window.innerHeight;
                    }});
                    if (visibleInputs[{input_idx}]) {{
                        visibleInputs[{input_idx}].focus();
                        visibleInputs[{input_idx}].select();
                    }}
                }}
            """)
            await asyncio.sleep(0.2)

            # 清空并输入新文本
            await page.keyboard.press("Control+a")
            await asyncio.sleep(0.1)
            await page.keyboard.type(text)
            await asyncio.sleep(0.3)

            return ToolResult(
                output=f"[smart] 成功在输入框 '{target['placeholder'] or target['labelText'] or element_description}' 中输入: {text}"
            )

        except Exception as e:
            logger.error(f"[smart] 输入失败: {e}")
            # 回退到视觉模型
            return await self._execute_vision_action(context, f"在{element_description}输入'{text}'", "type")

    # ========== 简化的 click 和 type 接口 ==========

    async def _click_submit_button(self, page) -> Optional[str]:
        """直接查找并点击真正的搜索/提交按钮元素（input[type=submit]/button），返回点击的元素描述。

        视觉坐标点击常点不中 submit 元素导致表单不提交；直接点元素本身最可靠。
        优先精确匹配"搜索/查询"，排除"查看订单"等干扰项。
        """
        try:
            return await page.evaluate(
                """() => {
                    const isVisible = (el) => {
                        const r = el.getBoundingClientRect();
                        return r.width > 0 && r.height > 0 && r.y >= 0 && r.y <= window.innerHeight;
                    };
                    const textOf = (el) => (el.value || el.textContent || el.title || '').trim();
                    const exclude = ['订单', '查看', '历史', '记录', '登录', '注册', '收藏'];
                    const cands = Array.from(document.querySelectorAll(
                        'input[type="submit"], button[type="submit"], button, a, [role="button"], [class*="search"], [class*="btn"]'
                    )).filter(isVisible);
                    // 第一轮：精确匹配 搜索/查询/search
                    for (const el of cands) {
                        const t = textOf(el);
                        const tl = t.toLowerCase();
                        if (t === '搜索' || t === '查询' || tl === 'search' || t === '查' || t === '搜') {
                            el.click(); return t || el.tagName;
                        }
                    }
                    // 第二轮：包含"搜"或"查"且不含排除词，文本简短
                    for (const el of cands) {
                        const t = textOf(el);
                        if (t.length > 6) continue;
                        if (exclude.some(x => t.includes(x))) continue;
                        const tl = t.toLowerCase();
                        if (t.includes('搜') || t.includes('查') || tl.includes('search')) {
                            el.click(); return t || el.tagName;
                        }
                    }
                    return null;
                }"""
            )
        except Exception as e:
            logger.warning(f"[click] 搜索按钮点击失败: {e}")
            return None

    async def _wait_for_search_results(self, page, timeout: float = 12.0) -> str:
        """搜索跳转后轮询等待结果页终态，返回 'price' | 'empty' | 'timeout'。

        航班列表/价格日历是 JS 动态加载：跳转刚完成时页面只有导航栏，
        agent 下一步 extract 必然扑空（实测要多花 2-3 步空转重试）。
        终态二选一：出现价格（¥/￥/N元）或明确空结果（暂无/无符合/请重新搜索）。
        等待发生在工具调用内部，不消耗 agent 步数。
        """
        js = """
            () => {
                const t = (document.body && document.body.innerText) || '';
                if (/[¥￥]/.test(t) || /\\d+\\s*元/.test(t)) return 'price';
                if (/暂无|无符合|请重新搜索/.test(t)) return 'empty';
                return '';
            }
        """
        deadline = asyncio.get_event_loop().time() + timeout
        while asyncio.get_event_loop().time() < deadline:
            try:
                state = await page.evaluate(js)
            except Exception:
                state = ""  # 跳转中间态 evaluate 可能失败，继续等
            if state:
                return state
            await asyncio.sleep(0.5)
        return "timeout"

    async def _wait_12306_results(self, page, timeout: float = 20.0) -> int:
        """等待 12306 查询结果，返回数据行数（0 表示没查到）。

        12306 的查询是**原地 AJAX**：URL 从头到尾都是 /otn/leftTicket/init 不变，
        结果直接加载进 `#queryLeftTable`。所以上层"URL 变了才算成功"的判据在这里
        永远不成立，必须换判据——用结果数据行 `tr[id^="ticket_"]` 的条数：
        表单有效时 2-3 秒内出现上百行（实测 115）；表单无效（车站电码为空）时
        **永远 0 行且页面不报任何错**（实测），只能靠行数区分。
        """
        js = """() => document.querySelectorAll('#queryLeftTable tr[id^="ticket_"]').length"""
        deadline = asyncio.get_event_loop().time() + timeout
        while asyncio.get_event_loop().time() < deadline:
            try:
                rows = await page.evaluate(js)
            except Exception:
                rows = 0  # 提交瞬间页面可能处于中间态，evaluate 失败继续等
            if rows:
                return rows
            await asyncio.sleep(0.5)
        return 0

    async def _read_12306_results_digest(self, page, limit: int = 15) -> str:
        """把 12306 结果表前若干行压成紧凑文本，直接塞进工具输出。

        为什么不交给 agent 再调 extract_content：extract_content 是把**整页** HTML
        转 markdown 后按 `max_content_length`（默认仅 2000 字符）截断再送 LLM，
        而 12306 结果页光导航栏+搜索历史就吃满预算，表格被整段截掉——E2E 实测 agent
        拿到的是"页面仅显示主界面（导航菜单、搜索历史等），未包含结果表格"，于是空转
        重试、白烧步数。结果本来就在 `#queryLeftTable` 里，按 DOM 直接读最可靠。
        """
        js = """
            (limit) => {
                const rows = [...document.querySelectorAll('#queryLeftTable tr[id^="ticket_"]')];
                if (!rows.length) return '';
                const squash = (el) => (el.innerText || '').replace(/\\s+/g, ' ').trim();
                const lines = rows.slice(0, limit).map((tr, i) => `${i + 1}. ${squash(tr)}`);
                // 席别列名来自表头行（含"二等座"的那一行），缺了就只能看到一串"有/无"
                const header = [...document.querySelectorAll('tr')]
                    .map(squash).find(t => t.includes('二等座')) || '';
                const out = [`12306 结果表：共 ${rows.length} 趟车次（下列前 ${lines.length} 趟）`];
                if (header) out.push(`列顺序：${header}`);
                out.push(...lines);
                if (rows.length > lines.length) {
                    out.push(`（其余 ${rows.length - lines.length} 趟未列出）`);
                }
                return out.join('\\n');
            }
        """
        try:
            return await page.evaluate(js, limit)
        except Exception as e:
            logger.warning(f"[click] 读取 12306 结果表失败: {e}")
            return ""

    async def _click(self, context: BrowserContext, element_description: str) -> ToolResult:
        """
        简化的点击操作，自动选择最佳策略：
        1. 如果是日期类描述，直接使用视觉模型
        2. 尝试通过 JavaScript 查找包含指定文字的元素
        3. 如果失败，使用视觉模型

        Args:
            context: 浏览器上下文
            element_description: 要点击的元素描述（如"搜索按钮"、"1月30日"）

        Returns:
            ToolResult
        """
        try:
            page = await context.get_current_page()
            await page.bring_to_front()
            await page.wait_for_load_state()

            logger.info(f"[click] 尝试点击: '{element_description}'")
            self._last_card_actual = None  # 本操作的页面回读值，出口由分发层统一对卡校验

            # 检查是否是日期类描述 - 描述中含"具体日期"（X月X日 / X号 / 纯数字 / ISO日期）才走日历视觉路径。
            # 注意：仅含"日历"字样不算（如"价格日历右侧的翻页箭头按钮"），否则指令会被拼成
            # "点击日历中的价格日历右侧的翻页箭头按钮"这种重复表述（实测踩坑）
            is_date_like = (
                element_description.isdigit() or
                re.search(r'^\d+[日号]?$', element_description) or
                re.search(r'\d+月\d+[日号]?', element_description) or
                re.search(r'\d{4}[-/]\d{1,2}[-/]\d{1,2}', element_description) or
                "calendar" in element_description.lower()
            )

            if is_date_like:
                # 主策略：日历 DOM 直选（绕开 GUI-Plus 坐标偏移，实测日历是纯 DOM 可直接操作）
                # 兜底：gui-plus 视觉模型（非标准日历组件的站点仍可用）
                target = self._extract_target_date(element_description)
                if target:
                    t_month, t_day = target
                    dom_val = None
                    if self._is_12306(page) and t_month:
                        # 12306 没有日历弹层，走它自己的日期快选条
                        dom_val = await self._select_date_12306(page, t_month, t_day)
                    if not dom_val:
                        dom_val = await self._select_date_from_calendar(
                            page, t_month, t_day
                        )
                    if dom_val:
                        self._record_finding(f"已选择 出发日期 = {dom_val}")
                        self._reset_url_counter(page.url)
                        self._last_card_actual = dom_val
                        return ToolResult(
                            output=f"[click] ✓ 日历DOM选择+回读验证: {dom_val}（目标 {t_month}月{t_day}日）"
                        )
                    logger.info(f"[click] 日历DOM选择失败，回退视觉模型")
                logger.info(f"[click] 检测到日期类描述，使用视觉模型精确定位（Playwright部分匹配不可靠）")
                # ⚠️ 不使用 Playwright 部分匹配（如text="8"会匹配到价格/其他日期/任意数字）
                # 直接走 gui-plus 视觉模型，由视觉 AI 在截图上看清楚日历再点击
                # 描述本身已含"日历"字样时不再加前缀，避免"点击日历中的日历中的20号"这类拼接
                date_prefix = "" if "日历" in element_description else "日历中的"
                result = await self._execute_vision_action(
                    context, f"点击{date_prefix}{element_description}，看清楚日期后再点击", "click"
                )
                # 日期回读验证：GUI-Plus 报告"点击成功"≠日期真的被选中
                # （实测：视觉点击自称点中"9月20日"，搜索却带着默认日期 09-08 出去）
                if result.output and "成功" in str(result.output) and not result.error:
                    ok, detail = await self._verify_date_selected(page, element_description)
                    if ok:
                        logger.info(f"[click] ✓ 日期回读验证通过: {detail}")
                        self._last_card_actual = detail
                        return ToolResult(
                            output=f"{str(result.output).strip()}\n✓ 日期回读验证: {detail}"
                        )
                    logger.warning(f"[click] ⚠️ 日期回读验证失败: {detail}")
                    # DOM 与视觉都失败 → 教恢复路径（默认日期搜索→价格日历翻页→extract）
                    advice = (
                        self._date_recovery_advice(t_month, t_day)
                        if target
                        else "请重新打开日历选择目标日期"
                    )
                    return ToolResult(
                        output=f"{str(result.output).strip()}\n⚠️ 日期回读验证失败: {detail}\n{advice}"
                    )
                if target:
                    # 视觉动作本身未成功（DOM 已失败）→ 同样给恢复路径
                    brief = str(result.output or result.error or "").strip()
                    return ToolResult(
                        output=f"{brief}\n{self._date_recovery_advice(*target)}"
                    )
                return result

            # 搜索/查询/提交按钮：优先直接点真正的 submit 元素（视觉坐标点击常点不中，无法触发表单提交）
            is_search_like = any(kw in element_description for kw in
                ["搜索", "查询", "查一下", "查找", "search", "submit", "提交"])
            if is_search_like and self._is_12306(page):
                # 12306 是原地 AJAX 查询：URL 永不变化，不能沿用下面"URL 变了才算成功"的判据
                clicked = await self._click_submit_button(page)
                if clicked:
                    rows = await self._wait_12306_results(page)
                    if rows:
                        logger.info(f"[click] 12306 查询完成：结果表 {rows} 行")
                        digest = await self._read_12306_results_digest(page)
                        if digest:
                            # 结果直接给全，agent 不必再 extract（整页截断会丢表格）
                            output = (
                                f"[click] 12306 查询完成（URL 不变属正常，结果原地加载）。"
                                f"以下即查询结果，可直接据此作答，无需再 extract_content：\n"
                                f"{digest}\n"
                                f"注：12306 列表只有余票状态没有票价，如实说明即可"
                            )
                        else:
                            output = (
                                f"[click] 12306 查询完成：结果表 {rows} 行"
                                f"（URL 不变属正常，结果原地加载），可直接 extract_content"
                            )
                        # 意图卡最后一道闸（12306 的 URL 不带查询参数，verify_url 自然为空）
                        card_notes = (
                            self._intent_card.verify_url(page.url) if self._intent_card else []
                        )
                        if card_notes:
                            output += "\n" + "\n".join(card_notes)
                        return ToolResult(output=output)
                    # 0 行：把真凶直接告诉 agent，别让它去猜"页面可能无变化"
                    from_val, from_code = await self._read_12306_station(page, False)
                    to_val, to_code = await self._read_12306_station(page, True)
                    logger.warning(
                        f"[click] 12306 查询后 20s 无车次行"
                        f"（出发 '{from_val}'/电码'{from_code}'，到达 '{to_val}'/电码'{to_code}'）"
                    )
                    if not from_code or not to_code:
                        bad = []
                        if not from_code:
                            bad.append(f"出发地（文本框='{from_val}'，电码为空）")
                        if not to_code:
                            bad.append(f"到达地（文本框='{to_val}'，电码为空）")
                        diag = (
                            "；".join(bad)
                            + "：城市没有真正选中（直接回车、或点到列表高亮项都会留下空电码），"
                            "需清空后逐字重新输入并点击候选城市，直到隐藏电码有值再查询"
                        )
                    else:
                        diag = "出发/到达电码均已填写，可能该日期未开售、无直达车次或被限流，可如实说明"
                    return ToolResult(
                        output=f"[click] 12306 查询已点击，但 20s 内没有出现车次行。{diag}"
                    )
                logger.info("[click] 未找到 12306 查询按钮，回退常规点击")

            if is_search_like:
                url_before = page.url
                clicked = await self._click_submit_button(page)
                if clicked:
                    await asyncio.sleep(2.5)  # 等待可能的页面跳转
                    url_after = page.url
                    if url_after != url_before:
                        logger.info(f"[click] 搜索按钮点击触发跳转: {url_before[:50]} → {url_after[:50]}")
                        # 结果页动态加载：等到出现价格或明确空结果再返回，避免下一步 extract 扑空
                        state = await self._wait_for_search_results(page)
                        note = {
                            "price": "页面已就绪：检测到价格信息，可直接 extract_content",
                            "empty": "页面已就绪：显示暂无结果（该日期可能未开售），可 extract 或查价格日历确认",
                            "timeout": "等待12s未见价格或空结果标记，页面可能仍在加载",
                        }[state]
                        logger.info(f"[click] 结果页等待终态: {state}")
                        # 意图卡最后一道闸：搜索 URL 参数对卡校验（日期/城市带错值搜出去在这暴露）
                        card_notes = (
                            self._intent_card.verify_url(url_after)
                            if self._intent_card
                            else []
                        )
                        output = f"[click] 成功点击搜索按钮并触发跳转: {url_after[:80]}\n{note}"
                        if card_notes:
                            output += "\n" + "\n".join(card_notes)
                        return ToolResult(output=output)
                    logger.info(f"[click] 已点击搜索按钮元素，但 URL 未变化（可能弹窗或需等待）")
                    return ToolResult(
                        output=f"[click] 已点击搜索按钮（{clicked}），URL 未跳转，可能页面无变化或需要等待加载"
                    )
                logger.info(f"[click] 未找到搜索 submit 元素，回退常规点击")

            # 策略1: 使用 Playwright locator 精确查找（优先文字精确匹配）
            try:
                # 尝试精确文字匹配
                locator = page.get_by_text(element_description, exact=True)
                if await locator.count() > 0:
                    # 找到精确匹配，点击第一个可见的
                    for i in range(await locator.count()):
                        el = locator.nth(i)
                        if await el.is_visible():
                            box = await el.bounding_box()
                            if box and box['y'] < 600:  # 只点击上半部分页面的元素
                                click_x = box['x'] + box['width'] / 2
                                click_y = box['y'] + box['height'] / 2
                                logger.info(f"[click] 精确匹配: '{element_description}' at ({click_x:.0f}, {click_y:.0f})")
                                await page.mouse.click(click_x, click_y)
                                await asyncio.sleep(0.5)
                                return ToolResult(
                                    output=f"[click] 成功点击: '{element_description}' at ({click_x:.0f}, {click_y:.0f})"
                                )

                # 尝试包含文字匹配（但要求元素文字长度不能太长）
                locator = page.get_by_text(element_description, exact=False)
                if await locator.count() > 0:
                    for i in range(min(await locator.count(), 10)):  # 最多检查10个
                        el = locator.nth(i)
                        if await el.is_visible():
                            text_content = await el.text_content()
                            # 只接受文字长度不超过描述3倍的元素
                            if text_content and len(text_content.strip()) <= len(element_description) * 3:
                                box = await el.bounding_box()
                                if box and box['y'] < 600:
                                    click_x = box['x'] + box['width'] / 2
                                    click_y = box['y'] + box['height'] / 2
                                    logger.info(f"[click] 包含匹配: '{text_content[:30]}' at ({click_x:.0f}, {click_y:.0f})")
                                    await page.mouse.click(click_x, click_y)
                                    await asyncio.sleep(0.5)
                                    return ToolResult(
                                        output=f"[click] 成功点击: '{text_content[:30]}' at ({click_x:.0f}, {click_y:.0f})"
                                    )
            except Exception as e:
                logger.debug(f"[click] Playwright locator 失败: {e}")

            # 策略2: 回退到视觉模型
            logger.info(f"[click] JavaScript 未找到匹配元素，使用视觉模型")
            return await self._execute_vision_action(context, f"点击{element_description}", "click")

        except Exception as e:
            logger.error(f"[click] 点击失败: {e}")
            # 最终回退到视觉模型
            return await self._execute_vision_action(context, f"点击{element_description}", "click")

    def _maybe_record_city_click(self, element_description: str, result: ToolResult):
        """从 click 操作中检测城市下拉选择，记录到 findings（标记为需验证）。"""
        if not element_description or not result:
            return
        # 检测是否是城市下拉选项的点击
        is_dropdown = any(kw in element_description for kw in ["下拉", "选项", "列表"])
        city_patterns = ["北京", "上海", "广州", "深圳", "成都", "杭州", "南京", "武汉", "西安", "重庆",
                         "昆明", "长沙", "郑州", "青岛", "大连", "厦门", "三亚", "海口", "天津", "苏州"]
        has_city = any(city in element_description for city in city_patterns)
        is_success = result.output and "成功" in str(result.output) and not result.error

        if is_success and (is_dropdown or has_city):
            for city in city_patterns:
                if city in element_description:
                    # ⚠️ 注意：gui-plus 报告点击成功不代表下拉选项真的被选中了
                    # 标记为"尝试"，需要后续 extract 验证
                    if any(kw in element_description for kw in ["出发", "depart"]):
                        self._record_finding(f"尝试选择出发城市={city}（已点击下拉，需 extract 验证是否生效）")
                    elif any(kw in element_description for kw in ["到达", "arriv", "目的"]):
                        self._record_finding(f"尝试选择到达城市={city}（已点击下拉，需 extract 验证是否生效）")
                    else:
                        self._record_finding(f"尝试选择城市={city}（已点击下拉，需验证）")
                    return

    def _is_city_like(self, description: str) -> bool:
        """检测是否为城市选择器类输入（需要下拉列表渲染时间）。"""
        return any(kw in description for kw in [
            "出发城市", "到达城市", "城市", "出发地", "目的地",
            "depart", "arriv", "city", "departure", "destination",
            "出发", "到达", "城市输入"
        ])

    def set_intent_card(self, card) -> None:
        """接收 agent 构建的意图卡（配置驱动结构化意图），后续城市/日期/搜索自动对卡校验。"""
        self._intent_card = card

    def _intent_card_note(self, description: str, actual: str) -> str:
        """输入闸：操作描述绑定到意图卡字段后，用页面回读值对卡校验（城市/日期等输入共用）。"""
        if not self._intent_card:
            return ""
        field = self._intent_card.bind_field(description)
        if not field:
            return ""
        return self._intent_card.check_value(field, actual)

    def _append_card_note(
        self, result: ToolResult, description: str, actual, requested: str = None
    ) -> None:
        """意图卡回执的统一挂载点：type/click 所有策略路径（含视觉兜底）的输出在此追加校验。

        各分支只负责把已知的页面实际值记到 _last_card_actual；没有回读值（actual 为空）
        绝不打印 ✓——拿"想填的值"当实际值去对卡等于用意图验证意图，会把"根本没填上"
        变成"✓ 与任务卡一致"（2026-09-11 火车票实测：日期视觉填写整条失败，闸却报 ✓，
        agent 据此认定填好继续往下走）。无回读值时只能做两件事：报"想填的值本身≠卡"
        （这是另一类真错），或者如实说明"未能确认"。

        requested 仅 type 侧传（要填的值）；click 侧描述不是"值"，不传即静默跳过。
        """
        if result.error:
            return
        if actual:
            note = self._intent_card_note(description, str(actual))
            if note:
                result.output = f"{result.output or ''}{note}"
            return
        if not requested or not self._intent_card:
            return
        field = self._intent_card.bind_field(description)
        if not field:
            return
        note = self._intent_card.check_value(field, str(requested))
        if note.startswith("\n✓"):
            # 无回读值时的 ✓ 不成立：只说明"想填的值"与卡一致，页面未必填上了
            note = ""
        if not note:
            label = self._intent_card.spec.fields[field].label
            note = f"\n⚠️ 未能确认{label}：未取得页面回读值，填写可能未生效"
        result.output = f"{result.output or ''}{note}"

    def _record_finding(self, finding: str):
        """记录一条进度发现，用于注入 prompt 让 agent 看到自己的进度。"""
        if finding and finding not in self._findings:
            self._findings.append(finding)
            if len(self._findings) > 15:
                self._findings.pop(0)
            logger.info(f"[findings] 记录进度: {finding}")

    def _maybe_record_prices(self, text: str, source: str):
        """从提取结果中识别价格信息并记录到进度便签。"""
        if not text:
            return
        # 匹配 "8月1日 ¥500" / "08-01 周六：¥500" 这类 日期+价格 组合
        date_prices = re.findall(r'((?:\d{1,2}[月/-]\d{1,2}日?|\d{4}-\d{2}-\d{2})[^\n¥]{0,20}?¥\s?\d[\d,]*)', text)
        found = False
        for dp in date_prices[:5]:
            self._record_finding(f"发现价格 {dp.strip()}（来源: {source}）")
            found = True
        if not date_prices:
            # 单独的 ¥ 价格也记录（最多3条）
            prices = re.findall(r'¥\s?\d[\d,]*', text)
            for p in prices[:3]:
                self._record_finding(f"发现价格 {p}（来源: {source}）")
                found = True
        # 找到了价格数据 → 该页面取得实质进展，重置循环计数
        if found:
            self._reset_url_counter(source)

    def _is_form_ready(self) -> bool:
        """检测是否两个城市都已处理（表单就绪，应点击搜索）。匹配已成功输入或尝试选择。"""
        departure_done = any(
            ("出发" in f or "depart" in f.lower()) and ("成功" in f or "尝试" in f)
            for f in self._findings
        )
        arrival_done = any(
            ("到达" in f or "arriv" in f.lower()) and ("成功" in f or "尝试" in f)
            for f in self._findings
        )
        return departure_done and arrival_done

    def _has_price_data(self) -> bool:
        """检测是否已经提取到了价格数据。"""
        return any("发现价格" in f or "¥" in f for f in self._findings)

    def get_findings_summary(self) -> str:
        """返回进度便签的文本摘要，供 agent 注入 prompt。"""
        parts = []
        if self._findings:
            parts.append("已完成的操作和已发现的信息：\n" + "\n".join(f"- {f}" for f in self._findings))

        # 表单就绪检测：两个城市都输入了，但没有价格数据 → 必须搜索
        if self._is_form_ready() and not self._has_price_data():
            parts.append("⚠️⚠️【强制指令】出发城市和到达城市均已输入完毕，表单已就绪！"
                         "下一步只能做：1) click 搜索按钮 2) wait 3-5秒 3) extract_content 提取结果。"
                         "在拿到价格数据之前，严禁 go_to_url 换站！")

        if self._blocked_sites:
            parts.append("已被反爬拦截的网站（不要再访问）：" + ", ".join(sorted(self._blocked_sites)))
        return "\n\n".join(parts)

    async def _readback_active_input(self, page) -> str:
        """回读当前焦点输入框的值，用于 type 操作后的零成本验证。"""
        try:
            return await page.evaluate("""
                () => {
                    const el = document.activeElement;
                    if (!el) return '';
                    if (el.value !== undefined) return el.value || '';
                    if (el.isContentEditable) return el.textContent || '';
                    return '';
                }
            """)
        except Exception:
            return ""

    async def _keyboard_select_dropdown(self, page, text: str) -> str:
        """
        键盘导航选择下拉选项：ArrowDown选中第一项 → Enter确认。
        对几乎所有标准HTML下拉选择器（ARIA combobox）有效。
        返回回读值。
        """
        await asyncio.sleep(0.6)  # 等待下拉渲染
        await page.keyboard.press("ArrowDown")
        await asyncio.sleep(0.15)
        await page.keyboard.press("Enter")
        await asyncio.sleep(0.5)  # 等待DOM更新
        return await self._readback_active_input(page)

    async def _focus_city_input(self, page, is_destination: bool) -> bool:
        """通过 JS 定位城市输入框并点击其交互容器（qcbox / ant-select），确保获得焦点。

        qunar 的 qcbox 组件会用 placeholder 浮层挡住输入框，直接点输入框无效，
        必须点 .qunar-qcbox 容器才能聚焦；ant-select 同理需点 selector。
        返回是否成功聚焦。
        """
        try:
            target = await page.evaluate(
                """(isDest) => {
                    const inputs = document.querySelectorAll('input');
                    let best = null;
                    for (const el of inputs) {
                        const rect = el.getBoundingClientRect();
                        if (rect.width <= 0 || rect.height <= 0) continue;  // 只找可见输入框
                        const id = (el.id || '').toLowerCase();
                        const name = (el.name || '').toLowerCase();
                        const ph = (el.placeholder || '').toLowerCase();
                        const isDestMatch = isDest && (
                            name.includes('tocity') || name.includes('arrcity') ||
                            id.includes('arrcity') || ph.includes('到达') || ph.includes('目的')
                        );
                        const isDepMatch = !isDest && (
                            name.includes('fromcity') || name.includes('depcity') ||
                            id.includes('depcity') || ph.includes('出发')
                        );
                        if (isDestMatch || isDepMatch) { best = el; break; }
                    }
                    if (!best) return null;
                    // 优先点击交互容器（qcbox / ant-select selector），placeholder 浮层挡在输入框上
                    const container = best.closest('.qunar-qcbox') || best.closest('.ant-select') || best;
                    const r = container.getBoundingClientRect();
                    container.scrollIntoView({ block: 'center' });
                    return { x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2) };
                }""",
                is_destination,
            )
            if not target:
                return False
            await page.mouse.click(target["x"], target["y"])
            await asyncio.sleep(0.6)
            return True
        except Exception as e:
            logger.warning(f"[type] 城市输入框聚焦失败: {e}")
            return False

    @staticmethod
    def _is_12306(page) -> bool:
        """当前页面是否 12306。

        12306 的查询表单与 qunar 差异很大（车站候选是 div#citem_N、日期是快选条、
        查询后 URL 不变），城市/日期/查询三处都需要分路处理。
        """
        try:
            return "kyfw.12306.cn" in (page.url or "")
        except Exception:
            return False

    async def _read_12306_station(self, page, is_destination: bool) -> tuple:
        """读取 12306 车站字段，返回 (可见文本框值, 隐藏电码值)。

        电码（#fromStation/#toStation）才是查询真正提交的参数。只看文本框会漏判：
        输入城市后直接回车，文本框显示"北京"而电码为空，点查询静默无反应。
        """
        try:
            got = await page.evaluate(
                """(isDest) => {
                    const t = document.querySelector(isDest ? '#toStationText' : '#fromStationText');
                    const c = document.querySelector(isDest ? '#toStation' : '#fromStation');
                    return [(t && t.value) || '', (c && c.value) || ''];
                }""",
                is_destination,
            )
            return (got[0], got[1]) if got else ("", "")
        except Exception:
            return ("", "")

    async def _click_city_option(self, page, text: str) -> bool:
        """在可见的城市下拉选项中，点击文本精确匹配的选项（qunar qcbox / 12306 车站列表）。

        注意：qunar 下拉第一项常为聚合的"所有地点"，ArrowDown+Enter 会选错，
        必须点击具体城市选项。使用 Playwright 真实鼠标点击（比 el.click() 可靠）。
        返回是否成功点击。
        """
        try:
            if self._is_12306(page):
                # 12306 车站候选：div#citem_N，首个子 span 是站名、第二个是拼音
                # （div 的 textContent 是"北京beijing"，qunar 那套按"（"切分的匹配不适用）
                target = await page.evaluate(
                    """(city) => {
                        const cands = document.querySelectorAll('div[id^="citem_"]');
                        for (const el of cands) {
                            const s = el.querySelector('span');
                            const name = s ? (s.textContent || '').trim() : '';
                            const r = el.getBoundingClientRect();
                            if (r.width > 0 && r.height > 0 && name === city) {
                                return { x: Math.round(r.x + r.width / 2),
                                         y: Math.round(r.y + r.height / 2) };
                            }
                        }
                        return null;
                    }""",
                    text,
                )
                if not target:
                    return False
                # 必须用真实鼠标点击：实测在 12306 上用 JS el.click() 提交的是列表的
                # "高亮项"而不是被点项（点"北京"的候选却选中了高亮的"北京北"）
                await page.mouse.click(target["x"], target["y"])
                await asyncio.sleep(0.8)
                return True
            target = await page.evaluate(
                """(city) => {
                    const cands = document.querySelectorAll(
                        '[role="option"], .qcbox-panel li, [class*="city"] li, [class*="suggest"] li, [class*="autocomplete"] li, li, a'
                    );
                    let best = null;
                    for (const el of cands) {
                        const t = (el.textContent || '').trim();
                        const main = t.split(/[（(]/)[0].trim();
                        const r = el.getBoundingClientRect();
                        if (r.width > 0 && r.height > 0 && r.y > 0 && r.y < window.innerHeight &&
                            (main === city || t === city)) {
                            best = { x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2) };
                            break;
                        }
                    }
                    return best;
                }""",
                text,
            )
            if not target:
                return False
            await page.mouse.click(target["x"], target["y"])
            await asyncio.sleep(0.8)
            return True
        except Exception as e:
            logger.warning(f"[type] 点击城市选项失败: {e}")
            return False

    async def _find_city_input_selector(self, page, is_destination: bool):
        """定位城市输入框，返回可用于 Playwright 定位的 CSS 选择器（无 id/name 时返回坐标）。"""
        try:
            return await page.evaluate(
                """(isDest) => {
                    const inputs = document.querySelectorAll('input');
                    for (const el of inputs) {
                        const r = el.getBoundingClientRect();
                        if (r.width <= 0 || r.height <= 0) continue;
                        const id = (el.id || '').toLowerCase();
                        const name = (el.name || '').toLowerCase();
                        const ph = (el.placeholder || '').toLowerCase();
                        const dest = isDest && (
                            name.includes('tocity') || name.includes('arrcity') ||
                            id.includes('arrcity') || id.includes('tostationtext') ||
                            ph.includes('到达') || ph.includes('目的'));
                        const dep = !isDest && (
                            name.includes('fromcity') || name.includes('depcity') ||
                            id.includes('depcity') || id.includes('fromstationtext') ||
                            ph.includes('出发'));
                        if (dest || dep) {
                            const rect = el.getBoundingClientRect();
                            const out = { x: Math.round(rect.x + rect.width / 2), y: Math.round(rect.y + rect.height / 2) };
                            if (el.id) out.css = '#' + el.id.replace(/[^\\w-]/g, '');
                            else if (el.name) out.css = 'input[name="' + el.name + '"]';
                            return out;
                        }
                    }
                    return null;
                }""",
                is_destination,
            )
        except Exception:
            return None

    def _extract_target_date(self, description: str) -> Optional[tuple]:
        """从元素描述中提取目标日期 (月, 日)。支持"9月20日"、"2026-09-20"、"20号"（仅日，月为 None）等写法。"""
        if not description:
            return None
        m = re.search(r"(\d{1,2})月(\d{1,2})[日号]?", description)
        if m:
            return (int(m.group(1)), int(m.group(2)))
        m = re.search(r"\d{4}[-/](\d{1,2})[-/](\d{1,2})", description)
        if m:
            return (int(m.group(1)), int(m.group(2)))
        m = re.search(r"(\d{1,2})[日号]", description) or re.fullmatch(
            r"(\d{1,2})", description.strip()
        )
        if m:
            return (None, int(m.group(1)))  # 只有"日"没有月份
        return None

    async def _verify_date_selected(self, page, element_description: str) -> tuple:
        """日期点击后回读验证：读取页面真实日期值，与描述中的目标日期比对。

        与城市选择器的 _verify_city_value 对齐——GUI-Plus 报告"点击成功"不代表
        日期真的被选中，必须回读页面真实状态（实测踩坑：视觉点击自称点中"9月20日"，
        搜索却带着默认日期出去）。

        读取来源：1) URL 中的日期参数（结果页 searchDepartureTime 等，优先出发日期）；
        2) 可见输入框中形如日期的值（搜索表单页）。
        返回 (是否匹配, 说明文本)。描述中无具体日期时返回 (True, "") 表示无法验证。
        """
        from urllib.parse import parse_qs, urlparse

        target = self._extract_target_date(element_description)
        if not target:
            return (True, "")
        t_month, t_day = target

        await asyncio.sleep(1.0)  # 等待日历组件把选中值写回输入框

        candidates = []
        # 1) URL 中的日期参数（结果页），优先出发日期相关参数，避免被返程日期干扰
        try:
            dep_vals, other_vals = [], []
            for key, values in parse_qs(urlparse(page.url).query).items():
                kl = key.lower()
                if "date" not in kl and "time" not in kl:
                    continue
                if not re.fullmatch(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}", values[0] or ""):
                    continue
                if "depart" in kl or "from" in kl:
                    dep_vals.extend(values)
                else:
                    other_vals.extend(values)
            candidates.extend(dep_vals or other_vals)
        except Exception:
            pass

        # 2) 可见输入框中形如日期的值（搜索表单页）
        try:
            vals = await page.evaluate(
                """() => {
                    const out = [];
                    for (const el of document.querySelectorAll('input')) {
                        const r = el.getBoundingClientRect();
                        if (r.width <= 0) continue;
                        const v = (el.value || '').trim();
                        if (v && /\\d{4}-\\d{1,2}-\\d{1,2}|\\d{1,2}月\\d{1,2}日/.test(v)) out.push(v);
                    }
                    return out;
                }"""
            )
            candidates.extend(vals or [])
        except Exception:
            pass

        def _parse(val) -> Optional[tuple]:
            m = re.search(r"\d{4}[-/](\d{1,2})[-/](\d{1,2})", str(val))
            if m:
                return (int(m.group(1)), int(m.group(2)))
            m = re.search(r"(\d{1,2})月(\d{1,2})[日号]?", str(val))
            if m:
                return (int(m.group(1)), int(m.group(2)))
            return None

        for val in candidates:
            got = _parse(val)
            if not got:
                continue
            g_month, g_day = got
            if (g_month, g_day) == (t_month, t_day):
                return (True, str(val))
            if t_month is None and g_day == t_day:  # 描述只有"20号"，比对日即可
                return (True, str(val))
        if candidates:
            shown = ", ".join(str(c) for c in candidates[:3])
            return (False, f"页面当前日期为 {shown}，与目标不符")
        # 读不到任何日期值（如非标准 input 组件）→ 软跳过，避免误报"未选中"
        return (True, "未读到日期值，无法验证（跳过）")

    # ---- 日期日历 DOM 直选（镜像城市选择器的三段式） ----
    # 背景：GUI-Plus 对去哪儿表单页的坐标点击系统性偏移 ~100px，日历根本打不开；
    # 实测日历是纯 DOM（td/[class*=day] 格子，innerText 即日期数字），DOM 直选绕过坐标问题。

    async def _operate_date_input(self, page, do_click: bool) -> Optional[str]:
        """定位日期输入框；do_click=True 时真实鼠标点击其中心打开日历（qunar 日历
        组件只认真实鼠标事件，DOM el.click() 打不开，实测踩坑）。返回输入框当前值，
        找不到返回 None。"""
        try:
            target = await page.evaluate(
                """() => {
                    const inputs = document.querySelectorAll('input');
                    let best = null;
                    for (const el of inputs) {
                        const r = el.getBoundingClientRect();
                        if (r.width <= 0 || r.height <= 0) continue;
                        const id = (el.id || '').toLowerCase();
                        const name = (el.name || '').toLowerCase();
                        const ph = el.placeholder || '';
                        if (id.includes('fromdate') || id.includes('from_date') || name.includes('fromdate')
                            || name.includes('from_date') || id.includes('departuredate')
                            || name.includes('departuredate') || id.includes('departdate')
                            || ph.includes('出发日期')) { best = el; break; }
                    }
                    if (!best) {
                        // 兜底：第一个值为日期格式的可见输入框
                        for (const el of inputs) {
                            const r = el.getBoundingClientRect();
                            if (r.width <= 0 || r.height <= 0) continue;
                            if (/^\\d{4}[-/.]\\d{1,2}[-/.]\\d{1,2}$/.test((el.value || '').trim())) {
                                best = el; break;
                            }
                        }
                    }
                    if (!best) return null;
                    best.scrollIntoView({ block: 'center' });
                    const r = best.getBoundingClientRect();
                    return { value: best.value || '', x: Math.round(r.x + r.width / 2), y: Math.round(r.y + r.height / 2) };
                }"""
            )
            if not target:
                return None
            if do_click:
                await page.mouse.click(target["x"], target["y"])
            return target["value"]
        except Exception as e:
            logger.debug(f"[date-dom] 定位日期输入框失败: {e}")
            return None

    async def _read_date_input_value(self, page) -> str:
        """回读日期输入框当前值（不点击）。"""
        val = await self._operate_date_input(page, do_click=False)
        return val or ""

    async def _find_calendar_panel(self, page) -> Optional[dict]:
        """找到可见的日历大面板（含 ≥28 个日期格），返回 {months: [[年,月]...], text}，无则 None。"""
        try:
            return await page.evaluate(
                """() => {
                    const panels = document.querySelectorAll('[class*="datepicker"], [class*="calendar"]');
                    for (const el of panels) {
                        const r = el.getBoundingClientRect();
                        if (r.width < 200 || r.height < 150) continue;  // 只认大面板
                        if (r.y + r.height < 0 || r.y > window.innerHeight) continue;
                        const cells = el.querySelectorAll('td, [class*="day"]');
                        if (cells.length < 28) continue;
                        const text = el.innerText || '';
                        const months = [];
                        const re = /(\\d{4})\\s*年\\s*(\\d{1,2})\\s*月/g;
                        let m;
                        while ((m = re.exec(text)) !== null) months.push([parseInt(m[1]), parseInt(m[2])]);
                        return { months: months, text: text.slice(0, 150) };
                    }
                    return null;
                }"""
            )
        except Exception:
            return None

    async def _click_calendar_next(self, page) -> bool:
        """点击日历面板的"下月"箭头。返回是否点到。

        选择器按可靠性排序：qunar 的 onclick 内嵌 '+1M' > chevron-right 图标 >
        通用 class 含 next 的小元素。（实测 qunar 箭头是 span.chevron-right，
        class 不含 next，通用选择器找不到）
        """
        try:
            return await page.evaluate(
                """() => {
                    const panels = document.querySelectorAll('[class*="datepicker"], [class*="calendar"]');
                    for (const el of panels) {
                        const r = el.getBoundingClientRect();
                        if (r.width < 200 || r.height < 150) continue;
                        if (el.querySelectorAll('td, [class*="day"]').length < 28) continue;
                        const arrows = el.querySelectorAll(
                            "[onclick*='+1M'], [class*='chevron-right'], [class*='next']"
                        );
                        for (const a of arrows) {
                            const ar = a.getBoundingClientRect();
                            if (ar.width > 0 && ar.width < 80 && ar.height > 0 && ar.height < 80) {
                                a.click(); return true;
                            }
                        }
                        return false;
                    }
                    return false;
                }"""
            )
        except Exception:
            return False

    async def _find_day_cells(self, page, t_month: Optional[int], day: int) -> list:
        """在第一个可见日历面板中找目标日的格子坐标（按优先级排序）。

        精确路径（qunar 实测）：td 的 onclick 内嵌 new Date(y, m0, d)（月 0 起始），
        直接按月日精确匹配，天然排除补位格与禁用格；
        兜底：排除禁用格（data-info/class 含 disable）后按 innerText 精确匹配。
        注意：qunar 面板追加月份列后横向溢出会被裁剪，被裁剪的格子有 rect 但
        鼠标坐标点不到 → 坐标命中后必须回读验证，失败换 _click_day_cell_by_onclick。
        """
        try:
            return await page.evaluate(
                """(args) => {
                    const { month, day } = args;
                    const panels = document.querySelectorAll('[class*="datepicker"], [class*="calendar"]');
                    for (const el of panels) {
                        const r = el.getBoundingClientRect();
                        if (r.width < 200 || r.height < 150) continue;
                        if (el.querySelectorAll('td, [class*="day"]').length < 28) continue;
                        const exact = [], textual = [];
                        for (const c of el.querySelectorAll('td, [class*="day"]')) {
                            const cr = c.getBoundingClientRect();
                            if (!(cr.width > 0 && cr.height > 0)) continue;
                            const pos = { x: Math.round(cr.x + cr.width / 2), y: Math.round(cr.y + cr.height / 2) };
                            // 精确路径：onclick 内嵌完整日期
                            const oc = c.getAttribute('onclick') || '';
                            const m = oc.match(/new\\s+Date\\(\\s*(\\d{4})\\s*,\\s*(\\d{1,2})\\s*,\\s*(\\d{1,2})/);
                            if (m) {
                                const mo = parseInt(m[2]) + 1, d = parseInt(m[3]);
                                if (d === day && (month === null || mo === month)) exact.push(pos);
                                continue;
                            }
                            // 兜底：非禁用格且文本精确等于日期数字
                            const disabled = /disable/i.test(c.getAttribute('data-info') || '') ||
                                             /disable/i.test(c.className || '');
                            if (disabled) continue;
                            if ((c.innerText || '').trim() === String(day)) textual.push(pos);
                        }
                        return exact.length ? exact : textual;
                    }
                    return [];
                }""",
                {"month": t_month, "day": day},
            )
        except Exception:
            return []

    async def _click_day_cell_by_onclick(self, page, t_month: Optional[int], t_day: int) -> bool:
        """DOM 直点路径（qunar 实测）：td 的 onclick 内嵌 new Date(y, m0, d)，
        找到命中目标月日的格子直接 el.click() 触发内联处理器。

        面板追加月份列后横向溢出被裁剪，被裁格子鼠标坐标点不到但 DOM click
        照常触发（内联 onclick 同步执行），比坐标点击可靠。
        """
        try:
            return await page.evaluate(
                """(args) => {
                    const { month, day } = args;
                    const panels = document.querySelectorAll('[class*="datepicker"], [class*="calendar"]');
                    for (const el of panels) {
                        if (el.querySelectorAll('td, [class*="day"]').length < 28) continue;
                        for (const c of el.querySelectorAll('td, [class*="day"]')) {
                            const oc = c.getAttribute('onclick') || '';
                            const m = oc.match(/new\\s+Date\\(\\s*(\\d{4})\\s*,\\s*(\\d{1,2})\\s*,\\s*(\\d{1,2})/);
                            if (!m) continue;
                            const mo = parseInt(m[2]) + 1, d = parseInt(m[3]);
                            if (d === day && (month === null || mo === month)) { c.click(); return true; }
                        }
                    }
                    return false;
                }""",
                {"month": t_month, "day": t_day},
            )
        except Exception:
            return False

    @staticmethod
    def _parse_month_day(val: Optional[str]) -> Optional[tuple]:
        """从回读值解析 (月, 日)，支持 '2026-09-20' 与 '9月20日' 两种格式。"""
        m = re.search(r"\d{4}[-/](\d{1,2})[-/](\d{1,2})", val or "")
        if m:
            return (int(m.group(1)), int(m.group(2)))
        m = re.search(r"(\d{1,2})月(\d{1,2})[日号]?", val or "")
        if m:
            return (int(m.group(1)), int(m.group(2)))
        return None

    async def _read_12306_selected_date(self, page) -> str:
        """读取 12306 日期快选条的当前选中项（返回 MM-DD，读不到返回空串）。

        这是 12306 日期是否真正生效的**唯一可靠信号**：input#train_date 的显示值
        能被 fill() 改掉而组件内部状态不变（实测），只有 li.sel 反映真实选中态。
        """
        try:
            raw = await page.evaluate(
                """() => {
                    const li = document.querySelector('#date_range li.sel');
                    return li ? (li.textContent || '').trim() : '';
                }"""
            )
        except Exception:
            return ""
        m = re.match(r"(\d{2}-\d{2})", raw or "")
        return m.group(1) if m else ""

    @staticmethod
    def _infer_12306_year(t_month: int) -> int:
        """由目标月份推断年份：目标月比当前月早半年以上即为明年的票（跨年）。

        12306 与快选条都只给 MM-DD，年份得自己补——而闸要拿"页面实际值"和任务卡
        的 YYYY-MM-DD 比，两边必须同一口径，否则会把选对的日期报成"选错了"。
        """
        today = datetime.now()
        return today.year + 1 if today.month - t_month >= 6 else today.year

    async def _type_12306_date(self, page, t_month: int, t_day: int) -> bool:
        """回退：往 #train_date 真实键盘输入 YYYY-MM-DD 并回车，仍以 li.sel 校验。

        不能改用 fill()：实测 fill 只改显示值、不同步内部状态（li.sel 仍是旧日期），
        拿显示值当成功信号会造出假 ✓。目标日已过去半年以上时按跨年处理。
        """
        year = self._infer_12306_year(t_month)
        value = f"{year:04d}-{t_month:02d}-{t_day:02d}"
        try:
            loc = page.locator("input#train_date").first
            await loc.click(timeout=3000)
            await page.wait_for_timeout(200)
            await loc.fill("")
            await loc.type(value, delay=100)
            await page.wait_for_timeout(400)
            await page.keyboard.press("Enter")
            await asyncio.sleep(0.6)
            await page.keyboard.press("Escape")
        except Exception as e:
            logger.warning(f"[date-12306] 输入日期回退失败: {e}")
            return False
        return await self._read_12306_selected_date(page) == f"{t_month:02d}-{t_day:02d}"

    async def _select_date_12306(self, page, t_month: int, t_day: int) -> Optional[str]:
        """【12306 日期】点日期快选条选中目标日，以 li.sel 回读验证。

        12306 的 input#train_date 点开不弹日历面板（现有日历 DOM 直选必然失败），
        真正的入口是它下方的快选条 #date_range（约 15 天，li 文本形如 "09-16 09-16 周三"）。
        返回**补全年份后的 YYYY-MM-DD**（页面只给 MM-DD，而闸要拿它和任务卡比），
        失败返回 None（调用方回退视觉路径）。
        """
        mmdd = f"{t_month:02d}-{t_day:02d}"
        full = f"{self._infer_12306_year(t_month):04d}-{mmdd}"
        logger.info(f"[date-12306] 主策略：日期快选条点选 {mmdd}")
        try:
            box = await page.evaluate(
                """(mmdd) => {
                    const hit = [...document.querySelectorAll('#date_range li')]
                        .find(li => (li.textContent || '').trim().startsWith(mmdd));
                    if (!hit) return null;
                    const s = hit.querySelector('span') || hit;
                    const r = s.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) return null;
                    return { x: Math.round(r.x + r.width / 2),
                             y: Math.round(r.y + r.height / 2) };
                }""",
                mmdd,
            )
            if box:
                await page.mouse.click(box["x"], box["y"])
                await asyncio.sleep(0.8)
                if await self._read_12306_selected_date(page) == mmdd:
                    return full
                logger.info(f"[date-12306] 快选条点击后 li.sel 未命中 {mmdd}")
            else:
                logger.info(f"[date-12306] 快选条中无 {mmdd}（可能超出 15 天窗口）")
            if await self._type_12306_date(page, t_month, t_day):
                return full
        except Exception as e:
            logger.warning(f"[date-12306] 日期选择异常: {e}")
        return None

    async def _select_date_from_calendar(
        self, page, t_month: Optional[int], t_day: int
    ) -> Optional[str]:
        """【DOM 直选日期】点开日期输入框的日历，直接点目标日的格子，回读输入框验证。

        结构对齐 _select_city_from_dropdown：定位输入框 → 操作日历面板（面板包含目标月）
        → 点目标格子 + 回读自愈。返回回读到的日期值（如 '2026-09-20'），失败返回 None
        （调用方回退视觉路径）。

        实测要点（qunar）：
        - 日历只认真实鼠标事件，打开输入框必须 page.mouse.click；
        - "+1M"箭头不是翻页而是向面板**追加**月份列（月份头累积），所以停止条件是
          "面板月份列表包含目标月"而非"左面板==目标月"；
        - 追加列横向溢出会被裁剪，被裁格子鼠标坐标点不到 → 优先 DOM 直点
          （td onclick 内嵌精确日期，el.click() 触发内联处理器），坐标点击只做兜底。
        """
        # 1. 真实鼠标点击日期输入框打开日历（DOM click 打不开，实测踩坑）
        if await self._operate_date_input(page, do_click=True) is None:
            logger.info("[date-dom] 未定位到日期输入框")
            return None
        await asyncio.sleep(0.8)

        # 2. 等待日历面板出现
        panel = None
        for _ in range(6):
            panel = await self._find_calendar_panel(page)
            if panel:
                break
            await asyncio.sleep(0.5)
        if not panel:
            logger.info("[date-dom] 点击输入框后未出现日历面板（非标准日历组件）")
            return None

        # 3. 点"下月"箭头直到面板包含目标月（qunar 追加列/传统翻页器均适用；
        #    月份头解析不出或无月份目标时跳过，best effort）
        if t_month:
            for _ in range(13):
                months = [m for _, m in (panel.get("months") or [])]
                if not months or t_month in months:
                    break
                if not await self._click_calendar_next(page):
                    logger.info("[date-dom] 未找到日历翻页箭头")
                    break
                await asyncio.sleep(0.7)
                panel = await self._find_calendar_panel(page)
                if not panel:
                    logger.info("[date-dom] 翻页后面板消失")
                    return None

        # 4a. DOM 直点：onclick 内嵌目标日期的格子 el.click()（不受溢出裁剪影响）
        if await self._click_day_cell_by_onclick(page, t_month, t_day):
            await asyncio.sleep(0.9)  # 等日历把选中值写回输入框
            val = await self._read_date_input_value(page)
            got = self._parse_month_day(val)
            if got and got[0] == (t_month or got[0]) and got[1] == t_day:
                logger.info(f"[date-dom] ✓ 日历DOM直选成功（onclick直点），回读: {val}")
                return val
            logger.info(f"[date-dom] onclick直点后回读 '{val}' 与目标({t_month}月{t_day}日)不符")

        # 4b. 鼠标坐标兜底（通用站点）：逐候选点击 + 回读自愈（补位格会选中相邻月）
        tried = set()
        for _ in range(4):
            cands = await self._find_day_cells(page, t_month, t_day)
            cand = next((c for c in cands if (c["x"], c["y"]) not in tried), None)
            if not cand:
                break
            tried.add((cand["x"], cand["y"]))
            try:
                await page.mouse.click(cand["x"], cand["y"])
            except Exception as e:
                logger.debug(f"[date-dom] 点击日期格失败: {e}")
                continue
            await asyncio.sleep(0.9)
            val = await self._read_date_input_value(page)
            got = self._parse_month_day(val)
            if got:
                g_month, g_day = got
                if g_day == t_day and (t_month is None or g_month == t_month):
                    logger.info(f"[date-dom] ✓ 日历DOM直选成功，回读: {val}")
                    return val
                logger.info(
                    f"[date-dom] 点击后回读 '{val}' 与目标({t_month}月{t_day}日)不符，尝试下一候选"
                )
        logger.info("[date-dom] 候选日期格均未命中目标")
        return None

    def _date_recovery_advice(self, t_month: Optional[int], t_day: int) -> str:
        """日期选择彻底失败后的恢复路径建议（默认日期搜索→价格日历翻页→extract，实测有效）。"""
        label = f"{t_month}月{t_day}日" if t_month else f"{t_day}号"
        return (
            f"日期选择失败（已尝试日历DOM直选与视觉点击两种方式），不要再反复点日历。"
            f"恢复路径：1) 直接 click 搜索按钮，按当前默认日期搜索；"
            f"2) 进入结果页后找到横向'价格日历'，点击其右侧翻页箭头直到 {label} 可见；"
            f"3) extract_content 提取 {label} 的价格，然后 terminate。"
        )

    async def _verify_city_value(self, page, is_destination: bool, city: str) -> str:
        """读取城市输入框当前值，用于回读验证。"""
        try:
            return await page.evaluate(
                """(isDest) => {
                    const inputs = document.querySelectorAll('input');
                    for (const el of inputs) {
                        const r = el.getBoundingClientRect();
                        if (r.width <= 0) continue;
                        const id = (el.id || '').toLowerCase();
                        const name = (el.name || '').toLowerCase();
                        const dest = isDest && (name.includes('tocity') || name.includes('arrcity') ||
                            id.includes('arrcity') || id.includes('tostationtext'));
                        const dep = !isDest && (name.includes('fromcity') || name.includes('depcity') ||
                            id.includes('depcity') || id.includes('fromstationtext'));
                        if (dest || dep) return el.value || '';
                    }
                    return '';
                }""",
                is_destination,
            )
        except Exception:
            return ""

    async def _select_12306_station(
        self, page, is_destination: bool, city: str
    ) -> Optional[str]:
        """12306 车站选择：输入城市 → 真实鼠标点候选项 → 校验隐藏电码非空。

        成功信号是**电码非空且文本框等于目标城市**，不是"文本框看起来对了"——
        直接回车会留下空电码（查询静默无反应），点到高亮项会选成别的站
        （实测点"北京"候选得到"北京北"/VAP）。这两种情况都只能靠校验发现，故失败重试。

        候选列表是**两个车站框共享的同一个 `div[id^="citem_"]` 列表**，它绑定在
        "最后一次被点的输入框"上：刚从出发地切到到达地时，列表里往往还是出发地的城市，
        此时按城市名找不到候选（`_click_city_option` 返回 False）。这种"找不到候选"
        **不能当作无事发生继续走**——一旦后续操作使输入框失焦，12306 的 blur 处理器会
        把当前高亮项提交成结果（实测 Blur 提交了错误的 北京北/VAP）。所以这里必须
        显式重绑：Escape 关掉旧列表 → 重新点一次输入框 → 列表按框内文本重渲染后再找。
        """
        label = "到达" if is_destination else "出发"
        input_sel = "#toStationText" if is_destination else "#fromStationText"
        for attempt in range(1, 4):
            try:
                await page.keyboard.press("Escape")
                loc = page.locator(input_sel).first
                await loc.click(timeout=3000)
                await page.wait_for_timeout(300)
                await loc.fill("")
                await loc.type(city, delay=150)
                await page.wait_for_timeout(1800)
                clicked = await self._click_city_option(page, city)
                if not clicked:
                    # 候选列表还绑在另一个车站框上 → Escape 后重新点击本框让它重绑，
                    # 列表会按框内已有的城市文本重新渲染
                    logger.info(f"[type] 12306 {label}站列表未含'{city}'，重绑候选列表")
                    await page.keyboard.press("Escape")
                    await page.wait_for_timeout(200)
                    await loc.click(timeout=3000)
                    await page.wait_for_timeout(1200)
                    clicked = await self._click_city_option(page, city)
                if clicked:
                    await page.wait_for_timeout(800)
                else:
                    # 关掉已"上膛"的高亮项，避免失焦时 blur 把它提交上去
                    await page.keyboard.press("Escape")
                    logger.warning(f"[type] 12306 {label}站未找到'{city}'候选项（第 {attempt} 次）")
                text_val, code = await self._read_12306_station(page, is_destination)
                if code and text_val.strip() == city:
                    logger.info(f"[type] 12306 {label}站已选定: {text_val}（电码 {code}）")
                    return text_val
                logger.warning(
                    f"[type] 12306 {label}站第 {attempt} 次未选定"
                    f"（文本框='{text_val}' 电码='{code}'），重试"
                )
            except Exception as e:
                logger.warning(f"[type] 12306 {label}站选择异常（第 {attempt} 次）: {e}")
        logger.warning(f"[type] 12306 {label}站 3 次均未选定，回退视觉兜底")
        return None

    async def _select_city_from_dropdown(
        self, page, is_destination: bool, city: str
    ) -> Optional[str]:
        """【已验证有效】点开城市下拉，直接点下拉里的目标城市（不清空、不输入）。

        对预填值和空值城市框都有效（qunar/同程均实测通过）。热门城市直接可选；
        若目标不在热门列表则输入过滤后再点。返回回读值（成功时含目标城市），失败返回 None。
        """
        if self._is_12306(page):
            return await self._select_12306_station(page, is_destination, city)

        sel = await self._find_city_input_selector(page, is_destination)
        if not sel:
            logger.info(f"[type] 未定位到{'到达' if is_destination else '出发'}城市输入框")
            return None

        # 1. force-click 打开下拉（force=True 绕过 placeholder 浮层遮挡）
        try:
            if sel.get("css"):
                await page.locator(sel["css"]).first.click(force=True, timeout=3000)
            else:
                await page.mouse.click(sel["x"], sel["y"])
            await asyncio.sleep(1.2)
        except Exception as e:
            logger.warning(f"[type] 打开城市下拉失败: {e}")
            return None

        # 2. 直接点下拉里的目标城市（热门城市直接可选，最可靠）
        if await self._click_city_option(page, city):
            await asyncio.sleep(0.6)
            readback = await self._verify_city_value(page, is_destination, city)
            if city in readback:
                return readback
            logger.info(f"[type] 热门城市点击后回读='{readback}'，尝试输入过滤")

        # 3. 目标不在热门列表 → 输入过滤 → 点过滤后的选项
        try:
            await page.keyboard.type(city)
            await asyncio.sleep(1.0)
        except Exception:
            pass
        if await self._click_city_option(page, city):
            await asyncio.sleep(0.6)
            readback = await self._verify_city_value(page, is_destination, city)
            if city in readback:
                return readback
        return None

    async def _type(self, context: BrowserContext, element_description: str, text: str) -> ToolResult:
        """
        统一的输入操作。内部自动处理普通文本框和下拉选择器，agent 无需感知差异。

        策略：日期→gui-plus；城市→点开下拉直接点目标城市（已验证最可靠），失败→gui-plus视觉兜底；
        其他→JS匹配→失败转gui-plus。
        """
        try:
            page = await context.get_current_page()
            await page.bring_to_front()
            await page.wait_for_load_state()
            logger.info(f"[type] 在 '{element_description}' 输入: '{text}'")
            self._last_card_actual = None  # 本操作的页面回读值，出口由分发层统一对卡校验

            is_date = any(kw in element_description for kw in [
                "日期", "出发日", "返程日", "选择日期", "日历", "date", "calendar", "出发时间", "返程时间"
            ])
            is_city = self._is_city_like(element_description)
            is_destination = any(kw in element_description for kw in ["到达", "目的地", "终点", "目标城市"])

            # === 日期：日历 DOM 直选优先，视觉兜底 ===
            if is_date:
                target = self._extract_target_date(text) or self._extract_target_date(
                    element_description
                )
                if target:
                    t_month, t_day = target
                    dom_val = None
                    if self._is_12306(page) and t_month:
                        # 12306 没有日历弹层，走它自己的日期快选条
                        dom_val = await self._select_date_12306(page, t_month, t_day)
                    if not dom_val:
                        logger.info(f"[type] 日期输入，主策略：日历DOM直选 {t_month}月{t_day}日")
                        dom_val = await self._select_date_from_calendar(
                            page, t_month, t_day
                        )
                    if dom_val:
                        self._record_finding(f"已选择 出发日期 = {dom_val}")
                        self._reset_url_counter(page.url)
                        self._last_card_actual = dom_val
                        return ToolResult(
                            output=f"[type] 已选择 '{element_description}' = '{text}' | ✓ 日历DOM选择+回读验证: {dom_val}"
                        )
                    logger.info(f"[type] 日历DOM选择失败，回退视觉模型")
                    vision_result = await self._execute_vision_action(
                        context,
                        f"在{element_description}选择日期'{text}'，先点击日期输入框打开日历，再找到对应日期点击",
                        "type",
                    )
                    # 视觉结果同样做回读验证；两种方式都失败 → 恢复路径建议
                    if (
                        vision_result
                        and vision_result.output
                        and "成功" in str(vision_result.output)
                        and not vision_result.error
                    ):
                        ok, detail = await self._verify_date_selected(page, text)
                        if ok:
                            self._record_finding(f"已通过视觉选择 出发日期（{detail}）")
                            self._reset_url_counter(page.url)
                            self._last_card_actual = detail
                            return ToolResult(
                                output=f"{str(vision_result.output).strip()}\n✓ 日期回读验证: {detail}"
                            )
                        return ToolResult(
                            output=(
                                f"{str(vision_result.output).strip()}\n"
                                f"⚠️ 日期回读验证失败: {detail}\n"
                                f"{self._date_recovery_advice(t_month, t_day)}"
                            )
                        )
                    brief = str(
                        (vision_result and (vision_result.output or vision_result.error)) or ""
                    ).strip()
                    return ToolResult(
                        output=f"{brief}\n{self._date_recovery_advice(t_month, t_day)}"
                    )
                logger.info(f"[type] 日期输入（未解析出目标日期），走视觉模型")
                return await self._execute_vision_action(
                    context, f"在{element_description}选择日期'{text}'，先点击日期输入框打开日历，再找到对应日期点击", "type"
                )

            # === 城市/目的地输入 ===
            # 主策略（已验证有效）：点开下拉 → 直接点下拉里的目标城市（不清空、不输入）
            # 对预填值和空值城市框都有效，qunar/同程实测通过
            if is_city or is_destination:
                logger.info(f"[type] 城市/目的地输入，主策略：点下拉选城市 '{text}'")
                readback = await self._select_city_from_dropdown(page, is_destination, text)
                if readback and text in readback:
                    self._record_finding(f"已选择 {element_description} = {text}")
                    self._reset_url_counter(page.url)
                    self._last_card_actual = readback
                    return ToolResult(
                        output=f"[type] 已选择 '{element_description}' = '{text}' | ✓ 点下拉验证: '{readback}'"
                    )

                # 检测是否触发模糊搜索跳转（qunar 按 Enter 选中"所有地点"）→ 返回搜索页
                if "fuzzy_list" in page.url:
                    logger.warning(f"[type] 触发模糊搜索跳转（URL={page.url[:80]}），返回搜索页")
                    try:
                        await page.go_back()
                        await asyncio.sleep(1.0)
                    except Exception:
                        pass

                # 主策略失败 → 回退 GUI-Plus 视觉点击下拉候选
                # （OTA 城市选择器常为自定义浮层，ArrowDown/Enter 键盘导航无效，视觉可直接"看"到候选项坐标）
                logger.info(f"[type] 键盘导航失败，回退 GUI-Plus 视觉点击下拉候选: '{text}'")
                vision_result = await self._execute_vision_action(
                    context,
                    f"输入框已输入'{text}'，页面上应弹出候选下拉列表。"
                    f"请点击候选列表中显示'{text}'的选项；若弹出的是全屏城市选择面板，则在面板中找到'{text}'并点击。"
                    f"如果下拉/面板不可见，先点击输入框重新打开再选择。",
                    "click",
                )
                if vision_result and not vision_result.error:
                    # 视觉点击后回读验证
                    await asyncio.sleep(0.6)
                    vision_readback = await self._readback_active_input(page)
                    if vision_readback and text in vision_readback:
                        self._record_finding(f"已通过视觉选择 {element_description} = {text}")
                        self._reset_url_counter(page.url)
                        self._last_card_actual = vision_readback
                        return ToolResult(
                            output=f"[type] 在 '{element_description}' 输入 '{text}' | ✓ 视觉选择成功: '{vision_readback}'"
                        )
                    # 视觉点击已执行但回读未确认（可能已生效但焦点/回读不准），返回结果供 agent 用 extract_content 复核
                    return ToolResult(
                        output=f"[type] 已在 '{element_description}' 输入 '{text}'，GUI-Plus 视觉点击完成（回读='{vision_readback}'）。"
                               f"建议 extract_content 确认当前表单状态。"
                    )
                logger.warning(
                    f"[type] GUI-Plus 视觉选择下拉失败: {vision_result.error if vision_result else '无结果'}"
                )

                # 全部尝试失败，返回明确提示（不记录为成功）
                return ToolResult(
                    output=f"[type] 已在 '{element_description}' 输入 '{text}' 并用键盘导航+视觉选择下拉，但回读值为'{readback}'而非'{text}'。"
                           f"⚠️ 当前网站的下拉选择器可能不是标准ARIA组件，请用以下方式之一补救：1) extract_content 查看当前表单状态 2) click 搜索按钮直接尝试搜索"
                )

            # === 普通文本输入：JS匹配 → 失败转gui-plus ===
            from app.llm import MULTIMODAL_MODELS
            if self.llm.model not in MULTIMODAL_MODELS:
                logger.info(f"[type] 模型 {self.llm.model} 不支持图片，使用gui-plus")
                return await self._execute_vision_action(
                    context, f"在{element_description}输入'{text}'", "type"
                )

            # JS收集可见输入框
            inputs = await page.evaluate("""
                () => {
                    const inputs = document.querySelectorAll('input[type="text"], input[type="search"], input:not([type]), textarea, [contenteditable="true"], [role="textbox"], [role="combobox"]');
                    const results = [];
                    for (const el of inputs) {
                        const rect = el.getBoundingClientRect();
                        if (rect.width <= 0 || rect.height <= 0) continue;
                        if (rect.y < 0 || rect.y > window.innerHeight) continue;
                        const placeholder = el.getAttribute('placeholder') || '';
                        const ariaLabel = el.getAttribute('aria-label') || '';
                        const name = el.getAttribute('name') || '';
                        const value = el.value || '';
                        let labelText = '';
                        if (el.id) {
                            const label = document.querySelector(`label[for="${el.id}"]`);
                            if (label) labelText = label.textContent?.trim() || '';
                        }
                        const parent = el.closest('div, label, li');
                        const parentText = parent ? parent.textContent?.trim().substring(0, 30) : '';
                        results.push({placeholder, ariaLabel, name, value, labelText, parentText,
                            rect: { x: rect.x, y: rect.y, width: rect.width, height: rect.height }});
                    }
                    return results;
                }
            """)

            if inputs and len(inputs) > 0:
                inputs_text = "\n".join([
                    f"[{i}] placeholder='{inp['placeholder']}' label='{inp['labelText']}' aria='{inp['ariaLabel']}' value='{inp['value'][:20]}' parent='{inp['parentText'][:20]}'"
                    for i, inp in enumerate(inputs)
                ])

                prompt = f"""找到最匹配的输入框。
用户想在这里输入: {element_description}
输入框列表:
{inputs_text}
返回最匹配的输入框索引（只返回数字，如: 0）。如果没有匹配项，返回 -1。"""

                try:
                    response = await asyncio.wait_for(
                        self.llm.ask(
                            messages=[{"role": "user", "content": prompt}],
                            system_msgs=[{"role": "system", "content": load_prompts("browser_use")["element_matcher_system"]}]
                        ),
                        timeout=10
                    )
                except (asyncio.TimeoutError, Exception):
                    logger.warning(f"[type] LLM匹配失败，转gui-plus")
                    return await self._execute_vision_action(
                        context, f"在{element_description}输入'{text}'", "type"
                    )

                match = re.search(r'-?\d+', response)
                if match:
                    idx = int(match.group())
                    if 0 <= idx < len(inputs):
                        if self._last_typed_index == idx and self._last_typed_desc != element_description:
                            self._last_typed_index = None
                            self._last_typed_desc = ""
                            return await self._execute_vision_action(
                                context, f"在{element_description}输入'{text}'，注意不要选到之前用过的输入框", "type"
                            )
                        target = inputs[idx]
                        click_x = target['rect']['x'] + target['rect']['width'] / 2
                        click_y = target['rect']['y'] + target['rect']['height'] / 2
                        logger.info(f"[type] JS匹配: [{idx}] at ({click_x:.0f}, {click_y:.0f})")
                        await page.mouse.click(click_x, click_y)
                        await asyncio.sleep(0.3)
                        await page.keyboard.press("Control+a")
                        await asyncio.sleep(0.1)
                        await page.keyboard.type(text)
                        await asyncio.sleep(0.3)
                        readback = await self._readback_active_input(page)
                        verify_msg = ""
                        if readback and text in readback:
                            verify_msg = f" | ✓ 已验证: '{readback}'"
                            self._record_finding(f"已成功输入 {element_description} = {text}")
                            self._reset_url_counter(page.url)
                            self._last_card_actual = readback
                        self._last_typed_index = idx
                        self._last_typed_desc = element_description
                        return ToolResult(
                            output=f"[type] 在 '{target['placeholder'] or target['labelText'] or element_description}' 输入: {text}{verify_msg}"
                        )

            # 所有策略失败 → gui-plus兜底
            logger.info(f"[type] 所有策略失败，gui-plus兜底")
            return await self._execute_vision_action(
                context, f"在{element_description}输入'{text}'", "type"
            )

        except Exception as e:
            logger.error(f"[type] 失败: {e}")
            return await self._execute_vision_action(
                context, f"在{element_description}输入'{text}'", "type"
            )

    async def get_current_state(
        self, context: Optional[BrowserContext] = None, lightweight: bool = True
    ) -> ToolResult:
        """
        获取当前浏览器状态作为 ToolResult。
        如果未提供 context，则使用 self.context。

        Args:
            context: 浏览器上下文
            lightweight: 轻量模式（默认开启）— 只取 URL/title/元素数，
                         不截全页截图、不写磁盘，节省每步 3-5 秒。
                         需要截图时（vision 操作）由对应方法自行按需拍摄。
        """
        try:
            # 使用提供的 context 或回退到 self.context
            ctx = context or self.context
            if not ctx:
                return ToolResult(error="Browser context not initialized")

            state = await ctx.get_state()

            # 如果不存在，创建 viewport_info 字典
            viewport_height = 0
            if hasattr(state, "viewport_info") and state.viewport_info:
                viewport_height = state.viewport_info.height
            elif hasattr(ctx, "config") and hasattr(ctx.config, "browser_window_size"):
                viewport_height = ctx.config.browser_window_size.get("height", 0)

            # 获取可交互元素信息（用于基础操作，复杂元素如日期选择器走视觉模型）
            interactive_elements_str = (
                state.element_tree.clickable_elements_to_string()
                if state.element_tree
                else ""
            )
            element_count = interactive_elements_str.count("[") if interactive_elements_str else 0

            # 调试信息
            logger.info(f"[browser] URL: {state.url}")
            if element_count == 0:
                logger.warning("[browser] No elements found - page may be empty")
                # 自动加入黑名单，防止后续再次访问
                from urllib.parse import urlparse
                domain = urlparse(state.url).netloc
                if domain:
                    self._blocked_sites.add(domain)
                    logger.warning(f"[browser] 已将 {domain} 加入反爬黑名单")

            screenshot = None
            if not lightweight:
                # 完整模式：才截全页截图并保存 HTML 调试文件
                page = await ctx.get_current_page()
                await page.bring_to_front()
                await page.wait_for_load_state()

                screenshot_bytes = await page.screenshot(
                    full_page=True, animations="disabled", type="jpeg", quality=80
                )
                screenshot = base64.b64encode(screenshot_bytes).decode("utf-8")

                # 保存 HTML 用于调试
                try:
                    html_content = await page.content()
                    debug_dir = Path("debug_html")
                    debug_dir.mkdir(exist_ok=True)
                    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                    url_safe = state.url.replace("https://", "").replace("http://", "")
                    url_safe = re.sub(r'[?#&=:/<>"|*\\]', '_', url_safe)[:50]
                    filename = f"{timestamp}_{url_safe}.html"
                    filepath = debug_dir / filename
                    with open(filepath, "w", encoding="utf-8") as f:
                        f.write(html_content)
                    logger.info(f"💾 已保存网页 HTML 到: {filepath}")
                except Exception as e:
                    logger.warning(f"⚠️ 保存 HTML 调试文件失败: {e}")

            # 构建包含所有必需字段的状态信息
            state_info = {
                "url": state.url,
                "title": state.title,
                "tabs": [tab.model_dump() for tab in state.tabs],
                "help": "[0], [1], [2], etc., represent clickable indices corresponding to the elements listed. Clicking on these indices will navigate to or interact with the respective content behind them.",
                "interactive_elements": interactive_elements_str,
                "scroll_info": {
                    "pixels_above": getattr(state, "pixels_above", 0),
                    "pixels_below": getattr(state, "pixels_below", 0),
                    "total_height": getattr(state, "pixels_above", 0)
                    + getattr(state, "pixels_below", 0)
                    + viewport_height,
                },
                "viewport_height": viewport_height,
            }

            return ToolResult(
                output=json.dumps(state_info, indent=4, ensure_ascii=False),
                base64_image=screenshot,
            )
        except Exception as e:
            return ToolResult(error=f"Failed to get browser state: {str(e)}")

    async def cleanup(self):
        """清理浏览器资源。"""
        async with self.lock:
            if self.context is not None:
                await self.context.close()
                self.context = None
                self.dom_service = None
            if self.browser is not None:
                await self.browser.close()
                self.browser = None

    def __del__(self):
        """确保在对象销毁时进行清理。"""
        if self.browser is not None or self.context is not None:
            try:
                asyncio.run(self.cleanup())
            except RuntimeError:
                loop = asyncio.new_event_loop()
                loop.run_until_complete(self.cleanup())
                loop.close()

    @classmethod
    def create_with_context(cls, context: Context) -> "BrowserUseTool[Context]":
        """创建具有特定上下文的 BrowserUseTool 的工厂方法。"""
        tool = cls()
        tool.tool_context = context
        return tool
