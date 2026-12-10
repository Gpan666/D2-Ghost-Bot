# -*- coding: utf-8 -*-
"""机灵大哥 · /raid —— 全突袭 × 全难度生涯卡片。

    /raid   （别名：突袭）

数据链路（core/activity_catalog.py 统一组装，两个副本类指令共用）：
    1. Manifest 全表扫描 DestinyActivityDefinition → 完整突袭目录
       （**每个副本只有 2 个难度行：标准档 / 大师档** —— 标准档含
        标准/普通/传说，大师档含 大师/巅峰；专家、探索者、永恒、最后通牒
        这类后缀既不是难度也不显示，见 core/activity_catalog._SUFFIX_CANON）；
    2. Bungie 活动历史按 activityHash 精确合并 → 玩过的行有数据，
       没玩过的行保留 0 / — —— 这正是需求核心：**没玩过的也要出现在列表里**；
    3. 副本封面（pgcrImage）批量下载到 data/images/activities/，
       同一副本不同难度共用同一张（文件名天然去重）；
    4. 渲染 raid_card.html（800px 宽自适应高，零外部资源）。

失败语义：Bungie 接口失败给一句人话并记日志；渲染失败**必须**回文本，
绝不允许「指令发了没反应」。

建档闸门（2026-10-14 用户规格「必须弄好后才给图」）：目标档案还在建（`data_pending`）
时**不出数据图** —— 构建中的导师列必然读不到，出图就是给用户看一列假 0；此时只发
建档卡片（由 core 的 resolve_card_target 按被查询目标发），等档案 ACTIVE 后再查。

建档完成**自动补推**（2026-10-14 第四次修订，用户规格）：
> 「假设我用 /raid 查询其他人的数据，建档，然后完成后，把这个数据图片发出来，
>   而不是什么都不发。」

`resolve_card_target` 在 `data_pending` 时把这条查询记进 `core/pending_push` 的队列；
档案建好后 `guardian._build_one` 的钩子调 `flush()`，本文件注册的 `_build_push_png`
把图重新组装出来并推给查询者（**被动回复窗口内直接发**）。
⇒ 用户**不需要**再手动查一次。

⚠️ 建档超过 QQ 的 5 分钟被动窗口时（腾讯 2025-04 起已取消「主动消息推送」，
超窗无法主动发），补推会**落库到查询者本人**（`guardian:pendingimg:*`）。
第七次修订（2026-10-14）：补发**不再挂在任意消息上**，改由本指令处理器在开头
调 `pending_push.deliver_pending_for(qq_id)` 顺手补发。

⚠️ **kind 命中就 return**（2026-10-14 生产事故修复）：补发的图与本次要出的图
是同一份数据（同玩家 / 同 kind / 档案已 ACTIVE），内容必然一致。第七次修订删掉
`already_pushed` 时漏了这一层，导致用户重查时连收两张一样的卡（生产实测：
补发 336797 bytes + 本次 329KB，都是 800×3010 的 raid 长卡）。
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
from core.activity_catalog import KIND_RAID
from core.bungie_api import ResourceNotFoundError
from core.bungie_oauth import BungieError

raid_cmd = on_command("raid", aliases={"突袭"}, priority=10, block=True)


@raid_cmd.handle()
async def handle_raid(event: MessageEvent, arg: Message = CommandArg()) -> None:
    """处理 /raid [名字#数字]：目录 × 历史 → 一张长卡。"""
    qq_id = event.get_user_id()
    activity_catalog.timing.reset()
    activity_catalog.timing.step("message")

    if not manifest_db.manifest_ready():
        await raid_cmd.finish(
            Message("本地武器库还没就绪（首次启动正在后台下载 Manifest），稍后再试。")
        )
        return

    # 先把「建档超 5 分钟窗口而落库」的待发图补掉（用户上次查的、还没拿到的那张），
    # 再处理本次查询。
    # ⚠️ 2026-10-14 生产事故修复（「建档后重查收到两张一样的图」）：
    #    补发的那张图与「本次查询正常出的图」是**同一个玩家、同一个 kind、同一份
    #    档案数据** ⇒ 内容必然一致（生产实测：补发 336797 bytes / 本次 329KB，
    #    都是 800×3010 的 raid 长卡）。所以 **kind 命中时必须直接 return**，
    #    否则用户连收两张一模一样的卡。
    #    判据用「kind 集合」而非「有无补发」：若落库的是 /地牢 的图、本次发 /raid，
    #    补发了地牢图之后本次 /raid 仍要正常出图（用户没拿到 raid 那张）。
    if KIND_RAID in await pending_push.deliver_pending_for(str(qq_id)):
        return

    try:
        target = await activity_catalog.resolve_card_target(str(arg), qq_id, KIND_RAID, "raid")
        activity_catalog.timing.step("resolve")
    except ResourceNotFoundError as exc:
        # 404：档案不存在 / 平台不对 / 游戏数据为私密 —— 与「接口炸了」区分开
        logger.warning(f"[raid] Bungie 资源不存在 | {exc}")
        await raid_cmd.finish(
            Message("Bungie 上找不到这个档案的数据（可能未公开或平台不符），无法统计。")
        )
        return
    except BungieError as exc:
        logger.warning(f"[raid] 数据获取失败 | {exc}")
        await raid_cmd.finish(Message(f"查询失败：{exc}"))
        return
    except Exception as exc:  # noqa: BLE001 - 任何异常都不能让指令静默
        logger.exception(f"[raid] 解析查询目标异常 | {type(exc).__name__}: {exc}")
        await raid_cmd.finish(Message("查询出错了，稍后再试试。"))
        return

    # 数据没就绪（档案还在建）⇒ **不出数据图**（2026-10-14 用户规格：不能给 0 数据）。
    # 构建中的导师列必然读不到（构建任务占着 sherpa 的同一把在飞键，见
    # guardian.is_data_pending），此时出图就是给用户看一整列假 0。
    # ⚠️ 第十一次修订（2026-10-14，用户规格「只需要一次，就是在数据出来后回复，
    #    然后这个回复就是@发指令的这个人」）：/raid 是 push 类 —— 建档完成后的
    #    **带 @ 数据图**就是那次查询的唯一回复，本轮**静默返回**，不再发任何
    #    文字/卡片。只有「push 没排上队（enqueue 失败）」这种兜底情况才补一句
    #    纯文本，绝不让用户一条回复都收不到。
    # ⚠️ 这个 finish() 刻意放在 try 之外：FinishedException 属于控制流异常，放进
    #    `except Exception` 的 try 里会被误接住，反而多回一句「查询出错了」。
    if target.get("data_pending"):
        if not target.get("push_queued") and not target.get("building_card_sent"):
            await raid_cmd.finish(
                Message(guardian_card.pending_hint_text(target["display_name"]))
            )
        return

    # ⚠️ 第七次修订：原先的 `already_pushed` 跳过分支已删除（改由开头的
    # `deliver_pending_for` kind 命中 return 承担）—— 那是**补发成功**时的
    # 「本次不再重复出图」。走到这里说明本轮没有补发同 kind 的落库图，
    # 按用户规格「然后正常响应本次查询」照常出图。
    try:
        data = await activity_catalog.build_card_data_for_member(
            target["membership_type"],
            target["membership_id"],
            target["display_name"],
            KIND_RAID,
            access_token=target["access_token"],
        )
    except ResourceNotFoundError as exc:
        # 404：档案不存在 / 平台不对 / 游戏数据为私密 —— 与「接口炸了」区分开
        logger.warning(f"[raid] Bungie 资源不存在 | {exc}")
        await raid_cmd.finish(
            Message("Bungie 上找不到这个档案的数据（可能未公开或平台不符），无法统计。")
        )
        return
    except BungieError as exc:
        logger.warning(f"[raid] 数据获取失败 | {exc}")
        await raid_cmd.finish(Message(f"查询失败：{exc}"))
        return
    except Exception as exc:  # noqa: BLE001 - 任何异常都不能让指令静默
        logger.exception(f"[raid] 组装卡片数据异常 | {type(exc).__name__}: {exc}")
        await raid_cmd.finish(Message("查询出错了，稍后再试试。"))
        return

    try:
        png: bytes = await img_renderer.render_template(
            "raid_card.html",
            _trim(data),
            width=config.IMG_RENDER_WIDTH,
            timeout=config.IMG_RENDER_TIMEOUT,
        )
        activity_catalog.timing.step("render")
    except img_renderer.RenderError as exc:
        logger.error(f"[raid] 卡片渲染失败 | {exc}")
        await raid_cmd.finish(Message("卡片渲染失败，稍后再试。"))
        return

    # ⚠️ QQ 适配器发本地字节必须用 file_image(bytes, 文件名)，不是 image(url)
    # 打点：把 finish() 包进 try/finally —— finish() 发送完会抛 FinishedException 结束
    # 处理，只有 finally 能在「发送真正完成之后」再记一笔，从而量到 QQ 上传耗时。
    try:
        await raid_cmd.finish(
            Message([MessageSegment.file_image(png, "raid_card.png")])
        )
    finally:
        activity_catalog.timing.step("upload")   # 本段 = 渲染完成→QQ 发送返回
        activity_catalog.timing.step("total")    # 累计 = 端到端总耗时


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
    """补推路径：按队列里的目标重新组装卡片并渲染成 PNG。

    与命令处理器走的是**同一套** `build_card_data_for_member` + `raid_card.html`，
    所以补推出来的图和用户当场查出来的图完全一致。
    """
    data = await activity_catalog.build_card_data_for_member(
        job["membership_type"],
        job["membership_id"],
        job["display_name"],
        KIND_RAID,
        access_token=job.get("access_token", ""),
    )
    return await img_renderer.render_template(
        "raid_card.html",
        _trim(data),
        width=config.IMG_RENDER_WIDTH,
        timeout=config.IMG_RENDER_TIMEOUT,
    )


pending_push.register_builder(KIND_RAID, _build_push_png)
