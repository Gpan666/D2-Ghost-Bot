# -*- coding: utf-8 -*-
"""机灵大哥 · QQ 指令面板创建脚本（一次性运维脚本，不参与机器人运行时）。

为什么需要它
------------
QQ 的「指令面板」**只能通过 HTTP API 创建**，开放平台网页后台没有入口。
官方文档：https://bot.q.qq.com/wiki/develop/api-v2/server-inter/menu-panel/

为什么拆成两个面板
------------------
官方硬限制：一个指令面板**最多 20 个元素**；一个机器人**最多 20 个面板**。
「机灵大哥」共 21 条指令，因此拆成 2 个面板：
    - 账号绑定（3 条）
    - 命运2查询（18 条，未超过 20）
c2c（单聊）与 group（群聊）两个场景各需一份 ⇒ 共 4 个面板。

调用链
------
    1) POST https://bots.qq.com/app/getAppAccessToken
       body = {"appId": "...", "clientSecret": "..."}      -> {"access_token": "...", ...}
    2) POST {API_BASE}/v2/panels
       header = Authorization: QQBot <access_token>  +  X-Union-Appid: <AppID>
       body   = {"scope": "c2c|group", "target_type": "all",
                 "panel": {"items": [...], "remark": "..."}}

用法
----
    # 默认行为 = 同步：线上已有同 remark 的面板走「修改」，没有才「新建」，
    #          因此新增 / 改名 / 删除指令后**重跑这一条即可**，不需要先删再建。
    docker compose exec qqbot-jiling python /app/scripts/create_qq_panels.py
    # 只打印将要提交的内容、不真正调用接口
    docker compose exec qqbot-jiling python /app/scripts/create_qq_panels.py --dry-run
    # 查询线上现有面板（含每条指令名，用来确认是否已经生效）
    docker compose exec qqbot-jiling python /app/scripts/create_qq_panels.py --list

安全
----
    - AppID / AppSecret **不硬编码**，一律从 config/.env.prod 读取；
    - access_token 打印时**打码**（日志里出现明文 token 是最常见的泄露途径）；
    - 只加载 .env.prod 这一个文件，不叠加 .env，保证密钥来源唯一。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

import httpx
from dotenv import dotenv_values

# ---------------------------------------------------------------------------
# 一、配置来源（与 core/config.py 保持同一套约定）
# ---------------------------------------------------------------------------
CONFIG_DIR = Path(os.environ.get("QQBOT_CONFIG_DIR", "/app/config"))
ENV_FILE = CONFIG_DIR / ".env.prod"

# ---------------------------------------------------------------------------
# 二、接口地址与限制
# ---------------------------------------------------------------------------
API_BASE_PROD = "https://api.sgroup.qq.com"
API_BASE_SANDBOX = "https://sandbox.api.sgroup.qq.com"

# 换票地址：**唯一可用的是 bots.qq.com**（官方适配器 qq_auth_base 的默认值就是它）。
# api.sgroup.qq.com 上的这个路径已下线，实测返回：
#   HTTP 404 {"message":"不支持的调用","code":11001,"err_code":40011002}
# 所以 bots.qq.com 排第一，api.sgroup.qq.com 仅作兜底；两个都会尝试，全部失败才报错。
TOKEN_URLS = (
    "https://bots.qq.com/app/getAppAccessToken",
    "https://api.sgroup.qq.com/app/getAppAccessToken",
)

REQUEST_TIMEOUT = 20.0
# 面板接口限频 10 QPM；4 次请求本不会触发，留点间隔以防并发冲突（err_code 40030009）。
REQUEST_INTERVAL = 0.6

# 官方硬限制（本地预检用，最终以接口判定为准）
MAX_ITEMS_PER_PANEL = 20
MAX_NAME_LEN = 14
MAX_DESC_LEN = 30

# ---------------------------------------------------------------------------
# 三、面板定义 —— 要新增指令就改这两个列表，然后重新运行脚本
# ---------------------------------------------------------------------------
# 说明：item 的 name 是「点击后填入聊天输入框」的内容，所以**不带前导斜杠**；
#       remark 是给开发者标记用途的备注（不对用户展示）。
BIND_ITEMS: list[dict[str, str]] = [
    {"type": "command", "name": "绑定", "desc": "绑定你的Bungie账号"},
    {"type": "command", "name": "我的绑定", "desc": "查看当前绑定的Bungie账号"},
    {"type": "command", "name": "解绑", "desc": "解除Bungie账号绑定"},
]

QUERY_ITEMS: list[dict[str, str]] = [
    {"type": "command", "name": "raid", "desc": "团队突袭统计"},
    {"type": "command", "name": "地牢", "desc": "地牢统计"},
    {"type": "command", "name": "周常", "desc": "本周完成的突袭与地牢"},
    {"type": "command", "name": "PVP", "desc": "熔炉竞技场生涯"},
    {"type": "command", "name": "智谋", "desc": "智谋生涯统计"},
    {"type": "command", "name": "生涯", "desc": "玩家生涯数据"},
    {"type": "command", "name": "称号", "desc": "查询玩家的称号进度"},
    {"type": "command", "name": "热力图", "desc": "游玩热力图"},
    {"type": "command", "name": "武器", "desc": "武器查询"},
    {"type": "command", "name": "护甲", "desc": "护甲查询"},
    {"type": "command", "name": "套装查询", "desc": "护甲套装 2/4 件效果"},
    {"type": "command", "name": "配装", "desc": "查看当前绑定角色配装"},
    {"type": "command", "name": "perk查询", "desc": "Perk 资料"},
    {"type": "command", "name": "武器筛选", "desc": "自由条件筛选武器"},
    {"type": "command", "name": "仓库搜索", "desc": "搜索仓库和装备栏里的武器和护甲"},
    {"type": "command", "name": "红框", "desc": "红框图样进度"},
    {"type": "command", "name": "红框获取", "desc": "红框武器获取指南"},
    {"type": "command", "name": "职业金", "desc": "搜索仓库的3个职业的职业金"},
    {"type": "command", "name": "老九", "desc": "老九本周又在卖什么"},
]

PANEL_DEFS: list[dict] = [
    {"remark": "机灵大哥-账号绑定", "items": BIND_ITEMS},
    {"remark": "机灵大哥-命运2查询", "items": QUERY_ITEMS},
]

# 生效场景：单聊 + 群聊各建一套
SCOPES: tuple[str, ...] = ("c2c", "group")


# ---------------------------------------------------------------------------
# 四、小工具
# ---------------------------------------------------------------------------
def mask(value: str, keep: int = 4) -> str:
    """打码后再打印：只保留首尾少量字符（与 core/config.py 的 masked() 同思路）。"""
    if not value:
        return "<空>"
    if len(value) <= keep * 2:
        return "*" * len(value)
    return f"{value[:keep]}...{value[-keep:]}(len={len(value)})"


def pretty(obj: object, limit: int = 800) -> str:
    """把响应体压成一行便于查看；过长则截断。"""
    text = json.dumps(obj, ensure_ascii=False) if isinstance(obj, (dict, list)) else str(obj)
    return text if len(text) <= limit else text[:limit] + " ...(截断)"


# ---------------------------------------------------------------------------
# 五、配置读取
# ---------------------------------------------------------------------------
def load_config() -> tuple[str, str, bool]:
    """从 .env.prod 读 QQ_BOTS，取出第一个机器人的 AppID / AppSecret / 是否沙箱。

    只加载 .env.prod 一个文件；不读进程环境变量，避免密钥来源不清。
    """
    if not ENV_FILE.is_file():
        raise SystemExit(f"找不到配置文件：{ENV_FILE}")

    values = {k: v for k, v in dotenv_values(ENV_FILE).items() if v is not None}

    raw = values.get("QQ_BOTS", "")
    if not raw:
        raise SystemExit(f"{ENV_FILE} 里没有 QQ_BOTS，无法获取 AppID / AppSecret。")

    try:
        bots = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"QQ_BOTS 不是合法 JSON：{exc}") from exc

    if not isinstance(bots, list) or not bots:
        raise SystemExit("QQ_BOTS 应为非空 JSON 数组。")

    bot = bots[0] if isinstance(bots[0], dict) else {}
    app_id = str(bot.get("id", "")).strip()
    secret = str(bot.get("secret", "")).strip()
    if not app_id or not secret:
        raise SystemExit("QQ_BOTS[0] 缺少 id 或 secret（请检查 .env.prod）。")

    sandbox = str(values.get("QQ_IS_SANDBOX", "")).strip().lower() in {"1", "true", "yes", "on"}
    return app_id, secret, sandbox


def resolve_api_base(sandbox: bool) -> str:
    return API_BASE_SANDBOX if sandbox else API_BASE_PROD


# ---------------------------------------------------------------------------
# 六、请求体组装 / 本地预检
# ---------------------------------------------------------------------------
def build_payload(scope: str, panel: dict) -> dict:
    """按官方 schema 组装创建请求体。

    注意两点（照抄网页示例很容易错）：
      1. items 与 remark 必须**嵌在 panel 对象里**，不是顶层字段；
      2. target_type=all 表示对该场景下**所有**用户/群生效
         （不传或传 specific 都需要额外指定 openid，单聊/群聊用户看不到）。
    """
    return {
        "scope": scope,
        "target_type": "all",
        "panel": {
            "items": panel["items"],
            "remark": panel["remark"],
        },
    }


def validate_panels() -> list[str]:
    """本地预检：超出官方长度/数量限制时给出告警（不阻断，最终由接口判定）。"""
    warnings: list[str] = []
    for panel in PANEL_DEFS:
        count = len(panel["items"])
        if count > MAX_ITEMS_PER_PANEL:
            warnings.append(f"{panel['remark']}：{count} 个元素，超过单面板上限 {MAX_ITEMS_PER_PANEL}")
        for item in panel["items"]:
            if len(item["name"]) > MAX_NAME_LEN:
                warnings.append(f"{panel['remark']}/{item['name']}：名称超过 {MAX_NAME_LEN} 字符")
            if len(item.get("desc", "")) > MAX_DESC_LEN:
                warnings.append(f"{panel['remark']}/{item['name']}：描述超过 {MAX_DESC_LEN} 字符")
    return warnings


def looks_like_exists(data: object) -> bool:
    """判断响应是否表示「面板已存在」。

    QQ 官方错误码表里**没有**专门的「重复创建」码，所以这里退一步：
    对整个响应（含错误文案）做关键字匹配，尽量兼容后端实际返回。
    """
    if isinstance(data, str):
        text = data
    elif isinstance(data, (dict, list)):
        text = json.dumps(data, ensure_ascii=False)
    else:
        return False
    lowered = text.lower()
    return any(key in lowered for key in ("exist", "duplicate", "重复", "已存在"))


# ---------------------------------------------------------------------------
# 七、接口调用
# ---------------------------------------------------------------------------
async def fetch_access_token(client: httpx.AsyncClient, app_id: str, secret: str) -> str:
    """换取 access_token（AppID + AppSecret → token）。

    两个坑：
      1. 换票接口**失败时也可能返回 HTTP 200** —— 业务错误放在 body 的 code/message 里
         （例如 code=10004「机器人不存在」）。所以不能只看状态码，必须校验 access_token。
      2. 端点地址会变（api.sgroup.qq.com 上的旧路径已 404）。因此这里**把所有候选地址
         都试一遍**，全部失败才报错，并把每次尝试的原始响应打出来，便于定位。
    """
    payload = {"appId": app_id, "clientSecret": secret}
    attempts: list[str] = []

    for url in TOKEN_URLS:
        print(f"[token] POST {url}")
        try:
            resp = await client.post(url, json=payload)
        except httpx.RequestError as exc:
            detail = f"连接失败 {type(exc).__name__}: {exc}"
            print(f"[token]   {detail}")
            attempts.append(f"{url} -> {detail}")
            continue

        print(f"[token]   HTTP {resp.status_code}")

        try:
            data = resp.json()
        except ValueError:
            data = None

        if isinstance(data, dict) and data.get("access_token"):
            # 打印打码后的响应，明文 token 绝不进日志
            safe = dict(data)
            safe["access_token"] = mask(str(data["access_token"]))
            print(f"[token]   换票成功：{pretty(safe)}")
            return str(data["access_token"])

        detail = pretty(data) if data is not None else f"非 JSON 响应：{resp.text[:200]}"
        print(f"[token]   {detail}")
        attempts.append(f"{url} -> HTTP {resp.status_code} {detail}")

    raise SystemExit(
        "[token] 所有换票地址均失败：\n"
        + "\n".join(f"        - {item}" for item in attempts)
        + "\n        排查顺序："
        "① QQ_BOTS 的 id/secret 是否取自「机器人」页签的 AppID/AppSecret"
        "（不要用频道机器人或其它应用的凭据）；"
        "② 该机器人是否已在 QQ 开放平台创建成功。"
    )


async def create_one(
    client: httpx.AsyncClient,
    api_base: str,
    token: str,
    app_id: str,
    scope: str,
    panel: dict,
) -> str:
    """创建单个面板，返回 'created' / 'exists' / 'failed'。"""
    url = f"{api_base}/v2/panels"
    headers = {
        # 官方 v2 鉴权：Authorization: QQBot <access_token>，另需 X-Union-Appid 头
        "Authorization": f"QQBot {token}",
        "X-Union-Appid": app_id,
    }

    print()
    print(f"== 创建面板 [{scope}] {panel['remark']}（{len(panel['items'])} 个指令）==")
    print(f"   POST {url}")

    try:
        resp = await client.post(url, headers=headers, json=build_payload(scope, panel))
    except httpx.RequestError as exc:
        print(f"   HTTP 请求失败：{type(exc).__name__}: {exc}")
        return "failed"

    print(f"   HTTP {resp.status_code}")

    data: object = None
    try:
        data = resp.json()
    except ValueError:
        print(f"   响应体（非 JSON）：{resp.text[:500]}")
    else:
        print(f"   响应体：{pretty(data)}")

    # 成功判据：HTTP 200 且带 panel_id
    if resp.status_code == 200 and isinstance(data, dict) and data.get("panel_id"):
        print(f"   -> 成功，panel_id = {data['panel_id']}")
        return "created"

    # 已存在
    if looks_like_exists(data) or looks_like_exists(resp.text):
        print("   -> 已存在，跳过")
        return "exists"

    # 常见错误码给点排查线索
    err_code = data.get("err_code") if isinstance(data, dict) else None
    if err_code == 40030013:
        print(
            f"   -> 超出数量限制（一个机器人最多 20 个面板，单面板最多 {MAX_ITEMS_PER_PANEL} 个元素）；"
            "请先删除旧面板再重试"
        )
    elif err_code == 40030020:
        print("   -> 内容存在安全风险，请修改面板文案后重试")
    elif err_code == 40030009:
        print("   -> 面板操作进行中（并发冲突），请稍后重试")
    elif err_code == 40030011:
        print("   -> 生效场景不合法，scope 仅支持 c2c/group/channel/dm")
    elif err_code == 40030015:
        print("   -> 面板元素类型不合法，type 仅支持 command/link")

    print(f"   -> 失败（err_code={err_code}）")
    return "failed"


async def update_one(
    client: httpx.AsyncClient,
    api_base: str,
    token: str,
    app_id: str,
    scope: str,
    panel_id: str,
    panel: dict,
) -> bool:
    """调用「修改指令面板」接口把新的 items 提交上去。

    官方接口族里 GET/DELETE 的路径都是 /v2/panels/{panel_id}，按同一套 REST 风格
    推测修改是 PUT —— 但请求体到底要不要带 scope/target_type 文档没写死，
    所以这里**先提交完整体**（与创建一致），失败再退回只提交 panel 的精简体。

    两个都不行就返回 False，交给上层走「删掉重建」。
    """
    url = f"{api_base}/v2/panels/{panel_id}"
    full = build_payload(scope, panel)
    minimal = {"panel": {"items": panel["items"], "remark": panel["remark"]}}

    for label, body in (("完整体", full), ("精简体", minimal)):
        print(f"\n== 修改面板 [{scope}] {panel['remark']}（{len(panel['items'])} 个指令，{label}）==")
        print(f"   PUT {url}")
        try:
            resp = await client.request(
                "PUT", url, headers=_auth_headers(token, app_id), json=body
            )
        except httpx.RequestError as exc:
            print(f"   HTTP 请求失败：{type(exc).__name__}: {exc}")
            continue

        try:
            data: object = resp.json()
        except ValueError:
            data = None
        print(f"   HTTP {resp.status_code} | {pretty(data) if data is not None else resp.text[:300]}")

        if 200 <= resp.status_code < 300:
            print("   -> 修改成功")
            return True

    return False


# ---------------------------------------------------------------------------
# 八、主流程
# ---------------------------------------------------------------------------
def _auth_headers(token: str, app_id: str) -> dict[str, str]:
    """官方 v2 鉴权头：Authorization: QQBot <token> + X-Union-Appid。"""
    return {"Authorization": f"QQBot {token}", "X-Union-Appid": app_id}


async def panel_detail(
    client: httpx.AsyncClient, api_base: str, token: str, app_id: str, panel_id: str
) -> dict:
    """查询单个面板详情（GET /v2/panels/{panel_id}）—— 列表接口只给 panel_id，
    要看面板里到底有哪些指令（比如是否已下线的「宗师」）必须再取详情。"""
    resp = await client.get(
        f"{api_base}/v2/panels/{panel_id}", headers=_auth_headers(token, app_id)
    )
    if resp.status_code >= 400:
        print(f"[detail] {panel_id} -> HTTP {resp.status_code} {resp.text[:200]}")
        return {}
    try:
        data = resp.json()
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    # 详情可能把面板对象放在 "panel" 里，也可能直接平铺 —— 两种都兼容
    if isinstance(data.get("panel"), dict):
        return data["panel"]
    return data


async def list_panels(
    client: httpx.AsyncClient, api_base: str, token: str, app_id: str
) -> list[dict]:
    """查询机器人当前所有指令面板（GET /v2/panels，**scope 必填**）。

    两个官方细节（2026-09-23 实测确认）：
      · 不带 scope 直接 400；必须按 c2c / group 分别拉取；
      · 响应体字段是 ``records``（不是 panels），分页靠 next_cursor / is_end。
    列表只返回 panel_id，指令明细要再调一次详情接口。
    """
    found: list[dict] = []
    for scope in ("c2c", "group"):
        cursor = ""
        while True:
            params: dict[str, str] = {"scope": scope, "limit": "50"}
            if cursor:
                params["cursor"] = cursor
            resp = await client.get(
                f"{api_base}/v2/panels", headers=_auth_headers(token, app_id), params=params
            )
            if resp.status_code >= 400:
                print(f"[list] scope={scope} -> HTTP {resp.status_code} {resp.text[:200]}")
                break
            try:
                data = resp.json()
            except ValueError:
                print(f"[list] scope={scope} -> 非 JSON 响应 {resp.text[:200]}")
                break
            records = data.get("records") or []
            for record in records:
                panel_id = str(record.get("panel_id") or "")
                if not panel_id:
                    continue
                detail = await panel_detail(client, api_base, token, app_id, panel_id)
                items = detail.get("items") or []
                if not items and not detail:
                    print(f"[list]   （{panel_id} 详情取不到，原始结构未知）")
                names = "、".join(
                    str((it or {}).get("name") or "?") for it in items if isinstance(it, dict)
                )
                print(
                    f"[list] {scope:5s} | {panel_id} | {detail.get('remark') or '-'} "
                    f"| {len(items)} 项 | {names}"
                )
                for it in items:
                    if isinstance(it, dict):
                        print(f"[list]     - {it.get('name')} :: {it.get('desc')}")
                found.append({"panel_id": panel_id, "scope": scope, "detail": detail})
                await asyncio.sleep(REQUEST_INTERVAL)
            if data.get("is_end") or not data.get("next_cursor"):
                break
            cursor = str(data.get("next_cursor") or "")
    print(f"[list] 合计 {len(found)} 个面板")
    return found


async def delete_panel(
    client: httpx.AsyncClient, api_base: str, token: str, app_id: str, panel_id: str
) -> bool:
    """删除单个面板（DELETE /v2/panels/{panel_id}）。"""
    url = f"{api_base}/v2/panels/{panel_id}"
    resp = await client.request(
        "DELETE", url, headers=_auth_headers(token, app_id)
    )
    print(f"[delete] DELETE {url} -> HTTP {resp.status_code} | {resp.text[:160]}")
    return 200 <= resp.status_code < 300


async def delete_all_panels(
    client: httpx.AsyncClient, api_base: str, token: str, app_id: str
) -> int:
    """清空全部面板（用于彻底下线含旧指令的面板后再重建）。"""
    panels = await list_panels(client, api_base, token, app_id)
    removed = 0
    for panel in panels:
        if await delete_panel(client, api_base, token, app_id, panel["panel_id"]):
            removed += 1
        await asyncio.sleep(REQUEST_INTERVAL)
    print(f"[delete] 已删除 {removed}/{len(panels)} 个面板")
    return removed


async def sync_panels(
    client: httpx.AsyncClient, api_base: str, token: str, app_id: str
) -> list[tuple[str, str, str]]:
    """把 PANEL_DEFS **同步**到线上：已存在同 remark 的面板走修改，没有才新建。

    修改失败（接口不支持 / 参数不合）自动降级为该面板的「删除 → 重建」，
    保证最终线上内容与 PANEL_DEFS 一致。
    """
    existing = await list_panels(client, api_base, token, app_id)
    # scope -> remark -> panel_id
    mapping: dict[str, dict[str, str]] = {}
    for panel in existing:
        detail = panel.get("detail") or {}
        remark = str(detail.get("remark") or "")
        if remark:
            mapping.setdefault(panel["scope"], {})[remark] = panel["panel_id"]

    results: list[tuple[str, str, str]] = []
    for scope in SCOPES:
        for panel in PANEL_DEFS:
            remark = panel["remark"]
            panel_id = mapping.get(scope, {}).get(remark)
            if panel_id:
                if await update_one(client, api_base, token, app_id, scope, panel_id, panel):
                    results.append((scope, remark, "updated"))
                    await asyncio.sleep(REQUEST_INTERVAL)
                    continue
                print(f"   -> 修改失败，降级为「删除 → 重建」")
                await delete_panel(client, api_base, token, app_id, panel_id)
                await asyncio.sleep(REQUEST_INTERVAL)
            outcome = await create_one(client, api_base, token, app_id, scope, panel)
            results.append((scope, remark, outcome))
            await asyncio.sleep(REQUEST_INTERVAL)
    return results


async def run(dry_run: bool, do_list: bool = False, do_delete_all: bool = False) -> int:
    app_id, secret, sandbox = load_config()
    api_base = resolve_api_base(sandbox)

    print("机灵大哥 · QQ 指令面板创建")
    print(f"  配置文件 ：{ENV_FILE}")
    print(f"  AppID    ：{mask(app_id)}")
    print(f"  AppSecret：{mask(secret)}")
    print(f"  接口环境 ：{'沙箱 sandbox' if sandbox else '正式 prod'}（{api_base}）")
    print(f"  请求计划 ：{len(PANEL_DEFS)} 个面板 × {len(SCOPES)} 个场景 = {len(PANEL_DEFS) * len(SCOPES)} 次请求")

    for warning in validate_panels():
        print(f"  [预检告警] {warning}")

    if dry_run:
        print("\n--dry-run：仅打印将提交的请求体，不调用任何接口 --")
        for scope in SCOPES:
            for panel in PANEL_DEFS:
                print(f"\n[{scope}] {panel['remark']}")
                print(json.dumps(build_payload(scope, panel), ensure_ascii=False, indent=2))
        return 0

    results: list[tuple[str, str, str]] = []
    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
        token = await fetch_access_token(client, app_id, secret)
        if do_list:
            await list_panels(client, api_base, token, app_id)
            return 0
        if do_delete_all:
            await delete_all_panels(client, api_base, token, app_id)
            return 0
        # 默认走「同步」：线上已有同 remark 的面板就修改，不存在才新建
        results = await sync_panels(client, api_base, token, app_id)

    print("\n================ 创建结果汇总 ================")
    label = {"created": "创建成功", "exists": "已存在，跳过", "failed": "失败", "updated": "修改成功"}
    for scope, remark, outcome in results:
        print(f"  [{scope:5s}] {remark:16s} {label.get(outcome, outcome)}")

    created = sum(1 for _, _, o in results if o == "created")
    exists = sum(1 for _, _, o in results if o == "exists")
    failed = sum(1 for _, _, o in results if o == "failed")
    print(f"  合计：成功 {created} / 已存在 {exists} / 失败 {failed}")

    if failed:
        print("\n建议：核对 AppID/AppSecret、机器人已上线，且面板总数未超过 20 个。")
        return 1

    print("\n完成。在 QQ 聊天窗口输入 / 即可看到两个指令面板。")
    return 0


def main() -> None:
    # 本地（尤其 Windows）调试时控制台默认 GBK，重设为 UTF-8 以免中文输出报错
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass

    # 一次性容器里跑时 stdout 取不回来，设 PANEL_LOG 让脚本自己把输出写进挂载目录
    log_path = os.environ.get("PANEL_LOG", "").strip()
    if log_path:
        handle = open(log_path, "w", encoding="utf-8")  # noqa: SIM115
        sys.stdout = handle  # type: ignore[assignment]
        sys.stderr = handle  # type: ignore[assignment]

    parser = argparse.ArgumentParser(description="创建机灵大哥的 QQ 指令面板（账号绑定 + 命运2查询）")
    parser.add_argument("--dry-run", action="store_true", help="只打印请求体，不调用接口")
    parser.add_argument("--list", action="store_true", help="只查询并打印现有面板列表")
    parser.add_argument(
        "--delete-all",
        action="store_true",
        help="删除机器人名下全部指令面板（用于清理含已下线指令的旧面板）",
    )
    args = parser.parse_args()

    sys.exit(asyncio.run(run(args.dry_run, args.list, args.delete_all)))


if __name__ == "__main__":
    main()
