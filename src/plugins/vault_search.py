# -*- coding: utf-8 -*-
"""机灵大哥 · /仓库搜索 —— 在仓库与三角色里按名字搜物品。

    /仓库搜索 隼月          （别名：vault）
    /仓库搜索 隼月 名字#1234 查别人
    /仓库搜索               未带名字 → 提示用法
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
from core.vault_search import build_vault_search_card_data

vault_cmd = on_command("仓库搜索", aliases={"vault", "仓库"}, priority=10, block=True)

USAGE = "用法：/仓库搜索 物品名（例如 /仓库搜索 隼月）"


@vault_cmd.handle()
async def handle_vault(event: MessageEvent, arg: Message = CommandArg()) -> None:
    qq_id = event.get_user_id()
    raw = str(arg).strip()
    if not raw:
        await vault_cmd.finish(Message(USAGE))
        return

    # 支持「/仓库搜索 隼月 名字#1234」查别人：末段长得像 Bungie ID 就拆出来当目标
    query, target_arg = _split_query_and_target(raw)

    try:
        target = await activity_catalog.resolve_card_target(
            target_arg, qq_id, "vault_search", "仓库搜索"
        )
        if target.get("data_pending"):
            # 档案还在建 ⇒ 不出数据图（建档卡片 /「正在建档，请稍等」已由 resolve_card_target 发出）
            if not target.get("building_card_sent") and not target.get("progress_replied"):
                await vault_cmd.send(Message(guardian_card.pending_hint_text(target["display_name"])))
            return

        data = await build_vault_search_card_data(
            target["membership_type"],
            target["membership_id"],
            target["display_name"],
            query,
            target["access_token"],
        )
    except ResourceNotFoundError as exc:
        logger.warning(f"[仓库搜索] Bungie 资源不存在 | {exc}")
        await vault_cmd.finish(Message("Bungie 上找不到这个档案。"))
        return
    except BungieError as exc:
        logger.warning(f"[仓库搜索] 数据获取失败 | {exc}")
        await vault_cmd.finish(Message(f"查询失败：{exc}"))
        return
    except Exception as exc:  # noqa: BLE001
        logger.exception(f"[仓库搜索] 组装卡片数据异常 | {type(exc).__name__}: {exc}")
        await vault_cmd.finish(Message("查询出错了，稍后再试试。"))
        return

    if not data:
        await vault_cmd.finish(
            Message(f"仓库和角色里都没找到「{query}」，检查下名字再试试。")
        )
        return

    try:
        # ★ 2026-10-26：改走 render_card —— 默认 2 倍图（物理 800 → 1600px）。
        # 这张卡在 QQ 里会被手机压到屏宽，1 倍图的 10~15px 字压完就糊成一团；
        # 配合模板里的字号放大，现在物理像素是原来的 2×2 倍。
        png: bytes = await img_renderer.render_card(
            "vault_search_card.html",
            _trim(data),
            width=config.IMG_RENDER_WIDTH,
            timeout=config.IMG_RENDER_TIMEOUT,
        )
    except img_renderer.RenderError as exc:
        logger.error(f"[仓库搜索] 卡片渲染失败，回退纯文本 | {exc}")
        await vault_cmd.finish(Message(str(data.get("text_fallback") or USAGE)))
        return
    await vault_cmd.finish(Message([MessageSegment.file_image(png, "vault_search_card.png")]))


def _split_query_and_target(raw: str) -> tuple[str, str]:
    """「隼月 名字#1234」→ (隼月, 名字#1234)；没有目标段就返回 (原文, "")。

    判据：最后一段包含「#」且 # 后是纯数字（Bungie ID 的固定形态），
    否则整串都当作搜索词 —— 物品名里带 # 的极罕见，宁可少拆不错拆。
    """
    parts = raw.rsplit(" ", 1)
    if len(parts) == 2:
        head, tail = parts[0].strip(), parts[1].strip()
        if "#" in tail and tail.rsplit("#", 1)[1].isdigit():
            return head, tail
    return raw, ""


def _trim(data: dict[str, Any]) -> dict[str, Any]:
    """StrictUndefined 连「存在性判断」都不允许，所有可选字段都要有兜底。"""
    data.setdefault("title", "")
    data.setdefault("banner_emblem_src", "")
    data.setdefault("player_meta", {})
    data.setdefault("query", "")
    data.setdefault("subtitle", "")
    data.setdefault("chips", [])
    data.setdefault("items", [])
    data.setdefault("text_fallback", "")
    data.setdefault("footer_left", "")
    data.setdefault("footer_right", "")
    for it in data["items"]:
        it.setdefault("sockets", [])
        it.setdefault("stats", [])
        for col in it["sockets"]:
            col.setdefault("kind", "circle")
            col.setdefault("plugs", [])
    return data
