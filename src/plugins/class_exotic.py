# -*- coding: utf-8 -*-
"""机灵大哥 · /职业金 —— 列出玩家**实际拥有**的职业金（职业物品槽异域护甲）。

    /职业金                  泰坦 → 猎人 → 术士 三个区块
    /职业金 泰坦             只看泰坦印记（也接受 titan / hunter / warlock）
    /职业金 猎人 名字#1234    查别人（公开可见的部分：装备栏；仓库通常需对方开放）

数据来自 Bungie Profile 组件（core/class_exotic.py）：
    102 仓库 + 201 角色背包 + 205 角色装备 + 300 实例 + 304 属性 + 305 插槽，
    筛 itemType=2 且稀有度=异域 且 **itemTypeDisplayName 含 印记/披风/臂环**。
每件展示：六维（实例 stats）+ 两个特性（实例插槽：固有异域特性 + 随机特性）。
"""

from __future__ import annotations

from typing import Any

from nonebot import on_command
from nonebot.adapters.qq import Message, MessageSegment
from nonebot.adapters.qq.event import MessageEvent
from nonebot.log import logger
from nonebot.params import CommandArg

from core import activity_catalog, class_exotic, config, guardian_card, img_renderer
from core.bungie_api import ResourceNotFoundError
from core.bungie_oauth import BungieError

class_exotic_cmd = on_command("职业金", aliases={"zyn", "异域护甲"}, priority=10, block=True)

USAGE = "用法：/职业金 [泰坦|猎人|术士]（可再带 名字#数字 查别人）"


@class_exotic_cmd.handle()
async def handle_class_exotic(event: MessageEvent, arg: Message = CommandArg()) -> None:
    qq_id = event.get_user_id()
    class_filter, target_arg = _parse_args(str(arg).strip())

    try:
        target = await activity_catalog.resolve_card_target(
            target_arg, qq_id, "class_exotic", "职业金"
        )
        if target.get("data_pending"):
            # 档案还在建 ⇒ 不出数据图（建档卡片 /「正在建档，请稍等」已由 resolve_card_target 发出）
            if not target.get("building_card_sent") and not target.get("progress_replied"):
                await class_exotic_cmd.send(Message(guardian_card.pending_hint_text(target["display_name"])))
            return

        data = await class_exotic.build_class_exotic_card_data(
            target["membership_type"],
            target["membership_id"],
            target["display_name"],
            target["access_token"],
            class_filter=class_filter,
        )
    except ResourceNotFoundError as exc:
        logger.warning(f"[职业金] Bungie 资源不存在 | {exc}")
        await class_exotic_cmd.finish(Message("Bungie 上找不到这个档案。"))
        return
    except BungieError as exc:
        logger.warning(f"[职业金] 数据获取失败 | {exc}")
        await class_exotic_cmd.finish(Message(f"查询失败：{exc}"))
        return
    except Exception as exc:  # noqa: BLE001
        logger.exception(f"[职业金] 组装卡片数据异常 | {type(exc).__name__}: {exc}")
        await class_exotic_cmd.finish(Message("查询出错了，稍后再试试。"))
        return

    if not data:
        await class_exotic_cmd.finish(
            Message("仓库和装备栏里没有找到职业金（印记 / 披风 / 臂环的异域护甲）。")
        )
        return

    try:
        png: bytes = await img_renderer.render_template(
            "class_exotic_card.html",
            _trim(data),
            width=config.IMG_RENDER_WIDTH,
            timeout=config.IMG_RENDER_TIMEOUT,
        )
    except img_renderer.RenderError as exc:
        logger.error(f"[职业金] 卡片渲染失败，回退纯文本 | {exc}")
        await class_exotic_cmd.finish(Message(str(data.get("text_fallback") or USAGE)))
        return
    await class_exotic_cmd.finish(Message([MessageSegment.file_image(png, "class_exotic.png")]))


def _parse_args(raw: str) -> tuple[int | None, str]:
    """「泰坦 名字#1234」→ (0, 名字#1234)；「名字#1234」→ (None, 名字#1234)。

    · 带数字后缀「#」的段 = 查询目标（与 /仓库搜索 同一套判据）；
    · 认得出职业关键词的段 = 职业过滤（泰坦/猎人/术士/titan/hunter/warlock）；
    · 其它残段忽略（不给用户报错，宽容处理）。
    """
    class_filter: int | None = None
    target = ""
    for part in raw.split():
        part = part.strip()
        if not part:
            continue
        if "#" in part and part.rsplit("#", 1)[1].isdigit():
            target = part
            continue
        parsed = class_exotic.parse_class_filter(part)
        if parsed is not None and class_filter is None:
            class_filter = parsed
    return class_filter, target


def _trim(data: dict[str, Any]) -> dict[str, Any]:
    """StrictUndefined 连存在性判断都过不去，可选字段必须全部兜底。"""
    data.setdefault("title", "")
    data.setdefault("banner_emblem_src", "")
    data.setdefault("player_meta", {})
    data.setdefault("subtitle", "")
    data.setdefault("chips", [])
    data.setdefault("groups", [])
    data.setdefault("text_fallback", "")
    data.setdefault("footer_left", "")
    data.setdefault("footer_right", "")
    for group in data["groups"]:
        group.setdefault("class_label", "")
        group.setdefault("items", [])
        group.setdefault("empty", not group["items"])
        group.setdefault("total", len(group["items"]))
        group.setdefault("hidden", 0)
        for item in group["items"]:
            item.setdefault("name", "")
            item.setdefault("slot", "")
            item.setdefault("owner", "")
            item.setdefault("light", "")
            item.setdefault("icon_src", "")
            item.setdefault("stats", [])
            item.setdefault("perks", [])
            for perk in item["perks"]:
                perk.setdefault("name", "")
                perk.setdefault("description", "")
                perk.setdefault("icon_src", "")
    return data
