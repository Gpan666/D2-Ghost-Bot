# -*- coding: utf-8 -*-
"""建档完成后「把数据图推给查询者」的待推送队列（2026-10-14 第四次修订）。

用户规格（原话）
----------------
> 「假设我用 /raid 查询其他人的数据，建档，然后完成后，把这个数据图片发出来，
>   而不是什么都不发。」
> 「/raid 只是举例，要所有不授权就可以查询的模块都要这样。」

⇒ 机制做成**通用层**：任何「卡片依赖档案」的指令，只要在插件里
`pending_push.register_builder(kind, fn)` 就自动接入 —— 首查时入队、建档完成时补推。
目前接入的是 `/raid` 与 `/地牢`（只有它们的卡片依赖档案里的导师列）。

为什么必须用队列（而不是在命令处理器里 await 建档）
--------------------------------------------------
建档 P95 = 301s ≈ 5 分钟。命令处理器要是 await 完再回，用户要干等 6 分钟；
而且 QQ 的**被动回复窗口只有 5 分钟**（超时报错），等完了那条查询消息的 msg_id
就失效了 —— 这正是第十次修订前「发了建档卡却没下文」的根因。所以：

    命令处理器：当场返回（建档卡片由 guardian_card 发）→ 把「谁查的/查的谁/什么指令」入队
    构建完成钩子（core/guardian._build_one）→ flush() → 后台补推数据图

第十二次修订起，补推**先被动回复原消息**（窗口内直接送达、不依赖群设置），
窗口过了才走主动消息兜底、再不行落库待发（见下面「发送通道」）。

发送通道（第十二/十三次修订，2026-10-15 生产实测后改）
---------------------------------------------------
· **先被动回复原消息（默认通道）**：建档完成那一刻，`plugins/guardian_notice`
  的发送器先 `bot.send(job 里的原 event, ...)` —— 回复用户发指令的那条消息
  （适配器自动带 msg_id/msg_seq = 被动回复）。窗口判定（5 分钟 / 同 msg_id
  5 次上限）交给 QQ 服务端，**不写死时钟**。大多数情况（预热过的账号 1~2
  分钟建完档）这一步就送达，且**不需要群开「主动消息」权限**、不消耗主动额度。
  2026-10-15 生产实测：未开权限的群里主动必被拒（40034105）⇒ 「主动优先」
  在那些群里等于不送达，所以改成**被动优先**。
· **消息内容 = 数据图 + 「引用回复」**（第十三次修订）：发送器用
  `[reference(msg_idx), file_image]` —— 新版 v2 文档的 `message_reference`
  「引用回复」（官方示例即 msg_type=7 + media + message_reference），把用户那条
  指令引在图上，视觉上明确指向发指令的人。
  ⚠️ **不再发 @ 标签文本** `<qqbot-at-user id=.../>`：新版 v2 文档写明 `content`
  「msg_type=0 时为全文」⇒ 带图的消息是 msg_type=7，其内容字段是 `media`，
  塞进 `content` 的标签不在任何受支持字段里，被原样显示成乱码（v11 生产事故）。
· **主动消息（兜底通道）**：被动失败（窗口已过 / 重启丢了 event）才走
  `send_to_group(group_openid, message=[file_image])` —— 不带 msg_id 即主动消息，
  **不带引用段**（主动消息没有可关联的 msg_id，无效引用会拖垮整条消息）。
· **落库待发 → 补发（被动）**：主动发送失败（群未开启设置 / 用户关闭
  「允许主动发送」/ 超频）⇒ 不重试，把「该给谁发什么图」落到**查询者本人**
  的 KV（`guardian:pendingimg:*`）。用户下次发 /raid 或 /地牢 时，
  插件处理器调 `deliver_pending_for` → `deliver`（`force_passive=True`）
  → 发送器走**被动回复**（当前消息的新鲜 msg_id，同样带引用）。
  ⚠️ 补发**绝不重试主动**：主动已经被拒过一次，再试一次还是被拒
  （2026-10-14 生产事故：微风的晴天#7116 二次 40034105，用户永远收不到图）。
· 「只需要一次」（第十一次修订用户规格）：一次建档查询只发**一条**消息 ——
  数据出来时的数据图（引用发指令者）。建档卡片 / 进度提示 / 就绪文字通知都
  **不再**出现（就绪通知机制已删除；建档卡片只保留给非 push 类指令）。

为什么队列放在**内存**里（不落库）
----------------------------------
队列与「构建任务」是**同一个进程内的同一件事**：进程一重启，构建任务就没了
（`recover_stuck` 会把 BUILDING 超时的档案置 EXPIRED），队列留着也无事可做。
而且 job 里持有的 bot / event 本来就无法序列化（event 是适配器对象）。
⇒ 内存队列 + 明确的生命周期（`JOB_MAX_AGE_SECONDS`），不引入无意义的持久化。
（主动消息只需要 group_openid —— 它在 job 里；落库待发的记录也会带上
group_openid，见 plugins/guardian_notice 的 pending 记录字段。）
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Awaitable, Callable

from core import guardian

#: 队列项最长存活。最坏建档 = 单步 180s × 3 次尝试 × 7 阶段 ≈ 21 分钟，留足余量。
JOB_MAX_AGE_SECONDS = 45 * 60

#: 同一目标最多排队条数（防刷：同一个人被反复查询时不要堆爆内存）。
MAX_JOBS_PER_TARGET = 8

#: kind → 「构建数据 + 渲染 PNG」函数。签名 `async fn(job: dict) -> bytes`。
#: 由**插件层**注册（core 不 import 适配器，也不知道各模板长什么样）。
Builder = Callable[[dict[str, Any]], Awaitable[bytes]]
_BUILDERS: dict[str, Builder] = {}

#: 真正的发送器。签名 `async fn(job: dict, png: bytes) -> str`，返回通道名
#: （`"passive"` 被动回复原消息当场发出 / `"active"` 主动消息兜底发出 /
#: `"deferred"` 被动+主动均未成、落库待发 / `"skipped"` 无处可发）供日志诊断。
#: 由**插件层**注册（通道选择与落库都在适配器侧）。
Sender = Callable[[dict[str, Any], bytes], Awaitable[str]]
_SENDER: Sender | None = None

#: 队列：目标 (membership_type, membership_id) → [job, ...]
#: job 里含 bot / event 两个**不可序列化**对象（见模块文档字符串）。
_QUEUE: dict[tuple[int, str], list[dict[str, Any]]] = {}

#: 后台推送任务的强引用（asyncio 只持弱引用，不存起来会被 GC —— 同 guardian._INFLIGHT）
_TASKS: set[asyncio.Task] = set()


# ---------------------------------------------------------------------------
# 注册（插件层在模块加载时调，只注册一次）
# ---------------------------------------------------------------------------
def register_builder(kind: str, builder: Builder) -> None:
    """注册某个 kind 的「构建数据 + 渲染 PNG」函数 —— 注册了才会入队/补推。"""
    _BUILDERS[str(kind)] = builder


def has_builder(kind: str | None) -> bool:
    """该 kind 是否接入了补推（没接入的指令保持原样，绝不入队）。"""
    return str(kind or "") in _BUILDERS


def register_sender(sender: Sender) -> None:
    """注册「怎么把图发出去」（插件层实现，core 只调）。"""
    global _SENDER
    _SENDER = sender


def reset_for_tests() -> None:
    """清空队列与注册表（**仅供回归测试**；生产代码不要调）。"""
    _QUEUE.clear()
    _TASKS.clear()


def clear_queue() -> None:
    """只清队列、**不动注册表**（测试用；也便于排查时手工清场）。"""
    _QUEUE.clear()


# ---------------------------------------------------------------------------
# 入队
# ---------------------------------------------------------------------------
def _event_info(event: Any) -> dict[str, str] | None:
    """从事件里抠出「回谁 / 回哪个群 / 回哪条消息」——鸭子类型，不 import 适配器。"""
    try:
        openid = str(event.get_user_id() or "")
    except Exception:  # noqa: BLE001 - 取不到就当没有消息上下文
        return None
    if not openid:
        return None
    group = getattr(event, "group_openid", None)
    return {
        "openid": openid,
        "group_openid": str(group) if group else "",
        "msg_id": str(getattr(event, "id", "") or ""),
        "event_id": str(getattr(event, "event_id", "") or ""),
    }


async def enqueue(
    *,
    kind: str,
    label: str,
    arg: str,
    membership_type: int,
    membership_id: str,
    display_name: str,
    access_token: str = "",
) -> bool:
    """把「这条查询要等建档完再出图」记进队列。返回是否真的入队。

    **唯一调用点**：`core/activity_catalog.resolve_card_target` —— 放在通用层，
    任何指令只要注册过 builder 就自动获得「建好补推」，插件侧零改动。

    取不到当前消息上下文（CLI / 定时任务 / 插件没加载）⇒ 返回 False（无处可推）。
    """
    from core import guardian_card

    if not has_builder(kind):
        return False
    ctx = guardian_card.current_event()
    if ctx is None:
        return False
    bot, event = ctx
    info = _event_info(event)
    if info is None:
        return False

    key = (int(membership_type), str(membership_id))
    jobs = _QUEUE.setdefault(key, [])
    # 同一个人、同一个指令、同一条消息重复 resolve ⇒ 只留一条（不刷屏）
    for j in jobs:
        if (
            j["kind"] == kind
            and j["openid"] == info["openid"]
            and j["msg_id"] == info["msg_id"]
        ):
            return False
    if len(jobs) >= MAX_JOBS_PER_TARGET:
        guardian._log(
            "warning",
            f"待推送队列已满，本次不入队 | {membership_type}/{membership_id} | {kind}",
        )
        return False

    jobs.append(
        {
            "kind": str(kind),
            "label": str(label),
            "arg": str(arg or ""),
            "membership_type": int(membership_type),
            "membership_id": str(membership_id),
            "display_name": str(display_name or ""),
            "access_token": str(access_token or ""),
            "bot": bot,
            "event": event,
            "ts": time.time(),
            **info,
        }
    )
    guardian._log(
        "info",
        f"待推送已入队 | {display_name or membership_id} | {kind} | "
        f"查询者={info['openid']} | 群={'是' if info['group_openid'] else '否'}",
    )
    # 注（第十次修订）：不再单独落「查询上下文」KV —— 主动消息通道不需要旧
    # msg_id（不带 msg_id 的 send_to_group 即主动消息），group_openid 已经在
    # job 里（`**info`），落库待发时随 pending 记录一起写（见 guardian_notice）。
    return True


async def pending_count(membership_type: int, membership_id: str) -> int:
    """该目标当前排了多少条待推送（诊断用）。"""
    return len(_QUEUE.get((int(membership_type), str(membership_id)), []))


# ---------------------------------------------------------------------------
# 构建完成 → 补推
# ---------------------------------------------------------------------------
async def flush(membership_type: int, membership_id: str) -> int:
    """把该目标的待推送全部派发出去（**非阻塞**：每条丢进后台任务）。返回派发条数。

    由 `core/guardian._build_one` 在「全量建档完成、已置 ACTIVE」之后调用。
    这里**不 await 发送**：构建任务还握着构建信号量，等网络 IO 会拖住后面的构建。
    """
    key = (int(membership_type), str(membership_id))
    jobs = _QUEUE.pop(key, [])
    if not jobs:
        return 0
    now = time.time()
    live = [j for j in jobs if now - float(j.get("ts") or 0) <= JOB_MAX_AGE_SECONDS]
    stale = len(jobs) - len(live)
    if stale:
        guardian._log("warning", f"待推送过期丢弃 {stale} 条 | {membership_type}/{membership_id}")
    for job in live:
        try:
            task = asyncio.create_task(_push_one(job))
        except RuntimeError:  # 没有事件循环（理论上不会走到）：退化成同步
            await _push_one(job)
            continue
        _TASKS.add(task)
        task.add_done_callback(_TASKS.discard)
    return len(live)


async def _push_one(job: dict[str, Any]) -> None:
    """单条：构建数据 → 渲染 PNG → 交给发送器。任何失败只记日志，绝不冒泡。"""
    kind = job["kind"]
    builder = _BUILDERS.get(kind)
    if builder is None or _SENDER is None:
        guardian._log(
            "warning",
            f"待推送跳过（builder={'有' if builder else '无'} / "
            f"sender={'有' if _SENDER else '无'}）| {kind}",
        )
        return

    try:
        png = await builder(job)
    except Exception as exc:  # noqa: BLE001 - 生成失败不能影响任何业务
        guardian._log(
            "warning",
            f"待推送卡片生成失败（放弃）| {job['display_name']} | {kind} | "
            f"{type(exc).__name__}: {exc}",
        )
        return

    try:
        channel = await _SENDER(job, png)
    except Exception as exc:  # noqa: BLE001
        guardian._log(
            "warning",
            f"待推送发送异常（放弃）| {job['display_name']} | {kind} | "
            f"{type(exc).__name__}: {exc}",
        )
        return

    if channel == "deferred":
        # 被动回复与主动消息均未成 ⇒ 已落库到查询者本人，等他下次发言再补发（见 deliver）。
        guardian._log(
            "info",
            f"建档完成补推数据图 | {job['display_name']} | {kind} | "
            f"通道=deferred（被动/主动均未发出，已落库待查询者下次发言补发）| "
            f"查询者={job['openid']}",
        )
        # ⚠️ 第十一次修订：「作废就绪通知」逻辑随就绪通知机制一起删除 ——
        # 用户规格「只需要一次」，没有第二条消息要作废。
        return

    guardian._log(
        "info",
        f"建档完成补推数据图 | {job['display_name']} | {kind} | 通道={channel} | "
        f"{len(png)} bytes | 查询者={job['openid']}",
    )


async def deliver(rec: dict[str, Any], bot: Any, event: Any) -> str:
    """**补发**一条落库的待推记录：用同一套 builder 重建 PNG，当场被动回复。

    调用点：`plugins/guardian_notice.py` 在处理查询者的**下一条消息**时
    （`take_pending_images` 取到记录后）。此时距该消息只有几百毫秒，必然在
    5 分钟被动窗口内，所以 job 里的 `ts` 用**当下时间**、并显式带 `force_passive`
    —— 发送器据此直接走被动回复，不再走任何落库分支。

    返回通道名（`"passive"` / `"skipped"` / `"error"`）。任何失败只记日志不冒泡。
    """
    kind = str(rec.get("kind") or "")
    builder = _BUILDERS.get(kind)
    if builder is None or _SENDER is None:
        guardian._log(
            "warning",
            f"待补推补发跳过（builder={'有' if builder else '无'} / "
            f"sender={'有' if _SENDER else '无'}）| {kind}",
        )
        return "skipped"

    job: dict[str, Any] = {
        **rec,
        "bot": bot,
        "event": event,
        "ts": time.time(),
        "force_passive": True,
    }
    try:
        png = await builder(job)
    except Exception as exc:  # noqa: BLE001 - 生成失败不能影响指令本身
        guardian._log(
            "warning",
            f"待补推补发卡片生成失败（放弃）| {rec.get('display_name')} | {kind} | "
            f"{type(exc).__name__}: {exc}",
        )
        return "error"
    try:
        channel = await _SENDER(job, png)
    except Exception as exc:  # noqa: BLE001
        guardian._log(
            "warning",
            f"待补推补发发送异常（放弃）| {rec.get('display_name')} | {kind} | "
            f"{type(exc).__name__}: {exc}",
        )
        return "error"

    guardian._log(
        "info",
        f"待补推已补发（查询者再次发言触发）| {rec.get('display_name')} | {kind} | "
        f"通道={channel} | {len(png)} bytes | 查询者={rec.get('openid')}",
    )
    if channel == "passive":
        # ⚠️ 第七次修订：原先这里还打一个「刚补发过」的 180s 短标记
        # （`mark_just_delivered` ⇒ 命令处理器 `already_pushed` 跳过出图）。
        # 现在补发挂在 **/raid、/地牢 指令**上，用户紧接着重发同一条查询时
        # 本来就该**先收到补的图、再收到本次查询结果**（用户明确要的两段），
        # 那套防重机制连同「任意发言补图」一起删除了。
        # ⚠️ 第十一次修订：「作废就绪通知」随就绪通知机制一起删除 ——
        # 用户规格「只需要一次」，补发成功后没有第二条消息要作废。
        pass
    return channel


async def deliver_pending_for(
    openid: str, bot: Any = None, event: Any = None
) -> set[str]:
    """把该查询者**落库**的待发图全部补发（在本次指令消息内，必然在被动窗口内）。

    `bot` / `event` 可以省略 —— 省略时从**当前消息上下文**取（`guardian_card.
    current_event()`，命令处理器里必然有值），这样插件处理器不用改签名、也不用
    额外注入 Bot 依赖，一行 `await pending_push.deliver_pending_for(qq_id)` 即可。

    **调用点**：`/raid` 与 `/地牢` 的指令处理器（2026-10-14 第七次修订）——
    建档超 5 分钟被动窗口时图会落到查询者本人 KV；等他下次用这两个指令时
    顺手补发，然后**正常响应本次查询**（用户原话：「补发该图，然后正常响应本次查询」）。

    为什么不再挂在「任意一条消息」上：在无关指令里突然收到一张旧图，观感很怪；
    而这两个模块的数据图本来就依赖建档数据，补给用户正是他要的。

    返回**补发成功的 kind 集合**（不是条数）—— 调用方要拿它判断「本次查询的 kind
    是否刚被补发过」。补发失败的记录会**放回** KV（取走即删会白丢一次机会）。

    ⚠️ 2026-10-14 生产事故修复（「建档后重查收到两张一样的图」）：
    补发的那张图与「本次查询正常出的图」是**同一个玩家、同一个 kind、同一份档案
    数据** ⇒ 内容必然一致。所以 kind 命中时调用方必须 `return`，否则用户会连收
    两张一模一样的卡。第七次修订删 `already_pushed` 时漏掉了这一层（详见
    `plugins/raid.py` / `plugins/dungeon.py` 的同名注释）。
    """
    from core import guardian_card
    from core.database import get_session

    openid = str(openid or "")
    delivered: set[str] = set()
    if not openid:
        return delivered
    if bot is None or event is None:
        ctx = guardian_card.current_event()
        if ctx is not None:
            bot, event = ctx
    if bot is None or event is None:
        return delivered  # 没有消息上下文（CLI / 定时任务）⇒ 无处可补

    try:
        async with get_session() as session:
            recs = await guardian.take_pending_images(session, openid)
    except Exception as exc:  # noqa: BLE001 - 读取失败绝不影响指令本身
        guardian._log("warning", f"待补推读取失败（忽略）| openid={openid} | {exc}")
        return delivered
    if not recs:
        return delivered

    for rec in recs:
        channel = await deliver(rec, bot, event)
        if channel == "passive":
            delivered.add(str(rec.get("kind") or ""))
            continue
        try:
            async with get_session() as session:
                await guardian.add_pending_image(session, openid, rec)
        except Exception:  # noqa: BLE001
            pass
    if delivered:
        guardian._log(
            "info",
            f"待补推已补发 {len(delivered)}/{len(recs)} 条 | "
            f"kind={sorted(delivered)} | 查询者={openid}",
        )
    return delivered


async def wait_pending_pushes(timeout: float = 60.0) -> None:
    """等所有后台推送收尾（测试用；也便于停机前收敛）。"""
    pending = [t for t in _TASKS if not t.done()]
    if pending:
        await asyncio.wait(pending, timeout=timeout)
