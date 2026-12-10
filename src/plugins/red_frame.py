# -*- coding: utf-8 -*-
"""机灵大哥 · /红框 —— 全部武器图样（深视共振萃取）提取进度。

    /红框                （别名：redframe）
    /红框 名字#1234       查别人

数据源：组件 900 Records × Manifest「深视共振萃取」记录定义（账号级）。
"""

from __future__ import annotations

from typing import Any

from nonebot import on_command
from nonebot.adapters.qq import Message, MessageSegment
from nonebot.adapters.qq.event import MessageEvent
from nonebot.log import logger
from nonebot.params import CommandArg

from core import activity_catalog, config, guardian_card, img_renderer
from core.bungie_api import ResourceNotFoundError
from core.bungie_oauth import BungieError
from core.weekly_stats import build_red_frame_card_data

red_frame_cmd = on_command("红框", aliases={"redframe"}, priority=10, block=True)


@red_frame_cmd.handle()
async def handle_red_frame(event: MessageEvent, arg: Message = CommandArg()) -> None:
    qq_id = event.get_user_id()
    try:
        target = await activity_catalog.resolve_card_target(str(arg), qq_id, "red_frame", "红框")
        if target.get("data_pending"):
            # 档案还在建 ⇒ 不出数据图（建档卡片 /「正在建档，请稍等」已由 resolve_card_target 发出）
            if not target.get("building_card_sent") and not target.get("progress_replied"):
                await red_frame_cmd.send(Message(guardian_card.pending_hint_text(target["display_name"])))
            return

        data = await build_red_frame_card_data(
            target["membership_type"],
            target["membership_id"],
            target["display_name"],
            target["access_token"],
        )
    except ResourceNotFoundError as exc:
        logger.warning(f"[红框] Bungie 资源不存在 | {exc}")
        await red_frame_cmd.finish(Message("Bungie 上找不到这个档案。"))
        return
    except BungieError as exc:
        logger.warning(f"[红框] 数据获取失败 | {exc}")
        await red_frame_cmd.finish(Message(f"查询失败：{exc}"))
        return
    except Exception as exc:  # noqa: BLE001
        logger.exception(f"[红框] 组装卡片数据异常 | {type(exc).__name__}: {exc}")
        await red_frame_cmd.finish(Message("查询出错了，稍后再试试。"))
        return

    fallback = str(data.get("text_fallback") or "没有可展示的图样进度")
    try:
        png: bytes = await img_renderer.render_template(
            "red_frame_card.html",
            _trim(data),
            width=config.IMG_RENDER_WIDTH,
            timeout=config.IMG_RENDER_TIMEOUT,
        )
    except img_renderer.RenderError as exc:
        logger.error(f"[红框] 卡片渲染失败，回退纯文本 | {exc}")
        await red_frame_cmd.finish(Message(fallback))
        return
    await red_frame_cmd.finish(Message([MessageSegment.file_image(png, "red_frame_card.png")]))


def _trim(data: dict[str, Any]) -> dict[str, Any]:
    data.setdefault("banner_emblem_src", "")
    data.setdefault("player_meta", {})
    data.setdefault("chips", [])
    data.setdefault("frames", [])
    data.setdefault("groups", [])
    data.setdefault("total", 0)
    data.setdefault("done_count", 0)
    return data
