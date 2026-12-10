# -*- coding: utf-8 -*-
"""机灵大哥 · /护甲 —— 按名称查**游戏内护甲定义**（与 /武器 同款版式）。

    /护甲 星火协议          （别名：armor）
    /护甲 凯旋圣歌胫甲      传说护甲 → 显示套装效果
    /护甲 星火协议 名字#1234  支持查别人（数据来自本地库，目标只是校验 + 标注）

数据**全部来自本地 Manifest**（``core/armor_search.py``），不请求 Bungie API：
· 查询结果是物品定义，对所有人一致，因此不需要绑定也能用；
· 「查别人」这里体现为：校验目标档案存在，并把玩家名写进卡片脚注。
"""

from __future__ import annotations

from typing import Any

from nonebot import on_command
from nonebot.adapters.qq import Message, MessageSegment
from nonebot.adapters.qq.event import MessageEvent
from nonebot.log import logger
from nonebot.params import CommandArg

from core import activity_catalog, armor_search, config, guardian_card, img_renderer, manifest_db

armor_cmd = on_command("护甲", aliases={"armor"}, priority=10, block=True)

USAGE = "用法：/护甲 护甲名（例如 /护甲 星火协议）"

MAX_CARDS = armor_search.MAX_CARDS


@armor_cmd.handle()
async def handle_armor(event: MessageEvent, arg: Message = CommandArg()) -> None:
    qq_id = event.get_user_id()
    raw = str(arg).strip()
    if not raw:
        await armor_cmd.finish(Message(USAGE))
        return

    query, target_arg = _split_query_and_target(raw)
    if not query:
        await armor_cmd.finish(Message(USAGE))
        return

    if not manifest_db.manifest_ready():
        logger.warning("[护甲] 本地 Manifest 尚未就绪，拒绝查询")
        await armor_cmd.finish(
            Message("本地装备库还没就绪（首次启动正在后台下载 Manifest），稍后再试。")
        )
        return

    # 「查别人」：只做档案校验 + 脚注标注（卡片内容本身与账号无关）
    viewer = ""
    if target_arg:
        try:
            target = await activity_catalog.resolve_card_target(
                target_arg, qq_id, "armor", "护甲"
            )
            if target.get("data_pending"):
                # 档案还在建 ⇒ 不出数据图（建档卡片 /「正在建档，请稍等」已由 resolve_card_target 发出）
                if not target.get("building_card_sent") and not target.get("progress_replied"):
                    await armor_cmd.send(Message(guardian_card.pending_hint_text(target["display_name"])))
                return

            viewer = str(target.get("display_name") or "")
        except Exception as exc:  # noqa: BLE001 - 目标解析失败不该把 500 抛到 QQ
            logger.warning(f"[护甲] 目标玩家解析失败 | {exc}")
            await armor_cmd.finish(Message(f"没找到玩家「{target_arg}」，检查下名字再试试。"))
            return

    try:
        items = await armor_search.search_armor(query)
    except manifest_db.ManifestNotReady:
        await armor_cmd.finish(Message("本地装备库尚未就绪，稍后再试。"))
        return
    except Exception as exc:  # noqa: BLE001
        logger.exception(f"[护甲] 查询失败 keyword={query}: {exc}")
        await armor_cmd.finish(Message("查询出错了，稍后再试。"))
        return

    if not items:
        await armor_cmd.finish(Message(await _not_found_message(query)))
        return

    try:
        images, fallback = await _render_cards(items, query, viewer)
    except img_renderer.RenderError as exc:
        logger.warning(f"[护甲] 图片渲染失败，回退文本 | {exc}")
        await armor_cmd.finish(Message(await _text_result(items, query)))
        return
    except Exception as exc:  # noqa: BLE001
        logger.exception(f"[护甲] 渲染异常，回退文本 | {type(exc).__name__}: {exc}")
        await armor_cmd.finish(Message(await _text_result(items, query)))
        return

    segments: list[Any] = []
    total = len(items)
    if total > MAX_CARDS:
        segments.append(
            MessageSegment.text(f"匹配「{query}」共 {total} 件，先看前 {MAX_CARDS} 件：\n")
        )
    elif total > 1:
        segments.append(MessageSegment.text(f"匹配「{query}」共 {total} 件：\n"))
    for index, png in enumerate(images):
        segments.append(MessageSegment.file_image(png, f"armor_{index}.png"))
    await armor_cmd.finish(Message(segments))


def _split_query_and_target(raw: str) -> tuple[str, str]:
    """「星火协议 名字#1234」→ (星火协议, 名字#1234)。与 /仓库搜索 同一套判据。"""
    parts = raw.rsplit(" ", 1)
    if len(parts) == 2:
        head, tail = parts[0].strip(), parts[1].strip()
        if "#" in tail and tail.rsplit("#", 1)[1].isdigit():
            return head, tail
    return raw.strip(), ""


async def _render_cards(
    items: list[dict], keyword: str, viewer: str
) -> tuple[list[bytes], str]:
    """渲染前 MAX_CARDS 张卡片，返回 (字节列表, 文本兜底)。"""
    import time

    fallback_parts: list[str] = []
    images: list[bytes] = []
    for definition in items[:MAX_CARDS]:
        data = await armor_search.build_armor_card_data(definition, viewer, keyword)
        fallback_parts.append(str(data.get("text_fallback") or ""))
        png = await img_renderer.render_template(
            "armor_card.html",
            _trim(data),
            width=config.IMG_RENDER_WIDTH,
            timeout=config.IMG_RENDER_TIMEOUT,
        )
        images.append(png)
    logger.info(f"[护甲] 渲染完成 | 张数={len(images)} | {time.strftime('%H:%M:%S')}")
    return images, "\n\n".join(part for part in fallback_parts if part)


async def _text_result(items: list[dict], keyword: str) -> str:
    """纯文本兜底（渲染失败时用）。"""
    lines: list[str] = []
    for definition in items[:MAX_CARDS]:
        data = await armor_search.build_armor_card_data(definition, "", keyword)
        lines.append(str(data.get("text_fallback") or ""))
    return "\n\n".join(line for line in lines if line) or USAGE


async def _not_found_message(keyword: str) -> str:
    """查不到时给**候选建议**（实测用户说的名字常常与本地化名不一致）。"""
    try:
        suggestions = await armor_search.suggest_armor(keyword)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[护甲] 候选建议查询失败 | {exc}")
        suggestions = []

    base = f"本地装备库里没有叫「{keyword}」的护甲。"
    if not suggestions:
        return base + "换个更完整的名字再试试（例如 /护甲 星火协议）。"
    names = []
    for definition in suggestions:
        display = definition.get("displayProperties") or {}
        tier = (definition.get("inventory") or {}).get("tierTypeName") or ""
        names.append(f"{display.get('name')}（{tier}）")
    return base + "你要找的是不是：" + "、".join(names) + "？"


def _trim(data: dict[str, Any]) -> dict[str, Any]:
    """StrictUndefined 连「存在性判断」都过不去，可选字段必须全部有兜底。"""
    data.setdefault("name", "")
    data.setdefault("rarity", "")
    data.setdefault("rarity_color", "#8a94a6")
    data.setdefault("type_label", "")
    data.setdefault("class_label", "")
    data.setdefault("keywords", "")
    data.setdefault("icon_src", "")
    data.setdefault("screenshot_src", "")
    data.setdefault("stats", [])
    data.setdefault("perk", None)
    data.setdefault("set_info", None)
    data.setdefault("chips", [])
    data.setdefault("viewer", "")
    data.setdefault("elapsed", "")
    data.setdefault("text_fallback", "")
    data.setdefault("footer_left", "")
    data.setdefault("footer_right", "")
    if data["set_info"]:
        data["set_info"].setdefault("name", "")
        data["set_info"].setdefault("perks", [])
    return data
