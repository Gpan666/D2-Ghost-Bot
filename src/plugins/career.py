# -*- coding: utf-8 -*-
"""机灵大哥 · /生涯 —— 生涯总览卡片（大数字布局）。

    /生涯                 （别名：career）
    /生涯 名字#1234        查别人

数据源（用户规格 + 实测修正）：
    · 组件 100（Profiles）—— 守护者名 / 守护者等级（currentGuardianRank）
    · 组件 200（Characters）—— 每个角色的职业 / 光等 / 等级 / 游戏时长 / 上次在线
    · 组件 900（Records）—— 已领取成就数（state & 1）
    · 账号统计端点 —— 累计击杀 / 死亡 / KD（组件 900/1100 都没有真实总量：1100 的
      「击杀数」是按分支职业拆的成就目标，completionValue 恒为 75000，不可用于总量）

四个大数字：总时长 / 最高光等 / 总击杀 / 总成就数。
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

KIND = "career"

career_cmd = on_command("生涯", aliases={"career"}, priority=10, block=True)


@career_cmd.handle()
async def handle_career(event: MessageEvent, arg: Message = CommandArg()) -> None:
    """处理 /生涯 [名字#数字]：组件 100/200/900 + 账号统计 → 一张总览卡。"""
    qq_id = event.get_user_id()

    try:
        target = await activity_catalog.resolve_card_target(str(arg), qq_id, KIND, "生涯")
        if target.get("data_pending"):
            # 档案还在建 ⇒ 不出数据图（建档卡片 /「正在建档，请稍等」已由 resolve_card_target 发出）
            if not target.get("building_card_sent") and not target.get("progress_replied"):
                await career_cmd.send(Message(guardian_card.pending_hint_text(target["display_name"])))
            return

        data = await player_stats.build_career_card_data(
            target["membership_type"],
            target["membership_id"],
            target["display_name"],
            target["access_token"],
        )
    except ResourceNotFoundError as exc:
        logger.warning(f"[生涯] Bungie 资源不存在 | {exc}")
        await career_cmd.finish(
            Message("Bungie 上找不到这个档案的数据（可能未公开或平台不符），无法统计。")
        )
        return
    except BungieError as exc:
        logger.warning(f"[生涯] 数据获取失败 | {exc}")
        await career_cmd.finish(Message(f"查询失败：{exc}"))
        return
    except Exception as exc:  # noqa: BLE001 - 任何异常都不能让指令静默
        logger.exception(f"[生涯] 组装卡片数据异常 | {type(exc).__name__}: {exc}")
        await career_cmd.finish(Message("查询出错了，稍后再试试。"))
        return

    fallback = str(data.get("text_fallback") or "生涯数据获取异常")
    try:
        png: bytes = await img_renderer.render_template(
            "career_card.html",
            _trim(data),
            width=config.IMG_RENDER_WIDTH,
            timeout=config.IMG_RENDER_TIMEOUT,
        )
    except img_renderer.RenderError as exc:
        logger.error(f"[生涯] 卡片渲染失败，回退纯文本 | {exc}")
        await career_cmd.finish(Message(fallback))
        return

    await career_cmd.finish(Message([MessageSegment.file_image(png, "career_card.png")]))


def _trim(data: dict[str, Any]) -> dict[str, Any]:
    """渲染入口兜底：缺字段补空值，避免 StrictUndefined 把卡打死。"""
    data.setdefault("banner_emblem_src", "")
    data.setdefault("player_meta", {})
    data.setdefault("seasons", [])
    data.setdefault("classes", [])
    data.setdefault("activities", [])
    return data
