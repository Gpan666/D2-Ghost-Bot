# -*- coding: utf-8 -*-
"""机灵大哥 · 卡片离线示例数据（**只给 CLI 自测出图用**，不参与线上渲染）。

为什么单独一个模块
------------------
`python -m core.img_renderer --template pvp_card.html` 需要一份长得像真数据的
payload 才能出图：Jinja 用 StrictUndefined，变量缺一个就抛 RenderError。
21 张卡片的示例数据塞进 img_renderer.py 会把它从「渲染基础设施」变成「一坨数据」，
所以这里单独放，由 img_renderer._sample_data_for() 按需 import。

⚠️ 三条约定
-----------
1. **示例数据里的图片字段一律留空串**（`screenshot_src` / `icon_src`）。
   理由跟 weapon 卡那条一致：写死某个 file:// 路径，在「没跑过 warmup、
   缓存里没这张图」的机器上会加载失败。留空正好走到「渐变占位 / 首字徽标」
   的降级分支 —— 这条分支必须随时可用，让它天天被自检覆盖反而是好事。
2. 数据是**编造但合理**的：字段名与结构必须和将来插件真产出的**一致**，
   否则示例图好看、线上却照样炸。
3. 改了模板变量记得同步这里 —— 两边是契约关系。
"""

from __future__ import annotations

from typing import Any

from core.weekly_stats import _svg_icon

# footer 右侧的统一短标识（各卡不同，写在各自的 sample 里）
FOOTER_LEFT = "机灵大哥 · 数据来自 Bungie API"


def _player_banner(title: str, subtitle: str, chips: list[str], footer_right: str) -> dict[str, Any]:
    """各卡共用的 banner 骨架（示例数据侧）。"""
    return {
        "title": title,
        "subtitle": subtitle,
        "chips": chips,
        "screenshot_src": "",
        "footer_left": FOOTER_LEFT,
        "footer_right": footer_right,
    }


# ---------------------------------------------------------------------------
# 4.1 PVP 生涯
# ---------------------------------------------------------------------------
def _split_row_names(data: dict[str, Any]) -> dict[str, Any]:
    """给样例行补「副本名 / 难度」拆分字段（2026-10-15 第十五次修订）。

    卡片模板（raid_card / dungeon_card）用 `name_base` + `difficulty` 两段渲染：
    难度做**独立徽章**（flex:0 0 auto），这样「克洛塔的末日：标准」不会再被
    CSS ellipsis 截成「克洛塔的末日：…」把难度吃掉。样例数据只写了完整 `name`，
    这里按最后一个「：」补出来，保证样例预览与真数据渲染完全一致。
    """
    for row in data.get("rows") or []:
        if "name_base" in row:
            continue
        base, sep, diff = str(row.get("name") or "").rpartition("：")
        row["name_base"] = base if sep else str(row.get("name") or "")
        row["difficulty"] = diff if sep else ""
        row["difficulty_tier"] = "大师" if diff in ("大师", "巅峰") else "标准"
    return data


def pvp() -> dict[str, Any]:
    data = _player_banner(
        "<示例玩家>#0000",
        "熔炉竞技场 · 生涯统计",
        ["黄金 III", "本赛季 128 场", "KD 1.42"],
        "PVP · career",
    )
    data.update(
        {
            "player_meta": {"light": "550", "rank": "7", "class_label": "术士",
                            "last_played": "20小时前"},
            # 两排 stat，每排 4 个；icon=自绘 SVG（weekly_stats._svg_icon）；sub=模式副标签
            "stat_groups": [
                {"label": "总局数", "value": "18,427", "icon_src": "", "sub": "熔炉竞技场//职业生涯"},
                {"label": "胜场", "value": "1,204", "icon_src": "", "sub": "熔炉竞技场//职业生涯"},
                {"label": "胜率", "value": "54.2%", "icon_src": "", "sub": "熔炉竞技场//职业生涯"},
                {"label": "总时长", "value": "612h", "icon_src": "", "sub": "熔炉竞技场//职业生涯"},
                {"label": "总击杀", "value": "41,908", "icon_src": "", "sub": "熔炉竞技场//职业生涯"},
                {"label": "总死亡", "value": "29,510", "icon_src": "", "sub": "熔炉竞技场//职业生涯"},
                {"label": "KD", "value": "1.42", "icon_src": "", "sub": "熔炉竞技场//职业生涯"},
                {"label": "KDA", "value": "1.68", "icon_src": "", "sub": "熔炉竞技场//职业生涯"},
            ],
            # 成就区：黄金级勋章节点 2342388818 的 4 条（cv=1，text = 获得次数；
            # 0 次写「未达成」而不是「完成 0 次」—— 2026-09-24 用户报计数有误后的定稿口径）
            "achievements": [
                {"name": "为你而做", "unlocked": False, "text": "未达成", "icon_src": ""},
                {"name": "第七砥柱", "unlocked": False, "text": "未达成", "icon_src": ""},
                {"name": "万夫莫敌", "unlocked": False, "text": "未达成", "icon_src": ""},
                {"name": "黑夜鬼魂", "unlocked": True, "text": "已达成 · 2 次", "icon_src": ""},
            ],
            # 近 20 场 KD 对比：三根柱子，值是相对高度（0~100）
            "kd_chart": {
                "title": "玩家近期 20 场 KD 对比柱形图",
                "legend": [
                    {"name": "队友平均 KD", "color": "var(--accent)"},
                    {"name": "玩家 KD", "color": "var(--good)"},
                    {"name": "对手平均 KD", "color": "var(--bad)"},
                ],
                # 20 组，每组三个高度（百分比）
                "bars": [
                    {"mate": 42, "self": 63, "foe": 38},
                    {"mate": 55, "self": 71, "foe": 46},
                    {"mate": 31, "self": 48, "foe": 52},
                    {"mate": 62, "self": 84, "foe": 41},
                    {"mate": 39, "self": 57, "foe": 44},
                    {"mate": 48, "self": 66, "foe": 59},
                    {"mate": 71, "self": 92, "foe": 37},
                    {"mate": 44, "self": 52, "foe": 61},
                    {"mate": 58, "self": 78, "foe": 43},
                    {"mate": 35, "self": 41, "foe": 55},
                    {"mate": 66, "self": 88, "foe": 49},
                    {"mate": 51, "self": 69, "foe": 47},
                    {"mate": 29, "self": 45, "foe": 33},
                    {"mate": 74, "self": 95, "foe": 51},
                    {"mate": 46, "self": 61, "foe": 58},
                    {"mate": 57, "self": 73, "foe": 42},
                    {"mate": 38, "self": 49, "foe": 64},
                    {"mate": 63, "self": 81, "foe": 45},
                    {"mate": 41, "self": 58, "foe": 39},
                    {"mate": 69, "self": 86, "foe": 53},
                ],
            },
            # 武器击杀（最近 20 把窗口，与「最近对局」同批）：图标 + 名称 + 爆头/击杀 + 爆头率 + 占比
            "weapon_kills": [
                {"name": "隼月", "kills": 46, "precision": 30, "hs": "65.2%", "pct": "18.4%", "icon_src": ""},
                {"name": "不宽容", "kills": 30, "precision": 12, "hs": "40.0%", "pct": "12.1%", "icon_src": ""},
                {"name": "伊邪纳岐的重担", "kills": 24, "precision": 2, "hs": "8.3%", "pct": "9.6%", "icon_src": ""},
                {"name": "引爆者", "kills": 20, "precision": 5, "hs": "25.0%", "pct": "7.8%", "icon_src": ""},
                {"name": "死寂之息", "kills": 16, "precision": 1, "hs": "6.2%", "pct": "6.2%", "icon_src": ""},
                {"name": "上古福音", "kills": 13, "precision": 9, "hs": "69.2%", "pct": "5.1%", "icon_src": ""},
                {"name": "巴巴罗萨", "kills": 11, "precision": 4, "hs": "36.4%", "pct": "4.3%", "icon_src": ""},
                {"name": "霰弹之握", "kills": 9, "precision": 0, "hs": "0.0%", "pct": "3.7%", "icon_src": ""},
            ],
            # 最近对局明细（用户 2026-09-24 定稿版式）：
            # [模式logo/相对时间] [模式名/地图] [胜负/比分] [KDA/KD] [武器（爆头/击杀 爆头率）]
            "matches": [
                {"mode_icon_src": "", "mode": "占领", "map": "碎片", "win": True, "result": "胜利",
                 "sub": "151 - 103", "stat1": "33/9/6", "stat2": "KD 3.67", "time": "11分钟前",
                 "guns": [
                     {"name": "玫瑰", "icon_src": "", "kills": 18, "precision": 15, "pct": "83.3%"},
                     {"name": "斗牛士64", "icon_src": "", "kills": 6, "precision": 1, "pct": "16.7%"},
                 ]},
                {"mode_icon_src": "", "mode": "占领", "map": "光辉悬崖", "win": True, "result": "胜利",
                 "sub": "150 - 137", "stat1": "5/10/4", "stat2": "KD 0.50", "time": "1小时前",
                 "guns": [
                     {"name": "爱莲娜之誓", "icon_src": "", "kills": 3, "precision": 0, "pct": "0.0%"},
                     {"name": "低语石台", "icon_src": "", "kills": 1, "precision": 0, "pct": "0.0%"},
                 ]},
                {"mode_icon_src": "", "mode": "生存", "map": "寡妇城", "win": False, "result": "失败",
                 "sub": "97 - 139", "stat1": "2/6/3", "stat2": "KD 0.33", "time": "3小时前",
                 "guns": [
                     {"name": "低语石台", "icon_src": "", "kills": 1, "precision": 1, "pct": "100.0%"},
                 ]},
                {"mode_icon_src": "", "mode": "铁旗", "map": "飞镖4号", "win": False, "result": "失败",
                 "sub": "28 - 145", "stat1": "12/13/5", "stat2": "KD 0.92", "time": "1天前",
                 "guns": [
                     {"name": "荆棘", "icon_src": "", "kills": 4, "precision": 2, "pct": "50.0%"},
                     {"name": "冰冷拒绝", "icon_src": "", "kills": 2, "precision": 0, "pct": "0.0%"},
                 ]},
            ],
            # ⚠️ 原 "modes"（模式明细）已随区块删除（2026-09-24，被「最近对局」取代）
        }
    )
    return data


# ---------------------------------------------------------------------------
# 4.2 突袭（全副本 × 全难度，没玩过的行也在；契约见 activity_catalog.build_card_data）
# ---------------------------------------------------------------------------
def raid() -> dict[str, Any]:
    data = _player_banner(
        "<示例玩家>#0000",
        "团队突袭 · 全副本 × 全难度",
        ["共 16 个副本", "完成 273 次"],
        "RAID · all difficulties",
    )
    data.update(
        {
            "banner_emblem_src": "",
            "player_meta": {"light": "1810", "rank": "7", "last_played": "2天前"},
            "section_title": "突袭列表",
            "rows": [
                {
                    "name": "救赎的边缘：标准",
                    "cover_src": "",
                    "tags": [
                        {"kind": "dayone", "ico": "☀", "text": "DayOne"},
                        {"kind": "flawless", "ico": "✓", "text": "Flawless"},
                    ],
                    "stats": [
                        {"label": "完成次数", "value": "12"},
                        {"label": "担任导师", "value": "34"},
                        {"label": "时间试炼", "value": "58:12"},
                        {"label": "全程最短", "value": "1:02:45"},
                        {"label": "最近一次", "value": "2026-09-14"},
                    ],
                    "played": True,
                },
                {
                    "name": "救赎的边缘：大师",
                    "cover_src": "",
                    "tags": [],
                    "stats": [
                        {"label": "完成次数", "value": "3"},
                        {"label": "担任导师", "value": "34"},
                        {"label": "时间试炼", "value": "1:22:40"},
                        {"label": "全程最短", "value": "1:30:02"},
                        {"label": "最近一次", "value": "2026-08-30"},
                    ],
                    "played": True,
                },
                {
                    "name": "克洛塔的末日",
                    "cover_src": "",
                    "tags": [
                        {"kind": "soloflaw", "ico": "✦", "text": "Solo Flawless"},
                        {"kind": "lowman", "ico": "▼", "text": "Lowman"},
                        {"kind": "contest", "ico": "★", "text": "Contest"},
                    ],
                    "stats": [
                        {"label": "完成次数", "value": "0"},
                        {"label": "担任导师", "value": "34"},
                        {"label": "时间试炼", "value": "—"},
                        {"label": "全程最短", "value": "—"},
                        {"label": "最近一次", "value": "—"},
                    ],
                    "played": False,
                },
                {
                    "name": "玻璃拱顶",
                    "cover_src": "",
                    "tags": [
                        {"kind": "flawless", "ico": "✓", "text": "Flawless"},
                        {"kind": "duo", "ico": "▲", "text": "Duo"},
                    ],
                    "stats": [
                        {"label": "完成次数", "value": "41"},
                        {"label": "担任导师", "value": "34"},
                        {"label": "时间试炼", "value": "38:02"},
                        {"label": "全程最短", "value": "41:19"},
                        {"label": "最近一次", "value": "2026-09-20"},
                    ],
                    "played": True,
                },
            ],
            "summary": [
                {"label": "突袭完成总次数", "value": "273"},
                {"label": "已通关副本", "value": "9 / 16"},
                {"label": "最快纪录", "value": "38m 02s"},
                {"label": "累计时长(约)", "value": "112h 30m"},
            ],
        }
    )
    return _split_row_names(data)


# ---------------------------------------------------------------------------
# 4.3 地牢（与突袭完全同构，只差主题色与文案）
# ---------------------------------------------------------------------------
def dungeon() -> dict[str, Any]:
    data = _player_banner(
        "<示例玩家>#0000",
        "地牢 · 全副本 × 全难度",
        ["共 9 个地牢", "完成 164 次"],
        "DUNGEON · all difficulties",
    )
    data.update(
        {
            "banner_emblem_src": "",
            "player_meta": {"light": "1810", "rank": "7", "last_played": "2天前"},
            "section_title": "地牢列表",
            "rows": [
                {
                    "name": "战争领主的废墟",
                    "cover_src": "",
                    "tags": [
                        {"kind": "flawless", "ico": "✓", "text": "Flawless"},
                        {"kind": "solo", "ico": "◆", "text": "Solo"},
                    ],
                    "stats": [
                        {"label": "完成次数", "value": "18"},
                        {"label": "担任导师", "value": "—"},
                        {"label": "时间试炼", "value": "—"},
                        {"label": "全程最短", "value": "26m 45s"},
                        {"label": "最近一次", "value": "2026-09-19"},
                    ],
                    "played": True,
                },
                {
                    "name": "战争领主的废墟：大师",
                    "cover_src": "",
                    "tags": [],
                    "stats": [
                        {"label": "完成次数", "value": "2"},
                        {"label": "担任导师", "value": "—"},
                        {"label": "时间试炼", "value": "—"},
                        {"label": "全程最短", "value": "44m 10s"},
                        {"label": "最近一次", "value": "2026-09-06"},
                    ],
                    "played": True,
                },
                {
                    "name": "平衡",
                    "cover_src": "",
                    "tags": [],
                    "stats": [
                        {"label": "完成次数", "value": "0"},
                        {"label": "担任导师", "value": "—"},
                        {"label": "时间试炼", "value": "—"},
                        {"label": "全程最短", "value": "—"},
                        {"label": "最近一次", "value": "—"},
                    ],
                    "played": False,
                },
                {
                    "name": "破碎王座",
                    "cover_src": "",
                    "tags": [
                        # 地牢没有官方首日成就 ⇒ 样例里也不放 DayOne（2026-09-22 修正）
                        {"kind": "flawless", "ico": "✓", "text": "Flawless"},
                    ],
                    "stats": [
                        {"label": "完成次数", "value": "61"},
                        {"label": "担任导师", "value": "—"},
                        {"label": "时间试炼", "value": "—"},
                        {"label": "全程最短", "value": "18m 33s"},
                        {"label": "最近一次", "value": "2026-09-12"},
                    ],
                    "played": True,
                },
            ],
            "summary": [
                {"label": "地牢完成总次数", "value": "164"},
                {"label": "已通关地牢", "value": "7 / 9"},
                {"label": "最快纪录", "value": "18m 33s"},
                {"label": "累计时长(约)", "value": "54h 05m"},
            ],
        }
    )
    return _split_row_names(data)


# ---------------------------------------------------------------------------
# 其余 18 张：结构与真数据一致，示例值编造但合理
# ---------------------------------------------------------------------------
def _simple(title: str, subtitle: str, chips: list[str], footer_right: str, **extra: Any) -> dict[str, Any]:
    data = _player_banner(title, subtitle, chips, footer_right)
    data.update(extra)
    return data


def weekly() -> dict[str, Any]:
    """/周常：本周（周三 01:00 起）完成的突袭 / 地牢清单（绿色主题）。"""
    return _simple(
        "<示例玩家>#0000", "本周完成的突袭和地牢 · 09-17 至 09-24",
        ["突袭 2 个", "地牢 2 个", "共 9 次通关"], "距下次刷新 3 天 5 小时",
        screenshot_src="",
        banner_emblem_src="",
        player_meta={"light": "550", "rank": "7", "class_label": "术士",
                     "last_played": "20小时前"},
        sections=[
            {"class_label": "术士", "light": 552, "emblem_src": "",
             "raids": [{"name": "救赎之园", "difficulty": "大师", "count": 2, "cover_src": ""}],
             "dungeons": [{"name": "深岩墓室", "difficulty": "", "count": 3, "cover_src": ""}],
             "raid_count": 1, "dungeon_count": 1, "clears": 5},
            {"class_label": "泰坦", "light": 549, "emblem_src": "",
             "raids": [{"name": "克洛塔的末日", "difficulty": "", "count": 3, "cover_src": ""}],
             "dungeons": [{"name": "异端深渊", "difficulty": "大师", "count": 1, "cover_src": ""}],
             "raid_count": 1, "dungeon_count": 1, "clears": 4},
            {"class_label": "猎人", "light": 548, "emblem_src": "", "raids": [], "dungeons": [],
             "raid_count": 0, "dungeon_count": 0, "clears": 0},
        ],
        raid_count=2,
        dungeon_count=2,
        refresh_text="距下次刷新 3 天 5 小时",
    )


def trials() -> dict[str, Any]:
    return _simple(
        "试炼 · 无尽之门", "本周试炼地图", ["无暇门票", "7 胜奖励：隼月（大师）"], "TRIALS · weekly",
        modifiers=[
            {"name": "群星之力", "desc": "超能力伤害提升"},
            {"name": "烈焰熔炉", "desc": "烈日伤害提升"},
            {"name": "时间膨胀", "desc": "复活时间延长"},
        ],
        rewards=[
            {"name": "3 胜", "item": "强化核心 ×3"},
            {"name": "5 胜", "item": "试炼装备（随机）"},
            {"name": "7 胜", "item": "隼月（大师杰作）"},
            {"name": "无暇", "item": "试炼之翼（称号）"},
        ],
    )


def nightfall() -> dict[str, Any]:
    return _simple(
        "湖之华彩", "本周日落打击 · 英雄 / 传说 / 大师", ["推荐光等 1830", "奖励加倍"], "NIGHTFALL · weekly",
        modifiers=[
            {"name": "虚空伤害提升", "desc": "虚空来源伤害 +25%"},
            {"name": "英雄：过载勇士", "desc": "需要过载模组"},
            {"name": "大师：势不可挡", "desc": "需要势不可挡模组"},
            {"name": "计时挑战", "desc": "限时击杀全部勇士"},
        ],
        drops=[
            {"name": "黎明启示", "rarity": "传说"},
            {"name": "虚空之握", "rarity": "传说"},
            {"name": "星陨碎片", "rarity": "异域"},
        ],
    )


def lost_sector() -> dict[str, Any]:
    return _simple(
        "今日遗失区域", "欧洲死区 · 天坑", ["大师难度", "推荐光等 1830"], "LOST SECTOR · daily",
        difficulty="大师",
        drops=[
            {"slot": "头盔", "name": "守望者面甲"},
            {"slot": "胸甲", "name": "星轨胸甲"},
            {"slot": "臂甲", "name": "遗落护腕"},
        ],
        note="单人通关约 4-6 分钟，掉落为异域护甲轮换。",
    )


def perk() -> dict[str, Any]:
    """`/perk查询`：特性本体（紫色 frame-block）+ 拥有该特性的武器 grid-4。"""
    return _simple(
        "回转弹药", "特性资料 · 本地武器库", ["特性", "84 把武器可拥有"], "PERK · lookup",
        screenshot_src="",
        perk_type="特性",
        icon_src="",
        name="回转弹药",
        desc="射空此武器的弹匣时，会根据命中次数从储存弹药中填装。",
        weapons=[
            {"name": "全面爆发", "type": "脉冲步枪", "tier": "异域", "icon_src": ""},
            {"name": "不可饶恕", "type": "微型冲锋枪", "tier": "传说", "icon_src": ""},
            {"name": "命运终结者", "type": "手炮", "tier": "传说", "icon_src": ""},
            {"name": "汇流愿景", "type": "斥候步枪", "tier": "传说", "icon_src": ""},
            {"name": "变形术", "type": "斥候步枪", "tier": "传说", "icon_src": ""},
            {"name": "伊尔·约特的尖牙", "type": "斥候步枪", "tier": "传说", "icon_src": ""},
            {"name": "无人幸存", "type": "微型冲锋枪", "tier": "传说", "icon_src": ""},
            {"name": "绞刑判官SR4", "type": "斥候步枪", "tier": "传说", "icon_src": ""},
        ],
        total=84,
        truncated=False,
    )


def weapon_filter() -> dict[str, Any]:
    """`/武器筛选`：条件 chips + 命中武器 grid-4（蓝色主题）。"""
    return _simple(
        "武器筛选结果", "本地武器库 · 按属性筛选", ["12 把命中"], "FILTER · weapons",
        screenshot_src="",
        conditions=["类型=手炮", "稀有度=异域"],
        hints=[],
        weapons=[
            {"name": "叛贼", "tier": "异域", "type": "手炮", "icon_src": ""},
            {"name": "引力子尖刺", "tier": "异域", "type": "手炮", "icon_src": ""},
            {"name": "流明", "tier": "异域", "type": "手炮", "icon_src": ""},
            {"name": "渎职", "tier": "异域", "type": "手炮", "icon_src": ""},
            {"name": "烈日弹丸", "tier": "异域", "type": "手炮", "icon_src": ""},
            {"name": "爱莲娜之誓", "tier": "异域", "type": "手炮", "icon_src": ""},
            {"name": "狂飙", "tier": "异域", "type": "手炮", "icon_src": ""},
            {"name": "鹰月", "tier": "异域", "type": "手炮", "icon_src": ""},
        ],
        total=12,
        truncated=False,
    )


def red_frame_guide() -> dict[str, Any]:
    return _simple(
        "红框获取 · 遗迹战刃", "红框武器获取指南", ["需要 5 个图样", "来源：深渊赛季"], "RED FRAME · guide",
        steps=[
            {"no": "01", "text": "完成深渊赛季主线任务第 3 章"},
            {"no": "02", "text": "在涅索斯击败「遗迹守卫」掉落初始图样"},
            {"no": "03", "text": "每周完成 4 个红框提取任务"},
            {"no": "04", "text": "在铸造炉完成 1 次深度塑形"},
            {"no": "05", "text": "集齐 5 个图样后于铸造炉塑形"},
        ],
    )


def map_card() -> dict[str, Any]:
    return _simple(
        "救赎之园", "突袭 · 梦魇之城", ["推荐光等 1830", "6 人", "挑战模式可用"], "MAP · raid",
        mechanics=[
            {"name": "第一阶段", "desc": "激活三座花园祭坛，摧毁护盾发生器"},
            {"name": "第二阶段", "desc": "收集 12 枚奉献之种，避免被梦魇吞噬"},
            {"name": "最终阶段", "desc": "在祭坛间传送并集火首领核心"},
        ],
    )


def loot() -> dict[str, Any]:
    return _simple(
        "救赎之园 掉落表", "突袭掉落", ["每周首通加成", "挑战掉落"], "LOOT · raid",
        weapons=[
            {"name": "上古福音", "rarity": "传说", "icon_src": ""},
            {"name": "圣洁之刃", "rarity": "传说", "icon_src": ""},
            {"name": "救赎之握", "rarity": "传说", "icon_src": ""},
        ],
        armors=[
            {"name": "梦魇头盔", "rarity": "传说", "icon_src": ""},
            {"name": "梦魇胸甲", "rarity": "传说", "icon_src": ""},
            {"name": "梦魇腿甲", "rarity": "传说", "icon_src": ""},
        ],
    )


def progress() -> dict[str, Any]:
    return _simple(
        "本周关卡进度", "进度机器人 · 9/15 - 9/22", ["赛季 24", "角色 3"], "PROGRESS · weekly",
        activities=[
            {"name": "突袭", "pct": 66, "text": "2 / 3"},
            {"name": "日落", "pct": 33, "text": "1 / 3"},
            {"name": "试炼", "pct": 0, "text": "0 / 1"},
            {"name": "智谋", "pct": 100, "text": "3 / 3"},
            {"name": "熔炉", "pct": 71, "text": "5 / 7"},
        ],
    )


def gambit() -> dict[str, Any]:
    """`/智谋`：名片 + 成就网格 + 生涯数据 + 最近对局（绿色主题，四模块）。"""
    return _simple(
        "<示例玩家>#0000",
        "智谋 · 生涯统计",
        ["161 场", "胜率 54%", "KD 1.87"],
        "GAMBIT · career",
        screenshot_src="",
        banner_emblem_src="",
        player_meta={
            "light": "550",
            "rank": "7",
            "class_label": "术士",
            "last_played": "1天前",
        },
        core=[
            {"label": "总局数", "value": "161"},
            {"label": "胜率", "value": "54.0%"},
            {"label": "KD", "value": "1.87"},
            {"label": "KDA", "value": "2.14"},
        ],
        details=[
            {"label": "最长连胜", "value": "7 连"},
            {"label": "战绩", "value": "87 胜 74 负"},
            {"label": "累计时长", "value": "26h 12m"},
            {"label": "场均击杀", "value": "26.4"},
            {"label": "场均助攻", "value": "5.1"},
            {"label": "场均死亡", "value": "14.1"},
        ],
        # 只含「游戏内可多次完成」的成就，progress 一律是「N 次」（1 次也写 1 次）
        achievements=[
            {"name": "黑暗纪元军械库", "desc": "在每个插槽中都装备智谋武器的情况下赢得一场智谋比赛。", "icon_src": "", "done": True, "progress": "1 次"},
            {"name": "光能对决", "desc": "在智谋中，在一名对手激活超能期间将其击败。", "icon_src": "", "done": True, "progress": "1 次"},
            {"name": "保护跑手", "desc": "在一名玩家从未损失任何萤光且存入50粒的情况下赢得一场比赛。", "icon_src": "", "done": True, "progress": "1 次"},
            {"name": "神话", "desc": "在智谋中达到神话阶层。", "icon_src": "", "done": True, "progress": "3 次"},
            {"name": "全赛季智谋", "desc": "赢得对抗各战斗种族的智谋比赛。", "icon_src": "", "done": True, "progress": "97 次"},
            {"name": "狩猎鹘鹰", "desc": "消灭各敌人种族的高价值目标（例如被通缉的敌人）。", "icon_src": "", "done": True, "progress": "61 次"},
        ],
        # 最近对局（用户 2026-09-24 定稿版式）：
        # [智谋logo/相对时间] [智谋/地图] [胜负/时长] [萤光存入/入侵击杀] [武器①② 击杀]
        matches=[
            {"mode_icon_src": "", "mode": "智谋", "map": "翡翠海岸", "win": True, "result": "胜利",
             "sub": "14m 41s", "stat1": "萤光 47", "stat2": "入侵击杀 2", "time": "2小时前",
             "guns": [{"name": "隼月", "icon_src": "", "kills": 8}, {"name": "IKELOS_SG_v1.0.3", "icon_src": "", "kills": 5}]},
            {"mode_icon_src": "", "mode": "智谋", "map": "伤魂大教堂", "win": False, "result": "失败",
             "sub": "13m 57s", "stat1": "萤光 36", "stat2": "入侵击杀 1", "time": "4小时前",
             "guns": [{"name": "荆棘", "icon_src": "", "kills": 11}, {"name": "低语石台", "icon_src": "", "kills": 3}]},
            {"mode_icon_src": "", "mode": "智谋", "map": "根冠新村", "win": True, "result": "胜利",
             "sub": "11m 02s", "stat1": "萤光 62", "stat2": "入侵击杀 0", "time": "1天前",
             "guns": [{"name": "爱莲娜之誓", "icon_src": "", "kills": 7}]},
        ],
    )


def career() -> dict[str, Any]:
    """`/生涯`：赛季历程（四列海报墙）+ 职业明细（各自名片横幅 + 模式 chips）。"""

    def season(name: str, number: int, start_date: str, season_days: int, plays: int,
               hours: str, daily: str, idle: str, level: int = 0) -> dict[str, Any]:
        return {
            "name": name, "number": number, "poster_src": "",
            "season_days": season_days, "start_date": start_date,
            "plays": plays, "play_hours": hours, "daily": daily, "idle": idle,
            "level": level,
        }

    def cls(name: str, hours: str, idle: str, modes: list[tuple[str, str]]) -> dict[str, Any]:
        return {
            "name": name, "banner_src": "", "icon_src": "",
            "hours": hours, "idle": idle,
            "modes": [{"name": m, "hours": h, "icon_src": ""} for m, h in modes],
        }

    return _simple(
        "<示例玩家>#0000",
        "生涯总览",
        ["总时长 3,033 小时", "当前光等 550", "总击杀 1,416,483", "已获成就 3,412"],
        "CAREER · summary",
        screenshot_src="",
        banner_emblem_src="",
        player_meta={
            "light": "550",
            "rank": "7",
            "class_label": "术士",
            "last_played": "1天前",
        },
        seasons=[
            # 顺序 = 旧 → 新（与线上一致）；poster_src 留空是为了在离线自检里
            # 走 .no-art 深色兜底分支（真实海报只在容器/生产上读本地压缩件）
            # S8/S9 故意留 0 场：验证「没玩过的赛季整格灰色」
            season("不朽赛季", 8, "2019-10-01", 71, 0, "0.0", "0.0", "0.0"),
            season("黎明赛季", 9, "2019-12-10", 85, 0, "0.0", "0.0", "0.0", level=0),
            season("英杰赛季", 10, "2020-03-10", 85, 147, "38.5", "0.5", "1.9", level=100),
            season("神隐赛季", 15, "2021-08-24", 175, 31, "7.2", "0.0", "0.8", level=99),
            season("终愿赛季", 23, "2023-11-28", 183, 507, "91.4", "0.5", "2.5", level=100),
            season("篇章：回响", 24, "2024-06-04", 96, 153, "89.7", "0.9", "7.9", level=107),
            season("篇章：怨魂", 25, "2024-10-08", 32, 22, "14.8", "0.5", "0.0", level=17),
            season("篇章：异端", 26, "2025-02-04", 118, 49, "24.8", "0.2", "0.2", level=31),
            season("赛季：溯回", 27, "2025-07-15", 141, 239, "67.9", "0.7", "0.2", level=99),
            # ★ S28 在官方 Manifest 里是**一条定义含两段季票**，卡片按窗口拆成两格
            #   （见 season_mapping.SEASON_SPLITS）；样例跟着拆，保证离线截图与线上一致。
            season("赛季：反叛", 28, "2025-12-02", 190, 640, "186.4", "1.0", "8.2", level=115),
            season("凯旋纪念碑", 28, "2026-06-09", 0, 696, "193.4", "1.6", "8.6", level=42),
        ],
        classes=[
            # Z 批版式：hours/idle 与 modes 全部「数值+h」（模板直出，不再拼单位）
            cls("术士", "2054.1h", "12.1h", [
                ("先锋", "172.4h"), ("突袭", "452.0h"), ("地牢", "96.3h"), ("熔炉", "74.5h"), ("智谋", "31.2h"),
            ]),
            cls("泰坦", "534.3h", "3.2h", [
                ("先锋", "48.1h"), ("突袭", "121.6h"), ("地牢", "22.7h"), ("熔炉", "28.4h"), ("智谋", "9.8h"),
            ]),
            cls("猎人", "445.0h", "2.4h", [
                ("先锋", "36.9h"), ("突袭", "59.8h"), ("地牢", "11.4h"), ("熔炉", "15.2h"), ("智谋", "7.5h"),
            ]),
        ],
    )


def titles() -> dict[str, Any]:
    """`/称号`：现有称号 / 传承称号 两段三列网格（紫色主题，已获得走金）。"""
    def cell(title: str, seal: str, owned: bool, progress: int, total: int) -> dict[str, Any]:
        return {
            "hash": 0,
            "title": title,
            "seal": seal,
            "icon_src": "",
            "owned": owned,
            "progress": progress,
            "total": total,
            "text": f"{progress}/{total}",
            "pct": round(progress * 100 / total) if total else 0,
        }

    return _simple(
        "<示例玩家>#0000",
        "称号与封印",
        ["已获得 23 / 78", "现有 45 · 传承 33", "当前佩戴 无时纱冠"],
        "TITLES · seals",
        screenshot_src="",
        banner_emblem_src="",
        player_meta={
            "light": "550",
            "rank": "7",
            "class_label": "术士",
            "last_played": "1天前",
        },
        current=[
            cell("无时纱冠", "永恒沙漠", True, 12, 12),
            cell("德瑞捷", "智谋", True, 9, 9),
            cell("光影后裔", "深岩墓室", True, 19, 19),
            cell("荣耀", "熔炉竞技场", True, 6, 6),
            cell("弑神者", "众神殿", True, 10, 10),
            cell("一代宗师", "30周年纪念", False, 9, 10),
            cell("虚拟战士", "光陨之秋", False, 8, 9),
            cell("死神之瞳", "死神之瞳", False, 27, 31),
            cell("冠军勇士", "冠军勇士", False, 0, 8),
        ],
        legacy=[
            cell("MMXX", "凯旋时刻2020", True, 28, 28),
            cell("先驱者", "影临", True, 15, 15),
            cell("全知全能", "全知全能", True, 7, 7),
            cell("暗影", "暗影崛起", False, 21, 23),
            cell("MMXXII", "凯旋时刻2022", False, 22, 28),
            cell("女王近卫", "女王近卫", False, 9, 12),
        ],
        owned_total=23,
        total=78,
        equipped="无时纱冠",
    )


def heatmap() -> dict[str, Any]:
    # 每月一个独立区域（用户 2026-09-24 定稿）：days 按周对齐（周一=0）并补齐整周，
    # level 0-6 决定色深，level == -2 为空占位格。
    import calendar as _cal
    from datetime import date as _date

    rows = []
    for year, month in [(2025, m) for m in range(10, 13)] + [(2026, m) for m in range(1, 10)]:
        days_in_month = _cal.monthrange(year, month)[1]
        days: list[dict[str, Any]] = [
            {"level": -2} for _ in range(_date(year, month, 1).weekday())
        ]
        for day in range(1, days_in_month + 1):
            roll = (year * 37 + month * 31 + day * 3) % 100
            # 近似真实分布：约 45% 没玩，其余按 0-1/1-2/2-4/>4 小时散开
            if roll < 45:
                hours = 0.0
            elif roll < 63:
                hours = 0.4 + (roll % 5) * 0.12
            elif roll < 80:
                hours = 1.2 + (roll % 7) * 0.11
            elif roll < 92:
                hours = 2.1 + (roll % 6) * 0.3
            else:
                hours = 4.2 + (roll % 5) * 0.5
            hours = round(hours, 1)
            # 分档与 weekly_stats._heatmap_level 保持一致（2026-09-27 从 5 档加到 7 档）
            if hours <= 0:
                level = 0
            elif hours <= 0.5:
                level = 1
            elif hours <= 1:
                level = 2
            elif hours <= 2:
                level = 3
            elif hours <= 4:
                level = 4
            elif hours <= 7:
                level = 5
            else:
                level = 6
            days.append(
                {
                    "level": level,
                    "hours": hours,
                    "count": 0 if hours <= 0 else (roll % 6) + 1,
                    "label": f"{month:02d}-{day:02d}",
                }
            )
        while len(days) % 7:
            days.append({"level": -2})
        rows.append(
            {
                "label": f"{year}-{month:02d}",
                "count": sum(1 for d in days if d.get("hours", 0) > 0),  # 活跃天数
                "total_hours": round(sum(d.get("hours", 0) for d in days), 1),
                "days": days,
            }
        )
    return _simple(
        "<示例玩家>#0000", "最近 12 个月 · 共 1,281 小时", ["游玩 1,281 小时", "活跃 210 天"], "HEATMAP · 12mo",
        rows=rows,
        weekdays=["一", "二", "三", "四", "五", "六", "日"],
        legend=["0 小时", "4 小时+"],
        player_meta={"light": "550", "rank": "7", "class_label": "术士",
                     "last_played": "20小时前"},
    )


def armor() -> dict[str, Any]:
    """/护甲（2026-09-24 重写为「游戏内护甲定义」查询）—— 异域样例，含六维 + 异域特性。"""
    return {
        "name": "星火协议",
        "rarity": "异域",
        "rarity_color": "#ceae33",
        "type_label": "胸甲",
        "class_label": "术士",
        "keywords": "星火协议",
        "icon_src": "",
        "screenshot_src": "",
        "stats": [
            {"name": "武器", "value": 0, "icon_src": ""},
            {"name": "生命值", "value": 0, "icon_src": ""},
            {"name": "职业", "value": 0, "icon_src": ""},
            {"name": "手雷", "value": 0, "icon_src": ""},
            {"name": "超能", "value": 0, "icon_src": ""},
            {"name": "近战", "value": 0, "icon_src": ""},
        ],
        "perk": {
            "name": "星火协议",
            "description": "融合手雷获得两次充能。用手雷最后一击可以获得裂变火花。",
            "icon_src": "",
        },
        "set_info": None,
        "chips": ["异域", "胸甲", "术士", "hash 124520917"],
        "viewer": "",
        "elapsed": "0.3s",
        "text_fallback": "【星火协议】异域胸甲 · 术士",
        "footer_left": "护甲查询 · ARMOR",
        "footer_right": "数据来源 本地 Manifest · 2026-09-24 00:00",
    }


def armor_legendary() -> dict[str, Any]:
    """/护甲 传说护甲样例 —— 显示套装效果（2/4 件套）。"""
    return {
        "name": "凯旋圣歌胫甲",
        "rarity": "传说",
        "rarity_color": "#a17fd6",
        "type_label": "腿甲",
        "class_label": "术士",
        "keywords": "凯旋圣歌胫甲",
        "icon_src": "",
        "screenshot_src": "",
        "stats": [
            {"name": "武器", "value": 12, "icon_src": ""},
            {"name": "生命值", "value": 8, "icon_src": ""},
            {"name": "职业", "value": 6, "icon_src": ""},
            {"name": "手雷", "value": 21, "icon_src": ""},
            {"name": "超能", "value": 15, "icon_src": ""},
            {"name": "近战", "value": 13, "icon_src": ""},
        ],
        "perk": None,
        "set_info": {
            "name": "凯旋圣歌",
            "perks": [
                {"count": 2, "label": "2 件套",
                 "name": "圣歌之力",
                 "description": "造成伤害后短时间内提升武器伤害。"},
                {"count": 4, "label": "4 件套",
                 "name": "凯旋回响",
                 "description": "最后一击有概率生成光球，拾取后延长增益时间。"},
            ],
        },
        "chips": ["传说", "腿甲", "术士", "hash 2147961687"],
        "viewer": "",
        "elapsed": "0.4s",
        "text_fallback": "【凯旋圣歌胫甲】传说腿甲 · 术士",
        "footer_left": "护甲查询 · ARMOR",
        "footer_right": "数据来源 本地 Manifest · 2026-09-24 00:00",
    }


def class_exotic() -> dict[str, Any]:
    """/职业金（2026-09-24 重做）：实际拥有的职业物品槽异域（印记/披风/臂环）。"""
    def stat(v):
        return {"name": "六维", "value": v, "icon_src": ""}

    return {
        "title": "<示例玩家>#0000",
        "banner_emblem_src": "",
        "player_meta": {"light": "550", "rank": "7", "class_label": "术士",
                        "last_played": "20小时前"},
        "subtitle": "仓库 + 装备栏里的职业金（印记 / 披风 / 臂环）",
        "chips": ["共 3 件职业金", "泰坦 1", "猎人 1", "术士 1"],
        "groups": [
            {"class_label": "泰坦", "empty": False, "total": 1, "hidden": 0, "items": [
                {"name": "崇高的真理印记", "slot": "泰坦印记", "owner": "仓库", "light": "550",
                 "icon_src": "",
                 "stats": [stat(16), stat(10), stat(6), stat(2), stat(8), stat(8)],
                 "perks": [
                     {"name": "崇高的真理", "description": "击中弱点后可暂时无限弹药。",
                      "icon_src": ""},
                     {"name": "猛击连结", "description": "近战最后一击为附近盟友提供伤害增益。",
                      "icon_src": ""},
                 ]},
            ]},
            {"class_label": "猎人", "empty": False, "total": 1, "hidden": 0, "items": [
                {"name": "机敏的谎言披风", "slot": "猎人披风", "owner": "猎人·装备栏", "light": "549",
                 "icon_src": "",
                 "stats": [stat(2), stat(16), stat(10), stat(6), stat(8), stat(2)],
                 "perks": [
                     {"name": "机敏的谎言", "description": "闪身后短暂提升操控与装填速度。",
                      "icon_src": ""},
                 ]},
            ]},
            {"class_label": "术士", "empty": True, "total": 1, "hidden": 0, "items": [
                {"name": "亵渎的礼物臂环", "slot": "术士臂环", "owner": "仓库", "light": "550",
                 "icon_src": "",
                 "stats": [stat(0), stat(0), stat(0), stat(0), stat(0), stat(0)],
                 "perks": [
                     {"name": "亵渎的礼物", "description": "手雷最后一击产生治疗与伤害 rift。",
                      "icon_src": ""},
                 ]},
            ]},
        ],
        "text_fallback": "职业金（职业物品槽异域护甲）",
        "footer_left": "职业金 · CLASS EXOTICS",
        "footer_right": "数据来源 Bungie API · 2026-09-24 00:00",
    }


def loadout() -> dict[str, Any]:
    return _simple(
        "当前配装", "全部职业 · 当前配装", ["3 个职业", "六维总和 1396", "装备 + 模组 + 特性"], "LOADOUT · all classes",
        player_name="<示例玩家>#0000",
        sections=[
            {
                "class_label": "术士", "light": 548,
                "last_played": "14小时前",
                "emblem_src": "", "emblem_bg_src": "",
                "subclass": {"name": "虫群之约", "icon_src": "", "ability_icons": []},
                "artifact": {"name": "NPA斥力调节器", "icon_src": "", "light": "548", "mod_icons": []},
                "weapons": [
                    {"name": "赫沃斯托夫7G-0X", "slot": "动能", "rarity": "异域", "icon_src": "",
                     "light": "550", "intrinsic": "原生弹匣", "perk_icons": []},
                    {"name": "岁时之巅", "slot": "能量", "rarity": "传说", "icon_src": "",
                     "light": "550", "intrinsic": "轻质框架", "perk_icons": []},
                    {"name": "阴沉利爪", "slot": "重型", "rarity": "传说", "icon_src": "",
                     "light": "550", "intrinsic": "复合弓匣", "perk_icons": []},
                ],
                "armors": [
                    {"name": "黎明副歌", "slot": "头盔", "rarity": "传说", "icon_src": "",
                     "mods": [{"name": "生命值模组", "icon_src": ""}]},
                    {"name": "光芒领主手套", "slot": "臂铠", "rarity": "传说", "icon_src": "", "mods": []},
                    {"name": "光芒领主胸甲", "slot": "胸甲", "rarity": "异域", "icon_src": "", "mods": []},
                    {"name": "光芒领主护腿", "slot": "腿甲", "rarity": "传说", "icon_src": "", "mods": []},
                    {"name": "至高碎片", "slot": "职业物品", "rarity": "传说", "icon_src": "", "mods": []},
                ],
                "stats": [
                    {"name": "机动", "value": 176, "icon_src": ""},
                    {"name": "韧性", "value": 22, "icon_src": ""},
                    {"name": "恢复", "value": 27, "icon_src": ""},
                    {"name": "纪律", "value": 50, "icon_src": ""},
                    {"name": "智慧", "value": 125, "icon_src": ""},
                    {"name": "力量", "value": 71, "icon_src": ""},
                ],
                "total": 471},
            {
                "class_label": "泰坦", "light": 547,
                "last_played": "1个月前",
                "emblem_src": "", "emblem_bg_src": "",
                "subclass": {"name": "雷霆冲锋", "icon_src": "", "ability_icons": []},
                "artifact": None,
                "weapons": [], "armors": [],
                "stats": [
                    {"name": "机动", "value": 155, "icon_src": ""},
                    {"name": "韧性", "value": 5, "icon_src": ""},
                    {"name": "恢复", "value": 25, "icon_src": ""},
                    {"name": "纪律", "value": 120, "icon_src": ""},
                    {"name": "智慧", "value": 85, "icon_src": ""},
                    {"name": "力量", "value": 45, "icon_src": ""},
                ],
                "total": 435},
        ],
    )


def red_frame() -> dict[str, Any]:
    return _simple(
        "<示例玩家>#0000", "进行中 4 / 已完成 9", ["赛季 24", "深渊武器"], "RED FRAME · progress",
        banner_emblem_src="",
        player_meta={"light": "548", "rank": "7", "last_played": "14小时前"},
        groups=[
            {"name": "救赎花园", "kind": "raid", "done": 1, "all_done": False, "sections": [
                {"name": "", "frames": [
                    {"name": "鲁莽神谕", "type": "自动步枪", "pct": 0, "text": "0/5", "done": False, "icon_src": ""},
                    {"name": "累积救赎", "type": "脉斥步枪", "pct": 20, "text": "1/5", "done": False, "icon_src": ""},
                    {"name": "上古福音", "type": "手炮", "pct": 20, "text": "1/5", "done": False, "icon_src": ""},
                    {"name": "神圣起源", "type": "脉冲步枪", "pct": 100, "text": "5/5", "done": True, "icon_src": ""},
                ]},
            ], "frames": []},
            {"name": "救赎的边缘", "kind": "raid", "done": 2, "all_done": True, "sections": [
                {"name": "", "frames": [
                    {"name": "作废", "type": "脉斥步枪", "pct": 100, "text": "5/5", "done": True, "icon_src": ""},
                    {"name": "迫近", "type": "微型冲锋枪", "pct": 100, "text": "5/5", "done": True, "icon_src": ""},
                    {"name": "终焉未至", "type": "狙击步枪", "pct": 100, "text": "5/5", "done": True, "icon_src": ""},
                ]},
            ], "frames": []},
            {"name": "异域任务", "kind": "exotic", "done": 0, "all_done": False, "sections": [
                {"name": "", "frames": [
                    {"name": "单人合唱", "type": "自动步枪", "pct": 20, "text": "1/5", "done": False, "icon_src": ""},
                    {"name": "死亡信使", "type": "榴弹发射器", "pct": 0, "text": "0/5", "done": False, "icon_src": ""},
                ]},
            ], "frames": []},
            {"name": "仄出售", "kind": "xur", "done": 1, "all_done": False, "sections": [
                {"name": "霰弹枪", "frames": [
                    {"name": "帝国法令", "type": "霰弹枪", "pct": 100, "text": "5/5", "done": True, "icon_src": ""},
                ]},
                {"name": "职业刀", "frames": [
                    {"name": "黄金长牙", "type": "剑", "pct": 0, "text": "0/5", "done": False, "icon_src": ""},
                ]},
                {"name": "侠盗赛季", "frames": [
                    {"name": "无赦", "type": "手炮", "pct": 40, "text": "2/5", "done": False, "icon_src": ""},
                ]},
            ], "frames": []},
            {"name": "篇章：回响", "kind": "season", "done": 0, "all_done": False, "sections": [
                {"name": "", "frames": [
                    {"name": "面纱威胁", "type": "自动步枪", "pct": 60, "text": "3/5", "done": False, "icon_src": ""},
                    {"name": "视野勘察", "type": "手炮", "pct": 0, "text": "0/5", "done": False, "icon_src": ""},
                ]},
            ], "frames": []},
        ],
    )


# ---------------------------------------------------------------------------
# 注册表：模板文件名 -> 取数据的函数
# ---------------------------------------------------------------------------
def lao_jiu() -> dict[str, Any]:
    """/老九（仄）售卖卡：两分区 grid-2，六维 3×2 + T 标签 + 价格徽章。"""
    _st = lambda a, b, c, d, e, f: [  # noqa: E731
        {"label": lb, "value": str(v)}
        for lb, v in zip(("生命", "近战", "手雷", "超能", "职业", "武器"), (a, b, c, d, e, f))
    ]
    return {
        "title": "仄 · 周常异域商人",
        "subtitle": "Xur 公共货商 · 每周刷新",
        "location": "地球 · 最后的城市",
        "updated": "09-22 16:20",
        "refresh_text": "09-25 17:00",
        "banner_figure_src": "",
        "sections": [
            {
                "title": "多样奇异优惠",
                "with_stats": True,
                "items": [
                    {
                        "name": "凯布利之刺", "type_label": "泰坦 · 臂铠",
                        "icon_src": "", "icon_char": "凯",
                        "sub_label": "",
                        "stats": _st(30, 20, 0, 0, 25, 30),
                        "t_label": "T75", "cost": "41", "cost_name": "奇异硬币", "cost_icon": "",
                    },
                    {
                        "name": "和平守护者", "type_label": "猎人 · 腿部护甲",
                        "icon_src": "", "icon_char": "和",
                        "sub_label": "",
                        "stats": _st(0, 19, 22, 14, 20, 0),
                        "t_label": "T75", "cost": "41", "cost_name": "奇异硬币", "cost_icon": "",
                    },
                ],
            },
            {
                "title": "奇异职业金",
                "with_stats": False,
                "items": [
                    {
                        "name": "相对主义", "type_label": "猎人披风",
                        "icon_src": "", "icon_char": "相",
                        "sub_label": "默认皮肤",
                        "stats": [], "t_label": "",
                        "cost": "41", "cost_name": "奇异硬币", "cost_icon": "",
                    },
                    {
                        "name": "坚忍克己", "type_label": "泰坦印记",
                        "icon_src": "", "icon_char": "坚",
                        "sub_label": "默认皮肤",
                        "stats": [], "t_label": "",
                        "cost": "41", "cost_name": "奇异硬币", "cost_icon": "",
                    },
                ],
            },
        ],
        "footer_left": FOOTER_LEFT,
        "footer_right": "刷新倒计时 2 天 18 小时后刷新",
    }


def vault_search() -> dict[str, Any]:
    """`/仓库搜索`：居中名片 + 检视式物品行（武器 perk 列 / 护甲六维）。"""

    def plug(name: str, equipped: bool = False, shape: str = "circle") -> dict[str, Any]:
        return {"name": name, "icon_src": "", "equipped": equipped, "shape": shape}

    def col(plugs: list[dict[str, Any]]) -> dict[str, Any]:
        return {"plugs": plugs}

    def stat(name: str, value: int) -> dict[str, Any]:
        return {"name": name, "value": value, "icon_src": ""}

    return _simple(
        "<示例玩家>#0000",
        "仓库 + 3 个角色 · 共命中 2 件",
        ["命中 2 件", "耗时 1.8s"],
        "VAULT SEARCH · summary",
        screenshot_src="",
        banner_emblem_src="",
        player_meta={"light": "550", "rank": "7", "class_label": "术士", "last_played": "1天前"},
        query="隼月",
        items=[
            {
                "name": "隼月",
                "kind": "weapon",
                "slot": "动能",
                "owner": "仓库",
                "light": 1810,
                "rarity": "传奇",
                "rarity_color": "#4a2d63",
                "icon_src": "",
                "type_label": "脉冲步枪",
                "weapon": {
                    "frame": plug("轻质框架", True, "square"),
                    "attrs": [
                        col([plug("枪管：箭头制动", True), plug("枪管：枪口制动器")]),
                        col([plug("弹匣：跳弹", True)]),
                    ],
                    "perks": [
                        col([plug("战锤排除者", True), plug("杀手风"), plug("伤口.filler")]),
                        col([plug("池塘低语", True), plug("杀戮风")]),
                        col([plug("始源特性：织网者的恩赐", True)]),
                        col([plug("大师杰作：击杀计数", True)]),
                    ],
                },
            },
            {
                "name": "星轨胸甲",
                "kind": "armor",
                "slot": "胸甲",
                "owner": "术士·装备",
                "light": 1815,
                "rarity": "传奇",
                "rarity_color": "#4a2d63",
                "icon_src": "",
                "type_label": "护甲",
                "stats": [
                    stat("机动", 8), stat("韧性", 14), stat("恢复", 10),
                    stat("纪律", 6), stat("智慧", 2), stat("力量", 16),
                ],
            },
        ],
    )


SAMPLES: dict[str, Any] = {
    "pvp_card.html": pvp(),
    "raid_card.html": raid(),
    "dungeon_card.html": dungeon(),
    "weekly_card.html": weekly(),
    "trials_card.html": trials(),
    "nightfall_card.html": nightfall(),
    "lost_sector_card.html": lost_sector(),
    "perk_card.html": perk(),
    "weapon_filter_card.html": weapon_filter(),
    "red_frame_guide_card.html": red_frame_guide(),
    "map_card.html": map_card(),
    "loot_card.html": loot(),
    "progress_card.html": progress(),
    "gambit_card.html": gambit(),
    "career_card.html": career(),
    "titles_card.html": titles(),
    "heatmap_card.html": heatmap(),
    "armor_card.html": armor(),
    "loadout_card.html": loadout(),
    "red_frame_card.html": red_frame(),
    "lao_jiu_card.html": lao_jiu(),
    "vault_search_card.html": vault_search(),
    "class_exotic_card.html": class_exotic(),
}
