# -*- coding: utf-8 -*-
"""机灵大哥 · /套装查询 —— 护甲套装 2/4 件效果查询（数据源：资料台 starside.work）。

    /套装查询 埃希恩记忆     （别名：armorset）
    /套装查询 VOG            → 玻璃拱顶来源的套装
    /套装查询 玻璃宝库        → 同上（别名）
    /套装查询 构造体          → 带「构造体」标签的全部套装

数据：``config/data/armor_sets.json``（由 ``scripts/fetch_armor_sets.py`` 抓取生成）
      ``config/data/source_aliases.json``（来源全名 ↔ 简称，手工维护）

匹配顺序（先精确后子串，命中即返回，多来源结果合并去重）：
    ① 精确匹配套装名
    ② 精确匹配来源（页面上的「来源」字段）
    ③ 精确匹配来源简称 / 别名（如 VOG → 玻璃拱顶；也支持分类名如 突袭/地牢）
    ④ 精确匹配功能性标签（如 构造体）
    ⑤ 以上都落空 → 子串匹配（同 ①→②→③→④ 顺序）

展示（2026-09-29 改版）：**命中 1 个或多个，每个套装都展开 2/4 件完整效果**；
多命中时按来源分组。效果描述里的关键词着色来自资料台 CSS（见 armor_set_card.html 的「逐字复制区」）。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from nonebot import on_command
from nonebot.adapters.qq import Message, MessageSegment
from nonebot.adapters.qq.event import MessageEvent
from nonebot.log import logger
from nonebot.params import CommandArg

from core import config, img_renderer

armor_set_cmd = on_command("套装查询", aliases={"armorset"}, priority=10, block=True)

USAGE = (
    "用法：/套装查询 关键词\n"
    "例：/套装查询 埃希恩记忆 ／ /套装查询 VOG ／ /套装查询 构造体"
)

_SET_TTL_SECONDS = 300.0  # 本地 JSON 的进程内缓存（改文件 5 分钟内生效）
_cache: dict[str, Any] = {"at": 0.0}


# ---------------------------------------------------------------------------
# 数据装载
# ---------------------------------------------------------------------------
def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        logger.warning(f"[套装查询] 数据文件缺失 | {path}")
    except Exception as exc:  # noqa: BLE001 - 数据坏了也不该打死指令
        logger.warning(f"[套装查询] 数据文件解析失败 | {path} | {exc}")
    return {}


def _norm(text: str) -> str:
    """匹配用归一化：去首尾空白 + 小写（中英混排时英文简称大小写不敏感）。"""
    return (text or "").strip().lower()


def _load_data() -> dict[str, Any]:
    """装载 armor_sets.json + source_aliases.json（带 5 分钟进程内缓存）。"""
    now = time.monotonic()
    if _cache.get("sets") and now - _cache["at"] < _SET_TTL_SECONDS:
        return _cache

    data_dir = Path(config.CONFIG_DIR) / "data"
    raw = _read_json(data_dir / "armor_sets.json")
    alias_raw = _read_json(data_dir / "source_aliases.json")

    sets: list[dict] = [s for s in (raw.get("sets") or []) if s.get("name")]
    sources: dict[str, list[str]] = raw.get("sources") or {}
    tags: dict[str, list[str]] = raw.get("tags") or {}

    # 别名 → 规范名（含"自己是自己的规范名"）；跳过 _ 开头的元数据键
    alias2canon: dict[str, str] = {}
    canon_aliases: dict[str, list[str]] = {}
    for canon, alist in alias_raw.items():
        if canon.startswith("_"):
            continue
        values = [str(x) for x in (alist or []) if str(x).strip()]
        canon_aliases[canon] = values
        alias2canon.setdefault(_norm(canon), canon)
        for a in values:
            alias2canon.setdefault(_norm(a), canon)

    _cache.update(
        {"at": now, "sets": sets, "sources": sources, "tags": tags,
         "alias2canon": alias2canon, "canon_aliases": canon_aliases}
    )
    logger.info(
        f"[套装查询] 数据就绪 | 套装={len(sets)} | 来源={len(sources)} | 标签={len(tags)} "
        f"| 别名映射={len(alias2canon)}"
    )
    return _cache


# ---------------------------------------------------------------------------
# 匹配
# ---------------------------------------------------------------------------
def _match(keyword: str) -> tuple[list[dict], str]:
    """按 6 段顺序匹配，返回 (命中的套装列表, 命中方式说明)。"""
    d = _load_data()
    sets: list[dict] = d["sets"]
    alias2canon: dict[str, str] = d["alias2canon"]
    kw = _norm(keyword)
    if not sets or not kw:
        return [], ""

    def by_name(s: dict) -> bool:
        return _norm(s.get("name")) == kw

    def by_source(s: dict) -> bool:
        return _norm(s.get("source")) == kw

    def by_category(s: dict) -> bool:
        return _norm(s.get("category")) == kw

    def by_tag(s: dict) -> bool:
        return any(_norm(t) == kw for t in (s.get("tags") or []))

    # —— ① 套装名 ——
    hit = [s for s in sets if by_name(s)]
    if hit:
        return hit, "套装名"

    # —— ② 来源 ——
    hit = [s for s in sets if by_source(s)]
    if hit:
        return hit, "来源"

    # —— ③ 来源简称 / 别名（VOG → 玻璃拱顶；也接受分类名） ——
    canon = alias2canon.get(kw)
    if canon:
        hit = [s for s in sets if _norm(s.get("source")) == _norm(canon)]
        if not hit:
            hit = [s for s in sets if _norm(s.get("category")) == _norm(canon)]
        if hit:
            return hit, f"简称/别名 → {canon}"
    hit = [s for s in sets if by_category(s)]
    if hit:
        return hit, "分类"

    # —— ④ 功能标签 ——
    hit = [s for s in sets if by_tag(s)]
    if hit:
        return hit, "标签"

    # —— ⑤ 子串兜底（同 ①→②→③→④ 顺序） ——
    hit = [s for s in sets if kw in _norm(s.get("name"))]
    if hit:
        return hit, "套装名（模糊）"
    hit = [s for s in sets if kw in _norm(s.get("source"))]
    if hit:
        return hit, "来源（模糊）"
    hit = [s for s in sets if any(kw in _norm(t) for t in (s.get("tags") or []))]
    if hit:
        return hit, "标签（模糊）"
    return [], ""


def _dedupe(items: list[dict]) -> list[dict]:
    """按套装名去重并保持稳定顺序。"""
    seen: set[str] = set()
    out: list[dict] = []
    for s in items:
        key = str(s.get("name"))
        if key not in seen:
            seen.add(key)
            out.append(s)
    return out


# ---------------------------------------------------------------------------
# 卡片数据
# ---------------------------------------------------------------------------
def _aliases_of(source: str) -> list[str]:
    return list((_load_data()["canon_aliases"] or {}).get(source) or [])


def _effect(piece: dict | None) -> dict[str, str]:
    """一条效果的展示字段：name（金色标题）+ desc_html（净化片段，保留资料台着色 class）+ desc（纯文本兜底）。"""
    p = piece or {}
    return {
        "name": str(p.get("name") or ""),
        "desc": str(p.get("desc") or ""),
        "desc_html": str(p.get("desc_html") or ""),
    }


def build_armor_set_card_data(keyword: str) -> dict[str, Any] | None:
    """构造 /套装查询 卡片数据；数据未装载时返回 None。

    命中 1 套 / 多套**走同一条路径**：每个套装都展开 2/4 件完整效果；
    多命中时按来源分组（模板只在来源数 > 1 时画分组头）。
    """
    d = _load_data()
    if not d.get("sets"):
        return None

    matched, how = _match(keyword)
    matched = _dedupe(matched)
    kw = keyword.strip()

    # 按来源分组（保持稳定顺序）
    order: list[str] = []
    grouped: dict[str, list[dict]] = {}
    for s in matched:
        src = s.get("source") or "其他"
        if src not in grouped:
            grouped[src] = []
            order.append(src)
        grouped[src].append(
            {
                "name": s.get("name"),
                "category": s.get("category") or "",
                "tags": list(s.get("tags") or []),
                "two_piece": _effect(s.get("two_piece")),
                "four_piece": _effect(s.get("four_piece")),
            }
        )

    data: dict[str, Any] = {
        "title": f"套装查询 · {kw}",
        "subtitle": "",
        "chips": [],
        "screenshot_src": "",
        "footer_left": "护甲套装 · 2/4 件效果",
        "footer_right": f"共 {len(d['sets'])} 套",
        "keyword": kw,
        "total": len(matched),
        "group_count": len(order),
        "groups": [
            {"source": src, "aliases": _aliases_of(src), "sets": grouped[src]} for src in order
        ],
        "text_fallback": "",
    }

    if not matched:
        data["subtitle"] = "没有匹配的护甲套装"
        data["text_fallback"] = (
            f"套装查询「{kw}」：没有匹配的护甲套装。可试 /套装查询 构造体 或 /套装查询 玻璃拱顶。"
        )
        return data

    if len(matched) == 1:
        s = matched[0]
        tags = list(s.get("tags") or [])
        tp, fp = _effect(s.get("two_piece")), _effect(s.get("four_piece"))
        data["subtitle"] = f"命中 1 套（按{how}）· {s.get('category') or '护甲套装'}"
        data["chips"] = [c for c in [s.get("category"), s.get("source")] if c] + [f"{len(tags)} 个标签"]
        data["text_fallback"] = (
            f"【{s.get('name')}】（来源：{s.get('source') or '—'}｜标签：{'、'.join(tags) or '无'}）\n"
            f"2 件 · {tp['name']}：{tp['desc']}\n"
            f"4 件 · {fp['name']}：{fp['desc']}"
        )
        return data

    # 多命中：完整效果由模板逐套展开；这里只做汇总 + 名称清单（纯文本兜底用）
    data["subtitle"] = f"命中 {len(matched)} 套（按{how}）· 覆盖 {len(order)} 个来源"
    data["chips"] = [f"关键词「{kw}」", f"{len(order)} 个来源", f"{len(matched)} 套"]
    lines: list[str] = []
    for src in order:
        lines.append(f"· {src}")
        for item in grouped[src]:
            lines.append(f"    {item['name']}（{'、'.join(item['tags']) or '无标签'}）")
    data["text_fallback"] = (
        f"套装查询「{kw}」：命中 {len(matched)} 套 / {len(order)} 个来源\n" + "\n".join(lines)
    )
    return data


# ---------------------------------------------------------------------------
# 指令入口
# ---------------------------------------------------------------------------
@armor_set_cmd.handle()
async def handle_armor_set(event: MessageEvent, arg: Message = CommandArg()) -> None:
    keyword = str(arg).strip()
    if not keyword:
        await armor_set_cmd.finish(Message(USAGE))
        return

    try:
        data = build_armor_set_card_data(keyword)
    except Exception as exc:  # noqa: BLE001
        logger.exception(f"[套装查询] 组装卡片数据异常 | {type(exc).__name__}: {exc}")
        await armor_set_cmd.finish(Message("查询出错了，稍后再试试。"))
        return

    if data is None:
        await armor_set_cmd.finish(Message("护甲套装数据未就绪（需先跑 scripts/fetch_armor_sets.py）。"))
        return

    fallback = str(data.get("text_fallback") or USAGE)
    try:
        png: bytes = await img_renderer.render_template(
            "armor_set_card.html",
            data,
            width=config.IMG_RENDER_WIDTH,
            timeout=config.IMG_RENDER_TIMEOUT,
        )
    except img_renderer.RenderError as exc:
        logger.error(f"[套装查询] 卡片渲染失败，回退纯文本 | {exc}")
        await armor_set_cmd.finish(Message(fallback))
        return
    await armor_set_cmd.finish(Message([MessageSegment.file_image(png, "armor_set_card.png")]))
