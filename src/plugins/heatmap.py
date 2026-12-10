# -*- coding: utf-8 -*-
"""机灵大哥 · /热力图 —— 最近 12 个月逐日游玩热力网格（每月一个独立区域，口径 = 时长）。

    /热力图              （别名：heatmap）
    /热力图 名字#1234     查别人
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
from core.weekly_stats import build_heatmap_card_data

heatmap_cmd = on_command("热力图", aliases={"heatmap"}, priority=10, block=True)


@heatmap_cmd.handle()
async def handle_heatmap(event: MessageEvent, arg: Message = CommandArg()) -> None:
    qq_id = event.get_user_id()
    try:
        target = await activity_catalog.resolve_card_target(str(arg), qq_id, "heatmap", "热力图")
        if target.get("data_pending"):
            # 档案还在建 ⇒ 不出数据图（建档卡片 /「正在建档，请稍等」已由 resolve_card_target 发出）
            if not target.get("building_card_sent") and not target.get("progress_replied"):
                await heatmap_cmd.send(Message(guardian_card.pending_hint_text(target["display_name"])))
            return

        data = await build_heatmap_card_data(
            target["membership_type"],
            target["membership_id"],
            target["display_name"],
            target["access_token"],
        )
    except ResourceNotFoundError as exc:
        logger.warning(f"[热力图] Bungie 资源不存在 | {exc}")
        await heatmap_cmd.finish(Message("Bungie 上找不到这个档案。"))
        return
    except BungieError as exc:
        logger.warning(f"[热力图] 数据获取失败 | {exc}")
        await heatmap_cmd.finish(Message(f"查询失败：{exc}"))
        return
    except Exception as exc:  # noqa: BLE001
        logger.exception(f"[热力图] 组装卡片数据异常 | {type(exc).__name__}: {exc}")
        await heatmap_cmd.finish(Message("查询出错了，稍后再试试。"))
        return

    try:
        png: bytes = await img_renderer.render_template(
            "heatmap_card.html",
            _trim(data),
            width=config.IMG_RENDER_WIDTH,
            timeout=config.IMG_RENDER_TIMEOUT,
        )
    except img_renderer.RenderError as exc:
        logger.error(f"[热力图] 卡片渲染失败，回退纯文本 | {exc}")
        await heatmap_cmd.finish(Message(str(data.get("text_fallback") or "暂无最近 12 个月数据")))
        return
    await heatmap_cmd.finish(Message([MessageSegment.file_image(png, "heatmap_card.png")]))


def _trim(data: dict[str, Any]) -> dict[str, Any]:
    data.setdefault("banner_emblem_src", "")
    data.setdefault("player_meta", {})
    data.setdefault("chips", [])
    data.setdefault("rows", [])
    data.setdefault("weekdays", ["一", "二", "三", "四", "五", "六", "日"])
    data.setdefault("legend", ["0 小时", "4 小时+"])
    return data
