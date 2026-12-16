"""多步驾驶（vision_task，快照版 gui-plus-2026-02-26）的单元测试（无网络、无浏览器、无 LLM）。

vision_task 走官方电脑端 computer_use 协议：模型每步回一段 "Action: …" 加一个
<tool_call>{"name": "computer_use", "arguments": {"action": …}}</tool_call>，坐标归一化到 0–1000。
下面用到的坐标和回复都是 2026-12-16 真实调用得到的。

末尾的 TestDriverLoop 用假页面 + 假客户端把整条驾驶循环离线跑一遍（消息窗口、坐标落点、收尾校验、
重复动作保护），不花 token。
"""

import asyncio
import json
import struct
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from app.tool.browser import vision
from app.tool.browser._common import (
    _normalize_key_combo,
    _snapshot_frame_size,
    _snapshot_to_page_coords,
)
from app.tool.browser_use_tool import BrowserUseTool


VIEWPORT = (1280, 1100)  # 项目的视口截图尺寸 (width, height)
# 去哪儿首页"机票"卡片在 1280×1100 截图里的范围 (x0, x1, y0, y1)
FLIGHT_CARD = (556, 676, 667, 819)
FORM_URL = "https://www.ly.com/flights/home"
GOAL_CITY = "把出发城市输入框改成北京"


def _inside(point, box):
    x, y = point
    x0, x1, y0, y1 = box
    return x0 <= x <= x1 and y0 <= y <= y1


def _reply(action_text, arguments):
    """按官方格式拼一条模型回复。"""
    call = json.dumps(
        {"name": "computer_use", "arguments": arguments}, ensure_ascii=False
    )
    return f"Action: {action_text}\n<tool_call>\n{call}\n</tool_call>"


# 真实回复：快照版在去哪儿首页截图上点"机票"卡片（卡片中心约 (616, 743)）
CLICK_REPLY = _reply(
    'Click on the "机票" (flight tickets) icon card.',
    {"action": "left_click", "coordinate": [478, 675]},
)
# 真实回复序列：在合成表单上把预填"上海"的出发城市输入框改成"北京"
CLICK_FORM = _reply("点击出发城市输入框", {"action": "left_click", "coordinate": [410, 310]})
KEY_CTRL_A = _reply("全选输入框内容", {"action": "key", "keys": ["ctrl", "a"]})
TYPE_BJ = _reply("输入北京", {"action": "type", "text": "北京"})
DONE = _reply("已把出发城市改成北京", {"action": "terminate", "status": "success"})
SHIFT = _reply("按一下 shift", {"action": "key", "keys": ["shift"]})


def _images_in(messages):
    return sum(
        1
        for m in messages
        if isinstance(m["content"], list)
        for c in m["content"]
        if c["type"] == "image_url"
    )


def _texts_in(messages):
    return "".join(
        c["text"]
        for m in messages
        if isinstance(m["content"], list)
        for c in m["content"]
        if c["type"] == "text"
    )


class TestSnapshotCoords(unittest.TestCase):
    def test_logged_click_lands_on_flight_card(self):
        """模型坐标 [478, 675] 换算后落在"机票"卡片里；当成页面像素直接点则会点空。"""
        mapped = _snapshot_to_page_coords(478, 675, *VIEWPORT)
        self.assertEqual(mapped, (611, 745))
        self.assertTrue(_inside(mapped, FLIGHT_CARD))
        self.assertFalse(_inside((478, 675), FLIGHT_CARD))

    def test_large_screenshot_is_normalized_too(self):
        """3008×1758 的截图上模型给 [680, 651]，按钮真实中心是 (2050, 1145)。"""
        self.assertEqual(_snapshot_to_page_coords(680, 651, 3008, 1758), (2045, 1145))

    def test_values_over_1000_pass_through(self):
        """文档示例里出现过大于 1000 的坐标，当作已经是页面像素。"""
        self.assertEqual(_snapshot_to_page_coords(2530, 314, *VIEWPORT), (2530, 314))
        self.assertEqual(_snapshot_to_page_coords(478, 1200, *VIEWPORT), (478, 1200))

    def test_frame_size_is_padded_to_multiples_of_16(self):
        self.assertEqual(_snapshot_frame_size(1280, 1100), (1280, 1104))
        self.assertEqual(_snapshot_frame_size(3008, 1758), (3008, 1760))


class TestKeyCombo(unittest.TestCase):
    def test_ctrl_shortcuts_become_cmd_on_mac(self):
        """模型清空输入框时给的是 ['ctrl', 'a']；macOS 上全选是 Cmd+A，且 Playwright 不认 'ctrl'。"""
        with patch("sys.platform", "darwin"):
            self.assertEqual(_normalize_key_combo(["ctrl", "a"]), "Meta+a")
            self.assertEqual(_normalize_key_combo("cmd+c"), "Meta+c")
            self.assertEqual(
                _normalize_key_combo(["Control", "Shift", "T"]), "Meta+Shift+t"
            )
        with patch("sys.platform", "linux"):
            self.assertEqual(_normalize_key_combo(["ctrl", "a"]), "Control+a")

    def test_common_key_names(self):
        self.assertEqual(_normalize_key_combo("Return"), "Enter")
        self.assertEqual(_normalize_key_combo(["esc"]), "Escape")
        self.assertEqual(_normalize_key_combo(["ArrowDown"]), "ArrowDown")
        self.assertEqual(_normalize_key_combo(["page down"]), "PageDown")
        self.assertEqual(_normalize_key_combo(["f5"]), "F5")
        self.assertEqual(_normalize_key_combo([]), "")
        self.assertEqual(_normalize_key_combo(None), "")


class TestDriverStep(unittest.TestCase):
    STEP = staticmethod(vision._driver_step)

    def test_click_coordinates_are_mapped_to_page_pixels(self):
        self.assertEqual(
            self.STEP(CLICK_REPLY, VIEWPORT), ("CLICK", {"x": 611, "y": 745})
        )

    def test_type_key_scroll_wait(self):
        with patch("sys.platform", "darwin"):
            self.assertEqual(self.STEP(TYPE_BJ, VIEWPORT), ("TYPE", {"text": "北京"}))
            self.assertEqual(
                self.STEP(KEY_CTRL_A, VIEWPORT), ("KEY_PRESS", {"key": "Meta+a"})
            )
        self.assertEqual(
            self.STEP(_reply("往下滚", {"action": "scroll", "pixels": -3}), VIEWPORT),
            ("SCROLL", {"axis": "y", "amount": -3.0}),
        )
        self.assertEqual(
            self.STEP(_reply("往右滚", {"action": "hscroll", "pixels": 2}), VIEWPORT),
            ("SCROLL", {"axis": "x", "amount": 2.0}),
        )
        self.assertEqual(
            self.STEP(_reply("等一下", {"action": "wait", "time": 2}), VIEWPORT),
            ("WAIT", {"time": 2.0}),
        )

    def test_terminate_answer_interact(self):
        self.assertEqual(
            self.STEP(DONE, VIEWPORT), ("FINISH", {"reason": "已把出发城市改成北京"})
        )
        self.assertEqual(
            self.STEP(
                _reply("找不到入口", {"action": "terminate", "status": "failure"}), VIEWPORT
            ),
            ("FAIL", {"reason": "找不到入口"}),
        )
        self.assertEqual(
            self.STEP(
                _reply("回答", {"action": "answer", "text": "最低价 380 元"}), VIEWPORT
            ),
            ("FINISH", {"reason": "最低价 380 元"}),
        )
        self.assertEqual(
            self.STEP(_reply("要登录", {"action": "interact", "text": "请先登录"}), VIEWPORT),
            ("FAIL", {"reason": "需要用户介入: 请先登录"}),
        )

    def test_other_click_variants_and_unknown(self):
        self.assertEqual(
            self.STEP(
                _reply("双击", {"action": "double_click", "coordinate": [500, 500]}),
                VIEWPORT,
            )[0],
            "DOUBLE_CLICK",
        )
        self.assertEqual(
            self.STEP(
                _reply("三击", {"action": "triple_click", "coordinate": [500, 500]}),
                VIEWPORT,
            )[0],
            "DOUBLE_CLICK",
        )
        self.assertEqual(
            self.STEP(
                _reply(
                    "拖动",
                    {
                        "action": "left_click_drag",
                        "coordinate": [100, 100],
                        "coordinate2": [300, 200],
                    },
                ),
                VIEWPORT,
            ),
            ("DRAG", {"x": 128, "y": 110, "x2": 384, "y2": 220}),
        )
        self.assertEqual(
            self.STEP(_reply("???", {"action": "teleport"}), VIEWPORT),
            ("UNKNOWN", {"action": "teleport"}),
        )
        self.assertEqual(
            self.STEP(_reply("点了但没给坐标", {"action": "left_click"}), VIEWPORT),
            ("CLICK", {}),
        )

    def test_reply_without_tool_call_is_rejected(self):
        self.assertIsNone(self.STEP("Action: 点击机票", VIEWPORT))
        self.assertIsNone(self.STEP("", VIEWPORT))
        # 闭合标签没写：也能取到
        unclosed = '<tool_call>\n{"name": "computer_use", "arguments": {"action": "wait", "time": 1}}'
        self.assertEqual(self.STEP(unclosed, VIEWPORT), ("WAIT", {"time": 1.0}))


class TestDriverMessages(unittest.TestCase):
    ROUNDS = [
        {
            "output": f"Action: 第{n}步\n<tool_call>\n{{}}\n</tool_call>",
            "image_url": f"data:image/png;base64,img{n}",
        }
        for n in range(1, 7)
    ]
    INSTRUCTION = (
        "Please generate the next move according to the UI screenshot, "
        "instruction and previous actions."
    )

    def test_first_round_is_instruction_plus_screenshot(self):
        messages = vision._driver_messages("SYS", "填表单", [], "", "data:now", 4)
        self.assertEqual([m["role"] for m in messages], ["system", "user"])
        self.assertEqual(
            _texts_in(messages[1:]),
            f"{self.INSTRUCTION}\n\nInstruction: 填表单\n\nPrevious actions:\nNone",
        )
        self.assertEqual(_images_in(messages), 1)

    def test_only_last_rounds_keep_their_screenshots(self):
        """6 轮历史、窗口 4：请求里只带 4 张旧截图 + 当前 1 张；更早的 2 轮只剩一句动作文字。"""
        messages = vision._driver_messages(
            "SYS", "填表单", self.ROUNDS, "已点击", "data:now", 4
        )
        self.assertEqual(
            [m["role"] for m in messages],
            ["system"] + ["user", "assistant"] * 4 + ["user"],
        )
        self.assertEqual(_images_in(messages), 5)
        first_user = _texts_in(messages[1:2])
        self.assertIn("Step 1: 第1步", first_user)
        self.assertIn("Step 2: 第2步", first_user)
        self.assertNotIn("Step 3:", first_user)
        self.assertEqual(messages[-1]["content"][0]["text"], "<tool_response>\n")
        self.assertTrue(_texts_in(messages[-1:]).endswith("已点击\n</tool_response>"))

    def test_window_can_cover_everything(self):
        messages = vision._driver_messages(
            "SYS", "填表单", self.ROUNDS[:3], "x", "data:now", 4
        )
        self.assertEqual(_images_in(messages), 4)
        self.assertIn("Previous actions:\nNone", _texts_in(messages[1:2]))


class TestGoalCities(unittest.TestCase):
    def test_labelled_cities(self):
        self.assertEqual(
            vision._goal_cities("填写机票搜索表单：出发城市北京，到达城市上海，出发日期12月25日，然后点击搜索"),
            ("北京", "上海"),
        )

    def test_fillers_between_label_and_city(self):
        """收尾校验以前会把"出发城市输入框改成北京"里的"输入框"当成城市。"""
        self.assertEqual(vision._goal_cities(GOAL_CITY), ("北京", None))
        self.assertEqual(
            vision._goal_cities("出发地改为哈尔滨，目的地选择框填入石家庄"),
            ("哈尔滨", "石家庄"),
        )

    def test_date_before_city_and_no_punctuation(self):
        self.assertEqual(vision._goal_cities("出发日期12月25日，出发城市北京到达城市上海"), ("北京", "上海"))

    def test_no_cities(self):
        self.assertEqual(vision._goal_cities("点击搜索按钮"), (None, None))
        self.assertEqual(vision._goal_cities(""), (None, None))


class FakeKeyboard:
    def __init__(self, page):
        self.page = page
        self.pressed = []
        self.typed = []

    async def press(self, key):
        self.pressed.append(key)
        if key == "Backspace" and self.page.focused is not None:
            self.page.value = ""

    async def type(self, text):
        self.typed.append(text)
        if self.page.focused is not None:
            self.page.value = text


class FakeMouse:
    def __init__(self):
        self.clicks = []
        self.wheels = []
        self.moved_to = None

    async def click(self, x, y, button="left", click_count=1):
        self.clicks.append((x, y, button, click_count))

    async def move(self, x, y, steps=1):
        self.moved_to = (x, y)

    async def wheel(self, dx, dy):
        self.wheels.append((dx, dy))

    async def down(self):
        pass

    async def up(self):
        pass


class FakePage:
    """假页面：只实现驾驶循环会用到的那几个方法；evaluate 按脚本内容分派。"""

    def __init__(self, value="上海", focused="dep", url=FORM_URL, size=VIEWPORT):
        self.url = url
        self.value = value
        self.focused = focused  # None 表示没有聚焦的输入框
        self.keyboard = FakeKeyboard(self)
        self.mouse = FakeMouse()
        self._png = (
            b"\x89PNG\r\n\x1a\n"
            + struct.pack(">I", 13)
            + b"IHDR"
            + struct.pack(">IIHHBBBB", *size, 8, 2, 0, 0, 0, 0)
        )

    async def bring_to_front(self):
        pass

    async def wait_for_load_state(self, *args):
        pass

    async def screenshot(self, type="png", full_page=False):
        return self._png

    async def evaluate(self, js, *args):
        if "kind: 'input'" in js:
            return (
                None if self.focused is None else {"kind": "input", "value": self.value}
            )
        if "activeElement" in js:
            return self.value
        if "querySelectorAll('input')" in js:
            return (
                []
                if self.focused is None
                else [{"key": self.focused, "val": self.value}]
            )
        if "innerText" in js:
            return f"表单 出发城市 {self.value}"
        raise AssertionError(f"假页面没料到这段脚本: {js[:60]}")


class FakeClient:
    """假的 GUI-Plus 客户端：按顺序吐出预设回复，并记下每次请求。"""

    def __init__(self, replies):
        self.requests = []
        self._replies = list(replies)
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, model, messages, extra_body):
        self.requests.append(
            {"model": model, "messages": messages, "extra_body": extra_body}
        )
        return SimpleNamespace(
            choices=[
                SimpleNamespace(message=SimpleNamespace(content=self._replies.pop(0)))
            ]
        )


class DriverStub:
    """承载被测方法的裸对象：借用真实实现，绕开 pydantic 构造。"""

    _execute_vision_task = BrowserUseTool._execute_vision_task
    _execute_driver_action = BrowserUseTool._execute_driver_action
    _verify_task_result = BrowserUseTool._verify_task_result
    _verify_form_state = BrowserUseTool._verify_form_state
    _readback_active_input = BrowserUseTool._readback_active_input
    _read_date_input_value = BrowserUseTool._read_date_input_value
    _extract_target_date = BrowserUseTool._extract_target_date
    _vision_action_signature = staticmethod(BrowserUseTool._vision_action_signature)
    _page_state_fingerprint = staticmethod(BrowserUseTool._page_state_fingerprint)

    def __init__(self, replies, page):
        self.client = FakeClient(replies)
        self.page = page

    def run(self, goal, **kwargs):
        async def go():
            context = SimpleNamespace(get_current_page=self._current_page)
            with patch.object(vision, "_gui_plus_client", lambda: self.client):
                return await self._execute_vision_task(context, goal, **kwargs)

        return asyncio.run(go())

    async def _current_page(self):
        return self.page


class TestExecuteDriverAction(unittest.TestCase):
    def setUp(self):
        self.page = FakePage()
        self.stub = DriverStub([], self.page)

    def act(self, action_type, params, scroll_at=None):
        return asyncio.run(
            self.stub._execute_driver_action(self.page, action_type, params, scroll_at)
        )

    def test_clicks(self):
        self.assertEqual(self.act("CLICK", {"x": 10, "y": 20}), "已点击 (10,20)")
        self.act("DOUBLE_CLICK", {"x": 1, "y": 2})
        self.act("RIGHT_CLICK", {"x": 3, "y": 4})
        self.assertEqual(
            self.page.mouse.clicks,
            [(10, 20, "left", 1), (1, 2, "left", 2), (3, 4, "right", 1)],
        )

    def test_type_replaces_existing_value(self):
        """输入即覆盖：聚焦的输入框里是"上海"，type 之后变成"北京"。"""
        result = self.act("TYPE", {"text": "北京"})
        self.assertIn("北京", result)
        self.assertEqual(self.page.value, "北京")
        self.assertEqual(self.page.keyboard.pressed[-1], "Backspace")

    def test_type_without_focused_input_is_reported(self):
        self.page.focused = None
        result = self.act("TYPE", {"text": "北京"})
        self.assertIn("没有聚焦的输入框", result)
        self.assertEqual(self.page.keyboard.typed, [])

    def test_scroll_key_and_bad_input(self):
        self.assertEqual(
            self.act("SCROLL", {"axis": "y", "amount": -3}, (5, 6)), "已垂直滚动 3 格"
        )
        self.assertEqual(self.page.mouse.wheels, [(0, 900)])  # pixels 为负 = 往下滚
        self.assertEqual(self.page.mouse.moved_to, (5, 6))
        self.assertEqual(self.act("SCROLL", {"axis": "x", "amount": 2}), "已水平滚动 2 格")
        self.assertEqual(self.page.mouse.wheels[-1], (-600, 0))  # pixels 为正 = 往左滚
        self.assertEqual(self.act("KEY_PRESS", {"key": ""}), "执行动作失败: key 动作缺少 keys")
        self.assertEqual(self.act("UNKNOWN", {}), "执行动作失败: 不支持的动作 UNKNOWN")
        self.assertIn("参数不完整", self.act("DRAG", {"x": 1, "y": 2}))


class TestDriverLoop(unittest.TestCase):
    def test_full_run_offline(self):
        """点击输入框 → ctrl+a → 输入北京 → terminate：四轮结束，坐标落点正确，历史窗口逐轮增长。"""
        stub = DriverStub([CLICK_FORM, KEY_CTRL_A, TYPE_BJ, DONE], FakePage())
        result = stub.run(GOAL_CITY)
        self.assertIsNone(result.error)
        self.assertIn("任务完成", result.output)
        self.assertIn("dep=北京", result.output)
        self.assertEqual(len(stub.client.requests), 4)
        self.assertEqual(stub.page.mouse.clicks, [(524, 342, "left", 1)])
        select_all = _normalize_key_combo(["ctrl", "a"])
        self.assertEqual(
            stub.page.keyboard.pressed, [select_all, select_all, "Backspace"]
        )
        self.assertEqual(stub.page.keyboard.typed, ["北京"])
        self.assertEqual(
            [_images_in(r["messages"]) for r in stub.client.requests], [1, 2, 3, 4]
        )
        self.assertEqual(
            [r["model"] for r in stub.client.requests],
            [vision.GUI_PLUS_DRIVER_MODEL] * 4,
        )
        for request in stub.client.requests:
            roles = [m["role"] for m in request["messages"]]
            self.assertEqual(roles[0], "system")
            self.assertTrue(all(a != b for a, b in zip(roles[1:], roles[2:])), roles)

    def test_history_window_caps_screenshots(self):
        """超过窗口后，请求里的截图数停在"窗口 4 + 当前 1"，早先的轮次只剩一句动作文字。"""
        stub = DriverStub([SHIFT] * 6 + [DONE], FakePage())
        result = stub.run("点击页面上的按钮")
        self.assertIsNone(result.error)
        self.assertEqual(
            [_images_in(r["messages"]) for r in stub.client.requests],
            [1, 2, 3, 4, 5, 5, 5],
        )
        self.assertIn(
            "Step 1: 按一下 shift", _texts_in(stub.client.requests[-1]["messages"])
        )

    def test_repeated_click_is_blocked_then_aborts(self):
        """同一个点击连续给出且页面不变：第 3 次不执行并提醒，第 4 次直接终止。"""
        stub = DriverStub([CLICK_FORM] * 4, FakePage())
        result = stub.run(GOAL_CITY)
        self.assertIsNotNone(result.error)
        self.assertIn("提前终止", result.error)
        self.assertEqual(len(stub.page.mouse.clicks), 2)
        self.assertIn("没有执行", _texts_in(stub.client.requests[-1]["messages"]))

    def test_same_click_counts_again_when_page_changed(self):
        """页面变了就不算重复：同样的点击可以连着点（比如点开再点选）。"""
        page = FakePage()
        stub = DriverStub([CLICK_FORM, CLICK_FORM, DONE], page)
        original_click = page.mouse.click

        async def click(x, y, button="left", click_count=1):
            await original_click(x, y, button, click_count)
            page.value = f"第{len(page.mouse.clicks)}次"  # 每次点击都让页面文字变化

        page.mouse.click = click
        result = stub.run("点击页面上的按钮")
        self.assertIsNone(result.error)
        self.assertEqual(len(page.mouse.clicks), 2)

    def test_early_finish_is_rejected_until_form_is_right(self):
        """模型没改城市就报完成：收尾校验打回，改对了才放行。"""
        stub = DriverStub([DONE, TYPE_BJ, DONE], FakePage())
        result = stub.run(GOAL_CITY)
        self.assertIsNone(result.error)
        self.assertEqual(len(stub.client.requests), 3)
        self.assertIn("任务还没有完成", _texts_in(stub.client.requests[1]["messages"]))

    def test_finish_after_navigation_checks_result_url(self):
        """点过搜索后页面跳转、表单不在了：改看结果页 URL 里的日期，不对就打回。"""
        stub = DriverStub([DONE, DONE], FakePage())
        original_create = stub.client._create

        async def create(model, messages, extra_body):
            reply = await original_create(model, messages, extra_body)
            seen = len(stub.client.requests)
            base = "https://www.ly.com/flights/itinerary/oneway/PEK-SHA?date=2026-12-{day}&from=%E5%8C%97%E4%BA%AC&to=%E4%B8%8A%E6%B5%B7"
            stub.page.url = base.format(day="24" if seen == 1 else "25")
            return reply

        stub.client.chat.completions.create = create
        result = stub.run("出发城市北京，到达城市上海，出发日期12月25日")
        self.assertIsNone(result.error)
        self.assertIn("结果页日期是 12月24日", _texts_in(stub.client.requests[1]["messages"]))
        self.assertIn("页面已跳转", result.output)

    def test_model_failure_ends_the_task(self):
        stub = DriverStub(
            [_reply("找不到", {"action": "terminate", "status": "failure"})], FakePage()
        )
        result = stub.run("点击搜索按钮")
        self.assertIn("判定任务失败", result.error)


if __name__ == "__main__":
    unittest.main()
