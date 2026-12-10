# -*- coding: utf-8 -*-
"""机灵大哥 · /老九 —— Xur（仄）本周售卖卡片。

    /老九   （别名：xur）

数据链路（core/xur.py 组装）：
    1. GetVendor 2190858386（components=400,402,305）——售卖与属性**必须授权**，
       因此只对已绑定用户开放（复用绑定 token）；
    2. 逐角色拉取按 itemHash 合并（异域护甲 3 职业各 3 件，各在自家职业角色请求里）；
    3. Manifest 反查物品定义与位置，图标落 data/images/items/；
    4. 渲染 lao_jiu_card.html（金主题，复用 base_card.css）。

失败语义：Bungie 接口失败给一句人话；渲染失败**必须**回纯文本售卖列表，
绝不允许「指令发了没反应」。
"""

from __future__ import annotations

import random
from typing import Any

from nonebot import on_command
from nonebot.adapters.qq import Message, MessageSegment
from nonebot.adapters.qq.event import MessageEvent
from nonebot.log import logger

from core import activity_catalog, config, guardian_card, img_renderer, xur
from core.bungie_oauth import BungieError

lao_jiu_cmd = on_command("老九", aliases={"xur"}, priority=10, block=True)

# 仄不在场（HTTP 500 + ErrorStatus=DestinyVendorNotFound，core 层已转成 XurAbsent）
# —— 这是**正常状态**不是故障，给几句有意思的话随机挑，别报「查询失败 HTTP 500」。
_XUR_ABSENT_LINES = (
    "仄这会儿不在店里——三眼外星人有自己的日程。等周五数据刷新后异域货柜重新开摊，届时再来。",
    "查无此人。仄（那个三眼外星人）本周销号了，周五刷新后才会回来摆摊。",
    "仄跑路了，货全拉走了，只留一句：'周五刷新见，带够光珀'。",
    "店里空空的，一个异域货都没有——仄本人也失踪中，周五刷新后再来。",
    "仄不在。这位外星商人来去如风，周五数据刷新后会重新现身。",
)


@lao_jiu_cmd.handle()
async def handle_lao_jiu(event: MessageEvent) -> None:
    """处理 /老九：绑定用户 → 仄的售卖 → 一张金卡。"""
    qq_id = event.get_user_id()

    try:
        # 售卖组件必须授权：resolve_card_target 空参数 = 自己的绑定档案（含 token）
        target = await activity_catalog.resolve_card_target("", qq_id, "xur", "老九")
        if target.get("data_pending"):
            # 档案还在建 ⇒ 不出数据图（建档卡片 /「正在建档，请稍等」已由 resolve_card_target 发出）
            if not target.get("building_card_sent") and not target.get("progress_replied"):
                await lao_jiu_cmd.send(Message(guardian_card.pending_hint_text(target["display_name"])))
            return

        data = await xur.build_xur_card_data(
            target["membership_type"],
            target["membership_id"],
            target["access_token"],
        )
    except BungieError as exc:
        logger.warning(f"[老九] 数据获取失败 | {exc} | error_status={getattr(exc, 'error_status', None)}")
        if getattr(exc, "error_status", None) == "XurAbsent":
            # 仄不在场是正常状态，不报「查询失败 HTTP 500」，给句有意思的话
            await lao_jiu_cmd.finish(Message(random.choice(_XUR_ABSENT_LINES)))
            return
        await lao_jiu_cmd.finish(Message(f"查询失败：{exc}"))
        return
    except Exception as exc:  # noqa: BLE001 - 任何异常都不能让指令静默
        logger.exception(f"[老九] 组装卡片数据异常 | {type(exc).__name__}: {exc}")
        await lao_jiu_cmd.finish(Message("查询出错了，稍后再试试。"))
        return

    fallback = str(data.get("text_fallback") or "仄的售卖数据获取异常")
    try:
        png: bytes = await img_renderer.render_template(
            "lao_jiu_card.html",
            _trim(data),
            width=config.IMG_RENDER_WIDTH,
            timeout=config.IMG_RENDER_TIMEOUT,
        )
    except img_renderer.RenderError as exc:
        logger.error(f"[老九] 卡片渲染失败，回退纯文本 | {exc}")
        await lao_jiu_cmd.finish(Message(fallback))
        return

    # ⚠️ QQ 适配器发本地字节必须用 file_image(bytes, 文件名)，不是 image(url)
    await lao_jiu_cmd.finish(
        Message([MessageSegment.file_image(png, "lao_jiu_card.png")])
    )


def _trim(data: dict[str, Any]) -> dict[str, Any]:
    """渲染入口兜底：缺字段补空值，避免 StrictUndefined 把卡打死。"""
    data.setdefault("banner_icon_src", "")
    data.setdefault("sections", [])
    return data
