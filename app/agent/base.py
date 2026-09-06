import json
import re
from abc import ABC, abstractmethod
from contextlib import asynccontextmanager
from typing import List, Optional

from pydantic import BaseModel, Field, model_validator

from app.llm import LLM
from app.logger import logger
from app.prompt.loader import load_prompts
from app.sandbox.client import SANDBOX_CLIENT
from app.schema import ROLE_TYPE, AgentState, Memory, Message


class BaseAgent(BaseModel, ABC):
    """用于管理 agent 状态和执行的抽象基类。

    提供状态转换、内存管理和基于步骤的执行循环的基础功能。
    子类必须实现 `step` 方法。
    """

    # 核心属性
    name: str = Field(..., description="agent 的唯一名称")
    description: Optional[str] = Field(None, description="可选的 agent 描述")

    # 提示词
    system_prompt: Optional[str] = Field(
        None, description="系统级指令提示词"
    )
    next_step_prompt: Optional[str] = Field(
        None, description="用于确定下一步行动的提示词"
    )

    # 依赖项
    llm: LLM = Field(default_factory=LLM, description="语言模型实例")
    memory: Memory = Field(default_factory=Memory, description="agent 的内存存储")
    state: AgentState = Field(
        default=AgentState.IDLE, description="当前 agent 状态"
    )

    # 执行控制
    max_steps: int = Field(default=10, description="终止前的最大步数")
    current_step: int = Field(default=0, description="执行中的当前步数")

    duplicate_threshold: int = 2

    class Config:
        arbitrary_types_allowed = True
        extra = "allow"  # 允许额外字段，以便在子类中灵活使用

    @model_validator(mode="after")
    def initialize_agent(self) -> "BaseAgent":
        """如果未提供，则使用默认设置初始化 agent。"""
        if self.llm is None or not isinstance(self.llm, LLM):
            self.llm = LLM(config_name=self.name.lower())
        if not isinstance(self.memory, Memory):
            self.memory = Memory()
        return self

    @asynccontextmanager
    async def state_context(self, new_state: AgentState):
        """用于安全 agent 状态转换的上下文管理器。

        Args:
            new_state: 在上下文中要转换到的状态。

        Yields:
            None: 允许在新状态下执行。

        Raises:
            ValueError: 如果 new_state 无效。
        """
        if not isinstance(new_state, AgentState):
            raise ValueError(f"Invalid state: {new_state}")

        previous_state = self.state
        self.state = new_state
        try:
            yield
        except Exception as e:
            self.state = AgentState.ERROR  # 失败时转换到 ERROR 状态
            raise e
        finally:
            self.state = previous_state  # 恢复到之前的状态

    def update_memory(
        self,
        role: ROLE_TYPE,  # type: ignore
        content: str,
        base64_image: Optional[str] = None,
        **kwargs,
    ) -> None:
        """向 agent 的内存添加一条消息。

        Args:
            role: 消息发送者的角色（user, system, assistant, tool）。
            content: 消息内容。
            base64_image: 可选的 base64 编码图像。
            **kwargs: 额外参数（例如，工具消息的 tool_call_id）。

        Raises:
            ValueError: 如果角色不受支持。
        """
        message_map = {
            "user": Message.user_message,
            "system": Message.system_message,
            "assistant": Message.assistant_message,
            "tool": lambda content, **kw: Message.tool_message(content, **kw),
        }

        if role not in message_map:
            raise ValueError(f"Unsupported message role: {role}")

        # 根据角色创建带有适当参数的消息
        kwargs = {"base64_image": base64_image, **(kwargs if role == "tool" else {})}
        self.memory.add_message(message_map[role](content, **kwargs))

    async def run(self, request: Optional[str] = None) -> str:
        """异步执行 agent 的主循环。

        Args:
            request: 可选的初始用户请求。

        Returns:
            总结执行结果的字符串。

        Raises:
            RuntimeError: 如果 agent 在开始时不在 IDLE 状态。
        """
        if self.state != AgentState.IDLE:
            raise RuntimeError(f"Cannot run agent from state: {self.state}")

        if request:
            self.update_memory("user", request)

        results: List[str] = []
        async with self.state_context(AgentState.RUNNING):
            while (
                self.current_step < self.max_steps and self.state != AgentState.FINISHED
            ):
                self.current_step += 1
                logger.info(f"Executing step {self.current_step}/{self.max_steps}")
                step_result = await self.step()

                # 检查是否卡住
                if self.is_stuck():
                    self.handle_stuck_state()

                results.append(f"Step {self.current_step}: {step_result}")

            if self.current_step >= self.max_steps:
                self.current_step = 0
                self.state = AgentState.IDLE
                results.append(f"Terminated: Reached max steps ({self.max_steps})")
                # 兜底：达到最大步数时，让 LLM 总结已收集到的信息，避免无声结束
                try:
                    summary = await self._generate_fallback_summary()
                    if summary:
                        results.append(f"Final Summary: {summary}")
                except Exception as e:
                    logger.warning(f"Failed to generate fallback summary: {e}")
        await SANDBOX_CLIENT.cleanup()

        # 优先返回最后一条有实质内容的 assistant 总结，而不是所有步骤的拼接
        final_answer = self._extract_final_answer()
        if final_answer:
            return final_answer
        return "\n".join(results) if results else "No steps executed"

    def _extract_final_answer(self) -> str:
        """从 memory 中提取最终答案：简洁的助理总结 + 格式化的价格发现。"""
        # 0. 优先取 terminate 调用显式携带的最终答案（用户视角、由 LLM 撰写，
        #    避免兜底抓"最后一条思考消息"时泄露"根据规则/现在整理"等内部措辞）
        for msg in reversed(self.memory.messages):
            if msg.role == "assistant" and msg.tool_calls:
                for tc in msg.tool_calls:
                    if tc.function and tc.function.name == "terminate":
                        try:
                            args = json.loads(tc.function.arguments or "{}")
                        except json.JSONDecodeError:
                            args = {}
                        answer = (args.get("result") or "").strip()
                        if answer:
                            return answer
                        break  # 最近一次 terminate 没带答案 → 走兜底

        # 1. 找最后一条有实质内容的 assistant 消息作为总结
        last_assistant = ""
        for msg in reversed(self.memory.messages):
            if msg.role == "assistant" and msg.content and len(msg.content.strip()) > 20:
                last_assistant = msg.content.strip()
                break

        # 2. 从工具结果中提取结构化的价格发现（只取简洁的价格行，不取原始文本）
        date_price_lines = []  # "09-20 周日：¥350" 这类带日期的，优先
        isolated_prices = []   # 孤立 "¥350"（无日期组合时才兜底用，避免末尾突兀）
        seen = set()
        for msg in reversed(self.memory.messages):
            if msg.role == "tool" and msg.content:
                for match in re.findall(r'(?:发现价格\s+)?(?:\d{2}[-/月]\d{2}日?[^\n]{0,30}?¥\s*\d[\d,]*)', msg.content):
                    clean = match.strip()
                    if clean not in seen and len(clean) > 3:
                        seen.add(clean)
                        date_price_lines.append(clean)
                for match in re.findall(r'¥\s*\d[\d,]*', msg.content):
                    if match not in seen:
                        seen.add(match)
                        isolated_prices.append(match)
            if len(date_price_lines) >= 10:
                break
        price_lines = date_price_lines[:8] or isolated_prices[:3]

        # 3. 组装：简洁总结 + 价格列表
        if price_lines:
            data_section = "\n".join(f"  {p}" for p in price_lines[:8])
        else:
            data_section = ""

        if last_assistant and data_section:
            return f"{last_assistant}\n\n查询结果：\n{data_section}"
        elif data_section:
            return f"查询结果：\n{data_section}"
        elif last_assistant:
            return last_assistant

        logger.info(f"_extract_final_answer: assistant_len={len(last_assistant)}, prices={len(price_lines)}")
        return "任务已结束，但未收集到有效数据。"

    async def _generate_fallback_summary(self) -> str:
        """达到最大步数时，基于已收集的信息生成最终总结返回给用户。"""
        if not self.memory.messages:
            return ""

        # 提取所有 tool 返回的有效内容（价格、航班等信息都在这里）
        collected = []
        for msg in self.memory.messages:
            if msg.role == "tool" and msg.content and len(msg.content) > 50:
                collected.append(msg.content[:2000])

        if not collected:
            return "已达到最大执行步数，未收集到有效信息。"

        user_request = ""
        for msg in self.memory.messages:
            if msg.role == "user" and msg.content:
                user_request = msg.content
                break

        # fallback 总结提示词（集中管理于 Prompt/agent_base.yaml）；用 replace 避免注入内容含 {} 时 format 崩溃
        collected_data = chr(10).join(collected[-6:])
        _summary_tpl = load_prompts("agent_base")["summary_prompt"]
        summary_prompt = (
            _summary_tpl.replace("{user_request}", user_request)
            .replace("{collected_data}", collected_data)
        )

        logger.info("Generating fallback summary from collected data...")
        summary = await self.llm.ask(
            messages=[{"role": "user", "content": summary_prompt}],
            system_msgs=[{"role": "system", "content": load_prompts("agent_base")["organizer_system"]}]
        )
        return summary

    @abstractmethod
    async def step(self) -> str:
        """执行 agent 工作流中的单个步骤。

        必须由子类实现以定义特定行为。
        """

    def handle_stuck_state(self):
        """通过添加提示来改变策略，处理卡住状态"""
        stuck_prompt = load_prompts("agent_base")["stuck_prompt"]
        self.next_step_prompt = f"{stuck_prompt}\n{self.next_step_prompt}"
        logger.warning(f"Agent detected stuck state. Added prompt: {stuck_prompt}")

    def is_stuck(self) -> bool:
        """通过检测重复内容来检查 agent 是否卡在循环中"""
        if len(self.memory.messages) < 2:
            return False

        last_message = self.memory.messages[-1]
        if not last_message.content:
            return False

        # 统计相同内容的出现次数
        duplicate_count = sum(
            1
            for msg in reversed(self.memory.messages[:-1])
            if msg.role == "assistant" and msg.content == last_message.content
        )

        return duplicate_count >= self.duplicate_threshold

    @property
    def messages(self) -> List[Message]:
        """从 agent 的内存中检索消息列表。"""
        return self.memory.messages

    @messages.setter
    def messages(self, value: List[Message]):
        """设置 agent 内存中的消息列表。"""
        self.memory.messages = value
