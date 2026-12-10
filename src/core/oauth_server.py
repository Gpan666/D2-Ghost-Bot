# -*- coding: utf-8 -*-
"""机灵大哥 · OAuth 回调服务器（独立端口）。

为什么不是「挂在 NoneBot 的 8080 上」
------------------------------------
用户浏览器最终访问的是 `https://<YOUR_DOMAIN>/callback`（不带端口），
由 Cloudflare 回源 → Lucky(5626) → `http://<NAS_LAN_IP>:18765` → 容器 8765。
NoneBot 主服务的 8080 另由 18080 映射。两条链路彼此独立，因此这里单起一个
ASGI 服务监听 `DESTINY_OAUTH_PORT`（默认 8765），与 NoneBot 共处同一事件循环。

state 防伪
----------
Bungie 会把 `state` 原样回显到回调地址。本实现用 `OAUTH_STATE_SECRET` 对
`{用户标识}.{时间戳}` 做 HMAC-SHA256，回调时用 `hmac.compare_digest` 常量时间比对：
    - **不可伪造** —— 没有密钥就签不出合法 state，别人无法把别人的标识绑到自己账号；
    - **有过期** —— 超出 `QQBOT_OAUTH_STATE_TTL`（默认 15 分钟）即失效；
    - **无需落库** —— 无状态校验，回调服务不依赖任何额外存储。

与适配器的关系
--------------
本模块**与消息适配层无关**：它只是一个 HTTP 端点 + 一次数据库写入，不 import 任何
适配器。唯一的例外是「绑定成功后给用户回一声」——那件事依赖适配器，而 QQ 官方机器人
**不支持主动推送**，所以 `_notify_user` 已退化为日志（详见该函数说明）。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import string
import time
from html import escape

import uvicorn
from fastapi import FastAPI, Query
from fastapi.responses import HTMLResponse
from nonebot.log import logger

from core import config, guardian
from core.bungie_oauth import BungieError, exchange_code_for_token, get_membership_from_token
from core.database import get_session, upsert_binding

# ---------------------------------------------------------------------------
# 一、state 签名 / 校验
# ---------------------------------------------------------------------------
_STATE_SIG_LEN = 32  # 取 HMAC-SHA256 十六进制前 32 位，256bit 截断到 128bit 已足够防伪造


def sign_state(qq_id: str | int) -> str:
    """生成带签名的 state：`{qq_id}.{时间戳}.{HMAC 前 32 位}`。

    密钥缺失时直接抛错 —— 绝不能退化成「无签名 state」，那等于把绑定功能
    开放给任何人伪造。
    """
    if not config.OAUTH_STATE_SECRET:
        raise RuntimeError("缺少 OAUTH_STATE_SECRET，无法生成安全的 state")
    payload = f"{qq_id}.{int(time.time())}"
    return f"{payload}.{_sign(payload)}"


def _sign(payload: str) -> str:
    digest = hmac.new(
        config.OAUTH_STATE_SECRET.encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return digest[:_STATE_SIG_LEN]


def verify_state(state: str) -> tuple[bool, str | None, str]:
    """校验 state。

    返回 `(是否合法, qq_id, 失败原因)`。失败原因用于日志与页面提示，
    不向用户暴露细节（避免给攻击者反馈）。
    """
    if not state:
        return False, None, "缺少 state 参数"
    parts = state.split(".")
    if len(parts) != 3:
        return False, None, "state 格式不正确"

    qq_id, ts_text, signature = parts
    # 常量时间比对：避免通过响应时间差逐字节猜签名。
    # 必须转成 **bytes** 再比：hmac.compare_digest(str, str) 要求两侧都是纯 ASCII，
    # 一旦 state 里混入中文/重音等非 ASCII 字符（远程可构造，如 state=1.2.中文），
    # 它会抛 TypeError 而不是返回 False —— 回调会变成 500，既污染日志又算不上
    # 「安全拒绝」。统一按 UTF-8 编码后比对即可彻底规避这类畸形输入。
    expected = _sign(f"{qq_id}.{ts_text}").encode("utf-8")
    if not hmac.compare_digest(expected, signature.encode("utf-8", "replace")):
        return False, None, "state 签名校验失败"

    try:
        issued_at = int(ts_text)
    except ValueError:
        return False, None, "state 时间戳非法"

    age = int(time.time()) - issued_at
    if age > config.OAUTH_STATE_TTL:
        return False, None, f"授权链接已过期（{age // 60} 分钟前生成，上限 {config.OAUTH_STATE_TTL // 60} 分钟）"
    if age < -60:
        # 允许 1 分钟时钟漂移，超过则视为异常
        return False, None, "state 时间戳来自未来"

    # 用户标识的字符集校验。
    #
    # ⚠️ 迁移要点：OneBot 时代这里校验的是「纯 ASCII 数字的 QQ 号」，
    #    换成 QQ 开放平台官方机器人后，适配器**拿不到 QQ 号**，
    #    `event.get_user_id()` 返回的是 **openid**（形如 A1B2C3D4E5F6... 的
    #    字母数字串）。若继续按纯数字校验，所有绑定回调都会在本步被判非法，
    #    表现为「点了授权链接却提示 state 无效」——线上必现。
    #
    # 因此改为「openid 形态」校验：ASCII、长度 1..128、仅允许 [A-Za-z0-9_-]。
    # 白名单而非黑名单，可同时挡住：
    #   - 换行/制表等控制字符（会污染日志）；
    #   - `<` `>` `&` 等（页面回显时的 XSS 风险）；
    #   - 全角数字、Unicode 空格等 str.isdigit() 会误判的输入。
    # 注意 qq_id 里不可能出现 `.`：上面 state.split(".") 要求恰好 3 段。
    if not qq_id or len(qq_id) > 128 or not qq_id.isascii():
        return False, None, "state 中的用户标识不合法"
    if not set(qq_id) <= set(string.ascii_letters + string.digits + "-_"):
        return False, None, "state 中的用户标识含非法字符"

    return True, qq_id, ""


# ---------------------------------------------------------------------------
# 二、结果页面
# ---------------------------------------------------------------------------
_PAGE_STYLE = """
  body { margin:0; padding:0; background:#11161d; color:#e6edf3;
         font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif; }
  .wrap { max-width:520px; margin:0 auto; padding:64px 24px; text-align:center; }
  .card { background:#1a212b; border:1px solid #2c3644; border-radius:14px;
          padding:36px 28px; }
  .icon { font-size:44px; line-height:1; margin-bottom:18px; }
  h1 { font-size:20px; margin:0 0 14px; font-weight:600; }
  p  { font-size:14px; line-height:1.7; color:#9aa7b6; margin:8px 0; }
  .name { color:#7fd1a0; font-weight:600; word-break:break-all; }
  .hint { margin-top:22px; font-size:12px; color:#5d6b7c; }
"""


def _page(icon: str, title: str, paragraphs: list[str], *, detail: str = "") -> HTMLResponse:
    """生成结果页。

    所有插入内容一律 `escape()`：`display_name` 来自 Bungie（用户可控），
    直接拼接会造成存储型 XSS，回调页在用户浏览器里打开，必须转义。
    """
    body = "".join(f"<p>{escape(p, quote=True)}</p>" for p in paragraphs)
    extra = f'<p class="hint">{escape(detail, quote=True)}</p>' if detail else ""
    return HTMLResponse(
        f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>机灵大哥 · Bungie 绑定</title><style>{_PAGE_STYLE}</style></head>
<body><div class="wrap"><div class="card">
  <div class="icon">{icon}</div>
  <h1>{escape(title, quote=True)}</h1>
  {body}
  {extra}
</div></div></body></html>""",
        status_code=200,
    )


# ---------------------------------------------------------------------------
# 三、FastAPI 应用
# ---------------------------------------------------------------------------
app = FastAPI(
    title="机灵大哥 OAuth 回调",
    # 关掉文档与 OpenAPI：这个服务只暴露一个回调端点，没有对外文档的必要，
    # 少一个可探测的接口面。
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


@app.get("/healthz")
async def healthz() -> dict[str, object]:
    """存活探针。仅返回端口与配置完备性，不泄露任何密钥值。"""
    return {
        "ok": True,
        "port": config.DESTINY_OAUTH_PORT,
        "redirect_uri": config.DESTINY_OAUTH_REDIRECT_URI,
        "missing_keys": config.missing_required_keys(),
    }


@app.get("/callback", response_class=HTMLResponse)
async def callback(
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    error_description: str | None = Query(default=None),
) -> HTMLResponse:
    """Bungie OAuth 回调入口。

    流程：校验 state → 换 token → 取档案 → 落库 → 提示用户回 QQ。
    任何一步失败都返回**可读的失败页**，同时把细节写进服务器日志。
    """
    # ① 用户在 Bungie 页面点了「拒绝授权」
    if error:
        logger.warning(f"[oauth] 用户拒绝授权或被拒绝：error={error} detail={error_description}")
        return _page(
            "🚫",
            "授权未完成",
            ["你在 Bungie 页面取消了授权，或授权被拒绝。", "如需绑定，请回 QQ 重新发送 /绑定。"],
            detail=f"Bungie 返回：{error}",
        )

    if not code:
        logger.warning("[oauth] 回调缺少 code 参数")
        return _page("⚠️", "回调参数不完整", ["没有收到授权码，无法完成绑定。", "请回 QQ 重新发送 /绑定。"])

    # ② 校验 state（防伪造 / 防过期）
    ok, qq_id, reason = verify_state(state or "")
    if not ok or qq_id is None:
        logger.warning(f"[oauth] state 校验失败：{reason}")
        return _page(
            "🛡️",
            "授权校验未通过",
            ["这条授权链接无效或已过期，出于安全考虑已拒绝。", "请回 QQ 重新发送 /绑定 获取新链接。"],
            detail=reason,
        )

    # ③ 用 code 换取令牌
    try:
        token = await exchange_code_for_token(code)
    except BungieError as exc:
        logger.error(f"[oauth] 换取令牌失败 qq={qq_id}：{exc}")
        return _page(
            "❌",
            "换取代币失败",
            ["Bungie 拒绝了这次授权码交换。", "常见原因：链接被重复使用，或授权码已超过有效期。"],
            detail=str(exc),
        )

    # ④ 拉取 Bungie 档案
    try:
        membership = await get_membership_from_token(token.access_token)
    except BungieError as exc:
        logger.error(f"[oauth] 获取档案失败 qq={qq_id}：{exc}")
        return _page(
            "❌",
            "获取档案失败",
            ["令牌已拿到，但读取《命运2》档案时出错。", "请稍后重试，或回 QQ 重新发送 /绑定。"],
            detail=str(exc),
        )

    # ⑤ 落库
    try:
        async with get_session() as session:
            await upsert_binding(
                session,
                qq_id=qq_id,
                membership_id=membership.membership_id,
                membership_type=membership.membership_type,
                display_name=membership.display_name,
                access_token=token.access_token,
                refresh_token=token.refresh_token,
                expires_in=token.expires_in,
            )
    except Exception as exc:  # noqa: BLE001 - 落库失败必须让用户看到，不能静默
        logger.exception(f"[oauth] 写入绑定记录失败 qq={qq_id}")
        return _page(
            "❌",
            "保存绑定失败",
            ["档案读取成功，但写入数据库时出错。", "请回 QQ 重新发送 /绑定 再试一次。"],
            detail=str(exc),
        )

    logger.success(
        f"[oauth] 绑定成功 qq={qq_id} -> {membership.type_label}"
        f"/{membership.display_name}({membership.membership_id})"
    )

    # ⑥ GuardianProfile：绑定成功即建档（后台分阶段补全，用户零等待）。
    #    传入本次回调拿到的 access_token：建档各阶段（组件 100/200/900）直接可用，
    #    不需要等用户下次查询。ensure_profile 自身毫秒级返回，绝不拖慢回调。
    bind_action = (
        await guardian.ensure_profile(
            membership.membership_type,
            membership.membership_id,
            display_name=membership.display_name,
            access_token=token.access_token,
            trigger="bind",
        )
    ).get("action")

    # 卡片话术记号（2026-10-14）：本次构建是「绑定」拉起的 ⇒ 用户下次查自己时，
    # 建档卡片说「已绑定成功，正在真正建立档案」，而不是「第一次查询需要建档」。
    # 只有真的拉起了构建才记（created/rebuilding）；active 之类不用记。
    # 记号由 _build_one 结束时清除（与「本轮已发过卡片」标记同生命周期）。
    if bind_action in ("created", "rebuilding"):
        await guardian.mark_bind_hint(
            membership.membership_type, membership.membership_id
        )

    # ⑦ 回执：官方机器人无主动推送能力，这里只记日志（详见 _notify_user 的说明）
    await _notify_user(
        qq_id,
        f"绑定成功，{membership.display_name}（{membership.type_label}）。"
        f"现在可以用 /raid /PVP /生涯 等指令了。",
    )

    return _page(
        "✅",
        "绑定成功",
        [
            f"守护者，Bungie 档案已关联：{membership.display_name}",
            f"平台：{membership.type_label}",
            "请回到 QQ 继续使用（官方机器人不会主动发消息，可发 /我的绑定 确认结果）。",
        ],
    )


async def _notify_user(qq_id: str, message: str) -> None:
    """绑定完成后的 QQ 回执 —— 官方机器人下**不再发消息**，只记日志。

    为什么改掉了（OneBot v11 → QQ 开放平台官方机器人）
    -------------------------------------------------
    - OneBot 时代这里调的是 `send_private_msg`，那是 OneBot 协议端的私有 API，
      官方适配器根本没有这个接口，调用必然抛 ApiNotAvailable；
    - 更根本的是**平台限制**：QQ 官方机器人不再提供主动推送能力，只能「被动回复」
      ——必须携带触发消息的 msg_id，且有时效与条数上限。本回调发生在用户浏览器侧，
      与当初那条 /绑定 消息之间没有可用的 msg_id，因此**技术上无法在这里主动发消息**。
    - 绑定结果改为在**回调网页**上呈现；用户回 QQ 发 /我的绑定 即可确认。

    函数签名保留（调用点不变），内容退化为日志；将来若要做「用户下次说话时顺带提示」，
    从数据库取一个待通知标记即可，不必依赖主动推送。
    """
    logger.info(
        f"[oauth] 绑定已落库 qq={qq_id}；官方机器人无可用被动回复上下文，回执以网页为准"
    )
    logger.debug(f"[oauth] 未发送的回执内容：{message}")


# ---------------------------------------------------------------------------
# 四、生命周期：由 bot.py 挂到 NoneBot driver 上
# ---------------------------------------------------------------------------
_server: uvicorn.Server | None = None
_task: asyncio.Task[None] | None = None


async def start_oauth_server() -> None:
    """启动回调服务（在 NoneBot 启动钩子里调用）。"""
    global _server, _task
    if _server is not None:
        logger.debug("[oauth] 回调服务已在运行，跳过重复启动")
        return

    server_config = uvicorn.Config(
        app,
        host=config.DESTINY_OAUTH_HOST,
        port=config.DESTINY_OAUTH_PORT,
        log_level="warning",
        access_log=False,  # 回调 URL 带 code/state，不要写进访问日志
    )
    _server = uvicorn.Server(server_config)

    # 关键：第二个 uvicorn 实例默认会抢占 SIGINT/SIGTERM 的处理权，
    # 与 NoneBot 主服务的优雅停机逻辑打架。这里把它换成空上下文，
    # 让主服务独占信号处理（不使用私有方法 _serve()）。
    _server.capture_signals = contextlib.nullcontext  # type: ignore[method-assign]

    _task = asyncio.create_task(_server.serve())
    logger.info(
        f"[oauth] 回调服务监听 http://{config.DESTINY_OAUTH_HOST}:{config.DESTINY_OAUTH_PORT}"
        f" | 对外地址 {config.DESTINY_OAUTH_REDIRECT_URI}"
    )


async def stop_oauth_server() -> None:
    """停止回调服务并关闭共享 HTTP 客户端。"""
    global _server, _task
    from core.bungie_oauth import close_client

    if _server is not None:
        _server.should_exit = True
    if _task is not None:
        with contextlib.suppress(Exception):
            await _task
    _server = None
    _task = None
    await close_client()
    logger.info("[oauth] 回调服务已停止")


def setup(driver) -> None:
    """把两个生命周期钩子注册到 NoneBot driver 上（由 bot.py 调用一次）。"""
    driver.on_startup(start_oauth_server)
    driver.on_shutdown(stop_oauth_server)
