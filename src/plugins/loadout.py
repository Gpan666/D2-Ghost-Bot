# -*- coding: utf-8 -*-
"""机灵大哥 · /配装 —— 全部职业的当前配装卡片。

    /配装                 （别名：loadout）
    /配装 名字#1234        查别人

每职业一个区块：横幅名片（徽章背景+ID+职业+光等+上次在线+六维）→ 分支/技能
→ 神器（含已选模组）→ 武器（perk 图标）| 护甲（模组图标）双列。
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
from core.weekly_stats import build_loadout_card_data

loadout_cmd = on_command("配装", aliases={"loadout"}, priority=10, block=True)


@loadout_cmd.handle()
async def handle_loadout(event: MessageEvent, arg: Message = CommandArg()) -> None:
    qq_id = event.get_user_id()
    try:
        target = await activity_catalog.resolve_card_target(str(arg), qq_id, "loadout", "配装")
        if target.get("data_pending"):
            # 档案还在建 ⇒ 不出数据图（建档卡片 /「正在建档，请稍等」已由 resolve_card_target 发出）
            if not target.get("building_card_sent") and not target.get("progress_replied"):
                await loadout_cmd.send(Message(guardian_card.pending_hint_text(target["display_name"])))
            return

        data = await build_loadout_card_data(
            target["membership_type"],
            target["membership_id"],
            target["display_name"],
            target["access_token"],
        )
    except ResourceNotFoundError as exc:
        logger.warning(f"[配装] Bungie 资源不存在 | {exc}")
        await loadout_cmd.finish(Message("Bungie 上找不到这个档案。"))
        return
    except BungieError as exc:
        logger.warning(f"[配装] 数据获取失败 | {exc}")
        await loadout_cmd.finish(Message(f"查询失败：{exc}"))
        return
    except Exception as exc:  # noqa: BLE001
        logger.exception(f"[配装] 组装卡片数据异常 | {type(exc).__name__}: {exc}")
        await loadout_cmd.finish(Message("查询出错了，稍后再试试。"))
        return

    if not data:
        await loadout_cmd.finish(Message("没有找到角色装备数据。"))
        return

    try:
        png: bytes = await img_renderer.render_template(
            "loadout_card.html",
            _trim(data),
            width=config.IMG_RENDER_WIDTH,
            timeout=config.IMG_RENDER_TIMEOUT,
        )
    except img_renderer.RenderError as exc:
        logger.error(f"[配装] 卡片渲染失败，回退纯文本 | {exc}")
        await loadout_cmd.finish(Message(str(data.get("text_fallback") or "暂无配装数据")))
        return
    await loadout_cmd.finish(Message([MessageSegment.file_image(png, "loadout_card.png")]))


def _trim(data: dict[str, Any]) -> dict[str, Any]:
    data.setdefault("banner_emblem_src", "")
    data.setdefault("player_meta", {})
    data.setdefault("player_name", "")
    data.setdefault("chips", [])
    data.setdefault("sections", [])
    data.setdefault("weapons", [])
    data.setdefault("armors", [])
    data.setdefault("stats", [])
    # V 批次模板新契约：每个职业区块的全部可选字段都要有兜底（StrictUndefined
    # 连「存在性判断」都不允许，缺键直接 UndefinedError）
    for sec in data["sections"]:
        sec.setdefault("class_label", "")
        sec.setdefault("light", 0)
        sec.setdefault("last_played", "")
        sec.setdefault("emblem_src", "")
        sec.setdefault("emblem_bg_src", "")
        sec.setdefault("subclass", None)
        sec.setdefault("artifact", None)
        sec.setdefault("weapons", [])
        sec.setdefault("armors", [])
        sec.setdefault("stats", [])
        sec.setdefault("total", 0)
        for w in sec["weapons"]:
            w.setdefault("light", "")
            w.setdefault("intrinsic", "")
            w.setdefault("perk_icons", [])
        for a in sec["armors"]:
            a.setdefault("mods", [])
    return data
