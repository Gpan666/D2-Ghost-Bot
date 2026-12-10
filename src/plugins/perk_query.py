# -*- coding: utf-8 -*-
"""机灵大哥 · /perk查询 —— 特性（Perk）资料 + 拥有该特性的武器清单。

    /perk查询 回转弹药       （别名：perk、特性查询）

输出顺序（用户规格）：
    1. 特性本体：名称 + 类型 + 官方描述（displayProperties.description）
    2. 全部拥有该特性的武器：图标 + 名称 + 稀有度 + 类型（**不截断**）

数据链路（全在本地 Manifest，不碰 Bungie 接口，因此无需绑定）：
    · 窄表 item_name_index 找同名插件定义（普通特性 / 强化特性各一条）；
    · gear_catalog 的持久反向索引（插件 hash → 武器 hash，扫描一次落盘）反查武器。

失败语义：找不到特性给一句人话（并提示别把 perk 名写成武器名）；
渲染失败回纯文本清单，绝不「指令发了没反应」。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from nonebot import on_command
from nonebot.adapters.qq import Message, MessageSegment
from nonebot.adapters.qq.event import MessageEvent
from nonebot.log import logger
from nonebot.params import CommandArg

from core import config, gear_catalog, image_cache, img_renderer, manifest_db

perk_cmd = on_command("perk查询", aliases={"perk", "特性查询"}, priority=10, block=True)


@perk_cmd.handle()
async def handle_perk_query(event: MessageEvent, arg: Message = CommandArg()) -> None:
    """处理 /perk查询 关键词：特性资料 + 可获得该特性的武器。"""
    keyword = str(arg).strip()
    if not keyword:
        await perk_cmd.finish(Message("用法：/perk查询 特性名，例如 /perk查询 回转弹药"))
        return

    if not manifest_db.manifest_ready():
        await perk_cmd.finish(
            Message("本地武器库还没就绪（首次启动正在后台下载 Manifest），稍后再试。")
        )
        return

    try:
        perks = await gear_catalog.find_perks(keyword)
        if not perks:
            await perk_cmd.finish(
                Message(
                    f"本地数据里找不到特性「{keyword}」。\n"
                    "注意这里查的是**特性/框架名**（如 回转弹药、亡命之徒），不是武器名。"
                )
            )
            return
        data = await _build_card_data(keyword, perks)
    except manifest_db.ManifestNotReady:
        await perk_cmd.finish(Message("本地武器库还没就绪，稍后再试。"))
        return
    except Exception as exc:  # noqa: BLE001 - 任何异常都不能让指令静默
        logger.exception(f"[perk查询] 组装卡片数据异常 | {type(exc).__name__}: {exc}")
        await perk_cmd.finish(Message("查询出错了，稍后再试试。"))
        return

    fallback = str(data.get("text_fallback") or "特性数据获取异常")
    try:
        png: bytes = await img_renderer.render_template(
            "perk_card.html",
            _trim(data),
            width=config.IMG_RENDER_WIDTH,
            timeout=config.IMG_RENDER_TIMEOUT,
        )
    except img_renderer.RenderError as exc:
        logger.error(f"[perk查询] 卡片渲染失败，回退纯文本 | {exc}")
        await perk_cmd.finish(Message(fallback[:900]))
        return

    # ⚠️ QQ 适配器发本地字节必须用 file_image(bytes, 文件名)
    await perk_cmd.finish(Message([MessageSegment.file_image(png, "perk_card.png")]))


async def _build_card_data(keyword: str, perks: list[dict[str, Any]]) -> dict[str, Any]:
    """把插件定义 + 反查到的武器组装成模板数据。"""
    primary = perks[0]
    display = primary.get("displayProperties") or {}
    name = (display.get("name") or keyword).strip()
    perk_type = (primary.get("itemTypeDisplayName") or "特性").strip()
    desc = (display.get("description") or "").strip()

    weapons = await gear_catalog.weapons_with_perk(
        [gear_catalog.to_unsigned_hash(p.get("hash")) for p in perks]
    )
    total = len(weapons)
    visible = weapons[: gear_catalog.RENDER_LIMIT]
    await _attach_icons(visible)

    icon_src = ""
    icon_relative = display.get("icon") or ""
    if icon_relative:
        local = await image_cache.ensure_icon(icon_relative)
        icon_src = Path(local).as_uri() if local else ""

    chips = [perk_type]
    if total:
        chips.append(f"{total} 把武器可拥有")
    if len(perks) > 1:
        chips.append("含强化特性")

    data: dict[str, Any] = {
        "title": name,
        "subtitle": desc[:40] if desc else "特性资料",
        "chips": chips,
        "screenshot_src": "",
        "perk_type": perk_type,
        "icon_src": icon_src,
        "name": name,
        "desc": desc or "（本地数据没有该特性的官方描述）",
        "weapons": visible,
        "total": total,
        "truncated": total > len(visible),
        "footer_left": "机灵大哥 · 数据来自本地 Manifest",
        "footer_right": "PERK · lookup",
        "text_fallback": (
            f"【{name}】{perk_type}\n{desc or '（无描述）'}\n"
            + ("可获得该特性的武器：" + "、".join(w["name"] for w in weapons[:20]) if weapons else "没有武器可拥有该特性")
        ),
    }
    return data


async def _attach_icons(rows: list[dict[str, Any]]) -> None:
    """把武器图标批量落地为 file:// URL（失败留空 → 模板走首字徽标）。"""
    wanted = [r.get("icon") for r in rows if r.get("icon")]
    mapping = await image_cache.ensure_many(wanted, image_cache.KIND_ICONS) if wanted else {}
    for row in rows:
        local = mapping.get(row.get("icon") or "")
        row["icon_src"] = Path(local).as_uri() if local else ""
        row.pop("icon", None)


def _trim(data: dict[str, Any]) -> dict[str, Any]:
    """渲染入口兜底：缺字段补空值，避免 StrictUndefined 把卡打死。"""
    data.setdefault("icons_missing", [])
    return data
