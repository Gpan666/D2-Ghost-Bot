# -*- coding: utf-8 -*-
"""机灵大哥 · /武器 —— 按名称查询武器并推送**图片卡片**。

    /武器 隼月
    /武器 加拉尔号角

名称**两级匹配**（用户 2026-09-23 指定）：
① 精确匹配：与 displayProperties.name 完全一致（大小写不敏感）→ 直接返回，不做长度门槛；
② 精确未命中且输入 ≥3 个字 → 子串模糊匹配（LIKE '%关键词%'，关键词必须**连续**
   出现在武器名里，「幸存碑文」匹配不到「幸存者碑文」），按 (名称长度, 名称) 排序，
   最多渲染 3 张；总数 >3 时首条消息提示「共 N 把，先看前 3 把」。
输入 1~2 个字不做模糊，回「未找到该武器，请输入完整名称」。
数据来自本地 Manifest（core/manifest_db.py），**不联网**，因此响应很快，
也不消耗 Bungie API 配额。渲染走 core/img_renderer.py（Playwright + 模板）。

只做武器：查询时带上 item_type=3（DestinyItemType.Weapon），
否则「名叫 XX 的任务道具 / 消耗品」会混进结果里。

降级策略（重要）
----------------
图片渲染是「锦上添花」，不能成为单点故障。以下任一情况都回退到原本的纯文本：
    - 渲染器不可用（未装 playwright / Chromium 缺失）
    - 模板缺失或渲染报错 / 超时
因此 `/武器` 永远不会因为渲染问题而「不回消息」。

卡片数据组装
------------
一张卡片的字段来自 Manifest 的四个地方，全部按 hash 批量取，避免 N 次往返：
    DestinyInventoryItemDefinition   —— 物品本体（名称/类型/稀有度/描述/属性/socket）
    DestinyStatDefinition            —— 属性中文名（不硬编码，随语言走）
    DestinyPlugSetDefinition         —— 随机 Perk 池（randomizedPlugSetHash 指向它）
    DestinySocketCategoryDefinition  —— socket 分类名（识别「固有特性」+ 列标题兜底）

关于**框架（固有特性）**：游戏里它是武器的核心身份，视觉上应贴在武器名下方，
而不是混在 Perk 池里当一列。识别链（依次尝试，命中即止）：
    a. socketCategories 里分类名含「固有 / Intrinsic」的那个分类；
    b. 该分类 socketIndexes 中第一个有 plug 的 socket，其 plug 即框架；
    c. 兜底：任意 socket 的 plug 的 itemTypeDisplayName ∈ FRAME_TYPE_NAMES。
   真机实测：分类名 =「固有特性」，框架 plug 的 itemTypeDisplayName =「固有」，
   例如「隼月」的框架是「超因果射击」。识别成功后该 socket 从 perk_pools 剥离，
   改由模板新增的 frame 字段单独渲染。

关于稀有度：一律用 `inventory.tierTypeName`（已是本地化中文「异域/传说」），
**不要**用 tierType 数字判断 —— 那里 Legendary=5、Exotic=6，极易记反。

关于**图片**（图标 / 截图）
--------------------------
卡片要显示真实图标与武器截图，但**渲染时不联网**（img_renderer 会把 http(s)
子资源一律 abort）。所以图片必须提前下到本地，模板用 `file://` 引用：

    武器图标  displayProperties.icon                  -> data["icon_local"] / ["icon_src"]
    武器截图  definition["screenshot"]                -> data["screenshot_local"] / ["screenshot_src"]
    框架图标  框架 plug 的 displayProperties.icon      -> frame["icon_local"] / ["icon_src"]
    perk 图标 每个 plug 的 displayProperties.icon      -> perk["icon_local"] / ["icon_src"]

    其中 ``*_local`` 是本地绝对路径（排查用），``*_src`` 是 ``Path.as_uri()``
    产出的 ``file://`` URL（模板实际放进 <img src>），空串表示没拿到图。

下载统一走 core/image_cache.py（并发 8、超时 15s、失败重试 1 次、**绝不抛异常**）。
任何一张图拿不到，对应 icon_local 留空字符串，模板自动回退**首字徽标** ——
图片是锦上添花，绝不能因为它把整张卡片搞挂。

⚠️ 配套约束：`img_renderer` 必须让页面本身是 `file://` 文档
（`page.goto(file://…)`），否则 Chromium 会拒载 `file://` 子资源，
图标会「静默一个都不显示」。详见 image_cache 模块头部注释。

关于**私有区字符**
------------------
Manifest 的中文文本里夹着 U+E000~U+F8FF 的「内嵌图标」码位，直接渲染就是一个 □。
实测（`_probe_pua.py`）：U+E070 = 勇士克制图标，出现在
    翻新A499 frame.name        = '干扰武器\ue070'
    翻新A499 frame.description = '发射一发高伤害弹药…克制\ue070屏障勇士。'
一律先过 `_sanitize_text()` 再进模板。
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

from nonebot import on_command
from nonebot.adapters.qq import Message, MessageSegment
from nonebot.adapters.qq.event import MessageEvent
from nonebot.log import logger

from core import config, image_cache, img_renderer, manifest_db
from core.send_retry import safe_finish

# DestinyItemType.Weapon = 3
ITEM_TYPE_WEAPON = 3

# 单条消息最多展示几条结果（QQ 单条消息有长度上限，也给用户留个收敛的预期）
MAX_RESULTS = 6

# 多命中时最多渲染几张卡片（每张都要排渲染队列，太多会拖慢响应）
MAX_CARDS = 3

# 模糊匹配的扫描上限：既要报出「共 N 把」的真实总数，又不能无界。
# 命中超过它时计数封顶（子串匹配 50 个以外基本是噪声）。
FUZZY_SCAN_LIMIT = 50

# ---- 卡片渲染上限（防止高随机性武器把图片拉得过长）----
MAX_PERK_COLUMNS = 6  # 最多几列（= 最多几个 socket）
MAX_PERKS_PER_COLUMN = 12  # 每列最多列几个 perk，超出用「另有 N 个」收尾
MAX_PLUG_POOL = 30  # 池子大于此值的 socket 直接跳过（典型：着色器 712 项）
MAX_STATS = 12  # 属性最多展示几条
MAX_DESC_LEN = 120  # 描述截断长度
FRAME_DESC_LEN = 80  # 框架描述截断长度

# 纯装饰性 socket，不属于 Perk 池。
# ⚠️ 按**本地化名称**匹配，因此与 Manifest 语言（zh-chs）耦合；
#    换语言时这里要一起改。英文名一并列出以便切换。
DECORATIVE_NAMES = {
    "武器装饰",
    "武器皮肤",  # ← zh-chs 实测值（60 把武器扫描里 13 把的装饰列标题就是它，
    "Weapon Ornaments",  #    写「武器装饰」匹配不上，注意区分）
    "着色器",
    "战斗特效",
    "默认皮肤",
    "Shaders",
    "Weapon Effects",
}

# 占位插槽 plug：游戏里用来「占个位」的空槽，不是真 perk，一律不展示。
# ⚠️ 判据见 `_is_placeholder_perk`：这一族的名字是系统生成的「空X插槽」模式
#    （空特征插槽 / 空管道插槽 / 空弹匣插槽 / 空枪托插槽 / 空插槽…），
#    逐个枚举永远追不完（用户反馈拦掉「空特征插槽」后，对照实验立刻漏出另外三个），
#    所以按**模式**匹配，英文 Empty 大小写不敏感兜底。
PLACEHOLDER_PERK_KEYWORDS = ("empty",)


def _is_placeholder_perk(name: str) -> bool:
    """是否**占位插槽**（空特征插槽 / 空管道插槽 / Empty …）。

    判据只有名称 —— Manifest 里这类 plug 的 itemTypeDisplayName 与普通 perk
    完全一样（都是「特性」），光看类型名区分不出来。

    规则（宁多杀不漏网，真 perk 的名字不可能同时带「空」和「插槽」）：
      1. 中文名：同时含「空」与「插槽」→ 占位（覆盖 空X插槽 全族）；
      2. 英文名：含 ``empty``（大小写不敏感，覆盖 Empty / Empty Socket）；
      3. 空名直接按占位处理。

    ⚠️ 必须在**列标题统计之前**剔除：它们的类型名会参与「出现最多的类型名」投票，
    一列塞了十几个空槽就会把标题从「枪管」顶成「特性」。
    """
    if not name:
        return True
    lowered = name.strip().lower()
    if "empty" in lowered:
        return True
    return ("空" in name) and ("插槽" in name)

# 「模组类」plug 的类型名：玩家可自由装配的模组 / 计数记录器 / 大师杰作 / 装饰。
# 这些**不是**武器的固有 perk 池，整列命中即不输出（判据见 _is_mod_column）。
# ⚠️ 实测补充两条（不补就会漏整列）：
#   1) zh-chs 下「击杀记录器」「空催化插槽」这类 plug 的 itemTypeDisplayName 是
#      **空字符串**，不是「击杀记录器」—— 所以 _is_mod_column 把「类型名为空」
#      也算作模组类证据；
#   2) 装饰列的实测类型名是 **「武器皮肤」**（不是「武器装饰」/「Weapon Ornament」），
#      60 把武器扫描里 13 把命中 —— 等价英文名一并列出。
MOD_TYPE_NAMES = {
    "武器模组",
    "武器模组 2",
    "武器模组 3",
    "Weapon Mod",
    "Weapon Mods",
    "击杀记录器",
    "Kill Tracker",
    "大师杰作",
    "Masterwork",
    "武器装饰",
    "武器皮肤",
    "Weapon Ornament",
    "Weapon Ornaments",
    "Weapon Skin",
}

# 「固有特性」分类的识别关键词（**子串**匹配分类名）。
# 真机实测 zh-chs 下该分类名就是「固有特性」；英文清单下是 "Intrinsic"。
INTRINSIC_CATEGORY_KEYWORDS = ("固有", "Intrinsic")

# 兜底识别：plug 的 itemTypeDisplayName 命中这些才算框架。
# ⚠️ 「固有」是**真机实测值**（隼月的超因果射击、幸存者碑文的精密框架都是它），
#    而不是「固有特性」或「武器框架」—— 只写后两个会永远匹配不上。
FRAME_TYPE_NAMES = {
    "固有",
    "固有特性",
    "武器框架",
    "Intrinsic",
    "Weapon Frame",
}

# 枚举 → 中文（这些枚举在 Manifest 里存的是裸数字，直接展示会很难看）
# DestinyDamageType: 0 None / 1 Kinetic / 2 Arc / 3 Solar / 4 Void / 5 Raid / 6 Stasis / 7 Strand
DAMAGE_TYPE_LABELS = {
    0: "无",
    1: "动能",
    2: "电弧",
    3: "烈日",
    4: "虚空",
    5: "突袭",
    6: "冰影",
    7: "缚丝",
}
# DestinyAmmunitionType: 1 Primary / 2 Special / 3 Heavy
AMMO_TYPE_LABELS = {1: "主武器", 2: "特殊武器", 3: "重型武器"}

# ---------------------------------------------------------------------------
# 文本清洗：私有区字符（U+E000 ~ U+F8FF）
# ---------------------------------------------------------------------------
# 游戏客户端用私有区码位当「内嵌图标」（字体把码位映射成小图）。这些码位在
# Manifest 里就是普通字符，原样进模板会渲染成一个 □（豆腐块）。
#
# 实测（见项目里的 `_probe_pua.py`，扫描 400 把武器）：
#   · 武器物品描述里**没有**私有区字符；
#   · 但「框架名 / 框架描述」里有：U+E070 = 勇士克制图标，例如
#         翻新A499 frame.name        = '干扰武器\ue070'
#         翻新A499 frame.description = '发射一发高伤害弹药，命中时暴力分解目标。克制\ue070屏障勇士。'
_PUA_RE = re.compile("[\ue000-\uf8ff]")
# 连续空格压缩（含全角空格与不换行空格）—— 删掉图标后可能留下双空格
_SPACE_RE = re.compile("[ \t\u00a0\u3000]{2,}")

# 「勇士克制」类私有区码位 → 它对应的中文说法。
# ⚠️ 只登记**实测确认**的码位；未登记的私有区字符一律删除 ——
#    宁可少一个图标，也不能凭空编出游戏里根本没有的词。
_CHAMPION_GLYPHS: dict[int, str] = {0xE070: "反屏障"}

# 语境词：窗口里出现这些词，说明这段文字已经在讲对应的勇士克制
_CHAMPION_TERMS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("反屏障", ("反屏障", "屏障")),
    ("过载", ("过载", "超载")),
    ("势不可挡", ("势不可挡", "不可阻挡")),
)
# 图标左右各看多少字符来判断「中文是不是已经写了」
_CONTEXT_WINDOW = 12


def _sanitize_text(text: str) -> str:
    """清掉私有区字符，顺带压掉连续空格并 strip。

    替换策略（**按邻域判断**，而不是见到图标就塞中文）：

    1. 图标左右 ``_CONTEXT_WINDOW`` 个字符内**已经写出了**对应的中文
       （如「克制⟨c⟩屏障勇士」）⇒ **删除**该字符。
       实测这条分支覆盖了全部真实数据：删掉后得到「克制屏障勇士」，
       正是游戏里的原文。若在这里替换成 ``[反屏障]``，会得到
       「克制[反屏障]屏障勇士」—— 重复且读不通。
    2. 邻域里没有中文，但该码位**有登记**（``_CHAMPION_GLYPHS``）
       ⇒ 替换为 ``[反屏障]`` 之类，避免把信息丢掉。
    3. 其余私有区字符（未登记、也没语境）⇒ 直接删除。
    """
    if not text:
        return ""
    if not _PUA_RE.search(text):
        # 没有私有区字符也要走一遍空格压缩：Manifest 里确实存在多余空格
        return _SPACE_RE.sub(" ", text).strip()

    pieces: list[str] = []
    for index, char in enumerate(text):
        if not _PUA_RE.match(char):
            pieces.append(char)
            continue
        window = text[max(0, index - _CONTEXT_WINDOW): index + _CONTEXT_WINDOW + 1]
        already_spelled = any(
            keyword in window for _term, keywords in _CHAMPION_TERMS for keyword in keywords
        )
        if already_spelled:
            continue  # 情形 1：中文已经写了 → 删掉图标
        term = _CHAMPION_GLYPHS.get(ord(char))
        if term:
            pieces.append(f"[{term}]")  # 情形 2：图标悬空 → 补出文字
        # 情形 3：未登记 → 删掉
    return _SPACE_RE.sub(" ", "".join(pieces)).strip()


weapon_cmd = on_command("武器", priority=10, block=True)


def _extract_keyword(raw: str) -> str:
    """从整条消息文本里切出查询关键词。

    "/武器 隼月" / "武器 隼月" / "/武器隼月" 都要能得到 "隼月"。
    """
    text = (raw or "").strip()
    position = text.find("武器")
    if position != -1:
        text = text[position + len("武器"):]
    return text.strip(" \t/．。：")


# ---------------------------------------------------------------------------
# 一、纯文本渲染（降级方案）
# ---------------------------------------------------------------------------
def _format_item(definition: dict, index: int | None = None) -> str:
    """把一条物品定义渲染成两行文本。图片渲染失败时用它兜底。"""
    display = definition.get("displayProperties") or {}
    # 文本降级路径同样过一遍清洗：名字里万一带私有区图标，聊天窗口里也是一个 □
    name = _sanitize_text(display.get("name") or "") or "（无名）"
    tier = (definition.get("inventory") or {}).get("tierTypeName") or ""
    type_display = definition.get("itemTypeDisplayName") or ""
    damage = DAMAGE_TYPE_LABELS.get(definition.get("defaultDamageType") or 0, "未知")
    ammo = AMMO_TYPE_LABELS.get(
        (definition.get("equippingBlock") or {}).get("ammoType") or 0, ""
    )

    # hash 统一展示成 uint32 正整数（Manifest 里存的有可能是个负数）
    item_hash = manifest_db.to_unsigned_hash(definition.get("hash"))

    head = f"【{name}】{tier}{type_display}"
    if index is not None:
        head = f"{index}. {head}"

    detail_parts = [f"伤害：{damage}"]
    if ammo:
        detail_parts.append(f"弹药：{ammo}")
    detail_parts.append(f"hash：{item_hash}")

    return f"{head}\n   " + " · ".join(detail_parts)


def _format_text_result(items: list[dict], keyword: str) -> str:
    """把查询结果整体渲染成纯文本（单条 / 多条两种形态）。"""
    if len(items) == 1:
        return _format_item(items[0])
    lines = [f"匹配「{keyword}」共 {len(items)} 条："]
    lines += [_format_item(item, index + 1) for index, item in enumerate(items)]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 二、卡片数据组装
# ---------------------------------------------------------------------------
def _truncate(text: str, limit: int) -> str:
    """按字符数截断并补省略号；同时把换行压成空格（卡片里不需要多行描述）。"""
    clean = " ".join((text or "").split())
    return clean if len(clean) <= limit else clean[: limit - 1] + "…"


async def _build_stats(definition: dict) -> list[dict[str, Any]]:
    """组装卡片用的属性列表。

    优先走 ``stats.statGroupHash`` → ``DestinyStatGroupDefinition.scaledStats``，
    那里同时给出展示顺序、分母与「是否纯数字」；查不到时退回「按 Manifest 里的
    原始顺序 + displayMaximum 兜底」，保证任何数据缺失都还能出图。

    纯数字属性（displayAsNumeric）排到最后：它们是孤立数值、和其它属性没有可比性，
    混在进度条中间会让版面读起来很乱（也符合游戏内 RPM 显示在底部的习惯）。
    """
    stats_block = definition.get("stats") or {}
    raw_stats: dict[str, Any] = stats_block.get("stats") or {}
    if not raw_stats:
        return []

    # ---- 1) 找出候选 statHash：优先 scaledStats 的顺序 ----
    scaled: list[dict[str, Any]] = []
    group_hash = stats_block.get("statGroupHash")
    if group_hash:
        groups = await manifest_db.get_definitions(
            manifest_db.STAT_GROUP_TABLE, [int(group_hash)]
        )
        group = groups.get(manifest_db.to_unsigned_hash(int(group_hash))) or {}
        scaled = list(group.get("scaledStats") or [])

    if scaled:
        ordered_hashes = [int(entry.get("statHash")) for entry in scaled if entry.get("statHash")]
        meta = {int(entry.get("statHash")): entry for entry in scaled if entry.get("statHash")}
    else:
        # 兜底：用 Manifest 里 json 对象的原始顺序
        ordered_hashes = [int(h) for h in raw_stats]
        meta = {}

    # ---- 2) 批量取属性中文名 ----
    stat_defs = await manifest_db.get_definitions(manifest_db.STAT_TABLE, ordered_hashes)

    # ---- 3) 逐条组装 ----
    stats: list[dict[str, Any]] = []
    for stat_hash in ordered_hashes:
        entry = raw_stats.get(str(stat_hash)) or raw_stats.get(stat_hash) or {}
        value = entry.get("value") or 0
        if not value:
            continue  # 0 值属性是噪声（Manifest 里每条武器都带一堆），游戏里也不显示

        stat_def = stat_defs.get(manifest_db.to_unsigned_hash(stat_hash)) or {}
        stat_name = (stat_def.get("displayProperties") or {}).get("name") or ""
        if not stat_name:
            continue

        entry_meta = meta.get(stat_hash) or {}
        denom = (
            entry_meta.get("maximumValue")
            or entry.get("displayMaximum")
            or entry.get("maximum")
            or 100
        )
        stats.append(
            {
                "name": stat_name,
                "value": value,
                "max": denom,
                # True = 游戏里就是纯数字（RPM / 弹匣 / 后坐方向），不画进度条
                "numeric": bool(entry_meta.get("displayAsNumeric", False)),
            }
        )
        if len(stats) >= MAX_STATS:
            break

    # 稳定排序：只按 numeric 分组，组内保持 scaledStats 的顺序
    stats.sort(key=lambda item: item["numeric"])
    return stats


def _order_sockets(
    sockets: dict, socket_entries: list[dict]
) -> tuple[list[int], dict[int, int], dict[int, list[int]]]:
    """整理 socket 的展示顺序与分类归属。

    Returns:
        ordered_indexes:  按分类声明顺序排好的 socket 下标（未归类的补到末尾）
        category_of:      socket 下标 -> 分类 hash（**uint32**，与 get_definitions 的键一致）
        category_indexes: 分类 hash -> 该分类下的 socket 下标（识别框架时要用）
    """
    ordered: list[int] = []
    category_of: dict[int, int] = {}
    category_indexes: dict[int, list[int]] = {}
    seen: set[int] = set()

    for category in sockets.get("socketCategories") or []:
        category_hash = category.get("socketCategoryHash")
        if category_hash is None:
            continue
        # 统一成 uint32：Manifest 里的 hash 有可能是负数，而 get_definitions 返回的键
        # 是 uint32；两边不一致就再也匹配不上分类名了。
        key = manifest_db.to_unsigned_hash(category_hash)
        bucket = category_indexes.setdefault(key, [])
        for index in category.get("socketIndexes") or []:
            if not isinstance(index, int) or not (0 <= index < len(socket_entries)):
                continue
            if index in seen:
                continue
            seen.add(index)
            ordered.append(index)
            category_of[index] = key
            bucket.append(index)

    # 有些 socket 不在任何分类里；补到末尾，保证不丢内容
    ordered += [i for i in range(len(socket_entries)) if i not in seen]
    return ordered, category_of, category_indexes


async def _resolve_socket_plugs(
    socket_entries: list[dict], ordered_indexes: list[int]
) -> tuple[list[dict[str, Any]], set[int]]:
    """把每个 socket 解析成 plug hash 列表。

    Returns:
        socket_plugs: [{index, plug_set, plugs}]，顺序与 ordered_indexes 一致
        needed_plugs: 需要查定义的 plug hash 全集（供调用方一次性批量取）
    """
    # ---- 1) 先理清每个 socket 的 plug set / inline plug hash ----
    socket_plugs: list[dict[str, Any]] = []
    needed_sets: set[int] = set()
    needed_plugs: set[int] = set()

    for index in ordered_indexes:
        entry = socket_entries[index] or {}
        plug_set_hash = entry.get("randomizedPlugSetHash") or entry.get("reusablePlugSetHash")
        if plug_set_hash:
            socket_plugs.append({"index": index, "plug_set": int(plug_set_hash), "plugs": []})
            needed_sets.add(int(plug_set_hash))
            continue

        inline = entry.get("reusablePlugItems") or []
        plugs = [
            int(item.get("plugItemHash")) for item in inline if item.get("plugItemHash")
        ]
        if not plugs:
            single = entry.get("singleInitialItemHash")
            plugs = [int(single)] if single else []
        if plugs:
            socket_plugs.append({"index": index, "plug_set": None, "plugs": plugs})
            needed_plugs.update(plugs)

    # ---- 2) 批量取 plug set 内容 ----
    if needed_sets:
        plug_sets = await manifest_db.get_definitions(
            manifest_db.PLUG_SET_TABLE, needed_sets
        )
        for candidate in socket_plugs:
            if candidate["plug_set"] is None:
                continue
            plug_set = plug_sets.get(manifest_db.to_unsigned_hash(candidate["plug_set"]))
            items = (plug_set or {}).get("reusablePlugItems") or []
            # currentlyCanRoll=False 的是历史遗留、当前已不掉落的旧 Perk
            plugs = [
                int(item["plugItemHash"])
                for item in items
                if item.get("plugItemHash") and item.get("currentlyCanRoll", True)
            ]
            candidate["plugs"] = plugs
            needed_plugs.update(plugs)

    return socket_plugs, needed_plugs


async def _socket_category_names(category_hashes: set[int | str]) -> dict[int, str]:
    """批量取 socket 分类名（识别「固有特性」与列标题兜底都要用）。"""
    wanted = set()
    for value in category_hashes:
        try:
            wanted.add(int(value))
        except (TypeError, ValueError):
            continue
    if not wanted:
        return {}
    definitions = await manifest_db.get_definitions(
        manifest_db.SOCKET_CATEGORY_TABLE, wanted
    )
    return {
        key: (definition.get("displayProperties") or {}).get("name") or ""
        for key, definition in definitions.items()
    }


def _frame_from_plug(
    plug_hash: int, index: int, plug_defs: dict[int, dict]
) -> tuple[dict[str, Any], int] | None:
    """把某个 plug 转成 frame 字段；名字为空（数据缺失）时返回 None。

    `icon` 是**相对路径**（供 image_cache 下载），`icon_local` 由
    `_finalize_icon_locals()` 统一回填；拿不到图时留空串，模板走首字徽标。
    """
    plug = plug_defs.get(manifest_db.to_unsigned_hash(plug_hash)) or {}
    display = plug.get("displayProperties") or {}
    # 先清洗再判空：私有区字符被删掉后可能只剩空白
    name = _sanitize_text(display.get("name") or "")
    if not name:
        return None
    return (
        {
            "name": name,
            # 描述先清洗（去掉 □ 码位）再截断，否则截断长度会浪费在看不见的字符上
            "description": _truncate(_sanitize_text(display.get("description") or ""), FRAME_DESC_LEN),
            "icon": (display.get("icon") or "").strip(),
            "icon_local": "",
            "icon_src": "",
        },
        index,
    )


def _detect_frame(
    socket_plugs: list[dict[str, Any]],
    plug_defs: dict[int, dict],
    category_indexes: dict[int, list[int]],
    category_names: dict[int, str],
) -> tuple[dict[str, Any] | None, int | None]:
    """识别武器的框架（固有特性）。

    Returns:
        (frame, 该 socket 的下标)；识别不到时 (None, None)。

    识别优先级（依次尝试，命中即止）：
        a. 分类名含「固有 / Intrinsic」的分类中，第一个有 plug 的 socket；
        b. 兜底：任意 socket 的 plug 的 itemTypeDisplayName 命中 FRAME_TYPE_NAMES。
    """
    by_index = {candidate["index"]: candidate for candidate in socket_plugs}

    # ---- a) 按「固有特性」分类找 ----
    for category_hash, indexes in category_indexes.items():
        category_name = category_names.get(category_hash) or ""
        if not any(keyword in category_name for keyword in INTRINSIC_CATEGORY_KEYWORDS):
            continue
        for index in indexes:
            candidate = by_index.get(index)
            if not candidate:
                continue
            for plug_hash in candidate["plugs"]:
                frame = _frame_from_plug(plug_hash, index, plug_defs)
                if frame is not None:
                    return frame

    # ---- b) 兜底：按 plug 类型名找 ----
    for candidate in socket_plugs:
        for plug_hash in candidate["plugs"]:
            plug = plug_defs.get(manifest_db.to_unsigned_hash(plug_hash)) or {}
            type_name = (plug.get("itemTypeDisplayName") or "").strip()
            if type_name not in FRAME_TYPE_NAMES:
                continue
            frame = _frame_from_plug(plug_hash, candidate["index"], plug_defs)
            if frame is not None:
                return frame

    return None, None


def _is_mod_column(title: str, plug_types: list[str]) -> bool:
    """整列都是「玩家可自由装配的模组 / 记录器 / 装饰」时返回 True。

    判据（命中其一即整列过滤）：
      1. **列标题**本身是模组类名称；
      2. 该列**全部** plug 的类型名要么命中 ``MOD_TYPE_NAMES``，要么为空
         （实测「击杀记录器」「空催化插槽」这类 plug 的 itemTypeDisplayName
          就是空字符串，不是「击杀记录器」，只做集合比对会漏掉整列）。

    刻意要求「**全部**命中」而不是「任一命中」：只要列里混有真实 perk，
    就照常展示，避免误伤既有模组又有特性插槽的混合列。类型名一个都没解析出来时
    也不过滤（宁可多显示一列，也不要静默吞掉真实内容）。
    """
    if title in MOD_TYPE_NAMES:
        return True
    if not plug_types:
        return False
    return all((not type_name) or (type_name in MOD_TYPE_NAMES) for type_name in plug_types)


def _build_pools(
    socket_plugs: list[dict[str, Any]],
    plug_defs: dict[int, dict],
    category_of: dict[int, int],
    category_names: dict[int, str],
    skip_index: int | None,
) -> list[dict[str, Any]]:
    """把 socket 的 plug 池组装成 [{title, perks, more}]。

    `perks` 里每项是 **dict**（不再是裸字符串）：
        {"name": "回转弹药", "icon": "/common/.../xxx.png", "icon_local": ""}
    `icon` 是供 image_cache 下载的相对路径；`icon_local` 先留空，
    由 `_finalize_icon_locals()` 批量下载后统一回填。

    排序与去重逻辑保持不变，另外两处过滤：
      · `skip_index`：被识别为**框架（固有特性）**的那个 socket 不作为 Perk 列出现
        （它已由 frame 字段单独渲染）；
      · 整列命中模组类的 socket（武器模组 / 击杀记录器 …）直接跳过，
        它们不是武器的固有 perk 池；
      · 单个 plug 命中**占位插槽**（空特征插槽 / Empty …）的不进列表
        （见 `_is_placeholder_perk`）—— 过滤后某列为空则该列整个不显示。

    同名多列（例如两个「特性」socket）**统一编号**：基础标题出现 N>1 次时，
    N 列依次叫「特性 1」「特性 2」…；只出现 1 次时不加编号（保持「枪管」这种干净写法）。
    ⚠️ 老实现只给第 2 列起加编号，第一列是光秃秃的「特性」，看起来像漏了字。
    """
    pools: list[dict[str, Any]] = []

    for candidate in socket_plugs:
        index = candidate["index"]
        if index == skip_index:
            continue

        plug_hashes = candidate["plugs"]
        # 池子太大 = 着色器之类的装饰池（典型 712 项），不是 Perk
        if not plug_hashes or len(plug_hashes) > MAX_PLUG_POOL:
            continue

        perks: list[dict[str, Any]] = []
        seen_names: set[str] = set()
        type_counter: dict[str, int] = {}
        plug_types: list[str] = []  # 去重后每个 plug 的类型名，供模组列判定用
        for plug_hash in plug_hashes:
            plug = plug_defs.get(manifest_db.to_unsigned_hash(plug_hash)) or {}
            display = plug.get("displayProperties") or {}
            # 清洗后再去重：两个原始名可能清洗成同一个名字（都带同一个 □ 图标），
            # 只按原始名去重的话，卡片上会出现两个一模一样的条目。
            plug_name = _sanitize_text(display.get("name") or "")
            if not plug_name:
                continue
            # 占位插槽先剔掉：它既不是 perk，也会用类型名污染下面的标题投票
            if _is_placeholder_perk(plug_name):
                continue
            # plug set 里同一个 plug 可能有多条记录（不同 weight / currentlyCanRoll 变体），
            # 去重后再展示，否则一列里会出现「箭头制退器 … 箭头制退器」这种重复。
            if plug_name in seen_names:
                continue
            seen_names.add(plug_name)
            perks.append(
                {
                    "name": plug_name,
                    "icon": (display.get("icon") or "").strip(),
                    "icon_local": "",
                    "icon_src": "",
                }
            )
            type_name = (plug.get("itemTypeDisplayName") or "").strip()
            plug_types.append(type_name)
            if type_name:
                type_counter[type_name] = type_counter.get(type_name, 0) + 1

        if not perks:
            continue

        # 列标题 = 该 socket 里出现最多的 plug 类型名（「枪管」「弹匣」「特性」），
        # 比 socket 分类名精确得多（分类名「武器特性」会把枪管/弹匣/特性混成一组）。
        title = max(type_counter, key=lambda k: type_counter[k]) if type_counter else ""
        if not title:
            title = category_names.get(category_of.get(index, 0), "")
        if not title:
            title = "PERK"
        if title in DECORATIVE_NAMES:
            continue
        # 模组槽（武器模组 / 击杀记录器 …）：整列不是固有 perk，直接不输出
        if _is_mod_column(title, plug_types):
            continue

        more = max(0, len(perks) - MAX_PERKS_PER_COLUMN)
        pools.append(
            {
                "title": title,
                "perks": perks[:MAX_PERKS_PER_COLUMN],
                "more": more,
            }
        )
        if len(pools) >= MAX_PERK_COLUMNS:
            break

    _number_duplicate_titles(pools)
    return pools


def _number_duplicate_titles(pools: list[dict[str, Any]]) -> None:
    """同名列**统一**编号：基础标题出现 N>1 次 → 「特性 1」…「特性 N」。

    单独抽出来是因为它要在**所有列都收集完**之后才能做（先知道总数才知道要不要编号），
    而列的产生在循环里是逐条追加的。

    ⚠️ 只出现 1 次的标题**保持原样**（「枪管」不该变成「枪管 1」）；
    空格用半角，与模板里 .perk-title 的居中/省略号样式无关。
    """
    counts: dict[str, int] = {}
    for pool in pools:
        title = str(pool.get("title") or "")
        counts[title] = counts.get(title, 0) + 1

    seen: dict[str, int] = {}
    for pool in pools:
        title = str(pool.get("title") or "")
        if counts.get(title, 0) <= 1:
            continue
        seen[title] = seen.get(title, 0) + 1
        pool["title"] = f"{title} {seen[title]}"


def _local_to_src(local_path: str) -> str:
    """把**本地绝对路径**转成模板能直接放进 ``<img src>`` 的 ``file://`` URL。

    ⚠️ 为什么不在模板里拼 ``file://{{ x_local }}``：
      · Windows 下会拼成 ``file://C:\\Users\\…``，Chromium 认不出来（本地没法预览验证）；
      · 不做百分号转义，路径带空格/中文就废。
    ``Path.as_uri()`` 两个问题一次解决（Linux 容器 / Windows 开发机都对）。

    空路径返回空串 —— 模板据此回退「首字徽标」。
    """
    if not local_path:
        return ""
    try:
        return Path(local_path).as_uri()
    except (ValueError, OSError):
        # 非绝对路径等异常情况：宁可不显示图，也不要让卡片渲染挂掉
        return ""


def _collect_icon_paths(data: dict[str, Any]) -> set[str]:
    """收集这张卡片需要的**全部图标相对路径**（武器 / 框架 / 每个 perk）。

    去重交给 set：同一个图标常被多个 perk 引用（例如同一把武器里
    「枪管」和「特性」两列共用一个 plug 图标）。
    """
    paths: set[str] = set()
    if data.get("icon"):
        paths.add(data["icon"])
    frame = data.get("frame")
    if frame and frame.get("icon"):
        paths.add(frame["icon"])
    for pool in data.get("perk_pools") or []:
        for perk in pool.get("perks") or []:
            if perk.get("icon"):
                paths.add(perk["icon"])
    return paths


async def _finalize_icon_locals(data: dict[str, Any]) -> dict[str, Any]:
    """一次性把这张卡片用到的所有图标下到本地，并回填 `icon_local`。

    只发**一轮**批量下载（而不是逐个 perk 各下一张）：几十个 perk 图标挨个串行下载
    会让 /武器 的首响慢到不可接受。

    任何一张失败都只是该项的 `icon_local` 留空串 —— 模板会回退首字徽标，
    **不会**影响卡片渲染。

    回填两个字段：
        ``icon_local`` —— 本地绝对路径（排查用）
        ``icon_src``   —— ``file://`` URL（模板实际放进 <img src> 的东西）
    """
    icon_paths = _collect_icon_paths(data)
    logger.info(
        f"[weapon] icon 路径收集 | count={len(icon_paths)} | sample={list(icon_paths)[:3]}"
    )

    mapping: dict[str, str] = {}
    if icon_paths:
        mapping = await image_cache.ensure_many(sorted(icon_paths), image_cache.KIND_ICONS)

    def _backfill(bucket: dict[str, Any]) -> None:
        """把 bucket 的 icon_local / icon_src 按它自己的 icon 相对路径回填。"""
        local = mapping.get(bucket.get("icon") or "", "")
        bucket["icon_local"] = local
        bucket["icon_src"] = _local_to_src(local)

    _backfill(data)
    frame = data.get("frame")
    if frame:
        _backfill(frame)
    for pool in data.get("perk_pools") or []:
        for perk in pool.get("perks") or []:
            _backfill(perk)

    logger.info(
        "[weapon] icon 本地化完成 | 命中={} | 武器图={} | 框架图={} | perk 图={}".format(
            len(mapping),
            "有" if data.get("icon_src") else "无",
            "有" if (frame or {}).get("icon_src") else "无",
            sum(1 for pool in data.get("perk_pools") or [] for perk in pool.get("perks") or [] if perk.get("icon_src")),
        )
    )
    return data


def _dedupe_items(items: list[dict]) -> list[dict]:
    """同名同型武器去重。

    背景：Manifest 里同一把武器常有多个不同 hash 的定义（DLC 时代重复定义、
    旧版变体等），``displayProperties.name`` 完全相同、卡片渲染出来一模一样，
    用户看到两条无法分辨的记录。按 (名称, 类型名, 稀有度, 伤害类型) 聚合，
    每组保留 hash 最小的那条（通常是 Bungie 的原始定义）。
    索引表侧已排除同 id 双写（id 是 PRIMARY KEY），这里只处理「多 id 同名」。
    索引表侧已排除同 id 双写（id 是 PRIMARY KEY），这里只处理「多 id 同名」。

    ⚠️ 2026-09-26 追加：给保留下来的那条挂 `_alt_hashes`（该组全部候选 hash，升序）。
    起因：实测「翻新A499」同组两条 3661051060 / 593808239，按「hash 最小」选中的
    593808239 其 screenshot 已是 **CDN 死链**（HTTP 404），而 3661051060 是有图的 ——
    静态信息无法区分（两条的 screenshot 字段都非空），只能**下载失败后再回退**。
    回退逻辑在 _build_card_data（见那里的注释）。
    """
    groups: dict[tuple, list[dict]] = {}
    for item in items:
        display = item.get("displayProperties") or {}
        key = (
            (display.get("name") or "").strip(),
            item.get("itemTypeDisplayName") or "",
            (item.get("inventory") or {}).get("tierTypeName") or "",
            item.get("defaultDamageType") or 0,
        )
        groups.setdefault(key, []).append(item)

    deduped: list[dict] = []
    for group in groups.values():
        group.sort(key=lambda it: manifest_db.to_unsigned_hash(it.get("hash")))
        primary = group[0]
        primary["_alt_hashes"] = [
            manifest_db.to_unsigned_hash(it.get("hash")) for it in group
        ]
        deduped.append(primary)
    if len(deduped) != len(items):
        logger.info(f"[weapon] 同名定义去重 | {len(items)} -> {len(deduped)}")
    return deduped


async def _build_card_data(definition: dict) -> dict[str, Any]:
    """把一条武器定义组装成 weapon_card.html 需要的模板变量。

    全程只发 4~6 条批量查询（而不是逐个 hash 各查一次）。
    """
    display = definition.get("displayProperties") or {}
    inventory = definition.get("inventory") or {}
    sockets = definition.get("sockets") or {}

    name = display.get("name") or "（无名）"
    item_hash = manifest_db.to_unsigned_hash(definition.get("hash"))

    data: dict[str, Any] = {
        "name": name,
        "type": definition.get("itemTypeDisplayName") or "",
        "rarity": inventory.get("tierTypeName") or "",
        "damage_type": DAMAGE_TYPE_LABELS.get(definition.get("defaultDamageType") or 0, ""),
        "ammo_type": AMMO_TYPE_LABELS.get(
            (definition.get("equippingBlock") or {}).get("ammoType") or 0, ""
        ),
        # 描述先清洗私有区字符再截断（否则截断长度会浪费在看不见的 □ 码位上）
        "description": _truncate(_sanitize_text(display.get("description") or ""), MAX_DESC_LEN),
        # 图片：icon / screenshot 存**相对路径**，*_local 存下载后的**本地绝对路径**，
        # *_src 存 Path.as_uri() 产出的 file:// URL —— 模板只认 *_src（渲染时不联网，
        # 见模块头注释），拿不到图时留空串，模板走首字徽标。
        "icon": (display.get("icon") or "").strip(),
        "icon_local": "",
        "icon_src": "",
        "screenshot": (definition.get("screenshot") or "").strip(),
        "screenshot_local": "",
        "screenshot_src": "",
        "item_hash": item_hash,
        # 框架（固有特性）：贴在武器名下方单独渲染；识别不到为 None，模板条件渲染
        "frame": None,
        "stats": [],
        "perk_pools": [],
    }

    # ---- 武器截图：单独下（落 data/images/weapons/，不走图标那一轮）----
    screenshot_path = str(definition.get("screenshot") or "").strip()
    screenshot_local = await image_cache.ensure_weapon_screenshot(screenshot_path)
    logger.info(
        f"[weapon] screenshot 路径 | path={screenshot_path or '空'} "
        f"| local={screenshot_local or '未下载'}"
    )

    # ⚠️ 2026-09-26 同名候选回退：Manifest 里同一把武器常有多条同名定义（见 _dedupe_items），
    #   去重时按「hash 最小」保留，但**小 hash 那条的截图可能是 CDN 死链** ——
    #   实测「翻新A499」：选中 593808239 → /screenshots/593808239.jpg 返回 HTTP 404，
    #   而同组的 3661051060 是有图的。两条的 screenshot 字段**都非空**，静态无法区分，
    #   所以只能「主候选下载失败 → 依次试同组其余候选」。
    if not screenshot_local:
        for alt_hash in (definition.get("_alt_hashes") or [])[1:]:
            try:
                alt_def = await manifest_db.get_definition(
                    manifest_db.ITEM_TABLE, alt_hash
                )
            except Exception as exc:  # noqa: BLE001 - 回退失败不该拖垮出卡
                logger.warning(f"[weapon] 同名候选定义读取失败 | hash={alt_hash} | {exc}")
                continue
            alt_path = str((alt_def or {}).get("screenshot") or "").strip()
            if not alt_path or alt_path == screenshot_path:
                continue
            alt_local = await image_cache.ensure_weapon_screenshot(alt_path)
            if alt_local:
                screenshot_local = alt_local
                logger.info(
                    f"[weapon] 主候选截图失效，回退同名候选 | hash={alt_hash} | {alt_path}"
                )
                break

    data["screenshot_local"] = screenshot_local or ""
    data["screenshot_src"] = _local_to_src(screenshot_local or "")

    # ---- 武器图标：先单独拿一次（结果直接写进 data["icon_local"]）----
    # 收尾那轮 ensure_many 也会包含它，届时命中缓存、不会重复请求。
    weapon_icon_path = data["icon"]
    weapon_icon_local = await image_cache.ensure_icon(weapon_icon_path)
    data["icon_local"] = weapon_icon_local or ""
    data["icon_src"] = _local_to_src(weapon_icon_local or "")

    # ---- banner 三级降级（2026-09-26）----
    # ⚠️ 实测 Manifest 里的 screenshot 可能是 **CDN 死链**（例：/screenshots/593808239.jpg
    #    直接返回 HTTP 404），这类失败不是网络抖动、重试无用 ⇒ 必须有降级路径。
    # 降级链：游戏内截图 → 武器图标（模板画在右侧，见 .banner-icon-hero）→ 纯渐变占位。
    # 这里只负责把「最终用了什么」打进日志（模板按 *_src 是否为空自动分支）。
    if data["screenshot_src"]:
        logger.info(f"[weapon] banner 用游戏内截图 | {screenshot_local}")
    elif data["icon_src"]:
        logger.info(
            f"[weapon] banner 降级用武器图标 | screenshot={screenshot_path or '空'}"
            f"（缺失或下载失败）| icon={data['icon'] or '空'}"
        )
    else:
        logger.info(
            f"[weapon] banner 降级为渐变占位 | screenshot={screenshot_path or '空'} | icon=空"
        )

    # ---- 属性 ----
    # 不要自己排属性顺序、也不要拿 stats[].displayMaximum 当分母：
    #   · `DestinyItemStat.maximum` 在武器上恒为 0，`displayMaximum` 是清一色 100，
    #     拿它做分母会让「每分钟发射数 140」被钳成满格、「弹匣 8」变成 8%。
    #   · 权威来源是 stats.statGroupHash 指向的 `DestinyStatGroupDefinition`：
    #       scaledStats[].statHash          —— 跨武器一致的**展示顺序**
    #       scaledStats[].maximumValue      —— 该属性的**分母**
    #       scaledStats[].displayAsNumeric  —— True 表示游戏里是纯数字，**不画进度条**
    #                                          （每分钟发射数 / 弹匣 / 后坐方向）
    data["stats"] = await _build_stats(definition)

    # ---- socket：框架 + Perk 池 ----
    socket_entries = sockets.get("socketEntries") or []
    # 注意：这里**不能**直接 return data —— 收尾的图标批量下载必须照跑，
    # 否则「有 icon 但没有 socket 的武器」会拿到一堆空 icon_local。
    if socket_entries:
        ordered_indexes, category_of, category_indexes = _order_sockets(
            sockets, socket_entries
        )
        category_names = await _socket_category_names(set(category_of.values()))

        # plug 定义只批量取一次，框架识别与 Perk 组装共用（否则同一批 hash 要查两遍）
        socket_plugs, needed_plugs = await _resolve_socket_plugs(
            socket_entries, ordered_indexes
        )
        plug_defs = (
            await manifest_db.get_definitions(manifest_db.ITEM_TABLE, needed_plugs)
            if needed_plugs
            else {}
        )

        frame, frame_index = _detect_frame(
            socket_plugs, plug_defs, category_indexes, category_names
        )
        data["frame"] = frame
        data["perk_pools"] = _build_pools(
            socket_plugs, plug_defs, category_of, category_names, frame_index
        )

    # ---- 收尾：把这张卡片用到的所有图标一次下齐并回填 ----
    return await _finalize_icon_locals(data)


# ---------------------------------------------------------------------------
# 三、主处理
# ---------------------------------------------------------------------------
# 渲染走 img_renderer.render_card：默认 2 倍图（CSS 逻辑宽 800 → 物理 1600px），
# 单张超过 2MB 自动降一档到 1.5 倍（1200px）重渲。
# ⚠️ 不要改成「把 CSS 宽度写成 1600」：那样所有字号/间距都要跟着翻倍重排，
#    且 img_renderer 的 clip 与高度测量都会错位。
WEAPON_CARD_SCALE = img_renderer.CARD_SCALE
WEAPON_CARD_SCALE_FALLBACK = img_renderer.CARD_SCALE_FALLBACK
WEAPON_CARD_MAX_BYTES = img_renderer.CARD_MAX_BYTES


async def _render_cards(items: list[dict]) -> list[bytes]:
    """渲染卡片；任何失败都抛给调用方去降级。"""
    started = time.perf_counter()
    images: list[bytes] = []
    for definition in items[:MAX_CARDS]:
        card_data = await _build_card_data(definition)
        png = await img_renderer.render_card(
            "weapon_card.html",
            card_data,
            width=config.IMG_RENDER_WIDTH,
            timeout=config.IMG_RENDER_TIMEOUT,
        )
        images.append(png)
    logger.info(
        "[weapon] 渲染完成 | 张数={} | 总耗时={:.0f}ms".format(
            len(images), (time.perf_counter() - started) * 1000
        )
    )
    return images


async def _send_cards(items: list[dict], keyword: str) -> None:
    """优先发图片卡片；失败则回退纯文本。

    发送逻辑（用户 2026-09-23 指定）：
    · N <= MAX_CARDS：全部渲染发出（N>1 时带「共 N 把」提示）；
    · N >  MAX_CARDS：渲染前 MAX_CARDS 张，首条消息提示「共 N 把，先看前 3 把」。
    """
    total = len(items)
    shown = items[:MAX_CARDS]
    header = ""
    if total > MAX_CARDS:
        header = f"匹配「{keyword}」共 {total} 把，先看前 {MAX_CARDS} 把：\n"
    elif total > 1:
        header = f"匹配「{keyword}」共 {total} 把，先看图：\n"

    try:
        images = await _render_cards(shown)
    except img_renderer.RenderError as exc:
        # 渲染失败不是用户能解决的问题，只告知「看文字」，细节留给日志
        logger.warning(f"[weapon] 图片渲染失败，回退文本 | {exc}")
        await safe_finish(weapon_cmd, Message(_format_text_result(shown, keyword)))
        return
    except Exception as exc:  # noqa: BLE001 - 渲染异常一律降级，绝不能吞掉消息
        logger.exception(f"[weapon] 图片渲染异常，回退文本 | {type(exc).__name__}: {exc}")
        await safe_finish(weapon_cmd, Message(_format_text_result(shown, keyword)))
        return

    segments: list[Any] = []
    if header:
        segments.append(MessageSegment.text(header))
    # ⚠️ QQ 适配器**没有** MessageSegment.image(bytes)。
    #    image(url) 只收 URL，发本地字节必须用 file_image(bytes, 文件名)——
    #    它会把内容 base64 后以 file_type=1 走富媒体接口。
    for index, png in enumerate(images):
        segments.append(MessageSegment.file_image(png, f"weapon_{index}.png"))
    await safe_finish(weapon_cmd, Message(segments))


@weapon_cmd.handle()
async def handle_weapon(event: MessageEvent) -> None:
    """处理 /武器 <名称>。"""
    keyword = _extract_keyword(event.get_plaintext())

    if not keyword:
        await safe_finish(
            weapon_cmd, Message("用法：/武器 <名称关键词>\n例如：/武器 隼月")
        )
        return

    # 本地清单还没下载完（首次启动时后台在跑），给一句明确的话而不是报错
    if not manifest_db.manifest_ready():
        logger.warning("[weapon] 本地 Manifest 尚未就绪，拒绝查询")
        await safe_finish(
            weapon_cmd,
            Message(
                "本地武器库还没就绪（首次启动正在后台下载 Manifest，通常需要几分钟）。"
                "稍后再试。"
            ),
        )
        return

    # ---- 匹配策略（用户 2026-09-23 指定，容器实测补第④级）----
    # ① 精确匹配：displayProperties.name 与输入完全一致（大小写不敏感）→ 直接返回。
    #    精确匹配不做长度门槛：/武器 隼月（2 个字）必须能命中。
    # ② 精确未命中 → 看长度：
    #    验收用例里「幸存者」（3 个字）要求能模糊命中「幸存者碑文」，而「月」「剑」
    #    （1 个字）必须拒绝 —— 用户伪代码写的 len<4 与他自己的用例矛盾，
    #    按**验收用例**取 len<3 拒绝（1~2 个字不做模糊）。
    # ③ 模糊 = 子串匹配（LIKE '%kw%'，天然要求关键词连续出现在武器名里，
    #    「幸存碑文」匹配不到「幸存者碑文」），按 (名称长度, 名称) 排序后
    #    最多渲染 MAX_CARDS 张；总数超上限时首条消息带「共 N 把，先看前 3 把」。
    # ④ 类型名兜底（容器实测新增）：武器名里不含类型词，用户输入「自动步枪」时
    #    ①②③ 全空 —— 但那明显是想按类型撒网（用户验收用例预期「多把取前 3」），
    #    用 itemTypeDisplayName LIKE 兜底，排序同③。
    try:
        items = await manifest_db.get_item_by_name(
            keyword, limit=MAX_RESULTS, item_type=ITEM_TYPE_WEAPON, exact=True
        )
        items = _dedupe_items(items)
        if not items and len(keyword) >= 3:
            fuzzy = await manifest_db.get_item_by_name(
                keyword, limit=FUZZY_SCAN_LIMIT, item_type=ITEM_TYPE_WEAPON, exact=False
            )
            fuzzy = _dedupe_items(fuzzy)
            # 名称短优先 → 字典序（精确同名在上一步已直接返回）
            fuzzy.sort(
                key=lambda d: (
                    len((d.get("displayProperties") or {}).get("name") or ""),
                    (d.get("displayProperties") or {}).get("name") or "",
                )
            )
            items = fuzzy
        if not items and len(keyword) >= 3:
            # ④ 类型名兜底：武器名不含类型词，「自动步枪」这类输入走这里撒网
            items = _dedupe_items(
                await manifest_db.get_items_by_type_name(
                    keyword, limit=MAX_RESULTS, item_type=ITEM_TYPE_WEAPON
                )
            )
    except manifest_db.ManifestNotReady:
        await safe_finish(weapon_cmd, Message("本地武器库尚未就绪，稍后再试。"))
        return
    except Exception as exc:  # noqa: BLE001 - 查询异常不该把 500 抛给 QQ
        logger.exception(f"[weapon] 查询失败 keyword={keyword}: {exc}")
        await safe_finish(weapon_cmd, Message("查询出错了，稍后再试。"))
        return

    if not items:
        await safe_finish(weapon_cmd, Message("未找到该武器，请输入完整名称"))
        return

    await _send_cards(items, keyword)
