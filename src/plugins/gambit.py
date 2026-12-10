# -*- coding: utf-8 -*-
"""机灵大哥 · /智谋 —— 智谋生涯统计卡片。

    /智谋                （别名：gambit）
    /智谋 名字#1234       查别人

数据源：Profile 活动历史里 mode=63（DestinyActivityModeType.Gambit）的全部对局。
输出：总局数 / 胜率 / KD / KDA / 最长连胜（另附战绩、累计时长、场均数据）。

口径说明：`standing` 0=胜利 1=失败（Bungie 原始字段）；胜负、击杀、死亡、助攻
全部来自每局自带的 values，不依赖任何本地换算。
"""

from __future__ import annotations

from typing import Any

from nonebot import on_command
from nonebot.adapters.qq import Message, MessageSegment
from nonebot.adapters.qq.event import MessageEvent
from nonebot.log import logger
from nonebot.params import CommandArg

from core import activity_catalog, config, guardian_card, img_renderer, player_stats
from core.bungie_api import ResourceNotFoundError
from core.bungie_oauth import BungieError

KIND = "gambit"

gambit_cmd = on_command("智谋", aliases={"gambit"}, priority=10, block=True)


@gambit_cmd.handle()
async def handle_gambit(event: MessageEvent, arg: Message = CommandArg()) -> None:
    """处理 /智谋 [名字#数字]：活动历史 mode=63 → 一张生涯卡。"""
    qq_id = event.get_user_id()

    try:
        target = await activity_catalog.resolve_card_target(str(arg), qq_id, KIND, "智谋")
        if target.get("data_pending"):
            # 档案还在建 ⇒ 不出数据图（建档卡片 /「正在建档，请稍等」已由 resolve_card_target 发出）
            if not target.get("building_card_sent") and not target.get("progress_replied"):
                await gambit_cmd.send(Message(guardian_card.pending_hint_text(target["display_name"])))
            return

        data = await player_stats.build_gambit_card_data(
            target["membership_type"],
            target["membership_id"],
            target["display_name"],
            target["access_token"],
        )
    except ResourceNotFoundError as exc:
        logger.warning(f"[智谋] Bungie 资源不存在 | {exc}")
        await gambit_cmd.finish(
            Message("Bungie 上找不到这个档案的数据（可能未公开或平台不符），无法统计。")
        )
        return
    except BungieError as exc:
        logger.warning(f"[智谋] 数据获取失败 | {exc}")
        await gambit_cmd.finish(Message(f"查询失败：{exc}"))
        return
    except Exception as exc:  # noqa: BLE001 - 任何异常都不能让指令静默
        logger.exception(f"[智谋] 组装卡片数据异常 | {type(exc).__name__}: {exc}")
        await gambit_cmd.finish(Message("查询出错了，稍后再试试。"))
        return

    fallback = str(data.get("text_fallback") or "智谋数据获取异常")
    try:
        png: bytes = await img_renderer.render_template(
            "gambit_card.html",
            _trim(data),
            width=config.IMG_RENDER_WIDTH,
            timeout=config.IMG_RENDER_TIMEOUT,
        )
    except img_renderer.RenderError as exc:
        logger.error(f"[智谋] 卡片渲染失败，回退纯文本 | {exc}")
        await gambit_cmd.finish(Message(fallback))
        return

    await gambit_cmd.finish(Message([MessageSegment.file_image(png, "gambit_card.png")]))


def _trim(data: dict[str, Any]) -> dict[str, Any]:
    """渲染入口兜底：缺字段补空值，避免 StrictUndefined 把卡打死。"""
    data.setdefault("banner_emblem_src", "")
    data.setdefault("player_meta", {})
    data.setdefault("core", [])
    data.setdefault("details", [])
    data.setdefault("achievements", [])
    data.setdefault("matches", [])
    return data
