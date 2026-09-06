from app.tool.base import BaseTool


_TERMINATE_DESCRIPTION = """当请求已满足或助手无法继续执行任务时终止交互。
完成所有任务后调用此工具结束工作。

⚠️ result 参数必须填写【给用户的完整最终答案】（不是内部工作笔记）：
- 直接回答用户问题，突出用户关心的信息（如目标日期的最低价）
- 必须包含具体数据（价格、日期），禁止空泛表述
- 语气面向用户，禁止出现"根据规则""现在整理并返回""调用工具"等内部措辞
- 示例：9月20日（周日）北京→杭州最低价 ¥350（来源：去哪儿网价格日历）。前后几日参考：09-21 ¥360、09-22 ¥370。"""


class Terminate(BaseTool):
    name: str = "terminate"
    description: str = _TERMINATE_DESCRIPTION
    parameters: dict = {
        "type": "object",
        "properties": {
            "status": {
                "type": "string",
                "description": "交互的完成状态。",
                "enum": ["success", "failure"],
            },
            "result": {
                "type": "string",
                "description": "给用户的完整最终答案（用户视角，含具体数据）。",
            },
        },
        "required": ["status"],
    }

    async def execute(self, status: str, result: str = "") -> str:
        """完成当前执行，返回给用户的最终答案"""
        if result:
            return result
        return f"The interaction has been completed with status: {status}"
