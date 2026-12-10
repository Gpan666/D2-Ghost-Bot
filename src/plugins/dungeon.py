# -*- coding: utf-8 -*-
"""机灵大哥 · /地牢 —— 全地牢 × 全难度生涯卡片。

    /地牢   （别名：dungeon）

与 /raid 完全同构（同一份 activity_catalog 组装逻辑、同一套模板布局），
只差三处：模式码 82、模板 dungeon_card.html、文案「地牢」。
刻意不抽公共插件基类 —— 两个文件各百余行，抽基类的间接成本高于复用收益，
且两卡后续大概率各自演化（比如地牢加单人无暇里程碑）。

数据链路见 core/activity_catalog.py 的模块注释。

建档完成**自动补推**（2026-10-14 第四次修订，用户规格）：与 /raid 完全同构 ——
首查入队（`resolve_card_target` → `core/pending_push`），档案建好后由
`guardian._build_one` 的钩子补推数据图，用户不需要再手动查一次。
第七次修订（2026-10-14）：超 5 分钟被动窗口时落库到查询者本人，改由本指令处理器
在开头调 `pending_push.deliver_pending_for(qq_id)` 补发。

⚠️ **kind 命中就 return**（2026-10-14 生产事故修复）：补发的图与本次要出的图是
同一份数据（同玩家 / 同 kind / 档案已 ACTIVE），内容必然一致。第七次修订删掉
`already_pushed` 时漏了这一层，导致用户重查时连收两张一样的卡（生产实测：
补发 336797 bytes + 本次 329KB，都是 800×3010 的长卡）。
旧的 `already_pushed` 跳过分支已随之删除。
"""

from __future__ import annotations

from typing import Any

from nonebot import on_command
from nonebot.adapters.qq import Message, MessageSegment
from nonebot.adapters.qq.event import MessageEvent
from nonebot.log import logger
from nonebot.params import CommandArg

from core import (
    activity_catalog,
    config,
    guardian_card,
    img_renderer,
    manifest_db,
    pending_push,
)
from core.activity_catalog import KIND_DUNGEON
from core.bungie_api import ResourceNotFoundError
from core.bungie_oauth import BungieError

dungeon_cmd = on_command("地牢", aliases={"dungeon"}, priority=10, block=True)


@dungeon_cmd.handle()
async def handle_dungeon(event: MessageEvent, arg: Message = CommandArg()) -> None:
    """处理 /地牢 [名字#数字]：目录 × 历史 → 一张长卡。"""
    qq_id = event.get_user_id()

    if not manifest_db.manifest_ready():
        await dungeon_cmd.finish(
            Message("本地武器库还没就绪（首次启动正在后台下载 Manifest），稍后再试。")
        )
        return

    # 先把「建档超 5 分钟窗口而落库」的待发图补掉（用户上次查的、还没拿到的那张）。
    # ⚠️ 2026-10-14 生产事故修复（「建档后重查收到两张一样的图」）：
    #    补发的那张图与「本次查询正常出的图」是**同一个玩家、同一个 kind、同一份
    #    档案数据** ⇒ 内容必然一致（生产实测：补发 336797 bytes / 本次 329KB，
    #    都是 800×3010 的长卡）。所以 **kind 命中时必须直接 return**，
    #    否则用户连收两张一模一样的卡。
    #    判据用「kind 集合」而非「有无补发」：若落库的是 /raid 的图、本次发 /地牢，
    #    补发了 raid 图之后本次 /地牢 仍要正常出图（用户没拿到地牢那张）。
    if KIND_DUNGEON in await pending_push.deliver_pending_for(str(qq_id)):
        return

    try:
        target = await activity_catalog.resolve_card_target(
            str(arg), qq_id, KIND_DUNGEON, "dungeon"
        )
    except ResourceNotFoundError as exc:
        # 404：档案不存在 / 平台不对 / 游戏数据为私密 —— 与「接口炸了」区分开
        logger.warning(f"[dungeon] Bungie 资源不存在 | {exc}")
        await dungeon_cmd.finish(
            Message("Bungie 上找不到这个档案的数据（可能未公开或平台不符），无法统计。")
        )
        return
    except BungieError as exc:
        logger.warning(f"[dungeon] 数据获取失败 | {exc}")
        await dungeon_cmd.finish(Message(f"查询失败：{exc}"))
        return
    except Exception as exc:  # noqa: BLE001 - 任何异常都不能让指令静默
        logger.exception(f"[dungeon] 解析查询目标异常 | {type(exc).__name__}: {exc}")
        await dungeon_cmd.finish(Message("查询出错了，稍后再试试。"))
        return

    # 数据没就绪（档案还在建）⇒ **不出数据图**（同 /raid；见 guardian.is_data_pending）。
    # ⚠️ 第十一次修订（2026-10-14，用户规格「只需要一次，就是在数据出来后回复，
    #    然后这个回复就是@发指令的这个人」）：/地牢 是 push 类 —— 建档完成后的
    #    **带 @ 数据图**就是那次查询的唯一回复，本轮**静默返回**。只有「push 没
    #    排上队（enqueue 失败）」这种兜底情况才补一句纯文本，绝不静默无响应。
    # ⚠️ finish() 刻意放在 try 之外：FinishedException 放进 `except Exception` 的 try
    #    里会被误接住，反而多回一句「查询出错了」。
    if target.get("data_pending"):
        if not target.get("push_queued") and not target.get("building_card_sent"):
            await dungeon_cmd.finish(
                Message(guardian_card.pending_hint_text(target["display_name"]))
            )
        return

    # ⚠️ 第七次修订：原先的 `already_pushed` 跳过分支已删除（同 /raid；改由开头的
    # `deliver_pending_for` kind 命中 return 承担）。走到这里说明本轮没有补发
    # 同 kind 的落库图，按用户规格「然后正常响应本次查询」照常出图。
    try:
        data = await activity_catalog.build_card_data_for_member(
            target["membership_type"],
            target["membership_id"],
            target["display_name"],
            KIND_DUNGEON,
            access_token=target["access_token"],
        )
    except ResourceNotFoundError as exc:
        # 404：档案不存在 / 平台不对 / 游戏数据为私密 —— 与「接口炸了」区分开
        logger.warning(f"[dungeon] Bungie 资源不存在 | {exc}")
        await dungeon_cmd.finish(
            Message("Bungie 上找不到这个档案的数据（可能未公开或平台不符），无法统计。")
        )
        return
    except BungieError as exc:
        logger.warning(f"[dungeon] 数据获取失败 | {exc}")
        await dungeon_cmd.finish(Message(f"查询失败：{exc}"))
        return
    except Exception as exc:  # noqa: BLE001 - 任何异常都不能让指令静默
        logger.exception(f"[dungeon] 组装卡片数据异常 | {type(exc).__name__}: {exc}")
        await dungeon_cmd.finish(Message("查询出错了，稍后再试试。"))
        return

    try:
        png: bytes = await img_renderer.render_template(
            "dungeon_card.html",
            _trim(data),
            width=config.IMG_RENDER_WIDTH,
            timeout=config.IMG_RENDER_TIMEOUT,
        )
    except img_renderer.RenderError as exc:
        logger.error(f"[dungeon] 卡片渲染失败 | {exc}")
        await dungeon_cmd.finish(Message("卡片渲染失败，稍后再试。"))
        return

    await dungeon_cmd.finish(
        Message([MessageSegment.file_image(png, "dungeon_card.png")])
    )


def _trim(data: dict[str, Any]) -> dict[str, Any]:
    """渲染入口的最外层兜底：缺字段时补空串，避免 StrictUndefined 把卡打死。"""
    data.setdefault("screenshot_src", "")
    data.setdefault("banner_cover_src", "")
    data.setdefault("chips", [])
    return data


# ---------------------------------------------------------------------------
# 建档完成后的补推（2026-10-14 第四次修订）——注册给 core/pending_push
# ---------------------------------------------------------------------------
async def _build_push_png(job: dict[str, Any]) -> bytes:
    """补推路径：与命令处理器同一套组装 + 同一个模板，图完全一致。"""
    data = await activity_catalog.build_card_data_for_member(
        job["membership_type"],
        job["membership_id"],
        job["display_name"],
        KIND_DUNGEON,
        access_token=job.get("access_token", ""),
    )
    return await img_renderer.render_template(
        "dungeon_card.html",
        _trim(data),
        width=config.IMG_RENDER_WIDTH,
        timeout=config.IMG_RENDER_TIMEOUT,
    )


pending_push.register_builder(KIND_DUNGEON, _build_push_png)
