# -*- coding: utf-8 -*-
"""机灵大哥 · /称号 —— 称号与封印卡片（现有称号 / 传承称号 两段网格）。

    /称号                  （别名：titles、封印）
    /称号 名字#1234         查别人

数据源：组件 900（Records）+ 本地 Manifest 的称号目录。
    · 「已获得」= state & 1（RecordState.Redeemed）
    · 「进度」= objectives[0].progress / completionValue（900 没有 objectiveProgress）
    · 「现有 / 传承」= 封印名落在哪棵展示树（现有根 616318467 / 传承根 1881970629，
      titleInfo 本身不带 legacy 标记 —— 实测，见 core/gear_catalog 模块头注释）
"""

from __future__ import annotations

from typing import Any

from nonebot import on_command
from nonebot.adapters.qq import Message, MessageSegment
from nonebot.adapters.qq.event import MessageEvent
from nonebot.log import logger
from nonebot.params import CommandArg

from core import activity_catalog, config, guardian_card, img_renderer, manifest_db, player_stats
from core.bungie_api import ResourceNotFoundError
from core.bungie_oauth import BungieError

KIND = "titles"

titles_cmd = on_command("称号", aliases={"titles", "封印"}, priority=10, block=True)


@titles_cmd.handle()
async def handle_titles(event: MessageEvent, arg: Message = CommandArg()) -> None:
    """处理 /称号 [名字#数字]：称号目录 × 账号进度 → 一张两段网格卡。"""
    qq_id = event.get_user_id()

    if not manifest_db.manifest_ready():
        await titles_cmd.finish(
            Message("本地武器库还没就绪（首次启动正在后台下载 Manifest），稍后再试。")
        )
        return

    try:
        target = await activity_catalog.resolve_card_target(str(arg), qq_id, KIND, "称号")
        if target.get("data_pending"):
            # 档案还在建 ⇒ 不出数据图（建档卡片 /「正在建档，请稍等」已由 resolve_card_target 发出）
            if not target.get("building_card_sent") and not target.get("progress_replied"):
                await titles_cmd.send(Message(guardian_card.pending_hint_text(target["display_name"])))
            return

        data = await player_stats.build_titles_card_data(
            target["membership_type"],
            target["membership_id"],
            target["display_name"],
            target["access_token"],
        )
    except ResourceNotFoundError as exc:
        logger.warning(f"[称号] Bungie 资源不存在 | {exc}")
        await titles_cmd.finish(
            Message("Bungie 上找不到这个档案的数据（可能未公开或平台不符），无法统计。")
        )
        return
    except BungieError as exc:
        logger.warning(f"[称号] 数据获取失败 | {exc}")
        await titles_cmd.finish(Message(f"查询失败：{exc}"))
        return
    except Exception as exc:  # noqa: BLE001 - 任何异常都不能让指令静默
        logger.exception(f"[称号] 组装卡片数据异常 | {type(exc).__name__}: {exc}")
        await titles_cmd.finish(Message("查询出错了，稍后再试试。"))
        return

    fallback = str(data.get("text_fallback") or "称号数据获取异常")
    try:
        png: bytes = await img_renderer.render_template(
            "titles_card.html",
            _trim(data),
            width=config.IMG_RENDER_WIDTH,
            timeout=config.IMG_RENDER_TIMEOUT,
        )
    except img_renderer.RenderError as exc:
        logger.error(f"[称号] 卡片渲染失败，回退纯文本 | {exc}")
        await titles_cmd.finish(Message(fallback))
        return

    await titles_cmd.finish(Message([MessageSegment.file_image(png, "titles_card.png")]))


def _trim(data: dict[str, Any]) -> dict[str, Any]:
    """渲染入口兜底：缺字段补空值，避免 StrictUndefined 把卡打死。"""
    data.setdefault("banner_emblem_src", "")
    data.setdefault("player_meta", {})
    data.setdefault("current", [])
    data.setdefault("legacy", [])
    data.setdefault("equipped", "")
    return data
