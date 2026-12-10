# -*- coding: utf-8 -*-
"""机灵大哥 · 建档卡片的事件桥接（2026-10-15 第十二次修订）。

三件事：

  ① 事件桥接（本插件存在的主要理由，**模块加载时注册一次**）
     建档图片卡片由 **core 层** 发：`core/activity_catalog.resolve_card_target`
     拉起构建后调 `guardian_card.maybe_send_building_card(...)`，**按被查询目标**
     发卡 —— 查别人时卡片写的是被查的那个人的名字。
     但 core 不许 import 适配器（分层约束：core/ 下没有任何 nonebot.adapters 引用），
     所以本插件把两件实现交给 core：
       · `register_event_provider(_provide_event)` —— 「当前在处理哪条消息」；
       · `register_sender(_send_building_card)`    —— 「怎么把卡片发出去」。
     core 在命令处理器里惰性调用前者，拿到当前事件（读到的一定是当前这条消息），
     再交给后者发送。
     ⚠️ 第十一次修订：**push 类指令（/raid、/地牢，注册过 builder）不再发
     建档卡片** —— 数据图（引用发指令者）就是那次查询的唯一回复。建档卡片
     只保留给**非 push 类**指令（它们的卡片不依赖档案，没有「数据出来后
     主动发图」这回事，卡片是唯一的进度反馈）。

  ② 「正在建档，请稍等」的引用回复（2026-10-14 第七/八次修订）
     建档卡片本轮已发过、用户又发指令查同一个正在建档的玩家 ⇒ core 调
     `_send_progress_reply`：用 `MessageSegment.reference(event.id)` **引用用户这条
     查询消息**回一句进度，60 秒防刷屏，不用 @。适配器不支持引用 ⇒ 降级纯文本。
     ⚠️ 第十一次修订：push 类指令不再触发这条（连卡片一起不发，见 ①）。

  ③ 档案就绪通知（**已删除**，2026-10-14 第十一次修订）
     用户规格「只需要一次，就是在数据出来后回复，然后这个回复就是@发指令的
     这个人」⇒ 一次建档查询只发**一条**机器人消息：数据出来时的数据图。
     原先的「就绪通知」（用户下次发指令时引用回复一句『档案已建档完成 ✅』）
     是第二条消息，已整体移除（matcher、消费、`guardian.notify_key` /
     `take_ready_notice` / `clear_ready_notice` 一并删除）。

  ④ 建档完成后的补推（第十/十一/十二/十三次修订）
     **第十二次修订（2026-10-15 生产实测驱动）**：建档完成那一刻，**先被动
     回复用户发指令的那条消息**（job 里带着原 event，同进程内 `Bot.send(
     event, [reference, file_image])` ⇒ 适配器带原 msg_id = 被动回复）。
     能不能发由 QQ 服务端判定（5 分钟窗口 / 同 msg_id 5 次上限），
     **不写死时钟**。为什么不是「直接主动发」（第十/十一次修订的做法）：
     主动消息要群主在群设置里开「机器人主动在群聊内发言」—— 2026-10-15
     生产实测，未开权限的群主动必被拒（40034105），而**被动回复不需要任何
     群设置**；且预热过的账号常常 1~2 分钟就建完档，窗口内被动直接送达，
     根本不该惊动主动消息。
     **第十三次修订（2026-10-15，用户实测「@ 乱码」驱动）：消息段改用
     `message_reference`「引用回复」**（`[reference(msg_idx), file_image]`），
     取代 v11 的 `text('<qqbot-at-user id="…" />')`。原因：新版 v2 文档把
     发送侧 msg_type 收敛为 0 文本/2 Markdown/7 富媒体，并写明 `content`
     「msg_type=0 时为全文」⇒ 带图的消息是 msg_type=7，其内容字段是 `media`，
     塞进 `content` 的 @ 标签**不在任何受支持字段里**，被原样显示成乱码。
     而 `message_reference` 官方明确「填写后以引用形式展示」，且**官方示例就是
     msg_type=7 + media + message_reference** ⇒ 图片消息可以带引用。
     ⚠️ 绝不走 markdown 段：msg_type=2 优先级更高 ⇒ 图片被直接丢掉
     （2026-10-14 第二次修订实测的坑），且 markdown 内图片要公网 URL。
     级联：**被动回复（原消息）→ 主动消息（send_to_group 不带 msg_id，兜底
     通道：窗口已过 / 重启丢了 event 时才用，**不带引用段**）→ 落库待发**。
     每一步失败都**不重试本步**，直接落下一步；主动也失败（群未开启设置 /
     用户关闭允许 / 超频）⇒ 把「该给谁发什么图」记到**查询者本人**的 KV，
     等查询者下次发 /raid 或 /地牢 时补发 —— 补发走**被动回复**（当前消息的
     新鲜 msg_id，同样带引用），**绝不重试主动**（生产事故：补发又试一次主动，
     同样被拒，用户永远收不到图）。

为什么本插件**不自己**发建档卡片（第一版的坑，用户实测反馈）
----------------------------------------------------------
第一版在这里（priority=1 matcher）直接看「用户**自己绑定档案**」的状态并抢发卡片，
结果「查别人的 ID 永远不出卡」：
  · 真正在建档的是**被查询目标**，目标要到命令处理器里才解析出来；
  · 命令处理器用 `finish()`（block=True）收尾，NoneBot 会抛 StopPropagation 掐掉
    后续所有 matcher —— 「priority=1 先登记、低优先级 matcher 再补发」这条路根本
    走不通（低优先级 matcher 不会被执行）；
  · priority=1 时插件还不知道这条消息查的是谁，抢发就会把**被查询目标**的卡片顶掉
    （`_EVENT_CARD_SENT`：一条消息只允许一张建档卡片）。
⇒ 卡片只在「解析出目标之后」发。本插件只负责把事件递过去，不发卡。

⚠️ 为什么用「提供者」而不是自己 set 一个 ContextVar（2026-10-14 读源码后改的）
---------------------------------------------------------------------------
最初想把事件放进自建 ContextVar（priority=1 的 matcher 里 set，命令处理器里读）。
读了 nonebot 2.5.0 源码才发现**不成立**：`handle_event` 是按优先级分组、每组用
`anyio` task group 的 `start_soon` **并发**跑 matcher 的（nonebot/message.py），
每个 matcher 一个独立 task、各自复制上下文 ⇒ **兄弟 matcher 之间 ContextVar 不互通**。
改成读 NoneBot **自己**的 `current_bot` / `current_event`：`Matcher.simple_run` 用
`ensure_context` 在**处理本消息的那个 task 里** set 好
（nonebot/internal/matcher/matcher.py:810-820），而命令处理器是它的下游调用，
所以 `resolve_card_target` 里读到的一定是当前这条消息，不会串台。
（容器实测版本 = nonebot2 2.5.0：日志 `nonebot:run:336` / `nonebot:load_plugin:187`
与 wheel 行号逐一对上。）

为什么不违反「非指令消息一律不回复」铁律（plugins/README.md）：
  1. matcher 的 `rule` 要求消息以 `/` 开头 —— 纯闲聊根本不触发本 matcher；
  2. ⚠️ 第十一次修订：本 matcher 现在**什么都不发**（就绪通知已删除），
     保留仅为不改注册结构；它 block=False，绝不干扰任何指令处理；
  3. priority=1 抢在所有指令 matcher（priority=10, block=True）之前跑，
     否则会被它们的 block=True 挡住；block=False 不拦任何指令；
  4. 只用 `bot.send()`，不抛控制流异常，绝不干扰后面的指令处理。
"""

from __future__ import annotations

from typing import Any

from datetime import datetime, timezone

from nonebot import on_message
from nonebot.adapters.qq import Bot, Message, MessageSegment
from nonebot.adapters.qq.event import MessageEvent
from nonebot.log import logger
from nonebot.matcher import current_bot, current_event

from core import guardian, guardian_card, pending_push
from core.database import get_session

#: QQ 官方适配器的群消息事件类名（@ 只在群里有意义；私聊没有 @ 语义）
_GROUP_EVENT_NAMES = ("GroupMessageCreateEvent", "GroupAtMessageCreateEvent")


def _is_command(event: MessageEvent) -> bool:
    """指令消息判定：正文（去空白）以 `/` 开头。

    官方适配器会把群聊的 @ 段落摘掉，所以正文就是用户实际输入
    （如 "/raid"）；非指令消息（纯聊天）返回 False，matcher 不触发。
    """
    try:
        return event.get_plaintext().strip().startswith("/")
    except Exception:  # noqa: BLE001 - 取不到文本按非指令处理
        return False


def _is_group_event(event: MessageEvent) -> bool:
    """是否群消息（保留给诊断/未来扩展；当前发卡不再用 @，所以不参与发送）。"""
    try:
        from nonebot.adapters.qq.event import GroupMessageCreateEvent

        if isinstance(event, GroupMessageCreateEvent):
            return True
    except Exception:  # noqa: BLE001 - 适配器结构变化不该影响通知
        pass
    return type(event).__name__ in _GROUP_EVENT_NAMES


# ⚠️ 为什么不 @ 任何人、改用**引用回复**（2026-10-15 第十三次修订，生产实测 + 新版 v2 文档）
# ---------------------------------------------------------------------------
# 症状（用户实测）：「机器人被动回复发乱码 `<qqbot-at-user id="9003D9455…" />`」
#   —— 标签被当普通文字原样显示。
# 根因（**新版 v2 文档** + 适配器 1.7.2 源码，两处都对得上）：
#   1. 新版 v2 文档「消息类型」把**发送侧**的 msg_type 收敛成三种：
#          0 文本(`content`) / 2 Markdown(`markdown`) / 7 富媒体(`media`)
#      并明确写：`content`「**msg_type=0 时为全文**」。⇒ msg_type=7 的内容字段是
#      `media`，塞进 `content` 的 @ 标签**不在任何受支持的内容字段里**，只能被当
#      普通文字原样显示。这正是用户看到的现象。
#   2. 旧文档（`trans/text-chain`，2024-06 更新）声称「群聊**图文消息**支持
#      `<qqbot-at-user id="" />`」——该页**已不在新版 v2 文档导航里**，属被淘汰的旧
#      说法。v11 依据它 + 「HTTP 200」误判为可行（200 只代表接口收下了，不代表
#      客户端渲染了）。
#   3. 适配器 `bot.py::send_to_group` 的 msg_type 仍是**按优先级挑一个**：
#          markdown/keyboard → 2 ；file_image 等媒体 → 7 ；都没有 → 0
#      markdown 判定**排在媒体之前** ⇒ 带 markdown 就 `media=None`、**图片被丢掉**。
#   ⇒ 「@ 标签 + 卡片图」在**一条** QQ 群消息里**做不到**（要 @ 就没图，要图就没 @）。
# 决策（用户 2026-10-15 选定）：**去掉 @ 标签，改成「引用回复」**。
#   新版 v2 文档「发送群聊消息」有 `message_reference` 字段：「引用回复。填写后以
#   引用形式展示，关联上下文」，且**官方示例就是 msg_type=7 + media +
#   message_reference** —— 图片消息完全支持引用。引用用户（非机器人）消息时，
#   `message_id` 取事件 `MessageScene.ext` 里的 `msg_idx`（见 `_user_reference_id`）。
#   ⇒ 一条图片消息 + 引用用户那条指令 = 视觉上明确指向发指令的人，且**没有乱码**。
# 如果将来真要恢复真 @：只能走 markdown（msg_type=2），而 markdown 内的图片必须是
#   **公网可访问的 URL**（官方：平台会下载转存该资源）——本地字节流做不到。
_AT_SUPPORTED = False


def _user_reference_id(event: MessageEvent) -> str:
    """取「引用用户这条消息」所需的 message_id（新版 v2 文档规定）。

    官方（api-v2 · 发送群聊消息 · `MessageReference`）：
      · 引用**非机器人发的消息** ⇒ `message_id` 取消息事件 `MessageScene` 的 `ext`
        数组里的 `msg_idx` 字段（形如 `REFIDX_xxxx==`）；
      · 引用**机器人自己发的消息** ⇒ 取发消息响应 `ext_info.ref_idx`。
    这里只引用用户的指令消息，所以读 `message_scene.ext`。

    ⚠️ 取不到就返回空串 —— **宁可不引用，也绝不发一个无效的 `message_reference`**：
    那会让整条消息发送失败（40034024「请求参数 msg_id 无效或越权」），用户连图都
    收不到。缺引用只是少了「引用条」，图照样送达。
    """
    try:
        scene = getattr(event, "message_scene", None)
        for ext in getattr(scene, "ext", None) or []:
            if isinstance(ext, str) and ext.startswith("msg_idx="):
                return ext.partition("=")[-1].strip()
    except Exception:  # noqa: BLE001 - 事件结构变化不该影响发送
        pass
    return ""


async def _send_building_card(bot: Bot, event: MessageEvent, payload: dict) -> None:
    """core 层要发建档卡片时调这个（由 `guardian_card.register_sender` 注册）。

    payload = {display_name, minutes, scene, png(bytes), text}。
    `png` 为空表示渲染失败 ⇒ 用 `text` 降级（信息等价：游戏 ID + 分钟数，绝不静默）。

    ⚠️ 消息里**只有图片段（或降级时的纯文本段）**，不带任何 @ 段 —— 见上面的说明。
    """
    if payload.get("png"):
        await bot.send(
            event, Message([MessageSegment.file_image(payload["png"], "building_card.png")])
        )
        return
    await bot.send(event, Message(str(payload.get("text") or "")))


#: 只认「/ 开头」的消息（指令消息）；block=False 不拦其他 matcher
# ⚠️ 第十一次修订（2026-10-14）：「档案就绪通知」matcher 已整体删除 ——
# 用户规格「只需要一次，就是在数据出来后回复」⇒ 一次建档查询只发**一条**
# 消息（引用发指令者的数据图），不再有「重发指令才触发的文字通知」这第二条。
notice_matcher = on_message(rule=_is_command, priority=1, block=False)


@notice_matcher.handle()
async def handle_guardian_lifecycle(bot: Bot, event: MessageEvent) -> None:
    """（占位）第十一次修订后本 matcher 不再发任何东西。

    保留 matcher 是为了不改 NoneBot 的注册结构（block=False 不拦任何指令）；
    其内不再消费任何状态 —— 就绪通知机制已删除（见模块文档第 ③ 节）。
    """
    return


def _provide_event() -> tuple[Bot, MessageEvent] | None:
    """回答 core 的「当前在处理哪条消息」（core 不 import 适配器，所以由这里答）。

    读 NoneBot 自己的上下文变量 —— `Matcher.simple_run` 用 `ensure_context` 在
    处理本消息的 task 里 set 好 `current_bot` / `current_event`，命令处理器
    （`resolve_card_target`）是它的下游调用，因此这里拿到的一定是当前这条消息。
    CLI / 定时任务里这两个变量没有值，`get()` 抛 LookupError ⇒ 返回 None ⇒ core 不发卡。
    """
    try:
        return current_bot.get(), current_event.get()
    except LookupError:
        return None


async def _send_progress_reply(bot: Bot, event: MessageEvent, payload: dict) -> None:
    """core 要回「正在建档，请稍等」时调这个（**引用回复**用户本次的查询消息）。

    引用回复用适配器原生的 `MessageSegment.reference(msg_id)` —— 官方适配器支持
    （`Reference.__str__` 是 `<reference:<id>>`，只在作为**消息段**时才有效）。

    ⚠️ 若构造或发送失败（适配器不认这个段 / 接口拒收），**降级为纯文本** ——
    绝不能把 `<reference:...>` 这种原始标签当文本发给用户（那正是以前 @ 标签
    翻车的同类事故）。也**不加 @ 标签文本**（msg_type=7 不解析它，见模块文档）。
    """
    text = str(payload.get("text") or "正在建档，请稍等")
    msg_id = str(payload.get("msg_id") or "")
    if msg_id:
        try:
            ref = MessageSegment.reference(msg_id)
            await bot.send(event, Message([ref, MessageSegment.text(text)]))
            return
        except Exception as exc:  # noqa: BLE001 - 引用失败 ⇒ 纯文本降级
            logger.warning(
                f"[guardian_notice] 引用回复失败，降级纯文本 | "
                f"{type(exc).__name__}: {exc}"
            )
    await bot.send(event, Message(text))


async def _send_ready_notice(
    bot: Bot, event: MessageEvent, notice: dict, qq_id: str
) -> None:
    """⚠️ 已删除（第十一次修订）：见模块文档第 ③ 节。

    用户规格「只需要一次，就是在数据出来后回复」⇒ 一次建档查询只发**一条**
    消息（引用发指令者的数据图），就绪文字通知整体移除。
    """
    raise NotImplementedError("就绪通知已删除（第十一次修订）")


# --- 模块加载时注册（只注册一次；core 只在有消息上下文时才会调用它们）---
guardian_card.register_event_provider(_provide_event)
guardian_card.register_sender(_send_building_card)
guardian_card.register_progress_sender(_send_progress_reply)


# ---------------------------------------------------------------------------
# 建档完成后的补推（2026-10-14 第四次修订；第六次修订改为「被动优先 + 落库待发」）
# ---------------------------------------------------------------------------
# > 「假设我用 /raid 查询其他人的数据，建档，然后完成后，把这个数据图片发出来，
# >   而不是什么都不发。」「/raid 只是举例，要所有不授权就可以查询的模块都要这样。」
#
# 队列与「谁来生成图」都在 core/pending_push（各指令自己 register_builder）；
# 这里只负责**怎么发出去**。
#
# ✅ 主动消息已可用（2026-06-22 官方开放 + 2026-10-14 实测）
# ---------------------------------------------------------
# 群主在群设置里开启「机器人主动在群聊内发言」后，机器人可对该群下发主动消息：
# 不带 msg_id 的 `send_to_group(group_openid, message)` 即主动消息（适配器原生
# 支持，见 bot.py::send_to_group —— msg_id/msg_seq 省略时 exclude_none 掉）。
# 实测（2026-10-14 晚，生产群 C7A2DFE5…）：纯文本 / 富媒体全链路（base64 上传
# file_info → msg_type=7）均 200，连续 5 条间隔 3s 未触发频控与月度额度
# （「每月 4 条」旧说法已过时；频控 = 单群 20 qpm）。
# ⇒ **第十二次修订起，建档完成先被动回复用户发指令的那条消息**（job 里带着
# 原 event，同进程内 `bot.send(event, ...)` 即被动回复；能否发由服务端判），
# 不再默认主动发；主动消息降级为**兜底**（被动失败：窗口已过 / 重启丢 event）。
# 2026-10-15 生产实测：未开「主动消息」权限的群里主动必被拒（40034105），
# 而被动回复不需要任何群设置 ⇒ 「主动优先」在那些群里等于不送达。
# 主动也失败（群未开启设置 / 用户关闭「允许主动发送」/ 超频）⇒ **不重试**，
# 回落**落库待发**：把「该给谁发什么图」记到**查询者本人**的 KV
# （core/guardian.pending_img_*），等查询者下次发 /raid 或 /地牢 时补发。
# ⚠️ 第七次修订：补发**不再挂在任意消息上** —— 改由 /raid、/地牢 这两个指令自己的
# 处理器调 `pending_push.deliver_pending_for(openid, bot, event)` 顺手补发（那时
# 一定在新的 5 分钟被动窗口内）。理由：在无关指令里突然收到一张旧图，观感很怪；
# 而这两个模块的数据图本来就依赖建档数据，补给用户正是他要的。


async def _send_pending_push(job: dict, png: bytes) -> str:
    """把补推的数据图发出去（由 `pending_push.register_sender` 注册）。返回通道名。

    **第十二次修订（2026-10-15 生产实测）—— 先被动回复原消息，主动仅兜底**：
    2026-10-15 生产实测：用户在**未开「主动消息」权限的群**里 /raid 空参
    （查自己已绑定的账号）⇒ 建档 73 秒完成 ⇒ 主动发图被群拒收
    （40034105）⇒ 落库等下次发言。问题：73 秒远在 5 分钟被动窗口内，
    **本来完全可以被动回复用户发指令的那条消息**，根本不需要主动消息。
    ⇒ 发送级联改成（每步失败**不重试本步**，直接落下一步）：

      0. `force_passive=True`（落库补发通道）⇒ **只走被动回复**，用当前消息的
         新鲜 msg_id。2026-10-14 生产事故：微风的晴天#7116 的主动发送被群
         设置拒收（40034105）后，补发路径又试了一次主动（23:30:20 第二次
         40034105），用户永远收不到图 ⇒ 补发**绝不重试主动**。
      1. **被动回复用户发指令的那条消息**（job 里的原 event 还在手，同进程内
         `bot.send(event, ...)` ⇒ 适配器自动带原 msg_id/msg_seq）。窗口判定
         （5 分钟 / 同 msg_id 5 次上限）交给 QQ 服务端，**不写死时钟**。
         预热过的账号经常 1~2 分钟就建完档 ⇒ 这是绝大多数情况的送达方式，
         且不消耗主动额度、不依赖任何群设置。
         1a. 先带**引用段**（见下）；被服务端拒收 ⇒ 1b 退回不带引用再试一次
             （**图必须送到**，引用只是锦上添花）。
      2. **主动消息兜底**（被动失败：窗口已过 / 重启丢了 event / 服务端拒收）：
         `send_to_group(group_openid, ...)` 不带 msg_id = 主动消息，**不带引用段**
         （主动消息没有可关联的 msg_id）。失败 ⇒ **不重试**，落库待发；
         单聊（无群 openid）不走这一步。

    **引用回复发指令的人（第十三次修订，取代 v11 的 @ 标签）**：消息 =
    `[reference(msg_idx), file_image]` —— 用新版 v2 文档的 `message_reference`
    「引用回复」（官方示例即 msg_type=7 + media + message_reference），把用户那条
    指令引在数据图上，视觉上明确指向发指令的人。
    ⚠️ 绝不把 `<qqbot-at-user id="..." />` 当**文本段**发：msg_type=7 的内容字段是
    `media`，`content` 不在其列 ⇒ 标签被当普通文字原样显示成乱码（v11 的生产事故，
    见模块文档）。引用所需的 `msg_idx` 由 `_user_reference_id` 从事件里取，
    取不到就**不加引用**（绝不发无效 message_reference 拖垮整条消息）。

    成功 ⇒ 返回通道名（`"passive"` 被动回复 / `"active"` 主动发出）；
    失败/无处可发 ⇒ `"deferred"`（已落库）或 `"skipped"`。
    """
    bot = job.get("bot")
    if bot is None:
        return "skipped"

    display_name = str(job.get("display_name") or "")
    kind = str(job.get("kind") or "guardian")
    openid = str(job.get("openid") or "")
    group_openid = str(job.get("group_openid") or "")

    # 消息段：**引用回复**用户发指令的那条消息（新版 v2 文档的 message_reference）
    # + 数据图。⚠️ 绝不放 @ 标签文本段：msg_type=7 的内容字段是 `media`，`content`
    # 不在其列 ⇒ 标签会被当普通文字原样显示（用户实测的乱码）。
    event = job.get("event")

    def _build_segs(with_ref: bool) -> list[Any]:
        """构造消息段；`with_ref=True` 时优先加「引用用户消息」段（被动回复路径）。"""
        out: list[Any] = []
        if with_ref and event is not None:
            ref_id = _user_reference_id(event)
            if ref_id:
                out.append(MessageSegment.reference(ref_id))
        out.append(MessageSegment.file_image(png, f"{kind}_card.png"))
        return out

    # --- 补发通道（`pending_push.deliver` 调用，force_passive=True）---
    # 用**当前消息的新鲜 msg_id** 被动回复（必然在新的 5 分钟窗口内）。
    # ⚠️ 绝不在这里重试主动发送 —— 主动已经被拒过一次（这就是它进了落库
    #    待发的原因），再试一次还是被拒，白烧一次频控额度。
    if job.get("force_passive"):
        if event is None:
            return "skipped"
        try:
            await bot.send(event, Message(_build_segs(True)))
            guardian._log(
                "info",
                f"待补推补发成功（被动回复 + 引用指令消息）| {display_name} | {kind} | "
                f"{len(png)} bytes | 查询者={openid}",
            )
            return "passive"
        except Exception as exc:  # noqa: BLE001 - 被动也失败 ⇒ 交回落库
            guardian._log(
                "warning",
                f"待补推补发失败（被动回复失败，交回落库）| {display_name} | {kind} | "
                f"{type(exc).__name__}: {exc}",
            )
            return "skipped"

    # --- 通道一（第十二次修订）：被动回复**用户发指令的那条消息** ---
    # 建档完成与用户查询是同一进程内的事 ⇒ job 里带着原 event，直接
    # `bot.send(event, ...)`（适配器自动带 msg_id/msg_seq = 被动回复）。
    # 能否发由 QQ 服务端判定（5 分钟窗口 / 同 msg_id 5 次上限）—— 不自己算
    # 时钟（2026-10-15 生产实测：预热账号 73 秒建完档，窗口内被动即可送达；
    # 未开「主动消息」权限的群主动必被拒 40034105，被动却不需要任何群设置）。
    event = job.get("event")
    if event is not None:
        # 1a) 首选：被动回复 + **引用**用户那条指令（视觉上明确指向发指令的人）。
        if _user_reference_id(event):
            try:
                await bot.send(event, Message(_build_segs(True)))
                guardian._log(
                    "info",
                    f"建档完成回复成功（被动回复原消息 + 引用指令消息）| {display_name} | "
                    f"{kind} | {len(png)} bytes | 查询者={openid}",
                )
                return "passive"
            except Exception as exc:  # noqa: BLE001 - 引用段被拒 ⇒ 退回不带引用
                # ⚠️ **图必须送到**，引用只是锦上添花：万一 `message_reference`
                # 被服务端拒收（接口变动 / 极端情况），退回「不带引用」的被动回复
                # 再试一次。同 msg_id 可回 5 次，用掉 2 次无妨。
                guardian._log(
                    "warning",
                    f"带引用的被动回复失败 ⇒ 退回不带引用再试一次（保证图能送达）| "
                    f"{display_name} | {kind} | {type(exc).__name__}: {exc}",
                )
        # 1b) 保底：被动回复（不带引用段）。
        try:
            await bot.send(event, Message(_build_segs(False)))
            guardian._log(
                "info",
                f"建档完成回复成功（被动回复原消息，无引用）| {display_name} | "
                f"{kind} | {len(png)} bytes | 查询者={openid}",
            )
            return "passive"
        except Exception as exc:  # noqa: BLE001 - 超窗/拒收 ⇒ 回落主动，不重试被动
            guardian._log(
                "warning",
                f"建档完成被动回复未成（超窗或服务端拒收），回落主动消息 | "
                f"{display_name} | {kind} | {type(exc).__name__}: {exc}",
            )

    # --- 通道二（兜底）：主动发图到来源群（不带 msg_id = 主动消息）---
    # 富媒体走适配器原生链路：file_image → msg_type=7 → 上传 file_info（群聊上传
    # 接口）→ 发送。file_info 有 TTL，拿到后立即发送，不缓存复用。
    # ⚠️ 主动消息**不带引用段**：`message_reference` 是「被动回复」语境的能力，
    #    主动消息没有可关联的 msg_id，带无效引用会把整条消息拖失败（见
    #    `_user_reference_id` 的说明）。
    if group_openid and openid:
        try:
            await bot.send_to_group(
                group_openid=group_openid, message=Message(_build_segs(False))
            )
            guardian._log(
                "info",
                f"建档完成主动发图成功 | {display_name} | {kind} | "
                f"{len(png)} bytes | 群={group_openid} | 查询者={openid}",
            )
            return "active"
        except Exception as exc:  # noqa: BLE001 - 主动失败 ⇒ 落库待发，不重试
            guardian._log(
                "warning",
                f"建档完成主动发图失败 ⇒ 落库待发，不重试 | {display_name} | {kind} | "
                f"群={group_openid} | {type(exc).__name__}: {exc}",
            )
    elif not group_openid:
        guardian._log(
            "info",
            f"查询来自单聊（无群 openid）⇒ 不尝试主动发送，落库待发 | "
            f"{display_name} | {kind} | 查询者={openid}",
        )

    # --- 落库待发（不重试）---
    if not openid:
        return "skipped"
    try:
        async with get_session() as session:
            await guardian.add_pending_image(
                session,
                openid,
                {
                    "kind": job.get("kind"),
                    "label": job.get("label"),
                    "arg": job.get("arg"),
                    "membership_type": job.get("membership_type"),
                    "membership_id": job.get("membership_id"),
                    "display_name": job.get("display_name"),
                    "access_token": job.get("access_token") or "",
                    "openid": openid,
                    "group_openid": group_openid,
                    "deferred_at": datetime.now(timezone.utc).isoformat(),
                },
            )
    except Exception as exc:  # noqa: BLE001 - 落库失败只能放弃（记日志，不冒泡）
        guardian._log(
            "warning",
            f"待补推落库失败（放弃）| openid={openid} | {exc}",
        )
        return "skipped"
    guardian._log(
        "info",
        f"待补推已落库（主动发送未成功，等用户下次发指令时补发）| "
        f"{display_name} | {kind} | 查询者={openid}",
    )
    return "deferred"


pending_push.register_sender(_send_pending_push)
