# -*- coding: utf-8 -*-
"""机灵大哥 · /周常 —— 本周（周三 01:00 起）完成的突袭与地牢。

    /周常                （别名：weekly）
    /周常 名字#1234       查别人

口径：窗口 = 北京时间周三 01:00 → 下周三 01:00；逐条 PGCR 校验
``completed == 1`` 才算完成（PGCR 不可用时退回活动历史自带的 completed）。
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
from core.weekly_stats import build_weekly_card_data

weekly_cmd = on_command("周常", aliases={"weekly"}, priority=10, block=True)


@weekly_cmd.handle()
async def handle_weekly(event: MessageEvent, arg: Message = CommandArg()) -> None:
    """处理 /周常 [名字#数字]：本周突袭 + 地牢完成清单。"""
    qq_id = event.get_user_id()

    try:
        target = await activity_catalog.resolve_card_target(str(arg), qq_id, "weekly", "周常")
        if target.get("data_pending"):
            # 档案还在建 ⇒ 不出数据图（建档卡片 /「正在建档，请稍等」已由 resolve_card_target 发出）
            if not target.get("building_card_sent") and not target.get("progress_replied"):
                await weekly_cmd.send(Message(guardian_card.pending_hint_text(target["display_name"])))
            return

        data = await build_weekly_card_data(
            target["membership_type"],
            target["membership_id"],
            target["display_name"],
            target["access_token"],
        )
    except ResourceNotFoundError as exc:
        logger.warning(f"[周常] Bungie 资源不存在 | {exc}")
        await weekly_cmd.finish(Message("Bungie 上找不到这个档案的活动数据。"))
        return
    except BungieError as exc:
        logger.warning(f"[周常] 数据获取失败 | {exc}")
        await weekly_cmd.finish(Message(f"查询失败：{exc}"))
        return
    except Exception as exc:  # noqa: BLE001
        logger.exception(f"[周常] 组装卡片数据异常 | {type(exc).__name__}: {exc}")
        await weekly_cmd.finish(Message("查询出错了，稍后再试试。"))
        return

    fallback = str(data.get("text_fallback") or "本周暂无突袭/地牢完成记录")
    try:
        png: bytes = await img_renderer.render_template(
            "weekly_card.html",
            _trim(data),
            width=config.IMG_RENDER_WIDTH,
            timeout=config.IMG_RENDER_TIMEOUT,
        )
    except img_renderer.RenderError as exc:
        logger.error(f"[周常] 卡片渲染失败，回退纯文本 | {exc}")
        await weekly_cmd.finish(Message(fallback))
        return

    await weekly_cmd.finish(Message([MessageSegment.file_image(png, "weekly_card.png")]))


def _trim(data: dict[str, Any]) -> dict[str, Any]:
    """渲染入口兜底：缺字段补空值，避免 StrictUndefined 把卡打死。"""
    data.setdefault("banner_emblem_src", "")
    data.setdefault("player_meta", {})
    data.setdefault("chips", [])
    data.setdefault("sections", [])
    data.setdefault("raids", [])
    data.setdefault("dungeons", [])
    data.setdefault("raid_count", 0)
    data.setdefault("dungeon_count", 0)
    data.setdefault("refresh_text", "")
    return data
