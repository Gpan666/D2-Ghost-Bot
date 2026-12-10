# -*- coding: utf-8 -*-
"""抓取「资料台 starside.work 护甲套装」静态页 → config/data/armor_sets.json。

数据源：https://starside.work/armor-sets/index.html （**静态 HTML**，无需 Playwright）

真实结构（2026-09-29 实测核对，56 套装 / 7 分类 / 112 条效果）：
    <section class="cat"><h2>目的地</h2>
      <article class="set" id="set-1-1">
        <div class="set-id">
          <h3>第七炽天使</h3>
          <dl class="set-meta"><div><dt>来源</dt><dd>发射基地</dd></div></dl>
          <ul class="set-tags"><li>回转</li><li>范围伤害</li><li>构造体</li></ul>
        </div>
        <div class="set-bonuses">
          <section class="bonus">
            <h4 class="bonus-head"><img class="bonus-icon" src="icons/002.png">
              <span class="piece">2 件</span><span class="bonus-name">拉斯普廷的怒火</span></h4>
            <div class="bonus-body"><p>使用<span class="el-solar">烈日</span>技能…</p></div>
          </section>
          <section class="bonus">…4 件…</section>
        </div>
      </article>
    </section>

⚠️ 与常识不符的三处（按真实页面为准）：
    1. `dl.set-meta` 的 dt **不只有「来源」**，还有「赛季 / 类型 / 更新」⇒ 全量存进 meta，
       `source` 优先取 dt=来源，缺则退回 赛季/类型。
    2. `div.bonus-body` 内是多个 `<p>` + 可能 `<ul>`，**并且带关键词着色 span**
       （`el-arc/el-solar/enemy/orb/health/term/exotic/…`）—— 颜色由资料台 CSS 定义。
       ⇒ 本脚本**保留净化后的 HTML 片段** `desc_html`（供卡片原样复现颜色），
          同时另存纯文本 `desc`（供纯文本兜底）。
    3. 关键词 span 的 class 是**白名单**保留的，其余属性/标签一律剥掉（防注入/防布局污染）。

解析器：**优先 BeautifulSoup(+lxml)**；容器里没装（本项目 requirements 未含）时自动退回
       **标准库兜底解析器**。两者输出已本地逐字段比对一致 ⇒ 无需为它改依赖 + 重建镜像。

用法：
    python scripts/fetch_armor_sets.py                      # 在线抓取并写 JSON
    python scripts/fetch_armor_sets.py --html x.html         # 离线调试
    python scripts/fetch_armor_sets.py --parser stdlib       # 强制标准库解析器
    python scripts/fetch_armor_sets.py --inspect 第七炽天使   # 打印某套装的 desc_html/desc_segments
"""

from __future__ import annotations

import argparse
import html as _html
import json
import re
import sys
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

import httpx

URL = "https://starside.work/armor-sets/index.html"
UA = "Mozilla/5.0 (compatible; qqbot-jiling/0.1 armor-set-fetcher)"

_SRC_DIR = Path(__file__).resolve().parent.parent          # …/src
_DEFAULT_CONFIG = _SRC_DIR.parent / "config"               # …/config

try:
    from bs4 import BeautifulSoup  # type: ignore

    _HAS_BS4 = True
except Exception:  # noqa: BLE001
    BeautifulSoup = None  # type: ignore
    _HAS_BS4 = False

# ---------------------------------------------------------------------------
# 白名单：bonus-body 里**只允许**这些标签 / class（来自资料台实测清单）
# ---------------------------------------------------------------------------
ALLOWED_TAGS: frozenset[str] = frozenset(
    {"p", "br", "ul", "ol", "li", "b", "strong", "em", "i", "code", "span"}
)
ALLOWED_CLASSES: frozenset[str] = frozenset(
    {
        # 关键词着色（资料台 site.css 定义颜色）
        "el-arc", "el-solar", "el-void", "el-stasis", "el-strand", "el-kinetic", "el-prismatic",
        "deb-arc", "deb-solar", "deb-void", "deb-stasis", "deb-strand",
        "enemy", "pickup", "orb", "stack", "armor-charge", "health",
        "exotic", "buff", "debuff", "ammo-heavy", "ammo-special",
        "bar-red", "bar-orange", "bar-yellow", "pvp",
        # 文本语义
        "term", "cond", "unsure", "note", "kind", "perk", "art-perk",
    }
)


# ---------------------------------------------------------------------------
# 通用清洗
# ---------------------------------------------------------------------------
def _t(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _strip_tags(text: str) -> str:
    return _t(_html.unescape(re.sub(r"<[^>]+>", " ", text or "")))


# ---------------------------------------------------------------------------
# bonus-body 片段：净化 + 分段
# ---------------------------------------------------------------------------
class _Sanitizer(HTMLParser):
    """只保留白名单标签/class，其余剥掉（文本照抄）。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.stack: list[tuple[str, bool]] = []

    def handle_starttag(self, tag: str, attrs) -> None:  # type: ignore[override]
        tag = tag.lower()
        if tag == "br":
            self.out.append("<br>")
            return
        if tag in ALLOWED_TAGS:
            kept = ""
            for key, val in attrs:
                if key.lower() == "class" and val:
                    names = [c for c in str(val).split() if c in ALLOWED_CLASSES]
                    if names:
                        kept = ' class="%s"' % " ".join(names)
            self.out.append(f"<{tag}{kept}>")
            self.stack.append((tag, True))
        else:
            self.stack.append((tag, False))

    def handle_startendtag(self, tag: str, attrs) -> None:  # type: ignore[override]
        if tag.lower() == "br":
            self.out.append("<br>")

    def handle_endtag(self, tag: str) -> None:  # type: ignore[override]
        tag = tag.lower()
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                name, emitted = self.stack.pop(i)
                if emitted:
                    self.out.append(f"</{name}>")
                return

    def handle_data(self, data: str) -> None:  # type: ignore[override]
        self.out.append(_html.escape(data, quote=False))

    def result(self) -> str:
        # 收尾：补齐未闭合的允许标签
        for name, emitted in reversed(self.stack):
            if emitted:
                self.out.append(f"</{name}>")
        self.stack.clear()
        return "".join(self.out)


def sanitize_fragment(fragment: str) -> str:
    """把 bonus-body 的原始 HTML 净化成白名单片段（保留颜色 class）。"""
    p = _Sanitizer()
    p.feed(fragment or "")
    p.close()
    return p.result()


class _Segmenter(HTMLParser):
    """把片段切成 [{text, class}]（供人工核对标记是否正确）。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.segs: list[dict] = []
        self.stack: list[str] = []

    def _cls(self) -> str | None:
        return self.stack[-1] if self.stack else None

    def handle_starttag(self, tag: str, attrs) -> None:  # type: ignore[override]
        tag = tag.lower()
        if tag == "br":
            self.segs.append({"text": "\n", "class": self._cls()})
            return
        cls = None
        for key, val in attrs:
            if key.lower() == "class" and val:
                names = [c for c in str(val).split() if c in ALLOWED_CLASSES]
                if names:
                    cls = names[0]
        if tag in ALLOWED_TAGS or cls:
            self.stack.append(cls or "")

    def handle_startendtag(self, tag: str, attrs) -> None:  # type: ignore[override]
        if tag.lower() == "br":
            self.segs.append({"text": "\n", "class": self._cls()})

    def handle_endtag(self, tag: str) -> None:  # type: ignore[override]
        tag = tag.lower()
        if tag in ALLOWED_TAGS and self.stack:
            # 只弹一层：嵌套结构够用（片段结构很浅）
            self.stack.pop()

    def handle_data(self, data: str) -> None:  # type: ignore[override]
        txt = _t(data)
        if txt:
            self.segs.append({"text": txt, "class": self._cls() or None})


def segment_fragment(fragment: str) -> list[dict]:
    s = _Segmenter()
    s.feed(fragment or "")
    s.close()
    return s.segs


# ---------------------------------------------------------------------------
# 解析器 A：BeautifulSoup
# ---------------------------------------------------------------------------
def _parse_bs4(html: str) -> list[dict]:
    soup = BeautifulSoup(html, "lxml")
    out: list[dict] = []
    for cat in soup.select("section.cat"):
        h2 = cat.find("h2")
        category = _t(h2.get_text(" ", strip=True)) if h2 else ""
        for art in cat.select("article.set"):
            h3 = art.select_one("h3")
            name = _t(h3.get_text(" ", strip=True)) if h3 else ""
            if not name:
                continue
            meta: dict[str, str] = {}
            for row in art.select("dl.set-meta > div"):
                dt, dd = row.find("dt"), row.find("dd")
                if dt is not None and dd is not None:
                    meta[_t(dt.get_text(" ", strip=True))] = _t(dd.get_text(" ", strip=True))
            tags = [
                _t(li.get_text(" ", strip=True))
                for li in art.select("ul.set-tags li")
                if _t(li.get_text(" ", strip=True))
            ]
            two = four = None
            for bonus in art.select("div.set-bonuses > section.bonus"):
                piece_el = bonus.select_one("span.piece")
                piece = _t(piece_el.get_text(strip=True)) if piece_el else ""
                name_el = bonus.select_one("span.bonus-name")
                bname = _t(name_el.get_text(" ", strip=True)) if name_el else ""
                body = bonus.select_one("div.bonus-body")
                inner = body.decode_contents() if body else ""
                blocks = [
                    _t(c.get_text(" ", strip=True))
                    for c in (body.find_all(recursive=False) if body else [])
                    if _t(c.get_text(" ", strip=True))
                ]
                entry = _mk_bonus(bname, inner, blocks)
                if "2" in piece:
                    two = entry
                elif "4" in piece:
                    four = entry
            out.append(_mk_set(name, category, meta, tags, two, four))
    return out


# ---------------------------------------------------------------------------
# 解析器 B：标准库兜底（输出与 A 完全一致）
# ---------------------------------------------------------------------------
_RE_ARTICLE = re.compile(r'<article[^>]*class="set"[^>]*>', re.I)
_RE_H2 = re.compile(r"<h2[^>]*>(.*?)</h2>", re.I | re.S)
_RE_BONUS = re.compile(r'<section[^>]*class="bonus"[^>]*>(.*?)</section>', re.I | re.S)
_RE_BODY = re.compile(r'<div[^>]*class="bonus-body"[^>]*>(.*?)</div>', re.I | re.S)
_RE_BLOCK = re.compile(r"<(p|ul|ol)[^>]*>(.*?)</\1>", re.I | re.S)


def _parse_stdlib(html: str) -> list[dict]:
    h2s = [(m.start(), _strip_tags(m.group(1))) for m in _RE_H2.finditer(html)]
    out: list[dict] = []
    for m in _RE_ARTICLE.finditer(html):
        art = html[m.end():]
        end = art.lower().find("</article>")
        art = art[:end] if end >= 0 else art
        category = next((txt for pos, txt in reversed(h2s) if pos < m.start()), "")

        h3 = re.search(r"<h3[^>]*>(.*?)</h3>", art, re.I | re.S)
        name = _strip_tags(h3.group(1)) if h3 else ""
        if not name:
            continue

        meta: dict[str, str] = {}
        for dt, dd in re.findall(r"<dt[^>]*>(.*?)</dt>\s*<dd[^>]*>(.*?)</dd>", art, re.I | re.S):
            meta[_strip_tags(dt)] = _strip_tags(dd)

        tags: list[str] = []
        ul = re.search(r'<ul[^>]*class="set-tags"[^>]*>(.*?)</ul>', art, re.I | re.S)
        if ul:
            tags = [_strip_tags(x) for x in re.findall(r"<li[^>]*>(.*?)</li>", ul.group(1), re.I | re.S)]
            tags = [x for x in tags if x]

        two = four = None
        for block in _RE_BONUS.findall(art):
            piece_m = re.search(r'<span[^>]*class="piece"[^>]*>(.*?)</span>', block, re.I | re.S)
            piece = _strip_tags(piece_m.group(1)) if piece_m else ""
            name_m = re.search(r'<span[^>]*class="bonus-name"[^>]*>(.*?)</span>', block, re.I | re.S)
            bname = _strip_tags(name_m.group(1)) if name_m else ""
            body_m = _RE_BODY.search(block)
            inner = body_m.group(1) if body_m else ""
            blocks = [_strip_tags(b) for _tag, b in _RE_BLOCK.findall(inner)]
            blocks = [x for x in blocks if x]
            entry = _mk_bonus(bname, inner, blocks)
            if "2" in piece:
                two = entry
            elif "4" in piece:
                four = entry
        out.append(_mk_set(name, category, meta, tags, two, four))
    return out


# ---------------------------------------------------------------------------
def _mk_bonus(bonus_name: str, inner_html: str, blocks: list[str]) -> dict:
    """一条效果：name + desc(纯文本) + desc_html(净化片段，保留颜色 class)。"""
    return {
        "name": bonus_name,
        "desc": "\n".join(blocks) or _strip_tags(inner_html),
        "desc_html": sanitize_fragment(inner_html),
    }


def _mk_set(name, category, meta, tags, two, four) -> dict:
    return {
        "name": name,
        "category": category,
        "source": meta.get("来源") or meta.get("赛季") or meta.get("类型") or "",
        "tags": tags,
        "meta": meta,
        "two_piece": two or {"name": "", "desc": "", "desc_html": ""},
        "four_piece": four or {"name": "", "desc": "", "desc_html": ""},
    }


def parse_sets(html: str, parser: str = "auto") -> tuple[list[dict], str]:
    if parser in ("auto", "bs4") and _HAS_BS4:
        try:
            return _parse_bs4(html), "bs4+lxml"
        except Exception as exc:  # noqa: BLE001
            if parser == "bs4":
                raise
            print(f"[fetch] bs4 解析失败（{exc}），退回标准库兜底")
    return _parse_stdlib(html), "stdlib"


def build_index(sets: list[dict]) -> dict:
    sources: dict[str, list[str]] = {}
    tags: dict[str, list[str]] = {}
    for s in sets:
        if s["source"]:
            sources.setdefault(s["source"], []).append(s["name"])
        for t in s["tags"]:
            tags.setdefault(t, []).append(s["name"])
    return {"sources": sources, "tags": tags}


def _out_path() -> Path:
    import os

    cfg = os.environ.get("QQBOT_CONFIG_DIR")
    base = Path(cfg) if cfg else _DEFAULT_CONFIG
    out = base / "data" / "armor_sets.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="抓取资料台护甲套装 → armor_sets.json")
    ap.add_argument("--html", help="改用本地 HTML 文件解析（离线调试）")
    ap.add_argument("--out", help="覆盖输出路径")
    ap.add_argument("--parser", choices=["auto", "bs4", "stdlib"], default="auto")
    ap.add_argument("--inspect", help="打印指定套装的 desc_html / desc_segments")
    args = ap.parse_args()

    if args.html:
        html = Path(args.html).read_text(encoding="utf-8")
        print(f"[fetch] 使用本地文件 {args.html}（{len(html)} 字节）")
    else:
        print(f"[fetch] GET {URL}")
        resp = httpx.get(URL, headers={"User-Agent": UA}, timeout=40, follow_redirects=True)
        resp.raise_for_status()
        html = resp.text
        print(f"[fetch] HTTP {resp.status_code} · {len(html)} 字节")

    sets, parser_used = parse_sets(html, args.parser)
    print(f"[fetch] 解析器 = {parser_used}（bs4 可用={_HAS_BS4}）")
    if not sets:
        print("[fetch] ❌ 解析到 0 个套装，页面结构可能变了", file=sys.stderr)
        return 1

    if args.inspect:
        target = next((s for s in sets if s["name"] == args.inspect), None)
        if not target:
            print(f"[inspect] 没找到套装「{args.inspect}」")
        else:
            for label, key in (("2 件套", "two_piece"), ("4 件套", "four_piece")):
                piece = target[key]
                print(f"\n===== {target['name']} · {label} · {piece['name']} =====")
                print("--- desc_html（净化后，喂给模板的片段）---")
                print(piece["desc_html"])
                print("--- desc_segments（{text, class}）---")
                for seg in segment_fragment(piece["desc_html"]):
                    print("   ", json.dumps(seg, ensure_ascii=False))
                print("--- desc（纯文本兜底）---")
                print(piece["desc"][:300])

    idx = build_index(sets)
    payload = {
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "source_url": URL,
        "parser": parser_used,
        "sets": sets,
        **idx,
    }
    out = Path(args.out) if args.out else _out_path()
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    cats: dict[str, int] = {}
    for s in sets:
        cats[s["category"]] = cats.get(s["category"], 0) + 1
    classes: set[str] = set()
    for s in sets:
        for key in ("two_piece", "four_piece"):
            classes |= set(re.findall(r'class="([^"]+)"', s[key].get("desc_html") or ""))
    print(f"[fetch] 套装总数 = {len(sets)}")
    print(f"[fetch] 来源分类 = {len(cats)} → {cats}")
    print(f"[fetch] 来源数   = {len(idx['sources'])}")
    print(f"[fetch] 标签总数 = {len(idx['tags'])}")
    print(f"[fetch] 描述里用到的 class（{len(classes)} 种）= {sorted(classes)}")
    print(f"[fetch] 已写出   = {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
