# -*- coding: utf-8 -*-
"""机灵大哥 · Bungie 账号绑定指令。

    /绑定     生成签名 state + Bungie 授权链接
    /解绑     删除当前 QQ 用户的绑定记录
    /我的绑定 显示已绑定的 Bungie 显示名

绑定流程（与 core/oauth_server.py 配对）：
    用户在 QQ 发 /绑定
      → 本模块用 OAUTH_STATE_SECRET 对 "{用户标识}.{时间戳}" 签名，拼成授权链接
      → 用户浏览器登录 Bungie 并授权
      → Bungie 重定向到 https://<YOUR_DOMAIN>/callback?code=...&state=...
      → core/oauth_server.py 验签 state、换 token、取档案、写 SQLite
      → 结果在**回调网页**上展示（官方机器人无主动推送能力，见下）

适配器差异（OneBot v11 → QQ 开放平台官方适配器）
------------------------------------------------
1. **不再有 event.user_id**。官方适配器的事件没有该字段，必须用
   `event.get_user_id()`；群聊返回的是成员 openid，单聊返回用户 openid。
2. **拿不到 QQ 号**。官方接口只下发 openid —— 一个「与机器人绑定」的匿名标识，
   不是 QQ 号码。于是 users.qq_id 这一列（列名保留，避免改表）里存的实际是 openid。
   它是稳定且唯一的（同一用户在同一机器人下恒定），用作主键完全够用；
   但要留意：**旧数据是按真实 QQ 号存的，迁移后会全部对不上号**（等于需要重新绑定）。
3. **群聊必须 @ 机器人**。官方限制：只有 @ 机器人的群消息才会推送过来
   （事件类型 GROUP_AT_MESSAGE_CREATE）。因此群内用法是「@机灵大哥 /绑定」；
   单聊（C2C）无需 @。

关于 group 场景的一点安全取舍
-----------------------------
state 里带的是**发起人**的用户标识，所以谁点到这条链接，谁的 Bungie 账号就会绑到
发起人的标识上。群里发出去等于把链接给了所有人。这里不禁止群内使用（否则
很多只能群聊的用户没法绑定），但会追加一行提示，把风险讲明白。
"""

from __future__ import annotations

from nonebot import on_command
from nonebot.adapters.qq import Message
from nonebot.adapters.qq.event import GroupMessageCreateEvent, MessageEvent
from nonebot.log import logger

from core import config
from core.bungie_oauth import generate_auth_url
from core.database import delete_user_binding, get_user, get_session
from core.models import as_utc
from core.oauth_server import sign_state

# priority 越小越先匹配；block=True 表示本条命中后不再继续匹配其他 matcher。
# 三个指令互不重叠（on_command 按完整命令词匹配），不会互相抢占。
#
# 注意：on_command 只做「命令词 + 前缀」匹配，不加 to_me 规则。
# 群聊消息本来就是「@ 机器人」才推送过来的（GROUP_AT_MESSAGE_CREATE），
# 适配器会把 @ 段落摘掉、并把正文里的前导空格 lstrip，所以正文就是 "/绑定"。
bind_cmd = on_command("绑定", aliases={"bind"}, priority=10, block=True)
unbind_cmd = on_command("解绑", aliases={"unbind"}, priority=10, block=True)
mybind_cmd = on_command("我的绑定", aliases={"mybind"}, priority=10, block=True)


def _user_key(event: MessageEvent) -> str:
    """取当前用户的稳定标识（openid 字符串）。

    必须走 `get_user_id()`：官方适配器的事件对象上没有 `user_id` 属性，
    写 `event.user_id` 会直接 AttributeError。
    """
    return str(event.get_user_id())


def _group_tip(event: MessageEvent) -> str:
    """群聊场景追加的安全提示。"""
    if isinstance(event, GroupMessageCreateEvent):
        return "\n\n注意：这条链接绑的是你本人，别转发给别人。"
    return ""


@bind_cmd.handle()
async def handle_bind(event: MessageEvent) -> None:
    """生成并回复 Bungie 授权链接。"""
    qq_id = _user_key(event)

    # 已绑定 → 引导先解绑，避免用户以为点了新链接就能换号（其实会被覆盖）
    async with get_session() as session:
        existing = await get_user(session, qq_id)

    if existing is not None and existing.is_bound:
        await bind_cmd.finish(
            Message(
                f"你已经绑定了 {existing.display_name}（{_platform_label(existing.bungie_membership_type)}）。\n"
                f"要换账号请先发 /解绑。"
            )
        )
        return

    # 配置缺失要在这一步就明确报出来，而不是等用户点到回调页才失败
    missing = config.missing_required_keys()
    if missing:
        logger.error(f"[bind] 配置不完整，无法生成授权链接：{missing}")
        await bind_cmd.finish(
            Message("机器人配置不完整，暂时无法绑定。\n缺少：" + "、".join(missing))
        )
        return

    try:
        state = sign_state(qq_id)
    except RuntimeError as exc:
        logger.error(f"[bind] 生成 state 失败：{exc}")
        await bind_cmd.finish(Message("绑定功能暂不可用（签名密钥缺失），请联系管理员。"))
        return

    url = generate_auth_url(state)
    logger.info(f"[bind] 已为用户 {qq_id} 生成授权链接")

    await bind_cmd.finish(
        Message(f"守护者，点这个链接登录 Bungie 账号，大哥等你回来。\n{url}{_group_tip(event)}")
    )


@unbind_cmd.handle()
async def handle_unbind(event: MessageEvent) -> None:
    """删除绑定记录。"""
    qq_id = _user_key(event)

    async with get_session() as session:
        existing = await get_user(session, qq_id)
        if existing is None or not existing.is_bound:
            await unbind_cmd.finish(Message("你还没有绑定 Bungie 账号。直接发 /绑定 就行。"))
            return
        display_name = existing.display_name
        removed = await delete_user_binding(session, qq_id)

    if removed:
        logger.info(f"[bind] 用户 {qq_id} 已解绑（原档案 {display_name}）")
        await unbind_cmd.finish(Message(f"已解绑 {display_name}。想重新绑定就再发 /绑定。"))
    else:
        # 理论上不会发生：上面刚查到记录。留一条以防并发删除。
        await unbind_cmd.finish(Message("解绑未生效，请稍后再试一次。"))


@mybind_cmd.handle()
async def handle_my_bind(event: MessageEvent) -> None:
    """显示当前绑定的 Bungie 显示名 + GuardianProfile 档案状态。"""
    qq_id = _user_key(event)

    async with get_session() as session:
        user = await get_user(session, qq_id)
        profile_row = None
        if user is not None and user.is_bound:
            # 档案状态展示（GuardianProfile）：未建档时下次查询会自动建档
            from core.database import get_profile

            profile_row = await get_profile(
                session,
                user.bungie_membership_type or 3,
                user.bungie_membership_id or "",
            )

    if user is None or not user.is_bound:
        await mybind_cmd.finish(Message("你还没有绑定 Bungie 账号。发 /绑定 即可开始。"))
        return

    lines = [
        f"当前绑定：{user.display_name}",
        f"平台：{_platform_label(user.bungie_membership_type)}",
    ]
    bound_at = as_utc(user.created_at)
    if bound_at is not None:
        lines.append(f"绑定时间：{bound_at.strftime('%Y-%m-%d %H:%M')} UTC")
    # 令牌状态：过期不代表绑定失效，refresh_token 可以自动续期
    lines.append(f"访问令牌：{'已过期（下次查询自动刷新）' if user.is_token_expired() else '有效'}")

    # ---- GuardianProfile 档案状态（2026-10-14 遗留项 ①）----
    from core import guardian  # 局部导入：只有走到这里才需要

    if profile_row is None:
        lines.append("玩家档案：未建档（下次查询自动建档，约几分钟内后台完成）")
    else:
        lines.append(f"玩家档案：{guardian.status_label(profile_row.status)}")
        built_at = as_utc(profile_row.last_build_at)
        if built_at is not None:
            lines.append(f"最近构建：{built_at.strftime('%Y-%m-%d %H:%M')} UTC")
        if profile_row.build_error:
            lines.append(f"构建告警：{profile_row.build_error[:60]}")
    await mybind_cmd.finish(Message("\n".join(lines)))


def _platform_label(membership_type: int | None) -> str:
    """把平台枚举转成中文名（避免展示裸数字）。"""
    from core.bungie_oauth import MEMBERSHIP_TYPE_LABELS

    if membership_type is None:
        return "未知平台"
    return MEMBERSHIP_TYPE_LABELS.get(membership_type, f"未知平台({membership_type})")
