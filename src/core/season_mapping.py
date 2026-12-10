# -*- coding: utf-8 -*-
"""赛季海报映射表（本地图片 ⇄ DestinySeasonDefinition）。

海报来源：用户本地图集，压缩到 **720px 宽 / JPEG q85**（单张 ≤150KB）后部署到
``data/images/season_posters/<赛季名>.jpg``，运行时**只读本地、零网络请求**。

映射结构（键 = 海报文件名去掉 .jpg 的赛季中文名）::

    {"宿怨赛季": {"season_hash": 2809059430, "season_number": 17,
                  "start_date": "2022-05-24"}, ...}

⚠️ 取图主键是 **season_number**（Bungie 改名不影响取图），名字只作二级兜底。
本 Manifest 实测文件名与 manifest 赛季名 **1:1 对应**，所以
``POSTER_NAME_ALIASES`` 在正常情况下不会命中 —— 保留它是为了应付 Bungie
后续改名（例：若某天 manifest 里「抗战赛季」变成「反抗赛季」，别名自动兜住）。

新增赛季海报 = 往目录丢 ``<赛季名>.jpg``，**代码零改动**。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# 文件名（= 赛季名） → 元数据；season_number 取自 DestinySeasonDefinition
# 数据来源：容器内 dump DestinySeasonDefinition（2026-09-23，manifest
# version=244213.26.06.29）。start_date 为 Bungie UTC 日期（取日期部分）。
# ---------------------------------------------------------------------------
SEASON_POSTERS: dict[str, dict[str, Any]] = {
    "不朽赛季": {"season_hash": 1743682818, "season_number": 8, "start_date": "2019-10-01"},
    "黎明赛季": {"season_hash": 1743682819, "season_number": 9, "start_date": "2019-12-10"},
    "英杰赛季": {"season_hash": 2809059425, "season_number": 10, "start_date": "2020-03-10"},
    "影临赛季": {"season_hash": 2809059424, "season_number": 11, "start_date": "2020-06-09"},
    "狂猎赛季": {"season_hash": 2809059427, "season_number": 12, "start_date": "2020-11-10"},
    "天选赛季": {"season_hash": 2809059426, "season_number": 13, "start_date": "2021-02-09"},
    # 「永夜赛季」（S14, 2021-05-11）本地暂无海报，走深色兜底格，不占位不造假
    "神隐赛季": {"season_hash": 2809059428, "season_number": 15, "start_date": "2021-08-24"},
    "苏生赛季": {"season_hash": 2809059431, "season_number": 16, "start_date": "2022-02-22"},
    "宿怨赛季": {"season_hash": 2809059430, "season_number": 17, "start_date": "2022-05-24"},
    "侠盗赛季": {"season_hash": 2809059433, "season_number": 18, "start_date": "2022-08-23"},
    "炽天使赛季": {"season_hash": 2809059432, "season_number": 19, "start_date": "2022-12-06"},
    "抗战赛季": {"season_hash": 2758726568, "season_number": 20, "start_date": "2023-02-28"},
    "深渊赛季": {"season_hash": 2758726569, "season_number": 21, "start_date": "2023-05-23"},
    "奇巫赛季": {"season_hash": 2758726570, "season_number": 22, "start_date": "2023-08-22"},
    "终愿赛季": {"season_hash": 2758726571, "season_number": 23, "start_date": "2023-11-28"},
    "篇章：回响": {"season_hash": 2758726572, "season_number": 24, "start_date": "2024-06-04"},
    "篇章：怨魂": {"season_hash": 2758726573, "season_number": 25, "start_date": "2024-10-08"},
    "篇章：异端": {"season_hash": 2758726574, "season_number": 26, "start_date": "2025-02-04"},
    "赛季：溯回": {"season_hash": 2758726575, "season_number": 27, "start_date": "2025-07-15"},
    # ★ S28 是 Bungie 的「一条定义含两段赛季」：同一 number=28 对应**两张**海报，
    #   靠 start_date 区分（2026-09-24 探针定论，见下面 SEASON_SPLITS）。
    #   hash 2758726560 是那条母定义自己的 hash，两段共用。
    "赛季：反叛": {"season_hash": 2758726560, "season_number": 28, "start_date": "2025-12-02"},
    "凯旋纪念碑": {"season_hash": 2758726560, "season_number": 28, "start_date": "2026-06-09"},
}

# ---------------------------------------------------------------------------
# ★ 官方「一条 SeasonDefinition」→ 卡片多格 的拆分表
#
# 场景（2026-09-24 容器探针定论）：Bungie 从 S28 起把**一整年**打包成一条
# ``DestinySeasonDefinition``，内部用 ``seasonPassList`` 的两段窗口划分子赛季::
#
#   S28  凯旋纪念碑   2025-12-02 → 2099-01-01（远期占位 = 尚未结束）
#        backgroundImagePath = /img/.../seasons/backgrounds/background_season_28_lawless.png
#                                                          ↑ lawless = 无法无天 / 反叛
#        ├ 季票「无序」3258768682  2025-12-02T17:00Z → 2026-06-09T17:00Z  ← 赛季：反叛
#        └ 季票「凯旋」3258768683  2026-06-09T17:00Z → 2099-01-01T17:00Z  ← 凯旋纪念碑
#
# 用户口径（2026-09-23 亲自确认，与上面两段窗口**逐日吻合**）：
#   · 「反叛」2025-12-02/03 上线，属「宿命边缘」DLC 的第二个大型资料片；
#   · 「凯旋纪念碑」2026-06-09 上线，是目前最新版本。
# ⇒ 卡片必须拆成**两格**，否则生涯「赛季历程」会少一个「赛季：反叛」。
#
# ⚠️ 只拆**显式登记**的赛季 —— 不做「看见两段季票就自动拆」的通用逻辑：
#    S27 也有两段季票（溯回 / 铁旗余灰），但用户图集里只有一张「赛季：溯回」，
#    自动拆会凭空多造一格。
# ⚠️ 段窗口必须与官方 ``seasonPassStartDate/EndDate`` **完全一致**：偏一天，那天的
#    活动就会落到相邻那格里（``_segment_progressions`` 也是按窗口对齐取 Lv 的）。
# ---------------------------------------------------------------------------
SEASON_SPLITS: dict[int, list[dict[str, Any]]] = {
    28: [
        {"name": "赛季：反叛", "start": "2025-12-02T17:00:00Z", "end": "2026-06-09T17:00:00Z"},
        {"name": "凯旋纪念碑", "start": "2026-06-09T17:00:00Z", "end": "2099-01-01T17:00:00Z"},
    ],
}


def expand_seasons(seasons: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把 ``SEASON_SPLITS`` 登记的赛季拆成多格，并按 ``start`` 升序返回（旧 → 新）。

    未登记的赛季原样保留；拆出的每一段继承母定义的 ``hash`` / ``number``，但
    ``name`` / ``start`` / ``end`` 用本段自己的，``pass_progressions`` 只保留
    **与本段窗口对齐的那段季票** —— 这样每格显示的是它自己那段的真实 ``Lv.XX``。

    幂等且向前兼容：官方日后真把新赛季补进清单（同名条目出现）时，对应段自动让位，
    不需要回来删这张表。
    """
    official_names = {(s.get("name") or "").strip() for s in seasons}
    out: list[dict[str, Any]] = []
    for season in seasons:
        splits = SEASON_SPLITS.get(int(season.get("number") or 0))
        if not splits:
            out.append(season)
            continue
        mother = (season.get("name") or "").strip()
        for spec in splits:
            name = (spec.get("name") or "").strip()
            # 母定义自己的名字不算「官方已收录」——否则两段里与母同名的那段会被误跳过
            if name != mother and name in official_names:
                continue
            segment = dict(season)
            segment.update(spec)
            segment["pass_progressions"] = _segment_progressions(
                season, (spec.get("start") or "").strip()
            )
            segment["_split_of"] = int(season.get("number") or 0)
            out.append(segment)
    out.sort(key=lambda s: str(s.get("start") or ""))
    # 同名去重（保排序后最先出现的那个），防止官方补条目后出现重复格
    seen: set[str] = set()
    deduped: list[dict[str, Any]] = []
    for season in out:
        key = (season.get("name") or "").strip()
        if key in seen:
            continue
        seen.add(key)
        deduped.append(season)
    return deduped


def _segment_progressions(season: dict[str, Any], start: str) -> list[int]:
    """取**起始日与 ``start`` 完全相同**的那段季票的进度哈希；取不到返回空表。

    空表 ⇒ 该格不显示 ``Lv.XX``（宁可不显示，也不拿别的段的等级顶上）。
    """
    for segment in season.get("pass_segments") or []:
        if (segment.get("start") or "").strip() == start and segment.get("progression"):
            return [int(segment["progression"])]
    return []

# 文件名 → Manifest 赛季名的别名表（**只在按名找不到时兜底**）。
# 本 Manifest 实测 4 条都不需要（manifest 用的就是文件名的写法），
# 保留以防 Bungie 改名。
POSTER_NAME_ALIASES: dict[str, str] = {
    "抗战赛季": "反抗赛季",
    "奇巫赛季": "神巫赛季",
    "赛季：溯回": "赛季：回归",
    "赛季：反叛": "赛季：无法无天",
}

# season_number → [(海报文件名 stem, 该图的赛季起始日), ...]
#
# ⚠️ 刻意存成**列表**：官方一条定义含两段赛季时（S28 = 反叛 + 凯旋纪念碑），
#    两段共用同一个 number，必须靠 start_date 才能精确挑出各自那张图。
_NUMBER_TO_FILES: dict[int, list[tuple[str, str]]] = {}
for _stem, _meta in SEASON_POSTERS.items():
    _NUMBER_TO_FILES.setdefault(int(_meta["season_number"]), []).append(
        (_stem, str(_meta.get("start_date") or ""))
    )

POSTER_SUBDIR = ("images", "season_posters")


def poster_dir() -> Path:
    """海报目录（``<QQBOT_DATA_DIR>/images/season_posters``）。"""
    from core import config

    path = Path(config.DATA_DIR)
    for part in POSTER_SUBDIR:
        path = path / part
    return path


def _file_path(stem: str) -> str:
    p = poster_dir() / f"{stem}.jpg"
    return str(p) if p.is_file() and p.stat().st_size > 0 else ""


def poster_path_for_season(season: dict[str, Any]) -> str:
    """给一个赛季条目，返回本地海报绝对路径（无则空串）。

    查找顺序：① ``season_number`` 命中映射表（同一 number 有多张图时 —— 官方一条
    定义含多段赛季，如 S28 = 反叛 + 凯旋纪念碑 —— 用**赛季起始日**精确挑）→
    ② 赛季名直接同名文件 → ③ 赛季名经别名表转换后同名文件。
    """
    number = season.get("number")
    if number:
        candidates = _NUMBER_TO_FILES.get(int(number)) or []
        if len(candidates) == 1:
            hit = _file_path(candidates[0][0])
            if hit:
                return hit
        elif candidates:
            want = (season.get("start") or "").strip()[:10]
            for stem, start_date in candidates:
                if start_date[:10] == want:
                    hit = _file_path(stem)
                    if hit:
                        return hit
    name = (season.get("name") or "").strip()
    if name:
        hit = _file_path(name)
        if hit:
            return hit
        alias = POSTER_NAME_ALIASES.get(name)
        if alias:
            hit = _file_path(alias)
            if hit:
                return hit
    return ""


def missing_posters(seasons: list[dict[str, Any]]) -> list[str]:
    """列出**有赛季数据但没有海报文件**的赛季名（按更新时间升序）。"""
    return [
        f"{s.get('name')}(S{s.get('number')})"
        for s in seasons
        if not poster_path_for_season(s)
    ]


def orphan_posters(seasons: list[dict[str, Any]]) -> list[str]:
    """列出**存在海报文件但匹配不到任何赛季**的文件名（供人工核对）。"""
    known_numbers = {
        int(s["number"]) for s in seasons if s.get("number") not in (None, 0)
    }
    known_names = {(s.get("name") or "").strip() for s in seasons}
    out: list[str] = []
    directory = poster_dir()
    if not directory.is_dir():
        return out
    for f in sorted(directory.glob("*.jpg")):
        meta = SEASON_POSTERS.get(f.stem)
        if meta is not None and int(meta["season_number"]) in known_numbers:
            continue
        if f.stem in known_names:
            continue
        out.append(f.name)
    return out


def self_check(seasons: list[dict[str, Any]] | None = None) -> str:
    """返回人类可读的核对报告（映射表 vs manifest 赛季名）。"""
    lines = [f"映射表条目={len(SEASON_POSTERS)}"]
    directory = poster_dir()
    files = sorted(p.name for p in directory.glob("*.jpg")) if directory.is_dir() else []
    lines.append(f"海报目录={directory} 文件数={len(files)}")
    if seasons is None:
        return "\n".join(lines)
    missing = missing_posters(seasons)
    orphans = orphan_posters(seasons)
    lines.append(f"缺海报的赛季({len(missing)})：{missing or '无'}")
    lines.append(f"匹配不到赛季的图片({len(orphans)})：{orphans or '无'}")
    for s in seasons:
        lines.append(
            f"  S{s.get('number'):>2} {s.get('name'):<10} → "
            f"{Path(poster_path_for_season(s)).name if poster_path_for_season(s) else '（无，走兜底）'}"
        )
    return "\n".join(lines)
