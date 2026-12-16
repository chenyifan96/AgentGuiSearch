"""GUI-Plus 视觉层的三个解析/执行问题的单元测试（无网络、无浏览器、无 LLM）。

背景（2026-12-16 实测），GUI-Plus 返回的坐标基于它在**服务端缩放后**的图。项目截图
1280×1100 在默认像素上限下被缩成 1064×924，模型给的坐标只有真实位置的约 0.83 / 0.84
倍，不换算直接点会落在目标左上方。vision.py 现在统一带 vl_high_resolution_images=True，
并在点击前把坐标换算回页面像素。

另外两个问题：模型常把动作参数平铺在 JSON 最外层（没有 "parameters" 一层），以前会被读成
空参数、动作空转；macOS 上 Chromium 的全选是 Cmd+A 而不是 Ctrl+A。

这里只覆盖基础版 gui-plus 的单步路径（截图 → 一个动作 → 执行）。多步驾驶换成快照版
gui-plus-2026-02-26 之后是另一套协议，测试在 test_browser_vision_driver.py。

下面用到的坐标和返回串都是当天真实调用得到的（不是构造的）：
  - 默认参数："点击机票图标或链接" → (510, 623)
  - 默认参数："点击候选列表中显示'上海'的选项" → (365, 109)
  - 高清参数："点击机票图标或链接" → (619, 732)
"""

import asyncio
import inspect
import json
import struct
import unittest
from unittest.mock import patch

from app.tool.browser import vision
from app.tool.browser._common import (
    _GUI_PLUS_MAX_PIXELS_HIGH_RES,
    _gui_plus_smart_resize,
    _gui_plus_to_page_coords,
    _png_size,
    _select_all_active_input,
)


DEFAULT_MAX_PIXELS = 1003520  # 不开 vl_high_resolution_images 时的默认像素上限（文档）
VIEWPORT = (1280, 1100)  # 项目的视口截图尺寸 (width, height)
# 去哪儿首页"机票"卡片在 1280×1100 截图里的范围 (x0, x1, y0, y1)，由截图量得
FLIGHT_CARD = (556, 676, 667, 819)
# vision_task 第 1 轮的真实原始返回：参数平铺在最外层，没有 "parameters" 这一层
FLAT_REPLY = '{"action": "TYPE", "x": [532, 338], "text": "北京", "needs_enter": false}'
# 单步点击的真实原始返回（16:19 日志）：坐标对被重复写进 x 和 y 两个键
NESTED_REPLY = (
    '{"action": " CLICK", "parameters": {"x": [510, 623], "y": [510, 623], '
    '"description": "机票图标或链接"}}'
)


def _inside(point, box):
    x, y = point
    x0, x1, y0, y1 = box
    return x0 <= x <= x1 and y0 <= y <= y1


def _png_header(width, height):
    """最小 PNG 头：签名 + IHDR 长度 + 'IHDR' + 宽高。"""
    return (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", 13)
        + b"IHDR"
        + struct.pack(">II", width, height)
    )


class FakeKeyboard:
    def __init__(self):
        self.pressed = []

    async def press(self, key):
        self.pressed.append(key)


class FakePage:
    def __init__(self):
        self.keyboard = FakeKeyboard()


class TestServerSideResize(unittest.TestCase):
    def test_default_cap_matches_live_image_tokens(self):
        """默认上限下 1280×1100 → 1064×924，对应实测的 1256 个图像 token。"""
        h_bar, w_bar = _gui_plus_smart_resize(
            VIEWPORT[1], VIEWPORT[0], DEFAULT_MAX_PIXELS
        )
        self.assertEqual((h_bar, w_bar), (924, 1064))
        self.assertEqual((h_bar // 28) * (w_bar // 28) + 2, 1256)

    def test_high_res_cap_matches_live_image_tokens(self):
        """高清上限下不缩放，只补齐到 28 的倍数，对应实测的 1796 个图像 token。"""
        h_bar, w_bar = _gui_plus_smart_resize(VIEWPORT[1], VIEWPORT[0])
        self.assertEqual((h_bar, w_bar), (1092, 1288))
        self.assertEqual((h_bar // 28) * (w_bar // 28) + 2, 1796)


class TestCoordinateMapping(unittest.TestCase):
    def test_logged_default_sample_lands_on_flight_card(self):
        """(510, 623) 原样点在空白横幅上；按默认上限换算后落在"机票"卡片里。"""
        raw = (510, 623)
        self.assertFalse(_inside(raw, FLIGHT_CARD))
        mapped = _gui_plus_to_page_coords(*raw, *VIEWPORT, DEFAULT_MAX_PIXELS)
        self.assertEqual(mapped, (614, 742))
        self.assertTrue(_inside(mapped, FLIGHT_CARD))

    def test_logged_default_sample_on_dropdown(self):
        """飞猪下拉那次：x 换算后是 439，与高清参数下模型返回的 x 一致。"""
        mapped = _gui_plus_to_page_coords(365, 109, *VIEWPORT, DEFAULT_MAX_PIXELS)
        self.assertEqual(mapped, (439, 130))

    def test_high_res_mapping_is_a_small_correction(self):
        """vision.py 实际走的高清路径：换算只是不到 1% 的补边修正，结果仍在卡片里。"""
        mapped = _gui_plus_to_page_coords(619, 732, *VIEWPORT)
        self.assertEqual(mapped, (615, 737))
        self.assertTrue(_inside(mapped, FLIGHT_CARD))
        self.assertLess(abs(mapped[0] - 619) / 619, 0.01)
        self.assertLess(abs(mapped[1] - 732) / 732, 0.01)

    def test_oversized_viewport_is_still_mapped_back(self):
        """视口大到超过高清上限时会再次缩放，换算必须跟着成立（角落点回到角落）。"""
        width, height = 4000, 4000
        h_bar, w_bar = _gui_plus_smart_resize(height, width)
        self.assertLess(h_bar, height)
        self.assertEqual(
            _gui_plus_to_page_coords(w_bar, h_bar, width, height), (4000, 4000)
        )
        self.assertEqual(_gui_plus_to_page_coords(0, 0, width, height), (0, 0))

    def test_unknown_image_size_passes_through(self):
        self.assertEqual(vision._to_page_coords(5, 7, None), (5, 7))
        self.assertEqual(vision._to_page_coords(5, 7, VIEWPORT), (5, 7))


class TestRequestAndMappingStayCoupled(unittest.TestCase):
    """换算默认按高清上限算，所以基础版的每次请求都必须带高清参数，两者不能拆开改。"""

    def test_base_model_calls_ask_for_high_resolution(self):
        """基础版 gui-plus 的两个调用点（单步动作、截图分析）带高清参数；多步驾驶用的是另一套。"""
        source = inspect.getsource(vision)
        self.assertEqual(
            source.count("chat.completions.create("), 3, "GUI-Plus 调用点数量变了，请同步检查本测试"
        )
        self.assertEqual(source.count("extra_body=GUI_PLUS_EXTRA_BODY"), 2)
        self.assertEqual(source.count("model=GUI_PLUS_MODEL"), 2)
        self.assertEqual(source.count("extra_body=GUI_PLUS_DRIVER_EXTRA_BODY"), 1)
        self.assertEqual(source.count("model=GUI_PLUS_DRIVER_MODEL"), 1)

    def test_high_resolution_flag_matches_mapping_cap(self):
        self.assertEqual(
            vision.GUI_PLUS_EXTRA_BODY, {"vl_high_resolution_images": True}
        )
        self.assertEqual(_GUI_PLUS_MAX_PIXELS_HIGH_RES, 12845056)

    def test_driver_receives_screenshot_size(self):
        """多步驾驶的坐标换算需要截图尺寸：循环里必须把它交给 _driver_step。"""
        loop = inspect.getsource(vision.VisionMixin._execute_vision_task)
        self.assertIn("_driver_step(response, img_size)", loop)


def _parse_single_step(raw: str) -> dict:
    """走单步动作的解析链：正则修补 + json.loads。"""
    return json.loads(vision._repair_gui_plus_json(raw))


class TestFlatParameters(unittest.TestCase):
    """模型常把参数平铺在最外层；以前这种返回会被读成空参数（TYPE 没文本、CLICK 没坐标）。"""

    def test_flat_reply_keeps_text_and_coordinates(self):
        action, params = vision._action_and_params(_parse_single_step(FLAT_REPLY))
        self.assertEqual(action, "TYPE")
        self.assertEqual(
            (params.get("x"), params.get("y"), params.get("text")), (532, 338, "北京")
        )
        self.assertFalse(params.get("needs_enter"))

    def test_nested_reply_uses_parameters_and_keeps_first_y(self):
        """坐标对重复写进 x、y 两个键时，y 应取坐标对里的第二个值 623，而不是 510。"""
        action, params = vision._action_and_params(_parse_single_step(NESTED_REPLY))
        self.assertEqual(action, "CLICK")
        self.assertEqual((params.get("x"), params.get("y")), (510, 623))
        self.assertNotIn("action", params)

    def test_key_press_keeps_its_key(self):
        """`"key"` 以 y 结尾：以前"补缺引号"的正则会把它改成 `"ke"y"`，JSON 解析失败、按键丢失。"""
        raw = '{"action": "KEY_PRESS", "parameters": {"key": "enter"}}'
        action, params = vision._action_and_params(_parse_single_step(raw))
        self.assertEqual((action, params.get("key")), ("KEY_PRESS", "enter"))

    def test_missing_opening_quote_before_y_is_still_repaired(self):
        raw = '{"action": "CLICK", "x": 209, y": 500}'
        action, params = vision._action_and_params(_parse_single_step(raw))
        self.assertEqual(action, "CLICK")
        self.assertEqual((params.get("x"), params.get("y")), (209, 500))

    def test_empty_or_null_parameters_fall_back_to_flat(self):
        for reply in (
            '{"action": "KEY_PRESS", "parameters": {}, "key": "Enter"}',
            '{"action": "KEY_PRESS", "parameters": null, "key": "Enter"}',
        ):
            action, params = vision._action_and_params(json.loads(reply))
            self.assertEqual((action, params.get("key")), ("KEY_PRESS", "Enter"), reply)


class TestPngSize(unittest.TestCase):
    def test_reads_width_and_height_from_ihdr(self):
        self.assertEqual(_png_size(_png_header(1280, 1100)), (1280, 1100))
        self.assertEqual(_png_size(_png_header(800, 600)), (800, 600))

    def test_rejects_non_png(self):
        with self.assertRaises(ValueError):
            _png_size(b"\xff\xd8\xff\xe0" + b"\x00" * 40)  # JPEG
        with self.assertRaises(ValueError):
            _png_size(b"\x89PNG")


class TestSelectAllActiveInput(unittest.TestCase):
    def test_mac_uses_cmd_a_then_backspace(self):
        """macOS 上 Control+a 只是把光标移到行首（实测得到"北京上海"），必须是 Cmd+A。"""
        page = FakePage()
        with patch("sys.platform", "darwin"):
            asyncio.run(_select_all_active_input(page))
        self.assertEqual(page.keyboard.pressed, ["Meta+a", "Backspace"])

    def test_other_platforms_keep_ctrl_a_then_backspace(self):
        for platform in ("linux", "win32"):
            page = FakePage()
            with patch("sys.platform", platform):
                asyncio.run(_select_all_active_input(page))
            self.assertEqual(
                page.keyboard.pressed, ["Control+a", "Backspace"], platform
            )


if __name__ == "__main__":
    unittest.main()
