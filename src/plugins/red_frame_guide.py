# -*- coding: utf-8 -*-
"""机灵大哥 · /红框获取 —— 红框武器获取途径（本地手工维护指南）。

    /红框获取 隼月        （别名：redframeguide）
    /红框获取             未带名字 → 提示用法
"""

from __future__ import annotations

from nonebot import on_command
from nonebot.adapters.qq import Message, MessageSegment
from nonebot.adapters.qq.event import MessageEvent
from nonebot.log import logger
from nonebot.params import CommandArg

from core import config, img_renderer
from core.weekly_stats import build_red_frame_guide_data

guide_cmd = on_command("红框获取", aliases={"redframeguide"}, priority=10, block=True)

USAGE = "用法：/红框获取 武器名（例如 /红框获取 隼月）"


@guide_cmd.handle()
async def handle_guide(event: MessageEvent, arg: Message = CommandArg()) -> None:
    name = str(arg).strip()
    if not name:
        await guide_cmd.finish(Message(USAGE))
        return

    data = build_red_frame_guide_data(name)
    if not data:
        await guide_cmd.finish(Message(f"暂未收录「{name}」的红框获取途径。"))
        return

    try:
        png: bytes = await img_renderer.render_template(
            "red_frame_guide_card.html",
            _trim(data),
            width=config.IMG_RENDER_WIDTH,
            timeout=config.IMG_RENDER_TIMEOUT,
        )
    except img_renderer.RenderError as exc:
        logger.error(f"[红框获取] 卡片渲染失败，回退纯文本 | {exc}")
        await guide_cmd.finish(Message(str(data.get("text_fallback") or USAGE)))
        return
    await guide_cmd.finish(Message([MessageSegment.file_image(png, "red_frame_guide_card.png")]))


def _trim(data: dict) -> dict:
    data.setdefault("steps", [])
    data.setdefault("chips", [])
    data.setdefault("screenshot_src", "")
    return data
