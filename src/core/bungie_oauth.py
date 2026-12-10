# -*- coding: utf-8 -*-
"""机灵大哥 · Bungie OAuth 客户端。

严格按 Bungie 官方文档实现（来源：github.com/Bungie-net/api/wiki/OAuth-Documentation）。
四个易错点先写在前面，避免后来者踩：

1. **授权请求不能带 `scope`**。Bungie 不支持动态 scope，带了会直接拒绝。
   scope 由开发者门户注册应用时决定。
2. **token 端点要求 `application/x-www-form-urlencoded`**，不是 JSON。
   confidential 客户端可把 `client_id` + `client_secret` 放在**请求体**里
   （文档原文：client_id 在用 Authorization 头时可省；client_secret 在不用
    Authorization 头时可放请求体）。本实现统一走请求体，公开/机密客户端都能用。
3. **`redirect_uri` 在 token 请求里是可选的**，带上则必须与门户登记值逐字符一致。
   本项目刻意**不带** —— 不带时 Bungie 必然使用登记值，少一个出错点。
4. **访问受保护资源要同时带两个头**：`X-API-Key`（应用级）与 `Authorization: Bearer`
   （用户级）。缺一个都是 401。

另注：token 响应**不套** `{"Response": ...}` 信封，是裸对象；
而 `GetMembershipsForCurrentUser` 走标准信封（`ErrorCode` / `Message` / `Response`）。
两者解析方式不同，别写成一锅。
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from typing import Any

import httpx

from core import config

# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------


class BungieError(RuntimeError):
    """Bungie 接口调用失败。携带 status / error_code，便于上层区分「重试」还是「放弃」。"""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        error_code: int | None = None,
        error_status: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.error_code = error_code
        self.error_status = error_status

    @property
    def is_auth_error(self) -> bool:
        """是否为「凭据失效」类错误（401，或 scope 不足等），调用方可据此触发重新绑定。"""
        return self.status == 401


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TokenBundle:
    """token 端点返回的凭据集合。"""

    access_token: str
    refresh_token: str | None
    expires_in: int | None
    refresh_expires_in: int | None
    membership_id: str | None  # 注意：这是 Bungie.net 会员 ID，不是 Destiny 档案 ID


@dataclass(frozen=True)
class MembershipInfo:
    """从 Bungie 档案里挑出的「主档案」。"""

    membership_id: str
    membership_type: int
    display_name: str
    bungie_net_name: str | None = None

    @property
    def type_label(self) -> str:
        """平台中文名，用于回复文案。"""
        return MEMBERSHIP_TYPE_LABELS.get(self.membership_type, f"未知平台({self.membership_type})")


# BungieMembershipType 枚举（Destiny2 相关部分）
MEMBERSHIP_TYPE_LABELS: dict[int, str] = {
    1: "Xbox",
    2: "PlayStation",
    3: "Steam",
    4: "战网",
    5: "Stadia",
    6: "Epic",
    254: "Bungie.net",
}

# ---------------------------------------------------------------------------
# HTTP 客户端（进程内复用连接池）
# ---------------------------------------------------------------------------
_client: httpx.AsyncClient | None = None


def _get_client() -> httpx.AsyncClient:
    """惰性创建共享 AsyncClient。复用连接池可显著降低多次 API 调用的握手开销。"""
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(
            timeout=httpx.Timeout(config.API_TIMEOUT),
            headers={"User-Agent": "qqbot-jiling/0.1 (+NoneBot2)"},
            follow_redirects=True,
        )
    return _client


async def close_client() -> None:
    """关闭共享客户端（进程退出时调用）。"""
    global _client
    if _client is not None and not _client.is_closed:
        await _client.aclose()
    _client = None


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------
def _client_auth_body() -> dict[str, str]:
    """构造客户端身份字段。

    - `client_id` 始终提供（文档：非 Authorization 头方式时必须提供）；
    - `client_secret` 仅在配置了密钥时提供（公开客户端提供它会被拒）。
    """
    body = {"client_id": config.BUNGIE_CLIENT_ID}
    if config.BUNGIE_CLIENT_SECRET:
        body["client_secret"] = config.BUNGIE_CLIENT_SECRET
    return body


def _basic_auth_header() -> dict[str, str]:
    """备用通道：Basic 认证头。

    当前实现走请求体，未使用本函数；保留它是为了让排障时能一行切换 ——
    若 Bungie 侧对某类应用只认 Authorization 头，改 `_post_token` 即可。
    """
    raw = f"{config.BUNGIE_CLIENT_ID}:{config.BUNGIE_CLIENT_SECRET}".encode()
    return {"Authorization": f"Basic {base64.b64encode(raw).decode()}"}


def _unwrap(payload: dict[str, Any], *, status: int | None) -> dict[str, Any]:
    """拆开 Bungie 标准信封，取出 `Response`；ErrorCode != 1 时抛 BungieError。"""
    error_code = payload.get("ErrorCode")
    if error_code != 1:
        raise BungieError(
            f"Bungie 接口返回错误：{payload.get('Message') or '未知错误'}"
            f"（ErrorCode={error_code}）",
            status=status,
            error_code=error_code if isinstance(error_code, int) else None,
            error_status=payload.get("ErrorStatus"),
        )
    response = payload.get("Response")
    if not isinstance(response, dict):
        raise BungieError("Bungie 接口返回体缺少 Response 字段", status=status)
    return response


async def _post_token(form: dict[str, str]) -> TokenBundle:
    """向 token 端点发一次请求并解析结果。exchange / refresh 共用。"""
    if not config.BUNGIE_CLIENT_ID:
        raise BungieError("未配置 BUNGIE_CLIENT_ID，无法进行 OAuth 流程")

    client = _get_client()
    try:
        resp = await client.post(
            config.BUNGIE_TOKEN_URL,
            data=form,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
    except httpx.HTTPError as exc:
        # 网络层异常（超时 / DNS / TLS）统一转换，避免上层出现两种异常类型
        raise BungieError(f"连接 Bungie token 端点失败：{exc}") from exc

    if resp.status_code != 200:
        # 失败响应是 OAuth 规范格式：{"error": "...", "error_description": "..."}
        detail = ""
        try:
            body = resp.json()
            detail = body.get("error_description") or body.get("error") or ""
        except ValueError:
            detail = resp.text[:200]
        raise BungieError(
            f"Bungie token 请求被拒绝（HTTP {resp.status_code}）：{detail or '无详情'}",
            status=resp.status_code,
        )

    data = resp.json()
    access_token = data.get("access_token")
    if not access_token:
        raise BungieError("Bungie token 响应缺少 access_token", status=resp.status_code)

    return TokenBundle(
        access_token=access_token,
        refresh_token=data.get("refresh_token"),
        expires_in=_as_int(data.get("expires_in")),
        refresh_expires_in=_as_int(data.get("refresh_expires_in")),
        membership_id=_as_str(data.get("membership_id")),
    )


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_str(value: Any) -> str | None:
    return None if value is None else str(value)


# ---------------------------------------------------------------------------
# 对外接口
# ---------------------------------------------------------------------------
def generate_auth_url(state: str) -> str:
    """生成 Bungie 官方授权链接。

    参数顺序与 Bungie 文档示例一致；**不含 scope，也不含 redirect_uri**
    （Bungie 不支持动态 scope；redirect_uri 省略时自动使用门户登记值）。
    """
    return (
        f"{config.BUNGIE_AUTHORIZE_URL}"
        f"?client_id={config.BUNGIE_CLIENT_ID}"
        f"&response_type=code"
        f"&state={state}"
    )


async def exchange_code_for_token(code: str) -> TokenBundle:
    """用授权码换取 access_token / refresh_token。

    必须先完成这一步才能访问任何用户级接口 —— 授权码本身不能当令牌用。
    """
    form = {"grant_type": "authorization_code", "code": code, **_client_auth_body()}
    return await _post_token(form)


async def refresh_access_token(refresh_token: str) -> TokenBundle:
    """用 refresh_token 换取新的 access_token。

    access_token 有效期仅 1 小时，refresh_token 为 90 天（7776000 秒），
    因此长期运行必然依赖本函数。

    返回的 `refresh_token` 可能为 None —— 此时调用方**必须保留旧值**，
    绝不能写成 None（见 database.upsert_binding 的处理）。
    """
    form = {"grant_type": "refresh_token", "refresh_token": refresh_token, **_client_auth_body()}
    return await _post_token(form)


async def get_membership_from_token(access_token: str) -> MembershipInfo:
    """用 access_token 拉取当前用户档案，返回主 Destiny 档案信息。

    端点：`GET /Platform/User/GetMembershipsForCurrentUser/`
    需要同时携带 `X-API-Key` 与 `Authorization: Bearer <token>`。
    """
    api_key = config.bungie_api_key()
    if not api_key:
        raise BungieError(f"未配置 {config.BUNGIE_API_KEY_ENV}，无法调用 Bungie 接口")

    client = _get_client()
    try:
        resp = await client.get(
            config.BUNGIE_MEMBERSHIP_URL,
            headers={"X-API-Key": api_key, "Authorization": f"Bearer {access_token}"},
        )
    except httpx.HTTPError as exc:
        raise BungieError(f"请求 Bungie 档案接口失败：{exc}") from exc

    if resp.status_code != 200:
        raise BungieError(
            f"获取 Bungie 档案失败（HTTP {resp.status_code}）"
            f"{'：访问令牌无效或已过期' if resp.status_code == 401 else ''}",
            status=resp.status_code,
        )

    response = _unwrap(resp.json(), status=resp.status_code)
    return pick_primary_membership(response)


def _is_empty_list(value: Any) -> bool:
    """value 是「空列表」时为 True；字段缺失（None）视为「未知」，返回 False。"""
    return isinstance(value, list) and len(value) == 0


def _cross_save_primary(memberships: list[dict[str, Any]]) -> dict[str, Any] | None:
    """按官方 `applicableMembershipTypes` 语义识别跨存档主账号；识别不到返回 None。

    官方 `UserInfoCard` 字段说明（community wiki / bungie-net）：
        未开启跨存档  : applicableMembershipTypes = [本账号类型]
        跨存档主账号  : 它覆盖的所有类型 + 自身类型（**非空**）
        被覆盖账号    : **空列表**
    因此只要列表中出现「空列表」成员，就说明该账号开启了跨存档，
    主账号即那个非空列表的成员（即便 Bungie 没有返回 primaryMembershipId）。
    """
    has_overridden = any(_is_empty_list(m.get("applicableMembershipTypes")) for m in memberships)
    if not has_overridden:
        return None
    return next(
        (m for m in memberships if not _is_empty_list(m.get("applicableMembershipTypes"))),
        None,
    )


def pick_primary_membership(response: dict[str, Any]) -> MembershipInfo:
    """从 `UserMembershipData` 中挑出「主档案」。

    选择优先级（命中即返回）：
        1. `primaryMembershipId` 指定的档案 —— Bungie 明确给出的主账号，最权威；
        2. 跨存档主账号 —— 由 `applicableMembershipTypes` 语义识别（见下方辅助函数），
           覆盖 `primaryMembershipId` 缺失的老账号；
        3. 列表第一条（兜底）。

    这样即使用户同时绑定了 Xbox / Steam / PSN 多个平台，也能稳定命中同一个档案。

    说明：**不再用 `crossSaveOverride` 判定**。该字段官方定义是「覆盖本账号的类型」，
    即只有**被覆盖**的账号才非空；拿它与自身 `membershipType` 比较在语义上是自相矛盾的，
    属于永远为假的无效判定（旧实现的这个分支实际从未命中）。
    """
    memberships = response.get("destinyMemberships") or []
    if not isinstance(memberships, list) or not memberships:
        raise BungieError(
            "该 Bungie 账号下没有找到《命运2》档案。"
            "请确认已创建过守护者角色并完成跨存档设置。"
        )

    primary_id = _as_str(response.get("primaryMembershipId"))
    chosen: dict[str, Any] | None = None

    if primary_id:
        chosen = next(
            (m for m in memberships if _as_str(m.get("membershipId")) == primary_id), None
        )
    if chosen is None:
        chosen = _cross_save_primary(memberships)
    if chosen is None:
        chosen = memberships[0]

    membership_id = _as_str(chosen.get("membershipId"))
    membership_type = _as_int(chosen.get("membershipType"))
    if not membership_id or membership_type is None:
        raise BungieError("Bungie 档案缺少 membershipId / membershipType 字段")

    # 展示名：新版优先 bungieGlobalDisplayName + 数字后缀，回退旧版 displayName
    global_name = _as_str(chosen.get("bungieGlobalDisplayName"))
    global_code = chosen.get("bungieGlobalDisplayNameCode")
    legacy_name = _as_str(chosen.get("displayName"))
    if global_name and global_code is not None:
        display_name = f"{global_name}#{global_code}"
    else:
        display_name = global_name or legacy_name or f"守护者{membership_id[-4:]}"

    net_user = response.get("bungieNetUser") or {}
    return MembershipInfo(
        membership_id=membership_id,
        membership_type=membership_type,
        display_name=display_name,
        bungie_net_name=_as_str(net_user.get("displayName")),
    )
