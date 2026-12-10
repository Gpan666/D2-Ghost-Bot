# -*- coding: utf-8 -*-
"""建档图片卡片：数据组装 + 渲染（GuardianProfile 遗留项，2026-10-14）。

发送链路与既有卡片（plugins/weekly.py）**完全一致**：

    building_card_data(...) → img_renderer.render_template("building_card.html", data)
    → PNG bytes → MessageSegment.file_image(png, "building_card.png")

设计约束
--------
1. **分钟数必须来自实测**：唯一来源是 `core/guardian.ESTIMATED_BUILD_MINUTES`
   （由 `_measure_build_time.py` 解析生产日志得出，见该常量的注释）。本模块
   不许自己算、不许写死「3 分钟」之类的漂亮数字。
2. **不假装进度**：分阶段状态没有落库（每步跑完才写 player_data），所以卡片
   只给「约 N 分钟」+ 静态的建档内容清单，不画进度条、不显示「第 3/7 步」。
3. **渲染失败不吞**：`render_template` 抛的 `RenderError` 由调用方降级成纯文本
   （见 `fallback_text`），本模块不做兜底截图。
"""

from __future__ import annotations

import asyncio
import contextvars
from typing import Any, Awaitable, Callable

from core import config, guardian

#: 模板文件名（src/templates/ 下，复用 base_card.css）
TEMPLATE_NAME = "building_card.html"

#: 建档内容清单（与 core/guardian.FULL_STAGES 一一对应的**人话**说法）。
#: 纯静态文案：真实进度不落库，写「已完成 3/7」就是编数据。
BUILD_ITEMS = (
    "身份与角色（等级 / 光等 / 徽章）",
    "生涯指标（组件 1100）",
    "突袭历史与难度定位",
    "地牢历史与难度定位",
    "导师贡献（带新手首通统计）",
    "首发日（DayOne）成就",
    "称号与封印进度",
)

#: 触发场景 → 卡片上的标签文案（不认识的场景按「建档中」处理，不编场景）
SCENE_LABELS = {
    "created": "首次建档",
    "rebuilding": "档案重建",
    "building": "建档中",
    "bind": "绑定后建档",
}

#: 场景标题（2026-10-14 用户规格：查询与绑定分开写）
#:   · 查询：在建档的是**被查询的那个人**（卡片副标题就是他的名字）；
#:   · 绑定：在建档的是**用户自己**。
#: ⚠️ 2026-10-14 第二次修订（用户规格）：卡片里原来那块**主提示语（`.lead`）整块删掉**
#: ——「有一句提示类似『数据就是这位被查询玩家的』的说明文字，把它整句删除（连同对应的
#: HTML 块），不是改写」。所以本模块**不再产出 `lead` 变量**，模板里也没有那个块了；
#: 卡片现在靠「场景标题 + 实测分钟数 + 建档内容清单 + 说明（含『再查一次』引导）」表达。
_SCENE_TITLE = {
    "bind": "绑定成功 · 正在建立档案",
}
_SCENE_TITLE_DEFAULT = "首次查询 · 正在建档"


def scene_title(scene: str) -> str:
    """卡片大标题（绑定场景与查询场景分开）。"""
    return _SCENE_TITLE.get(scene, _SCENE_TITLE_DEFAULT)


def guide_text(command_text: str = "") -> str:
    """卡片**引导行**：回显用户**实际发的指令原文**（2026-10-14 第七/八次修订）。

    用户规格原话：「卡片引导文案回显用户实际发的指令原文（如发的是
    『/生涯 玩家#1234』，卡片就写『请重新发送一次『/生涯 玩家#1234』』）」。

    ⚠️ 这里**绝不写**「稍后自动发送 / 自动补发」：QQ 的主动消息能力已被平台取消
    （腾讯 2025-04-16 公告，生产实测 `40034105`，见 core/pending_push 文档），
    写了就是骗人 ⇒ 统一引导用户**自己重发一次指令**。
    """
    cmd = (command_text or "").strip()
    if cmd:
        return f"档案建立完成后，请重新发送一次「{cmd}」即可查看数据"
    return "档案建立完成后，请重新发送一次查询指令即可查看数据"


def scene_note() -> str:
    """卡片说明块（两个场景通用）。

    ⚠️ 必须写明「**再发一次查询**才能看到完整数据」（2026-10-14 用户规格 3.3：
    「BUILDING 期间用户发查询指令时，明确回复『档案正在建立，完成后再查一次即可』
    之类的引导，不许静默无响应」）。

    ⚠️ 第七次修订：「建好后会**主动通知**你一次」这类「自动」表述已全部删除 ——
    大多数模块建好后不再自动发图（只有 /raid、/地牢 保留，见用户取舍），
    统一改成「请重新发送查询指令」，避免用户干等。
    """
    return (
        "建档在后台进行，不会占用你的查询；期间的指令照常可用。"
        "建好后请重新发送一次查询指令即可看到完整数据。"
    )


def progress_text(display_name: str = "", *, minutes: int | None = None) -> str:
    """BUILDING 期间重复查询 ⇒ 引用回复的纯文本（「正在建档，请稍等」）。

    ⚠️ 只用纯文本，不带任何 @ 段（官方适配器里 @ 与图片/文本互斥，见模块文档）。
    时长给的是**首次建档总时长**（实测档位），不是「还剩多久」—— 剩余时间无从得知，
    报一个偏小的剩余值就是糊弄（2026-10-14 用户规格 3.3）。
    """
    name = (display_name or "").strip()
    who = f"「{name}」" if name else "该玩家"
    return f"{who}的档案正在建档，请稍等（首次建档{eta_text(minutes)}）。"


def estimated_minutes() -> int:
    """建档预计分钟数（唯一来源：guardian.ESTIMATED_BUILD_MINUTES，实测取整）。"""
    return max(1, int(guardian.ESTIMATED_BUILD_MINUTES))


def eta_text(minutes: int | None = None) -> str:
    """卡片主文案：具体分钟数（如「约 6 分钟」）。"""
    return f"约 {int(minutes or estimated_minutes())} 分钟"


# ⚠️ 2026-10-14 第三次修订（用户规格）：原来 `eta_block` 里还有一行小字
#   「按真实账号实测耗时（P95 ≈ 292s）取整，通常更快」——用户要求**整行删除**
#   （连同对应的 HTML 块）。所以本模块**不再产出 `eta_hint`**，模板里也没有那个块了。
#   分钟数本身（`eta_text`）保留：那是用户明确要求的「实测档位」。
#   `guardian.ESTIMATED_BUILD_P95_SECONDS` 仍保留为**档位的推导来源**（注释/测试用），
#   只是不再往用户脸上印技术口径。


def building_card_data(
    display_name: str,
    *,
    minutes: int | None = None,
    scene: str = "created",
    command_text: str = "",
) -> dict[str, Any]:
    """组装模板变量。模板开了 StrictUndefined，**这里必须把所有键都填齐**。"""
    name = (display_name or "").strip() or "你的 Bungie 档案"
    eta = eta_text(minutes)
    return {
        "title": scene_title(scene),
        "subtitle": name,
        "chips": [eta, SCENE_LABELS.get(scene, SCENE_LABELS["building"])],
        "eta_text": eta,
        "items": list(BUILD_ITEMS),
        "note": scene_note(),
        # 引导行：回显用户实际发的指令原文（如「/生涯 玩家#1234」）
        "guide": guide_text(command_text),
        "command_text": (command_text or "").strip(),
        "footer_left": "机灵大哥 · 数据来自 Bungie API",
        "footer_right": "GuardianProfile",
        # 不引外链图（零外部资源铁律），走 base_card.css 的渐变占位
        "screenshot_src": "",
    }


def fallback_text(
    display_name: str,
    *,
    minutes: int | None = None,
    scene: str = "created",
    command_text: str = "",
) -> str:
    """渲染失败时的纯文本降级文案（与卡片信息等价，不含任何图片）。"""
    name = (display_name or "").strip() or "你的 Bungie 档案"
    guide = guide_text(command_text)
    if scene == "bind":
        return f"已绑定成功，正在真正建立档案，{eta_text(minutes)}后即可查询。{guide}。"
    return f"第一次查询需要先为「{name}」建档（{eta_text(minutes)}）。{guide}。"


def pending_hint_text(
    display_name: str, *, minutes: int | None = None, command_text: str = ""
) -> str:
    """数据没就绪时的**纯文本**提示（建档卡片因去重没发出去时的兜底，绝不静默）。

    用在「档案还在建、但本轮建档卡片已经发过（或发不出去）」的场合 —— 用户至少要知道
    「不是没数据，是还在建、稍后再查」。

    ⚠️ 只报**全量建档的总时长**，绝不报「还要再等 N 分钟」（2026-10-14 用户规格 3.3：
    不许写小于实测的数字）。用户在 BUILDING 期间随时可能来查，剩余时间无从得知，
    报一个偏小的剩余值就是糊弄。
    """
    name = (display_name or "").strip() or "这位玩家"
    return (
        f"「{name}」的档案正在建立中，首次建档{eta_text(minutes)}；"
        f"{guide_text(command_text)}。"
    )


async def render_building_card(
    display_name: str,
    *,
    minutes: int | None = None,
    scene: str = "created",
    command_text: str = "",
    width: int | None = None,
    timeout: float | None = None,
) -> bytes:
    """渲染建档卡片为 PNG bytes（失败抛 `img_renderer.RenderError`，由调用方降级）。"""
    from core import img_renderer

    data = building_card_data(
        display_name, minutes=minutes, scene=scene, command_text=command_text
    )
    return await img_renderer.render_template(
        TEMPLATE_NAME,
        data,
        width=int(width or config.IMG_RENDER_WIDTH),
        timeout=float(timeout or config.IMG_RENDER_TIMEOUT),
    )


# ---------------------------------------------------------------------------
# 二、按「被查询目标」发卡（2026-10-14 修订）
# ---------------------------------------------------------------------------
# 背景（用户实测反馈）：第一版只在 plugins/guardian_notice.py 的 priority=1 matcher 里
# 看**用户自己绑定档案**的状态，于是「查别人的 ID」永远不出卡 —— 真正在建档的是被查询
# 目标，而目标的解析发生在命令处理器里的 `resolve_card_target`（比 priority=1 晚）。
#
# 现在改成：`resolve_card_target` 拉起构建后，**当场**为那个目标发卡。
# 但 core 不许 import 适配器（分层约束：消息发送只能在 plugins 层），所以用
# 「事件提供者 + 发送器」两件小机关把两边接起来（都是插件层实现、core 只调）：
#
#   plugins/guardian_notice.py（模块加载时注册，只注册一次）
#       ├─ register_event_provider(「当前在处理哪条消息」)   ← 读 NoneBot 自己的上下文
#       └─ register_sender(「怎么把卡片发出去」)
#   core/activity_catalog.resolve_card_target（命令处理器里，晚几毫秒）
#       └─ maybe_send_building_card(...) → current_event() → _SENDER(bot, event, payload)
#
# ⚠️ 为什么用「提供者」而不是自己 set 一个 ContextVar：
#    NoneBot 2.5 的 `handle_event` 是按优先级分组、每组用 `anyio` task group 的
#    `start_soon` **并发**跑 matcher 的（见 nonebot/message.py）—— 每个 matcher 一个
#    独立 task、各自复制上下文，**兄弟 matcher 之间 ContextVar 不互通**。
#    所以「priority=1 的插件 set 一个变量、命令处理器再读」这条路根本不成立
#    （2026-10-14 读了 nonebot 2.5.0 源码后确认，实测版本与 wheel 行号逐一对上）。
#    改读 NoneBot **自己**设的 `current_bot` / `current_event`：
#    `Matcher.simple_run` 用 `ensure_context` 在**处理本消息的那个 task 里** set 好
#    （nonebot/internal/matcher/matcher.py:810-820），命令处理器是它的下游调用，
#    因此 `resolve_card_target` 里读到的一定是**当前这条**消息，不会串台。
#    取不到（CLI / 定时任务 / 插件没加载）⇒ None ⇒ 不发卡。

#: 本次消息是否已经发过建档卡片 —— **一条消息最多一张卡**
#: （同一 task 内有效；命令处理器里同一消息可能多次 resolve，避免重复）
_EVENT_CARD_SENT: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "guardian_card_event_sent", default=False
)

#: 事件提供者：由插件层注册，返回 (bot, event) 或 None（core 不 import 适配器）
EventProvider = Callable[[], "tuple[Any, Any] | None"]
_EVENT_PROVIDER: EventProvider | None = None

#: 发送器：由插件层注册（core 不 import 适配器）。签名 (bot, event, payload) -> None
Sender = Callable[[Any, Any, dict[str, Any]], Awaitable[None]]
_SENDER: Sender | None = None

#: 「正在建档，请稍等」的发送器（2026-10-14 第七/八次修订）。
#: 与建档卡片分开注册：这条要**引用回复**用户本次的查询消息（`MessageSegment.reference`），
#: 只有插件层认得适配器；不支持时降级为纯文本（绝不把原始标签当文本发出去）。
ProgressSender = Callable[[Any, Any, dict[str, Any]], Awaitable[None]]
_PROGRESS_SENDER: ProgressSender | None = None

#: 后台发送任务的强引用（asyncio 只持弱引用，不存起来会被 GC —— 同 guardian._INFLIGHT）
_SEND_TASKS: set[asyncio.Task] = set()


def register_sender(sender: Sender) -> None:
    """注册「怎么把卡片发出去」（插件层实现，core 只调）。"""
    global _SENDER
    _SENDER = sender


def register_progress_sender(sender: ProgressSender) -> None:
    """注册「怎么把『正在建档，请稍等』发出去」（插件层实现，core 只调）。"""
    global _PROGRESS_SENDER
    _PROGRESS_SENDER = sender


def register_event_provider(provider: EventProvider) -> None:
    """注册「当前在处理哪条消息」（插件层实现，core 只调）。"""
    global _EVENT_PROVIDER
    _EVENT_PROVIDER = provider


def current_event() -> "tuple[Any, Any] | None":
    """当前正在处理的消息 (bot, event)；取不到（CLI / 定时任务 / 插件未加载）返回 None。

    必须在**命令处理器调用栈内**调用（`resolve_card_target` 里就是这么做的）——
    此刻 NoneBot 已经把 current_bot / current_event 设好了。
    """
    if _EVENT_PROVIDER is None:
        return None
    try:
        return _EVENT_PROVIDER()
    except Exception:  # noqa: BLE001 - 取不到就当「没有消息上下文」，绝不冒泡
        return None


def event_card_sent() -> bool:
    """本次消息是否已经发过建档卡片。"""
    return bool(_EVENT_CARD_SENT.get())


def scene_of_action(action: str | None) -> str:
    """ensure_profile 的 action → 卡片标签场景（不认识的按「建档中」，不编场景）。"""
    return {
        "created": "created",
        "rebuilding": "rebuilding",
        "building": "building",
        "bind": "bind",
    }.get(str(action or ""), "building")


async def maybe_send_building_card(
    membership_type: int,
    membership_id: str,
    display_name: str = "",
    *,
    scene: str = "created",
    command_text: str = "",
) -> bool:
    """该目标「正在建档」且本轮还没发过卡 ⇒ 发一张建档卡片。返回是否真的发了。

    **唯一调用点**：`core/activity_catalog.resolve_card_target` —— 覆盖全部查询指令，
    含「查别人」（本次修订的核心：第一版由插件按「自己绑定档案」发卡，查别人永远不出卡）。

    为什么不从插件层（priority=1）发：那时还没解析出查询目标，抢发会顶掉被查询目标
    的卡片；而命令处理器用 `finish()`（block=True）收尾会抛 StopPropagation 掐掉
    后续 matcher，「先登记、低优先级再补发」这条路走不通。详见 plugins/guardian_notice.py。

    前置条件：插件已 `register_sender` 且已 `register_event_provider`，且**当前确实
    在处理一条消息**（即本函数是在命令处理器调用栈里被调的）；CLI / 定时任务里
    `current_event()` 返回 None ⇒ 直接返回 False，绝不凭空发消息。

    非阻塞：渲染要 1~2s，这里丢到后台任务里发，不拖慢用户的查询。
    任何失败都只记日志、返回 False，**绝不冒泡**（发卡不能影响查询）。
    """
    # ⚠️ 必须在**调用点**取事件：此刻还在命令处理器的 task 里（current_bot/current_event
    #    有效）；丢进后台任务后再取就未必了，所以把结果显式带过去。
    ctx = current_event()
    if _SENDER is None or ctx is None:
        # 不做静默失败：这类「本该有卡却没有」正是用户实测报过的症状，
        # 必须留一行可诊断的日志（谁没注册 / 还是拿不到消息上下文）。
        guardian._log(
            "warning",
            f"建档卡片跳过：没有消息上下文 | {membership_type}/{membership_id} | "
            f"sender={'已注册' if _SENDER else '未注册'}",
        )
        return False  # 没有消息上下文（CLI / 定时任务 / 插件未加载）⇒ 无处可发
    if event_card_sent():
        return False  # 一条消息最多一张建档卡
    try:
        from core.database import get_session

        async with get_session() as session:
            if not await guardian.take_building_card_slot(
                session, membership_type, membership_id
            ):
                return False  # 本轮构建周期已发过
    except Exception as exc:  # noqa: BLE001
        guardian._log(
            "warning",
            f"建档卡片占坑失败（本次不发卡）| {membership_type}/{membership_id} | {exc}",
        )
        return False

    # 先占住「本事件已发卡」再起后台任务，防止并发路径各发一张
    _EVENT_CARD_SENT.set(True)
    try:
        task = asyncio.create_task(
            _send_building_card(
                ctx,
                membership_type,
                membership_id,
                display_name,
                scene,
                command_text=command_text,
            )
        )
    except RuntimeError:  # 没有事件循环：退化成同步发送
        await _send_building_card(
            ctx,
            membership_type,
            membership_id,
            display_name,
            scene,
            command_text=command_text,
        )
        return True
    _SEND_TASKS.add(task)
    task.add_done_callback(_SEND_TASKS.discard)
    return True


async def _send_building_card(
    ctx: "tuple[Any, Any]",
    membership_type: int,
    membership_id: str,
    display_name: str,
    scene: str,
    *,
    command_text: str = "",
) -> None:
    """后台发送：渲染（失败则纯文本降级）→ 交给注册的发送器。异常只记日志。"""
    if _SENDER is None:
        return
    bot, event = ctx
    minutes = estimated_minutes()
    payload: dict[str, Any] = {
        "display_name": display_name,
        "minutes": minutes,
        "scene": scene,
        "command_text": command_text,
        "png": b"",
        "text": "",
    }
    try:
        payload["png"] = await render_building_card(
            display_name, minutes=minutes, scene=scene, command_text=command_text
        )
    except Exception as exc:  # noqa: BLE001 - 渲染失败必须降级成文字，不能静默
        guardian._log(
            "warning",
            f"建档卡片渲染失败，降级为纯文本 | {membership_type}/{membership_id} | "
            f"{type(exc).__name__}: {exc}",
        )
        payload["text"] = fallback_text(
            display_name, minutes=minutes, scene=scene, command_text=command_text
        )

    try:
        await _SENDER(bot, event, payload)
        guardian._log(
            "info",
            f"建档卡片已发 | {membership_type}/{membership_id} | {display_name or '未知'} | "
            f"scene={scene} | 约{minutes}分钟 | "
            + (f"{len(payload['png'])} bytes" if payload["png"] else "纯文本降级"),
        )
    except Exception as exc:  # noqa: BLE001 - 发送失败不能影响任何业务
        guardian._log(
            "warning",
            f"建档卡片发送失败（忽略）| {membership_type}/{membership_id} | "
            f"{type(exc).__name__}: {exc}",
        )


async def maybe_reply_building_progress(
    membership_type: int,
    membership_id: str,
    display_name: str = "",
    *,
    qq_id: str = "",
    minutes: int | None = None,
) -> bool:
    """档案 **BUILDING 期间**用户又来查 ⇒ 引用回复一句「正在建档，请稍等」。

    **唯一调用点**：`core/activity_catalog.resolve_card_target`（本轮建档卡片已发过、
    用户又发了指令 ⇒ 这里回一句进度提示，而不是再发一张完整卡片）。

    与建档卡片的三点区别（2026-10-14 第七/八次修订用户规格）：
      1. **引用回复**用户本次的查询消息（插件层用 `MessageSegment.reference` 实现，
         不支持时降级纯文本 —— 绝不把原始标签当文本发出去）；
      2. **不用 @**（官方适配器里 @ 与媒体/文本互斥，见模块文档）；
      3. **60 秒防刷屏**：同一查询者、同一目标 60 秒内只回一次（`guardian.take_progress_hint_slot`）。
         静默返回也要能诊断：占位被挡时记一行 debug 日志即可（不发就是不发）。

    返回是否真的发了（False = 没发，调用方据此决定要不要补纯文本兜底）。
    """
    ctx = current_event()
    if _PROGRESS_SENDER is None or ctx is None:
        return False
    if not await guardian.take_progress_hint_slot(
        str(qq_id or ""), membership_type, membership_id
    ):
        return False  # 60 秒内刚提示过 ⇒ 不刷屏

    bot, event = ctx
    payload: dict[str, Any] = {
        "text": progress_text(display_name, minutes=minutes or estimated_minutes()),
        "msg_id": str(getattr(event, "id", "") or ""),
        "display_name": display_name,
    }
    try:
        await _PROGRESS_SENDER(bot, event, payload)
        guardian._log(
            "info",
            f"『正在建档，请稍等』已回复（引用）| {membership_type}/{membership_id} | "
            f"{display_name or '未知'} | 查询者={qq_id}",
        )
        return True
    except Exception as exc:  # noqa: BLE001 - 提示失败绝不影响指令
        guardian._log(
            "warning",
            f"『正在建档，请稍等』回复失败（忽略）| {membership_type}/{membership_id} | "
            f"{type(exc).__name__}: {exc}",
        )
        return False


async def wait_pending_sends(timeout: float = 30.0) -> None:
    """等所有后台发送任务收尾（测试用；也便于停机前收敛）。"""
    pending = [t for t in _SEND_TASKS if not t.done()]
    if pending:
        await asyncio.wait(pending, timeout=timeout)
