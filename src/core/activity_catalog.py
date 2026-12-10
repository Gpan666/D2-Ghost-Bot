# -*- coding: utf-8 -*-
"""机灵大哥 · 突袭 / 地牢 活动目录（Manifest 全量 × 玩家数据合并）。

为什么需要这个模块
------------------
Bungie 的活动历史接口**只返回玩家玩过的活动**——没玩过的副本 API 里根本没有。
要做「列出全部副本」的卡片，正确姿势是：
    1. 从本地 Manifest 扫出完整活动目录（含所有难度变体）；
    2. 拉 Bungie 活动历史，按 activityHash 精确匹配合并；
    3. 玩家没玩过的行保留在列表里，数值显示 0 / —。

同一个副本不同难度 = 不同 activityHash（各自的 DestinyActivityDefinition），
所以「拆行」是目录的自然结果；关键是**合并方向不能反**——
只允许「同名同图同难度的内部变体」归并成一行（hash 集合并入），
不同难度/不同副本永远不合并。真实数据里「利维坦: 普通」有 12 个 hash
（内部轮换变体），不去重的话卡片上会出现 12 行一模一样的「0 次」。

难度识别（来自真实 Manifest，不是拍脑袋）
------------------------------------------
名称后缀的分隔符半角全角混用（``利维坦: 普通`` / ``众神殿：崇高欧里克斯``）。
**副本只有 2 个难度档**（2026-10-13 用户规格）：
    标准档 = 标准 / 普通 / 传说（无后缀也算标准档）
    大师档 = 大师 / 巅峰
其余后缀（专家 / 探索者 / 探索者（匹配）/ 永恒 / 最后通牒 / 竞赛 / 等级58 /
首领名）**都不是难度，整条不显示**。规则：取最后一个冒号后的片段，
命中 ``_SUFFIX_CANON`` 才算难度；不命中的行直接跳过。
**没有后缀**的基础活动按标准档处理（玻璃拱顶这类主定义就是普通模式本体）。
"""

from __future__ import annotations

import asyncio
import re
import time
from pathlib import Path
from typing import Any

from nonebot.log import logger
from sqlalchemy.ext.asyncio import AsyncSession

from core import bungie_api, image_cache, manifest_db, player_stats
from core.bungie_oauth import BungieError
from core.database import get_user
from core.manifest_db import to_unsigned_hash
from core.models import User

KIND_RAID = "raid"
KIND_DUNGEON = "dungeon"

# ---------------------------------------------------------------------------
# 打点计时器（2026-09-26 第一轮性能优化：只加日志，不改任何数据逻辑）
# ---------------------------------------------------------------------------
# 全局单例：插件层在消息入口 timing.reset()，随后每完成一个阶段调用
# timing.step(名)，输出 [timing] <阶段名> | 本段耗时=Xms | 累计=Yms。
# 只在 INFO 级打印，降级/失败路径不受影响。
class _Timing:
    def __init__(self) -> None:
        self._start = time.perf_counter()
        self._mark = self._start

    def reset(self) -> None:
        self._start = time.perf_counter()
        self._mark = self._start

    def step(self, name: str) -> None:
        now = time.perf_counter()
        seg = (now - self._mark) * 1000
        total = (now - self._start) * 1000
        logger.info(f"[timing] {name} | 本段耗时={seg:.0f}ms | 累计={total:.0f}ms")
        self._mark = now


timing = _Timing()

# 卡片主题（两张卡共用布局，只有主题色/文案不同）
THEMES: dict[str, dict[str, str]] = {
    KIND_RAID: {
        "section_title": "突袭列表",
        "subtitle": "团队突袭 · 全副本 × 全难度",
        "unit": "次",
        "empty_tip": "守护者还没有突袭记录，去开一趟车吧。",
    },
    KIND_DUNGEON: {
        "section_title": "地牢列表",
        "subtitle": "地牢 · 全副本 × 全难度",
        "unit": "次",
        "empty_tip": "守护者还没有地牢记录，一个人也能闯。",
    },
}

# Manifest 里的活动模式码 → 目录种类
_MODE_OF_KIND: dict[str, int] = {
    KIND_RAID: bungie_api.MODE_RAID,
    KIND_DUNGEON: bungie_api.MODE_DUNGEON,
}

# DestinyActivityTypeDefinition 的归属判据（2026-09-22 查本地 Manifest 定论）。
# 新活动（如永恒沙漠、分离教义、晚星之主）的定义 activityModeTypes/direct
# 全是 None，只看模式码会把它们整个漏掉；activityTypeHash 是稳定归属——
# 这两个 hash 十年未变，新突袭/地牢一律复用。名称分别是「突袭」「地牢」。
_TYPE_HASH_OF_KIND: dict[str, int] = {KIND_RAID: 2043403989, KIND_DUNGEON: 608898761}

# 非难度的玩法变体后缀（匹配制入门、轮换、叙事周）。
#
# ⚠️ 2026-10-13 第三阶段 P4（用户规格，勿凭直觉改回）：
#    「副本只有 2 个难度（标准/传说、大师/巅峰），其他都不需要」
#    ⇒ 永恒 / 探索者 / 探索者（匹配）/ 最后通牒 / 专家 这些后缀**整条不显示**
#      （它们不是难度，也没有对应的生涯指标）。判定走 `_canon_of` 的
#      「未知后缀 ⇒ canon=原后缀 ∉ KNOWN_DIFFICULTIES ⇒ 跳过」统一规则。
#
#    为什么必须排除（P3 的实测证据，仍然有效）——它们不被族级生涯完成数指标统计：
#
#      · 深渊机灵 mid=4611686018475835545：C(族)=28，而
#        W(标准 24 + 大师 4) = 28 **恰好相等**，另有「永恒」1 场在指标之外；
#      · 守望者尖塔 mid=4611686018478742380：C(族)=12 = W(标准 10 + 大师 2)，
#        另有「探索者」1 场在指标之外；mid=4611686018475835545 同型（永恒 2 场）。
#      · 国王的陨落 mid=4611686018490512212：C=51 = W(标准 47 + 大师 4)，
#        另有「专家」1 场在指标之外。
#
#    若把它们并进标准行 ⇒ 该行 W 恒比 C 多出这些场次 ⇒ **W > C** ⇒ 闭合被
#    误判为 `defs_mismatch`（深渊机灵 gt=37、守望者尖塔 gt=45、预言 gt=34）。
#    所以它们既不进 W，也不占卡片行。（2026-10-13 实测这些后缀共 515 场，
#    分布在 3 个地牢 + 国王的陨落。）
#
#    仅「自定义」保留并入：它只出现在众神殿 3 个入口（本就是独立 base、
#    且已登记为 single_encounter ⇒ 一律 UNVERIFIABLE），并入只为让卡片行名干净。
_VARIANT_MERGE_SUFFIXES = ("自定义",)

# 非难度变体词（**整条不显示**，见下方 P4 注释）。仅用于文档与自检，
# 判定走「canon ∉ KNOWN_DIFFICULTIES ⇒ 跳过」这条统一规则。
_NON_DIFFICULTY_VARIANTS = ("专家", "探索者", "探索者（匹配）", "永恒", "最后通牒")

# 众神殿的「特色重置/特色安可」周变体（光等 300 的限时玩法）——
# 社区不视为独立突袭，整个排除，hash 也不进 Contest 判定
_EXCLUDED_BASE_PREFIXES = ("特色重置", "特色安可")

# 后缀难度词 → (规范难度名, 排序序号)。**副本只有 2 个难度档**。
#
# ⚠️ 2026-10-13 第三阶段 P4（用户规格，勿凭直觉改回）：
#    「所有副本都只有 2 个难度：标准/传说 与 大师/巅峰，其他都不需要。」
#    ⇒ 规范难度名收敛为 **标准 / 大师** 两个：
#
#      标准档 ← 标准 / 普通 / 传说      （无后缀也按标准档）
#      大师档 ← 大师 / 巅峰
#
#    两档之外的任何后缀（专家 / 探索者 / 探索者（匹配）/ 永恒 / 最后通牒 /
#    等级NN / 首领名…）**既不是难度、也不显示**，整条跳过（见 build_catalog
#    里「canon ∉ KNOWN_DIFFICULTIES ⇒ continue」）。
#
#    支持这条规则的 Manifest 硬证据（2026-10-13 实测，_probe_difficulty_rows.py）：
#      · 「克洛塔的末日: 普通」与「克洛塔的末日: 传说」的
#        activityModeTypes / directActivityModeType / activityLightLevel
#        **三者完全相同**（[82, 7] / 82 / 1790）⇒ 传说就是标准档的另一条定义；
#      · 「异端深渊: 普通」与「异端深渊: 标准」同为 [82,7]/82/940；
#      · 巅峰（Prestige）只出现在利维坦族三族，与大师同为「大师档」。
#
#    历史沿革（保留，便于回溯）：
#      · P3 曾把「专家」单独成行 + UNVERIFIABLE（因为实测族级指标不统计它）。
#        P4 起它直接不显示 —— 结论一致（不参与统计），只是不再占一行。
#      · P4 之前「突袭: 传说」是**整条排除**（用户规格不显示该行，hash 一起丢）。
#        现在传说并入标准档 ⇒ 该排除块已删除，传说定义的 hash 回归标准行
#        （实测克洛塔的末日: 传说 有 24 场真实通关，之前一直被丢掉）。
_SUFFIX_CANON: dict[str, tuple[str, int]] = {
    "标准": ("标准", 0),
    "普通": ("标准", 0),
    "传说": ("标准", 0),
    "大师": ("大师", 1),
    "巅峰": ("大师", 1),
}
_SUFFIX_ORDER_OTHER = 2
# 竞赛/挑战（DayOne 类限时事件）不作为独立行，hash 留给 Contest 标签判定。
# 后缀可能是「竞赛」也可能带「模式」，用包含匹配兜住
_EXCLUDED_SUFFIXES = ("竞赛", "挑战")

# ---------------------------------------------------------------------------
# 「更高难度」同义变体后缀（2026-10-13 六次修订）
# ---------------------------------------------------------------------------
# 同一个副本的**高难度档**在 Manifest 里可能有好几个名字，且它们**不落**在
# 标准/大师这两档规范难度上：
#   · 竞赛 / 挑战：DayOne 类限时变体（实测「玻璃拱顶：挑战模式」= VoG 首发期的
#     大师档名字，42 场全部集中在 2021-05-23、light=1300；「平衡: 竞赛」同理）；
#   · 专家：DayOne contest（实测「国王的陨落: 专家」55 人、集中在 2022-08-27
#     单日）/ The Final Shape 之后的「专家」难度 —— 语义上都是**比标准更难**。
# 这些变体按 P4 规格**不占卡片行、也不进族级 W**（它们的 hash 不在任何行里），
# 但它们**是真实的高难度通关记录**。导师判定要的是「他第一次通过大师难度」，
# 漏看这些变体会把老手判成新人（凭空造出导师贡献）。
# ⇒ 目录把它们单独收进 ``master_variant_hashes``，交给
#   :mod:`core.sherpa_verify` 的 **prior 扫描**使用（只用于找「更早的同难度通关」），
#   **不**进 W_family / W_slot，避免破坏族级闭合口径。
#
# ⚠️ 明确**不**收进来的后缀：探索者 / 探索者（匹配）/ 永恒 / 最后通牒 / 自定义 /
#    等级NN / 首领名 —— 它们不是「更高难度」（探索者是更简单的引导档）。
_MASTER_VARIANT_SUFFIXES = ("竞赛", "挑战", "专家")

# 已知突袭的发布顺序（新 → 旧）。Manifest 里没有可靠的发布时间字段
# （releaseTime 全 0，index 是表内排序不是发布序），光等又会因日落失真，
# 所以突袭这串名字直接写死；没登记的名字排最后。
# 地牢**不走**这张表：改用图鉴「地牢」展示节点的 Bungie 官方发布序
# （见 _dungeon_release_ranks，自动从 Manifest 读取，不硬编码）。
_RELEASE_ORDER: tuple[str, ...] = (
    # 突袭（新 → 旧）
    "永恒沙漠（史诗）",
    "永恒沙漠",
    "救赎的边缘",
    "克洛塔的末日",
    "梦魇根源",
    "国王的陨落",
    "门徒誓约",
    "玻璃拱顶",
    "深岩墓室",
    "救赎花园",
    "最后一愿",
    "忧愁王冠",
    "往日之苦",
    "利维坦，星之塔",
    "世界吞噬者，利维坦",
    "利维坦",
)

# ---------------------------------------------------------------------------
# 利维坦系显示名（2026-10-15 第十四次修订，用户规格）
# ---------------------------------------------------------------------------
# 用户规格：突袭模块里「利维坦，星之塔」与「世界吞噬者，利维坦」两个副本，
# **去掉名字里的「利维坦」**（前者是前缀、后者是后缀）；「利维坦」本体名字不动。
# 另外这三个副本（利维坦族，2017 年首发）在游戏里难度就叫 **普通 / 巅峰
# （Prestige）**，不是后来通用的「标准 / 大师」⇒ 它们的难度后缀单独换名。
#
# ⚠️ **只改显示名**（`row["name"]` → 卡片），**绝不动** `base_name` 与 `canon`：
#   · `base_name` 是 `sherpa_closure_rules.json` 的键、也是族级指标匹配的族名
#     （「星之塔完成数」靠包含匹配落到「利维坦，星之塔」）—— 改它会让难度闭合
#     与导师列静默失效；
#   · `canon`（标准/大师）是难度闭合、缓存键（core/cache_versions.py）的键。
#   所以映射只发生在 build_catalog 生成 `row["name"]` 的最后一步。
_BASE_NAME_DISPLAY: dict[str, str] = {
    "利维坦，星之塔": "星之塔",
    "世界吞噬者，利维坦": "世界吞噬者",
}
# 利维坦族（含本体）：难度显示为「普通 / 巅峰」
_LEVIATHAN_FAMILY = frozenset({"利维坦，星之塔", "世界吞噬者，利维坦", "利维坦"})
_DIFFICULTY_DISPLAY_LEVIATHAN: dict[str, str] = {"标准": "普通", "大师": "巅峰"}


def display_name_of(base_name: str, canon: str) -> tuple[str, str]:
    """(base_name, canon) → (显示副本名, 显示难度名)（第十四次修订）。

    利维坦族：副本名去掉「利维坦」，难度显示成「普通 / 巅峰」（游戏内原名）。
    其余副本原样返回（仍是「标准 / 大师」）。调用方自行决定是否拼后缀。
    """
    shown_base = _BASE_NAME_DISPLAY.get(base_name, base_name)
    if base_name in _LEVIATHAN_FAMILY:
        shown_canon = _DIFFICULTY_DISPLAY_LEVIATHAN.get(canon, canon)
    else:
        shown_canon = canon
    return shown_base, shown_canon


# Bungie 的通用占位图：拿它当封面只会显示一片灰，不如直接走渐变兜底
_PLACEHOLDER_MARK = "placeholder.jpg"

# ---------------------------------------------------------------------------
# 众神殿（Pantheon）：3 个入口**合并成一行**，行名就叫「众神殿」
# ---------------------------------------------------------------------------
# Manifest 里 2026 新版是 3 条「众神殿：BOSS名: 自定义」定义（光等 0、direct=None，
# 后缀「自定义」走标准行合并后 base_name 正好是下面这三个）；2024 旧版的
# 「众神殿：崇高欧里克斯/不屈胡克/至高阿特拉克斯/极致奈扎雷克」及各类特色轮换
# 均按用户规格隐藏 —— 名字以「众神殿」开头但不在此白名单的定义整条跳过。
#
# ⚠️ 2026-10-13 五次修订（用户规格）：
#   用户原话「把 3 跟众神殿合成一个，名称就是众神殿 不带后缀」。
#   合并后 base_name = `_PANTHEON_BASE`、canon = 标准（三者的后缀都是「自定义」，
#   已按 `_VARIANT_MERGE_SUFFIXES` 并入标准行）⇒ 目录里只有一行，行名按
#   「单难度副本不加后缀」的规则正好就是「众神殿」。
#   ✅ 顺带解决一个老问题：Bungie 的众神殿导师指标叫**「众神殿遭遇战导师」**
#      （hash 3043654438，career trait 4263853822）。指标名是「众神殿遭遇战」，
#      而 3 个入口的长名一个都对不上它 ⇒ 此前官方值一直是「—」；
#      合并成「众神殿」后走 `_match_activity_base` 的双向包含规则
#      （「众神殿」⊂「众神殿遭遇战」）即命中。实测目标账号该指标 = 28。
#   ⚠️ 完成数指标同理：「众神殿遭遇战完成数」（hash 628803538）也只在合并后才挂得上。
_PANTHEON_BASE = "众神殿"
_PANTHEON_ENTRIES: tuple[str, ...] = (
    "众神殿：革命暴动首领",
    "众神殿：超越摩格斯",
    "众神殿：辉煌卡鲁斯",
)

# 异端深渊：P4 起**不再**并成单行。
#
# ⚠️ 2026-10-13 P4：旧实现（`_SINGLE_ROW_BASE = "异端深渊"`）把该副本的
#    标准/普通/传说/大师/专家**全部 hash 并进一行**（canon 取「标准」），
#    结果那一行的 W 含大师通关、而族级指标口径不同 ⇒ 恒定 W > C，
#    闭合被判 `defs_mismatch`（实测 gt=3）。
#    按用户规格「副本只有 2 个难度」拆开后：标准行（标准+普通+传说）+ 大师行，
#    与其它副本口径一致。该特例已删除。
#
# 「等级58」「等级55」这类 Bungie 内部活动定义（任务/教程伪装成难度变体），
# 出现在最后一愿下面混淆视听 —— 按后缀「等级+数字」整条排除
_LEVEL_SUFFIX_RE = re.compile(r"等级\s*\d+")

# ---------------------------------------------------------------------------
# 担任导师（Sherpa）+ 时间试炼指标 —— 均来自 GetProfile 组件 1100
# ---------------------------------------------------------------------------
# 数据链路（2026-09-22 定稿，不再手工维护 hash 表）：
#   1. GetProfile components=1100 → metrics["<hash>"].objectiveProgress.progress
#   2. 回本地 Manifest 查 DestinyMetricDefinition（list_metric_definitions）
#   3. 两类指标共用一次请求：
#      - 导师：名字含「导师」，如「永恒沙漠导师」
#      - 时间试炼：名字以「时间试炼」/「限时试炼」结尾，如「梦魇根源时间试炼」、
#        「门徒誓约限时试炼」；progress 单位是毫秒
#      - 同一副本有 career/season/week 三条，只取 career（traitHashes 含
#        4263853822）；2356777566=每周 / 2230116619=赛季 忽略
#   4. 指标名剥「导师」/「时间试炼」/「限时试炼」后缀 = 活动名 → _match_activity_base
#      - 含「史诗」→ 只挂含「史诗」的行（永恒沙漠（史诗）独立指标）
#      - 精确同名优先；双向包含；最后按字段子序列匹配且要求唯一命中
#        （「众神铁拳殿时间试炼」↔「众神殿」：众、神、殿 按序出现但不连续）
#      - 「"深岩墓室"」带中文引号 → 清洗正则剥掉；匹配不到（灯塔/连胜/前兆等）忽略
#   5. 新活动上线时 Manifest 一更新就自动带出新指标，零维护
_SHERPA_NAME_KEYWORD = "导师"
_TRIAL_SUFFIXES = ("时间试炼", "限时试炼")  # 剥后缀时长者优先（没有互相为前缀的关系）
_SHERPA_TRAIT_CAREER = 4263853822
# 指标名清洗：中文引号 / 直引号 / 空白（「"深岩墓室"导师」这类）
_SHERPA_NAME_STRIP_RE = re.compile(r"[“”\"'\s]+")


def _match_activity_base(clean: str, base_names: set[str]) -> list[str]:
    """指标清洗名 → 命中的活动 base_name 列表（0 或 1 个）。

    匹配优先级（每条规则都是上一条失配后的兜底）：
      1. 精确同名 —— 「利维坦」指标必须落「利维坦」行，不能被「利维坦，星之塔」抢走
      2. 双向包含 —— base ⊂ 指标名（「众神殿」⊂「众神殿遭遇战」）或反向
        （「星之塔」⊂「利维坦，星之塔」）；多命中取最长 base
      3. 字段子序列且唯一命中 —— 「众神铁拳殿」↔「众神殿」
    """
    if "史诗" in clean:
        return [b for b in base_names if "史诗" in b]
    exact = [b for b in base_names if b == clean]
    if exact:
        return exact
    contains = [b for b in base_names if b in clean or clean in b]
    if len(contains) == 1:
        return contains
    if len(contains) > 1:
        return [max(contains, key=len)]
    subseq = [
        b for b in base_names
        if (idx := 0) == 0
        and all((idx := clean.find(ch, idx) + 1) > 0 for ch in b)
    ]
    return subseq if len(subseq) == 1 else []


def _iter_career_metrics(
    metrics: dict[str, Any], metric_defs: list[dict[str, Any]]
):
    """遍历 Metrics，产出 (清洗后的活动名, progress 原值, 是否时间试炼)。

    只保留 traitHashes 含 career（4263853822）的指标；weekly/season 忽略。
    """
    defs_by_hash = {d["hash"]: d for d in metric_defs}
    for key, entry in (metrics or {}).items():
        definition = defs_by_hash.get(to_unsigned_hash(key))
        if definition is None:
            continue
        name = definition.get("name") or ""
        is_trial = name.endswith(_TRIAL_SUFFIXES)
        if _SHERPA_NAME_KEYWORD not in name and not is_trial:
            continue
        if _SHERPA_TRAIT_CAREER not in (definition.get("trait_hashes") or []):
            continue
        progress = (entry.get("objectiveProgress") or {}).get("progress")
        clean = _SHERPA_NAME_STRIP_RE.sub("", name)
        if clean.endswith(_SHERPA_NAME_KEYWORD):
            clean = clean[: -len(_SHERPA_NAME_KEYWORD)]
        elif clean.endswith(_TRIAL_SUFFIXES[0]):
            clean = clean[: -len(_TRIAL_SUFFIXES[0])]
        elif clean.endswith(_TRIAL_SUFFIXES[1]):
            clean = clean[: -len(_TRIAL_SUFFIXES[1])]
        yield clean, progress, is_trial


def extract_sherpa_by_raid(
    metrics: dict[str, Any],
    metric_defs: list[dict[str, Any]],
    base_names: set[str],
) -> dict[str, int]:
    """把 Metrics 原始数据解析成 {突袭 base_name: 职业生涯导师次数}。

    ⚠️ 这个字典是**副本族级**的：按 base_name 索引，Bungie 的 career 导师指标
       每副本仅一条、指标名不带难度 ⇒ 同副本的标准/大师必然拿到同一个数。
       穷尽核查确认 Bungie 侧不存在分难度数据，改用活动历史推算也不可靠
       （详见 extract_sherpa_by_row 的核查记录）。

    ✅ 用途（2026-10-13 三次修订 · 用户定稿）：**族级总数** —— 用户明确该值
       就是该副本两个难度之和，卡片以它为总量、按自算下界比例拆到两难度，
       见 `core.sherpa.build_display_counts`。
       ⚠️ 因此**不要**把它直接塞进某个难度行（那会让同族两行显示同一个数，
       线上事故「没有难度区分」就是它）——**必须先拆**。
       它同时仍用于 `sherpa.scan()` 里的官方/自算对账日志。

    Args:
        metrics: bungie_api.get_metrics() 的返回（hash(str) → 指标数据）。
        metric_defs: manifest_db.list_metric_definitions() 的返回。
        base_names: 突袭目录的 base_name 全集（聚合行按 base 共享同一导师数）。
    """
    result: dict[str, int] = {}
    for clean, progress, is_trial in _iter_career_metrics(metrics, metric_defs):
        if is_trial or _SHERPA_NAME_KEYWORD in clean or not clean:
            continue  # 时间试炼不是导师指标；别名清洗失败也跳过
        try:
            count = int(progress or 0)
        except (TypeError, ValueError):
            continue
        targets = _match_activity_base(clean, base_names)
        for base in targets:
            # 同一 base 出现多个 career 指标不该发生，防御性取大值
            result[base] = max(result.get(base, 0), count)
    return result


# 「XX完成数」指标里混着的变体名，不是纯完成数（无瑕/指导/巅峰/发布活动期间等）
_CLEAR_METRIC_NOISE_RE = re.compile(r"无瑕|单人|指导|巅峰|发布活动")

# 生涯「完成数」指标的后缀并不统一（2026-10-13 实测 Manifest 全部 402 条指标）：
#   完成数   66 条  —— 「深岩墓室完成数」「守望者尖塔完成数」…
#   完成次数  2 条  —— 「玻璃拱顶完成次数」「门徒誓约完成次数」（旧活动用词）
#   完成      3 条  —— 「“深渊机灵”完成」「深渊机灵无瑕完成」「深渊机灵单人无瑕完成」
# 旧实现只认「完成数」⇒ 玻璃拱顶 / 门徒誓约 / 深渊机灵的生涯完成数**一直被漏读**，
# 在导师核验里表现为「该副本族没有生涯指标 ⇒ 无法闭合」，白白丢掉可判定的样本。
# 按长度降序匹配（先长后短），避免「完成数」抢走「完成次数」。
_CLEAR_METRIC_SUFFIXES: tuple[str, ...] = ("完成次数", "完成数", "完成")

# 极少数指标名不是「<活动名>+后缀」，而是整句描述，后缀规则套不上。
# 按**指标 hash → base_name** 精确登记（显式、可审计、零误配风险）：
#   1220559535 「完成“平衡”地牢的场数」= 平衡（地牢）的生涯完成数
# （同名的「在发布活动期间完成“平衡”地牢的场数。」被 _CLEAR_METRIC_NOISE_RE 排除。）
_CLEAR_METRIC_ALIASES: dict[int, str] = {
    1220559535: "平衡",
}


def _clear_metric_base(
    name: str, metric_hash: int, base_names: set[str]
) -> list[str]:
    """指标名 → 命中的活动 base_name 列表（0 或 1 个）。"""
    alias = _CLEAR_METRIC_ALIASES.get(metric_hash)
    if alias:
        return [alias] if alias in base_names else []
    clean = ""
    for suffix in _CLEAR_METRIC_SUFFIXES:
        if name.endswith(suffix):
            clean = name[: -len(suffix)]
            break
    clean = _SHERPA_NAME_STRIP_RE.sub("", clean.strip())
    if not clean:
        return []
    return _match_activity_base(clean, base_names)


# ---------------------------------------------------------------------------
# 按难度限定的完成数指标（第三阶段 P2）
# ---------------------------------------------------------------------------
# Bungie 只对**极少数**副本提供了难度专项的完成数指标（2026-10-13 实测全部 402 条
# 指标里只有 6 条名字带难度词）：巅峰世界吞噬者完成数 / 巅峰利维坦完成数 /
# 巅峰星之塔完成数 / 暗屋之声大师完成数 / 传说星芒校准完成数 /
# 永恒沙漠史诗突袭完成数（「史诗」是活动名的一部分，不是难度）。
#
# ⚠️ P4 起这些指标名里的难度词会走 ``_SUFFIX_CANON`` 规范化：
#    「巅峰世界吞噬者完成数」→ (世界吞噬者，利维坦 | 大师)，
#    与槽位 canon（巅峰 → 大师）对齐。
#
# ⚠️ 这与族级「XX完成数」**口径不同**。实测「世界吞噬者，利维坦」的 5 个 W>C 样例，
#    **每一个的「标准」W 都恰好等于族级 C**（6=6 / 4=4 / 6=6 / 1=1 / 4=4），
#    多出来的全是巅峰 ⇒ 族级指标只覆盖标准难度。
#    把多难度 W 相加去对族级 C，必然得出 W > C 的假结论。
#    所以必须把难度专项指标单独解析出来，让闭合比较**按同一口径**进行。
_DIFFICULTY_METRIC_PREFIXES: tuple[str, ...] = ("巅峰", "大师", "专家", "传说")


def extract_difficulty_clear_counts(
    metrics: dict[str, Any],
    metric_defs: list[dict[str, Any]],
    base_names: set[str],
) -> dict[tuple[str, str], int]:
    """解析「按难度限定」的生涯完成数 → ``{(base_name, 规范难度): 完成数}``。

    只认「<难度词><活动名><完成后缀>」这一种形态；匹配不到**唯一**活动名的一律丢弃
    （宁可少一条，也不猜）。「史诗」等属于活动名的词不在难度词表内，不会误配。

    ⚠️ P4：指标名里的难度词也走 ``_SUFFIX_CANON`` 规范化 —— 否则
    「巅峰世界吞噬者完成数」会解析成 ``(族, "巅峰")``，而槽位 canon 已是「大师」，
    两边键对不上 ⇒ 难度闭合静默失效。
    """
    defs_by_hash = {d["hash"]: d for d in metric_defs}
    out: dict[tuple[str, str], int] = {}
    for key, entry in (metrics or {}).items():
        definition = defs_by_hash.get(to_unsigned_hash(key))
        if definition is None:
            continue
        name = definition.get("name") or ""
        head = next((p for p in _DIFFICULTY_METRIC_PREFIXES if name.startswith(p)), None)
        if head is None:
            continue
        canon = _SUFFIX_CANON.get(head, (head, _SUFFIX_ORDER_OTHER))[0]
        if canon not in KNOWN_DIFFICULTIES:
            continue  # 「专家XX完成数」这类非 2 档难度词：没有对应槽位，直接丢
        rest = ""
        for suffix in _CLEAR_METRIC_SUFFIXES:
            if name.endswith(suffix):
                rest = name[: -len(suffix)]
                break
        if not rest:
            continue
        clean = _SHERPA_NAME_STRIP_RE.sub("", rest[len(head):].strip())
        if not clean:
            continue
        targets = _match_activity_base(clean, base_names)
        if len(targets) != 1:
            continue
        try:
            value = int((entry.get("objectiveProgress") or {}).get("progress"))
        except (TypeError, ValueError):
            continue
        slot = (targets[0], canon)
        # 同一 (族, 规范难度) 出现多条指标时取大值（防御性；实测无此情况）
        out[slot] = max(out.get(slot, 0), value)
    return out


def extract_clear_counts(
    metrics: dict[str, Any],
    metric_defs: list[dict[str, Any]],
    base_names: set[str],
) -> dict[str, int]:
    """把 Metrics 里的生涯「完成数」career 指标解析成 {活动 base_name: 生涯完成数}。

    为什么用它兜底（2026-09-22）：活动历史只有现存角色的记录 —— **已删除角色**
    的通关 Bungie 不提供，卡片会显示 0；而 Metrics 是账号级生涯总数，删角色不丢。
    与历史实测一致（<示例玩家>：深岩墓室指标 82 = 历史统计 82）。

    后缀口径见 ``_CLEAR_METRIC_SUFFIXES``：同时接受「完成数 / 完成次数 / 完成」
    三种写法（Bungie 不同年代的活动用词不统一，2026-10-13 实测）；
    无瑕/单人/指导/巅峰/发布活动期间这些变体**不是**纯完成数，全部排除；
    极少数整句命名的指标走 ``_CLEAR_METRIC_ALIASES`` 精确登记。
    """
    defs_by_hash = {d["hash"]: d for d in metric_defs}
    result: dict[str, int] = {}
    for key, entry in (metrics or {}).items():
        definition = defs_by_hash.get(to_unsigned_hash(key))
        if definition is None:
            continue
        name = definition.get("name") or ""
        metric_hash = to_unsigned_hash(key)
        if _CLEAR_METRIC_NOISE_RE.search(name):
            continue
        if metric_hash not in _CLEAR_METRIC_ALIASES and not any(
            name.endswith(suffix) for suffix in _CLEAR_METRIC_SUFFIXES
        ):
            continue
        progress = (entry.get("objectiveProgress") or {}).get("progress")
        try:
            count = int(progress or 0)
        except (TypeError, ValueError):
            continue
        if count <= 0:
            continue
        targets = _clear_metric_base(name, metric_hash, base_names)
        for base in targets:
            result[base] = max(result.get(base, 0), count)
    return result
def extract_time_trials(
    metrics: dict[str, Any],
    metric_defs: list[dict[str, Any]],
    base_names: set[str],
) -> dict[str, int]:
    """把 Metrics 里的「时间试炼」指标解析成 {活动 base_name: 最快秒数}。

    progress 单位是毫秒，除以 1000 取整为秒。取不到的不进表（显示「—」），
    绝不从活动历史自己算 —— 官方计时口径与逐局时长不一致。
    """
    result: dict[str, int] = {}
    for clean, progress, is_trial in _iter_career_metrics(metrics, metric_defs):
        if not is_trial or not clean:
            continue  # 导师指标不是时间试炼
        try:
            seconds = int(float(progress or 0) / 1000)
        except (TypeError, ValueError):
            continue
        if seconds <= 0:
            continue
        targets = _match_activity_base(clean, base_names)
        for base in targets:
            # 同一 base 多个 career 试炼指标不该发生，防御性取最小值
            result[base] = min(result.get(base, seconds), seconds)
    return result

_SPLIT_RE = re.compile(r"[:：]")


def _split_difficulty(name: str) -> tuple[str, str | None]:
    """拆出 (base_name, 原始后缀)。无后缀返回 None。"""
    parts = _SPLIT_RE.split(name.strip())
    if len(parts) >= 2 and parts[-1].strip():
        return "：".join(parts[:-1]), parts[-1].strip()
    return name.strip(), None


def _canon_of(suffix: str | None) -> tuple[str, int]:
    """原始后缀 → (规范难度名, 排序序号)。规则见 _SUFFIX_CANON 注释。"""
    if suffix is None:
        return ("标准", 0)
    hit = _SUFFIX_CANON.get(suffix)
    if hit:
        return hit
    return (suffix, _SUFFIX_ORDER_OTHER)


def _unsigned(value: Any) -> int | None:
    """activityHash 兼容 signed/unsigned 两种存储形态。"""
    if value is None:
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number & 0xFFFFFFFF


# 目录行允许出现的规范难度名（与 core.activity_evidence.KNOWN_DIFFICULTIES 一致）。
# 不在此列 ⇒ 既不是难度、也不显示（P4：副本只有 标准 / 大师 两档）。
KNOWN_DIFFICULTIES: tuple[str, ...] = ("标准", "大师")


async def audit_difficulty_mapping(kind: str) -> list[dict[str, Any]]:
    """副本族 / 难度映射检查表（第三阶段 P1-B，只读 Manifest + 目录构建结果）。

    输出每条含：
        base_name / canon / hashes / definition_names / difficulty_certain / evidence

    用途：把「某一行到底由哪些 Manifest 定义聚合而来」摊开，供人工核对，
    并由 ``_verify_sherpa3.py`` 做自动化断言（禁止仅按中文名相似度归并）。
    """
    rows = await build_catalog(kind)
    definitions = await manifest_db.list_activity_definitions()
    name_by_hash: dict[int, str] = {}
    for d in definitions:
        h = _unsigned(d.get("hash"))
        if h is not None:
            name_by_hash[h] = (d.get("displayProperties") or {}).get("name") or ""
    out: list[dict[str, Any]] = []
    for row in rows:
        hashes = sorted(int(h) & 0xFFFFFFFF for h in (row.get("hashes") or ()))
        names = sorted({name_by_hash[h] for h in hashes if h in name_by_hash})
        mode_level = [h for h in hashes if h not in name_by_hash]
        out.append({
            "base_name": row["base_name"],
            "canon": row["canon"],
            "hashes": [f"{h:08x}" for h in hashes],
            "definition_names": names,
            "mode_level_hashes": [f"{h:08x}" for h in mode_level],
            "difficulty_certain": row["canon"] in KNOWN_DIFFICULTIES,
            "evidence": (
                "Manifest DestinyActivityDefinition 逐定义归属"
                "（activityTypeHash / activityModeTypes / directActivityModeType），"
                "按 (base_name, 规范难度) 聚合；难度后缀来自 _split_difficulty + _canon_of"
            ),
        })
    return out


def _format_duration(seconds: float) -> str:
    seconds = int(seconds)
    if seconds <= 0:
        return "—"
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    return f"{minutes}m {secs:02d}s"


# ---------------------------------------------------------------------------
# 一、目录构建（纯 Manifest，离线可跑）
# ---------------------------------------------------------------------------
async def build_catalog(kind: str) -> list[dict[str, Any]]:
    """从 Manifest 扫出该模式全部活动，聚合成行（不含玩家数据）。

    行结构（与模板契约一致，示例见 core/card_samples.py）：
        {hashes: set[int], name, base_name, difficulty, order, cover_path, ...}
    """
    mode = _MODE_OF_KIND[kind]
    definitions = await manifest_db.list_activity_definitions()
    # Bungie 数据怪癖：「克洛塔的末日: 普通/传说」的 directActivityModeType 竟是 82
    # （地牢码），但它明明是突袭。排除规则必须**非对称**：只排除「在另一模式有归属、
    # 在本模式没有任何归属」的副本名 —— 克洛塔两种归属都有，以突袭为准，不能两头都赶走。
    other = (
        bungie_api.MODE_DUNGEON if mode == bungie_api.MODE_RAID else bungie_api.MODE_RAID
    )

    def _base_of(d: dict[str, Any]) -> str:
        return _split_difficulty((d.get("displayProperties") or {}).get("name") or "")[0]

    other_owned = {_base_of(d) for d in definitions if d.get("directActivityModeType") == other}
    self_owned = {_base_of(d) for d in definitions if d.get("directActivityModeType") == mode}
    # 归属冲突以突袭为准：有 direct=4 定义的副本永远是突袭，
    # 地牢目录整体让路；突袭目录只排除「纯地牢归属」的副本名。
    if mode == bungie_api.MODE_RAID:
        conflicting = other_owned - self_owned
    else:
        conflicting = other_owned
    rows: dict[tuple[str, str], dict[str, Any]] = {}
    contest_hashes: dict[str, set[int]] = {}  # base_name → 竞赛/挑战变体 hash 集合
    # base_name → 「更高难度」同义变体 hash 集合（含 竞赛/挑战/专家，见
    # _MASTER_VARIANT_SUFFIXES 注释）。只供 sherpa_verify 的 prior 扫描使用。
    master_variants: dict[str, set[int]] = {}
    for definition in definitions:
        # 垃圾定义过滤（2026-09-22 二次勘误）：
        #   - isPlaylist == True → 播放列表聚合入口，不是具体副本
        #   - redacted 已在 manifest_db 扫描层排除
        #   - 「等级58」「等级55」这类 Bungie 内部活动（任务/教程伪装成难度变体）
        # ⚠️ **不能**按 activityLightLevel==0 过滤：救赎的边缘：标准、玻璃拱顶：大师、
        #   深渊机灵/二象性/守望者尖塔：大师、分离教义/晚星之主 全变体都是 light=0，
        #   而这些定义的 hash 正是活动历史里用的 —— 滤掉它们 = 丢通关数据（实锤）。
        name_raw = (definition.get("displayProperties") or {}).get("name") or ""
        if definition.get("isPlaylist") or _LEVEL_SUFFIX_RE.search(name_raw):
            continue
        # 归属判定：模式码 **或** activityTypeHash 任一命中。
        # 只看模式码会漏掉 modes=None 的新活动（永恒沙漠/分离教义/晚星之主等）。
        type_hash = definition.get("activityTypeHash")
        modes = definition.get("activityModeTypes") or []
        if mode not in modes and type_hash != _TYPE_HASH_OF_KIND[kind]:
            continue
        # directActivityModeType 才是活动在游戏目录里的真实归属：
        # 「克洛塔的末日: 普通」这类突袭定义的 modes 数组里也含 82（地牢码），
        # 只看 activityModeTypes 会把突袭混进地牢目录（反之亦然）。
        direct = definition.get("directActivityModeType")
        # direct 与本模式不符时才排除 —— 但 activityTypeHash 明确归属本模式时
        # 信任 type：克洛塔的末日: 普通 (direct=82 却是突袭) 这类怪癖定义的 hash
        # 正是历史记录里用的，逐定义排除会丢通关数据（实测丢了 10 场）。
        # 跨模式污染仍由下方「副本名归属冲突」的非对称规则兜底。
        if (
            direct is not None
            and direct != mode
            and type_hash != _TYPE_HASH_OF_KIND[kind]
        ):
            continue
        name = (definition.get("displayProperties") or {}).get("name") or ""
        if not name:
            continue
        base_name, suffix = _split_difficulty(name)
        # 该副本名在另一模式目录里有归属 → 排除（见上方 conflicting 注释）
        if base_name in conflicting:
            continue
        # 众神殿的「特色重置/特色安可」周变体：整体排除
        if base_name.startswith(_EXCLUDED_BASE_PREFIXES):
            continue
        # 非难度的玩法变体（见 _VARIANT_MERGE_SUFFIXES 的长注释）：
        # 仅「自定义」（众神殿模式词）并入标准行；其余非难度后缀走下方统一排除。
        if suffix is not None and any(w in suffix for w in _VARIANT_MERGE_SUFFIXES):
            suffix = None
        # 众神殿：只保留 3 个入口（白名单见 _PANTHEON_ENTRIES 注释），
        # 旧版 BOSS 轮次 / 特色变体一律隐藏
        if base_name.startswith("众神殿") and base_name not in _PANTHEON_ENTRIES:
            continue
        # 众神殿 3 入口**合并成一行**（2026-10-13 五次修订 · 用户规格）。
        # ⚠️ 必须放在白名单检查**之后**：白名单用的是原始长名。
        if base_name in _PANTHEON_ENTRIES:
            base_name = _PANTHEON_BASE
        # 竞赛/挑战是 DayOne 类限时事件，不作为独立行；
        # hash 留给该副本的 Contest 标签判定（见 _CONTEST 后处理）。
        if suffix is not None and any(word in suffix for word in _EXCLUDED_SUFFIXES):
            unsigned = _unsigned(definition.get("hash"))
            direct_hash = _unsigned(definition.get("directActivityModeHash"))
            if direct_hash is not None and direct_hash == _unsigned(type_hash):
                direct_hash = None  # 模式级 hash，见下方 ★ 注释
            contest_hashes.setdefault(base_name, set()).update(
                h for h in (unsigned, direct_hash) if h is not None
            )
            # 竞赛/挑战也是「更高难度」同义变体 ⇒ 一并收进 prior 扫描集合
            master_variants.setdefault(base_name, set()).update(
                h for h in (unsigned, direct_hash) if h is not None
            )
            continue
        canon, order = _canon_of(suffix)
        # ⚠️ 2026-10-13 P4 统一排除规则（用户规格）：副本只有 2 个难度档
        #    （标准/传说 → 标准；大师/巅峰 → 大师）。规范难度落在这两个之外的
        #    后缀 —— 专家 / 探索者 / 探索者（匹配）/ 永恒 / 最后通牒 / 等级NN /
        #    首领名 / 众神殿 等 —— **既不是难度也不显示**，整条跳过。
        #    这样它们的 hash 不会进任何行、不会污染族级 W；卡片上也不再占行。
        #    （实测这些后缀共 515 场，分布在 3 个地牢 + 国王的陨落；排除后
        #      闭合口径与族级生涯指标一致，见 _VARIANT_MERGE_SUFFIXES 注释。）
        if canon not in KNOWN_DIFFICULTIES:
            # ⚠️ 整条跳过 —— 但**「更高难度」同义变体**（专家 等）的 hash 必须留下：
            # 它们虽然不占行、不进 W，却是真实的高难度通关记录；导师判定要靠它们
            # 找「更早的同难度通关」（漏看 ⇒ 把老手判成新人）。见上方
            # _MASTER_VARIANT_SUFFIXES 的长注释。
            if suffix is not None and any(w in suffix for w in _MASTER_VARIANT_SUFFIXES):
                mv_unsigned = _unsigned(definition.get("hash"))
                mv_direct = _unsigned(definition.get("directActivityModeHash"))
                if mv_direct is not None and mv_direct == _unsigned(type_hash):
                    mv_direct = None  # 模式级 hash，见下方 ★ 注释
                master_variants.setdefault(base_name, set()).update(
                    h for h in (mv_unsigned, mv_direct) if h is not None
                )
            continue
        cover_path = definition.get("pgcrImage") or ""
        if cover_path.endswith(_PLACEHOLDER_MARK):
            cover_path = ""  # 占位图没有展示价值，直接走渐变兜底
        light = definition.get("activityLightLevel") or 0

        # 聚合 key 只用 (base_name, 规范难度)：同一副本同一难度必是一行。
        # cover_path 不进 key —— 同组内有的定义带 placeholder 图、有的没图，
        # 按图分会把「门徒誓约：普通」裂成两行；组内封面取第一个非空的。
        key = (base_name, canon)
        row = rows.get(key)
        unsigned = _unsigned(definition.get("hash"))
        direct_hash = _unsigned(definition.get("directActivityModeHash"))
        # ★ directActivityModeHash == activityTypeHash 时是「模式级」hash
        #   （地牢=608898761），不是本活动专属 —— 并进行 hash 会污染整行统计
        #   （2026-09-22 实测：每个异端深渊行都被塞进 608898761）。
        if direct_hash is not None and direct_hash == _unsigned(type_hash):
            direct_hash = None
        if row is None:
            rows[key] = {
                "hashes": {h for h in (unsigned, direct_hash) if h is not None},
                "base_name": base_name,
                "canon": canon,
                "order": order,
                "cover_path": cover_path,
                # 该行**全部**封面（按 Manifest 出现顺序去重）。
                # 普通副本只有一张；合并后的「众神殿」有 3 张（三个入口各一张 BOSS 图），
                # 卡片按用户规格把它们并排显示成一条（见 raid_card.html 的 .raid-thumb-strip）。
                "cover_paths": [cover_path] if cover_path else [],
                "light": light,
                "index": definition.get("index") or 0,
            }
        else:
            # 同名同难度的内部变体：hash 并入，光等取最大值，封面取第一个非空的
            row["hashes"].update(h for h in (unsigned, direct_hash) if h is not None)
            row["light"] = max(row["light"], light)
            row["index"] = max(row["index"], definition.get("index") or 0)
            if not row["cover_path"] and cover_path:
                row["cover_path"] = cover_path
            if cover_path and cover_path not in row["cover_paths"]:
                row["cover_paths"].append(cover_path)

    # 行名生成：单难度副本直接用 base_name（不加后缀）；
    # 多难度副本用「base_name：规范难度」。竞赛/挑战 hash 附到对应副本的行上。
    variant_counts: dict[str, int] = {}
    for base_name, _canon in rows:
        variant_counts[base_name] = variant_counts.get(base_name, 0) + 1
    for (base_name, canon), row in rows.items():
        # 显示名（2026-10-15 第十四次修订）：利维坦系去掉「利维坦」+ 难度显示
        # 「普通 / 巅峰」。⚠️ 只改这一处**显示**；base_name / canon 本身（族级
        # 指标匹配、难度闭合、缓存键）一律不动，见 display_name_of 的注释。
        shown_base, shown_canon = display_name_of(base_name, canon)
        multi = variant_counts[base_name] > 1
        row["name"] = f"{shown_base}：{shown_canon}" if multi else shown_base
        # 卡片用的**拆分字段**（2026-10-15 第十五次修订，用户报障驱动）：
        # 「克洛塔的末日：标准」整串塞进 .raid-name 后会被 CSS ellipsis 截成
        # 「克洛塔的末日：…」，**难度直接看不见**。⇒ 模板改成「副本名 + 独立
        # 难度徽章」两段渲染（徽章 flex:0 0 auto，永不被截）。
        # 单难度行 difficulty 为空串（不显示徽章）。
        row["name_base"] = shown_base
        row["difficulty"] = shown_canon if multi else ""
        row["difficulty_tier"] = canon  # 内部口径 标准/大师，仅供模板配色
        row["contest_hashes"] = contest_hashes.get(base_name, set())
        # 「更高难度」同义变体 hash（竞赛/挑战/专家）。供 sherpa_verify 的
        # prior 扫描使用；**不**进行内 hashes、不参与任何 W 统计。
        row["master_variant_hashes"] = master_variants.get(base_name, set())

    result = list(rows.values())
    release_ranks: dict[str, int] = {}
    if kind == "dungeon":
        try:
            release_ranks = await _dungeon_release_ranks()
        except Exception as exc:  # Manifest 未就绪/表结构变化 → 光等兜底
            logger.warning(f"[activity_catalog] 地牢图鉴发布序获取失败，退回光等兜底：{exc}")
    # 未收录进图鉴节点的地牢用光等降序兜底区分新旧（光等只在这里用，不参与正排）
    light_by_base: dict[str, int] = {}
    if kind == "dungeon":
        for d in definitions:
            base = _base_of(d)
            if base:
                light_by_base[base] = max(light_by_base.get(base, 0), d.get("activityLightLevel") or 0)
    _sort_rows(result, kind, release_ranks, light_by_base)
    logger.info(
        f"[activity_catalog] {kind} 目录构建完成 | 定义数={len(definitions)} → 行数={len(result)}"
    )
    return result


async def _dungeon_release_ranks() -> dict[str, int]:
    """地牢发布序（旧 → 新，rank 越小越旧），来源：图鉴「地牢」展示节点。

    Manifest 的 DestinyActivityDefinition 没有任何可用日期字段（releaseTime
    全 0、无 releaseDate；光等在光能重置后失真），但「图鉴 → 地牢」展示节点
    （DestinyPresentationNodeDefinition，displayProperties.name == "地牢"）的
    子节点是 Bungie 官方按发布先后排好的地牢列表（2026-09-22 实测与真实
    发布日期完全吻合，且新地牢上线会自动追加）。
    返回 {base_name: rank}；未收录进节点的地牢不在返回值里，由 _sort_rows
    用光等降序兜底排最后。
    """
    nodes = await manifest_db.list_presentation_nodes()
    # 全部节点的 hash → 名字索引（子节点里只存 hash，要反查名字）
    name_by_hash: dict[int, str] = {}
    for n in nodes:
        nm = ((n.get("displayProperties") or {}).get("name") or "").strip()
        h = n.get("hash")
        if h is not None and nm:
            name_by_hash[_unsigned(h)] = nm
    # 名为「地牢」的节点可能有多条，取子节点最多且子节点都有名字的那条
    best: list[str] = []
    for n in nodes:
        if ((n.get("displayProperties") or {}).get("name") or "").strip() != "地牢":
            continue
        children = (n.get("children") or {}).get("presentationNodes") or []
        names = [
            name_by_hash.get(_unsigned(c.get("presentationNodeHash")), "")
            for c in children
            if c.get("presentationNodeHash") is not None
        ]
        names = [x for x in names if x]
        if len(names) > len(best):
            best = names
    if len(best) < 3:  # 正常应有 9+ 个地牢子节点，太少说明结构变了
        raise ValueError(f"图鉴「地牢」节点子节点异常（仅 {len(best)} 项），拒绝采用")
    logger.info(f"[activity_catalog] 图鉴「地牢」发布序（旧→新）：{' → '.join(best)}")
    return {name: i for i, name in enumerate(best)}


def _sort_rows(
    rows: list[dict[str, Any]],
    kind: str = "raid",
    release_ranks: dict[str, int] | None = None,
    light_by_base: dict[str, int] | None = None,
) -> None:
    """组间按发布顺序（新 → 旧），组内按难度序号（标准 → 大师）。

    突袭：众神殿**合并行**固定置顶（2026-10-13 五次修订：3 个入口已并成一行
    「众神殿」），其余按 _RELEASE_ORDER。
    地牢：按图鉴「地牢」展示节点的 Bungie 官方发布序（_dungeon_release_ranks，
    自动读取）；未收录的副本排最后，组内按光等降序区分先后。
    """
    release_ranks = release_ranks or {}
    light_by_base = light_by_base or {}
    # 众神殿 3 入口已合并为一行 ⇒ 置顶占位恒为 1 行
    pantheon_len = 1

    def raid_rank(base_name: str) -> int:
        if base_name == _PANTHEON_BASE:
            return 0
        try:
            return pantheon_len + _RELEASE_ORDER.index(base_name)
        except ValueError:
            return pantheon_len + len(_RELEASE_ORDER)  # 没登记的排最后

    if kind == "dungeon" and release_ranks:
        node_len = max(release_ranks.values()) + 1

        def dungeon_key(r: dict[str, Any]) -> tuple:
            base = r["base_name"]
            if base in release_ranks:
                # 已收录：rank 越大越新 → 取负让新的排前；未收录统一排最后
                return (0, -release_ranks[base], r["order"], -r["index"])
            return (1, -(light_by_base.get(base, 0)), r["order"], -r["index"])

        rows.sort(key=dungeon_key)
        for base in sorted({r["base_name"] for r in rows}):
            if base in release_ranks:
                logger.info(
                    f"[activity_catalog] 地牢排序 | {base} | 图鉴发布序 "
                    f"rank={release_ranks[base]}/{node_len}（0=最旧）"
                )
            else:
                logger.info(
                    f"[activity_catalog] 地牢排序 | {base} | 未收录图鉴节点 → "
                    f"光等兜底 light={light_by_base.get(base, 0)}"
                )
        return

    rows.sort(
        key=lambda r: (
            raid_rank(r["base_name"]),
            r["order"],
            -r["index"],
        )
    )


# ---------------------------------------------------------------------------
# 二、玩家数据合并（Bungie 活动历史）
# ---------------------------------------------------------------------------
def _entry_hash(entry: dict[str, Any]) -> int | None:
    details = entry.get("activityDetails") or {}
    return _unsigned(details.get("directorActivityHash")) or _unsigned(
        details.get("referenceActivityHash")
    )


def _entry_completed(entry: dict[str, Any]) -> bool:
    raw = ((entry.get("values") or {}).get("completed") or {}).get("basic") or {}
    return raw.get("value") == 1


def _entry_completed_run(entry: dict[str, Any]) -> bool:
    """「打完全程」的通关：completed=1 且 completionReason=0（正常打完，非中途退）。"""
    if not _entry_completed(entry):
        return False
    reason = (((entry.get("values") or {}).get("completionReason") or {}).get("basic") or {}).get(
        "value"
    )
    return reason == 0


def _entry_duration(entry: dict[str, Any]) -> float:
    raw = ((entry.get("values") or {}).get("activityDurationSeconds") or {}).get(
        "basic"
    ) or {}
    try:
        return float(raw.get("value") or 0)
    except (TypeError, ValueError):
        return 0.0


def _entry_period(entry: dict[str, Any]) -> str:
    raw = str(entry.get("period") or "")
    return raw[:10]  # 2024-06-10T14:22:33Z -> 2024-06-10


# DayOne（首日）判定：**只看官方 Record**（Profile 组件 900，state&1 == 已领取）。
#
# 为什么不再写死日期表（2026-09-22 修正）
# --------------------------------------
# 旧实现维护了一张手写的「各副本首发日 + 24h 窗口」表，用它反推活动历史里的通关
# 时间。实测两个方向都错：
#   1) 地牢根本不存在「首日」这项荣誉 —— Manifest 里「N 小时内完成」这类官方成就
#      只有突袭有（10 条），地牢一条都没有；旧表硬给地牢编了日期，于是把
#      「深渊机灵」「战争领主的废墟」两行错误地标上了 DayOne；
#   2) 手写日期本身就是错的：克洛塔的末日被写成 2023-12-01（那其实是地牢
#      「战争领主的废墟」的首发日），导致该突袭应有的 DayOne 反而缺失；
#      贪婪之握写成 2019-12-10（实为 2021-12-07，赛季开服日）、二象性写成
#      2022-06-11（实为 2022-05-27）等，不一而足。
# 唯一权威来源是官方成就（见 manifest_db.list_dayone_records）：
#     「在“梦魇根源”发布后48小时内将其完成。」
#      「在“玻璃拱顶”突袭开放后24小时内完成它以及所有遭遇战挑战。」
# 拿到成就 hash 后按 Record 状态判定，与 Flawless 完全同一套机制，零手写数据。
def _activity_base_in(activity: str, epic: bool, bases: set[str]) -> str | None:
    """官方成就描述里的活动名 → 目录行的 base_name（DayOne / Contest 共用）。

    「永恒沙漠」与「永恒沙漠（史诗）」是两条独立成就，靠描述里的「史诗」区分。
    """
    name = (activity or "").strip()
    if not name:
        return None
    if epic:
        for candidate in (f"{name}（史诗）", f"{name}(史诗)"):
            if candidate in bases:
                return candidate
    if name in bases:
        return name
    for base in bases:  # 兜底：官方名可能是目录名的前缀或超集
        if base.startswith(name) or name.startswith(base):
            return base
    return None


async def analyze_dayone(bases: set[str], record_states: dict[int, int]) -> set[str]:
    """求「已拿到首日」的副本集合（官方成就 state&1 == Redeemed）。

    地牢目录里没有任何官方首日成就 ⇒ 返回空集 ⇒ 地牢卡片不会出现 DayOne。
    按用户规格打印 [DAYONE STATES] 便于核对；[DAYONE RECORDS] 那段是**无条件全量
    dump**（Manifest 里所有「N 小时内完成」成就，跟本卡目录无关），2026-09-26 起
    降为 debug（与 [CONTEST RECORDS] 同处理）。
    """
    records = await manifest_db.list_dayone_records()
    logger.debug("[DAYONE RECORDS]（官方「N 小时内完成」成就，仅突袭有）")
    for rec in records:
        logger.debug(
            f"  {rec['hash']} | {rec['name']} | {rec['hours']}h | "
            f"活动={rec['activity']!r} | {rec['desc']}"
        )
    got: set[str] = set()
    logger.info("[DAYONE STATES]")
    for rec in records:
        base = _activity_base_in(rec["activity"], rec["epic"], bases)
        state = record_states.get(rec["hash"])
        redeemed = isinstance(state, int) and bool(state & 1)
        if base is None:
            logger.info(
                f"  {rec['name']}: 活动名 {rec['activity']!r} 不在本卡目录 → 跳过"
            )
            continue
        logger.info(
            f"  {base}: recordHash={rec['hash']} state={state} redeemed={redeemed} "
            f"→ {'显示 DayOne ✅' if redeemed else '不显示'}"
        )
        if redeemed:
            got.add(base)
    logger.info(f"[DAYONE STATES] 已获首日副本={sorted(got)}")
    return got


async def analyze_contest(bases: set[str], record_states: dict[int, int]) -> set[str]:
    """求「竞赛模式通关」的副本集合（官方「以竞赛模式/难度完成”X“」成就）。

    地牢侧再套一道白名单（_DUNGEON_CONTEST_BASES = 最新 3 个地牢），
    双保险：即使将来 Manifest 里冒出老地牢的竞赛定义也不会误挂。
    """
    records = await manifest_db.list_contest_records()
    # 2026-09-26：这一段是**无条件全量 dump**（Manifest 里所有竞赛成就，含地牢的），
    # 而真正的目录过滤发生在下面的 [CONTEST STATES]，所以 /raid 的日志里会混进
    # 「…完成“晚星之主”地牢」这类跟本卡无关的行。功能不受影响，纯噪音 ⇒ 整段降为 debug，
    # 需要排查 Contest 误挂时把日志级别调到 DEBUG 就能原样拿回。
    logger.debug("[CONTEST RECORDS]（官方「以竞赛模式/难度完成」成就）")
    for rec in records:
        logger.debug(f"  {rec['hash']} | {rec['name']} | 活动={rec['activity']!r} | {rec['desc']}")
    got: set[str] = set()
    logger.info("[CONTEST STATES]")
    for rec in records:
        base = _activity_base_in(rec["activity"], rec["epic"], bases)
        state = record_states.get(rec["hash"])
        redeemed = isinstance(state, int) and bool(state & 1)
        if base is None:
            logger.info(f"  {rec['name']}: 活动名 {rec['activity']!r} 不在本卡目录 → 跳过")
            continue
        logger.info(
            f"  {base}: recordHash={rec['hash']} state={state} redeemed={redeemed} "
            f"→ {'显示 Contest ✅' if redeemed else '不显示'}"
        )
        if redeemed:
            got.add(base)
    logger.info(f"[CONTEST STATES] 竞赛通关副本={sorted(got)}")
    return got


def _entry_completed_clear(entry: dict[str, Any]) -> bool:
    """是否「成功通关」：completed=1 且 completionReason=0（未放弃/未失败）。"""
    if not _entry_completed(entry):
        return False
    values = entry.get("values") or {}
    raw_reason = (values.get("completionReason") or {}).get("basic") or {}
    reason = raw_reason.get("value")
    if reason is None:
        details = entry.get("activityDetails") or {}
        reason = details.get("completionReason")
    return reason == 0


def _entry_deaths(entry: dict[str, Any]) -> int | None:
    raw = ((entry.get("values") or {}).get("deaths") or {}).get("basic") or {}
    try:
        return int(raw.get("value"))
    except (TypeError, ValueError):
        return None


def _entry_player_count(entry: dict[str, Any]) -> int | None:
    raw = ((entry.get("values") or {}).get("playerCount") or {}).get("basic") or {}
    try:
        return int(raw.get("value"))
    except (TypeError, ValueError):
        return None


def merge_player_stats(
    rows: list[dict[str, Any]], history: list[dict[str, Any]]
) -> set[str]:
    """把活动历史按 hash 精确合并进行内（原地修改）。

    行内新增：plays / completed / total_seconds / last_played / entries（通关明细，
    供特殊完成标签与全程最短判定）。玩家没玩过的行这些字段保持 0 —— **行本身保留**。
    best_seconds 不在这里算：checkpoint 通关与全程通关在历史 values 里无法区分，
    由 compute_full_run_best 经 PGCR 阶段证据重算。
    返回：在竞赛/挑战变体上通关过的副本名集合（Contest 标签用）。
    """
    by_hash: dict[int, dict[str, Any]] = {}
    contest_by_hash: dict[int, str] = {}
    for row in rows:
        for hash_value in row["hashes"]:
            by_hash[hash_value] = row
        for hash_value in row.get("contest_hashes") or ():
            contest_by_hash[hash_value] = row["base_name"]

    contest_cleared: set[str] = set()
    matched = 0
    for entry in history:
        hash_value = _entry_hash(entry) or -1
        row = by_hash.get(hash_value)
        if row is None:
            # 不属于任何行 —— 检查是不是该副本的竞赛/挑战变体
            base_name = contest_by_hash.get(hash_value)
            if base_name and _entry_completed_clear(entry):
                contest_cleared.add(base_name)
            continue
        matched += 1
        completed = _entry_completed(entry)
        duration = _entry_duration(entry)
        period = _entry_period(entry)
        row["plays"] = row.get("plays", 0) + 1
        if completed:
            row["completed"] = row.get("completed", 0) + 1
            # 累计时长（汇总卡「累计时长(约)」用）：所有通关局时长求和。
            # 注意：行内「全程最短」不在这里算 —— checkpoint 通关混在历史里，
            # 必须经 PGCR 阶段证据重算（见 compute_full_run_best）。
            if _entry_completed_run(entry):
                row["total_seconds"] = row.get("total_seconds", 0) + (duration or 0)
            if not row.get("last_played") or period > row["last_played"]:
                row["last_played"] = period
        else:
            row.setdefault("last_played", "")
        # 所有命中条目都收集（不只通关的）：Flawless 要按 instanceId 把
        # 同一场活动的**所有 checkpoint 段**死亡数加总，失败的段也有死亡数。
        instance_id = str(
            (entry.get("activityDetails") or {}).get("instanceId") or ""
        )
        row.setdefault("entries", []).append(
            {
                "period": period,
                "clear": bool(completed and _entry_completed_clear(entry)),
                "deaths": _entry_deaths(entry),
                "player_count": _entry_player_count(entry),
                "duration": duration or None,
                "instance_id": instance_id,
                "aid": hash_value,
            }
        )
    logger.info(
        f"[activity_catalog] 玩家数据合并完成 | 历史条目={len(history)} | 命中={matched}"
        f" | 竞赛通关副本={len(contest_cleared)}"
    )
    return contest_cleared


# ---------------------------------------------------------------------------
# 三、特殊完成标签（全部英文，见改动说明）
# ---------------------------------------------------------------------------
# 图标与模板侧 kind 一一对应；text 直接用英文（社区术语）
_DAYONE_TAG = {"kind": "dayone", "ico": "☀", "text": "DayOne"}
_CONTEST_TAG = {"kind": "contest", "ico": "★", "text": "Contest"}

# 地牢竞赛模式的**白名单**（用户规格 2026-09-22）：地牢竞赛只存在于最新的 3 个地牢，
# 更早的地牢没有竞赛模式。Manifest 里偶发的「竞赛/挑战」同名变体（例如「平衡: 竞赛」）
# 或旧数据残留都不该让老地牢亮出 Contest。
_DUNGEON_CONTEST_BASES: frozenset[str] = frozenset({"晚星之主", "分离教义", "平衡"})

# Bungie 返回的时间一律 UTC；卡片按北京时间（UTC+8）展示 —— 格式化统一走
# core/player_stats.fmt_bjt（2026-09-22 把 _fmt_bjt 挪过去，供 5 张卡共用）。


def _efficiency_tag(player_count: int | None, deaths: int | None, max_players: int) -> dict[str, str] | None:
    """人效标签：Solo/Solo Flawless/Duo/Duo Flawless/Lowman，组内取最高。"""
    if player_count is None or player_count <= 0:
        return None
    flawless = deaths == 0
    if player_count == 1:
        return {"kind": "soloflaw", "ico": "✦", "text": "Solo Flawless"} if flawless else {
            "kind": "solo", "ico": "◆", "text": "Solo"
        }
    if player_count == 2:
        return {"kind": "duoflaw", "ico": "✧", "text": "Duo Flawless"} if flawless else {
            "kind": "duo", "ico": "▲", "text": "Duo"
        }
    if player_count < max_players:
        return {"kind": "lowman", "ico": "▼", "text": "Lowman"}
    return None


# Flawless 只看尾王段死亡数的特例（2026-09-22 用户规格）：永恒沙漠的官方无暇
# 判定只算最后一段，前面的 checkpoint 段死亡不影响。史诗同规则。
# （规格要求放 raid.py，但判定逻辑统一在 activity_catalog，就近定义避免循环依赖。）
# ⚠️ 已弃用（2026-09-22）：Flawless 全面改用 Destiny Record 判定后，下面这套
# 「按 instanceId 汇总 checkpoint 死亡数」的历史推断**不再被任何路径调用**。
# 保留仅为回退参考 —— 用户规格明确禁止用它推断 Flawless（普通完成 ≠ 无暇）。
FLAWLESS_LAST_SEGMENT_ONLY = {"永恒沙漠", "永恒沙漠（史诗）"}


def _is_flawless_run(
    base_name: str, entries: list[dict[str, Any]], max_players: int, kind: str
) -> bool:
    """按 instanceId 把同一场活动的所有 checkpoint 段分组，判 Flawless。

    条件（2026-09-22 用户规格）：
      - 该场至少有一段 completionReason == 0（成功通关）；
      - 同 instanceId 所有段的个人死亡数相加 == 0（永恒沙漠特例：只算尾王段）；
      - 通关段参与人数 == 满编（突袭 6 / 地牢 3）。
    Bungie 实测怪癖：playerCount 会多记 1（6 人突袭=7、3 人地牢=4），
    偶尔为 -1（未知），所以满编判定用 [满编, 满编+1] 区间 —— 严格 ==满编
    会把用户确认过的无暇记录（忧愁王冠/深岩墓室，playerCount=7）也拒掉。

    每场判定都打完整日志（用户规格格式），方便逐场核对。
    """
    groups: dict[str, list[dict[str, Any]]] = {}
    for e in entries:
        inst = e.get("instance_id") or ""
        if inst:
            groups.setdefault(inst, []).append(e)
    for inst, segs in groups.items():
        completing = next((s for s in segs if s.get("clear")), None)
        if completing is None:
            continue  # 该场没通关（completionReason != 0），直接不合格
        players = completing.get("player_count")
        deaths_list = [s.get("deaths") or 0 for s in segs]
        if base_name in FLAWLESS_LAST_SEGMENT_ONLY:
            total = completing.get("deaths") or 0
        else:
            total = sum(deaths_list)
        full = players is not None and max_players <= players <= max_players + 1
        result = bool(full and total == 0)
        logger.info(
            f"[{kind}] Flawless | {base_name} | aid={completing.get('aid')} | "
            f"segments={len(segs)} | deaths_per_seg={deaths_list} | "
            f"total={total} | playerCount={players} | result={result}"
        )
        if result:
            return True
    return False


# ---------------------------------------------------------------------------
# 四、Flawless（无暇）判定 —— 只用 Destiny Record（state & 1 == Redeemed）
# ---------------------------------------------------------------------------
# 唯一判据（2026-09-22 用户规格）：Profile 组件 900 里该无暇成就的 state 含
# RecordState.Redeemed 位（state & 1 == 1）。活动历史 / checkpoint 死亡数 /
# 参与人数 / 完成次数一律**不许**参与 Flawless 判定（普通完成 ≠ 无暇）。
#
# RecordHash 的来源分两类，全部有 Manifest 证据，且每次出卡都逐条打印便于审计：
#   1) _FLAWLESS_RECORDS：突袭既有映射（2026-09-22 已核对正确，**保持原样**）。
#      本轮只补齐缺失的「最后一愿」：Manifest 实测它的无暇成就是 380332968
#      「佩特拉运行」（描述：「完成佩特拉运行版本的"最后一愿"突袭」）—— 名字里
#      不含「无暇/Flawless」字样，这正是它此前 NOT FOUND 的根因；账户实测
#      state=67（含 Redeemed 位）。
#   2) 地牢：从 DestinyRecordDefinition 自动推导（不硬编码）。每个地牢都有
#      「火力战队无暇」+「单人无暇」两条，描述统一为「在不死亡且不离开活动的
#      情况下完成…」，直接以副本名 + 无暇语义双条件绑定；单人无暇蕴含无暇，
#      作为兜底来源。推导不出证据的副本一律不显示 Flawless（打印 NOT FOUND）。
_FLAWLESS_RECORDS: dict[str, int] = {
    "永恒沙漠": 2730634807,         # 不死英雄
    "永恒沙漠（史诗）": 3730746991,   # 不死英雄II
    "救赎的边缘": 3553593767,       # 不计代价
    "国王的陨落": 1360511082,       # 国王症结
    "救赎花园": 1522774125,        # 天生完美
    "忧愁王冠": 3292013042,         # 安逸王冠
    "克洛塔的末日": 2572383496,      # 完美真相
    "玻璃拱顶": 2750088202,         # 无暇玻璃拱顶
    "门徒誓约": 4019717242,         # 深渊复生
    "梦魇根源": 397062446,          # 生存梦魇
    "深岩墓室": 3560923614,         # 适者生存
    "最后一愿": 380332968,          # 佩特拉运行（Petra's Run = 最后一愿无暇模式）
    # 众神殿 3 入口 / 利维坦系 / 世界吞噬者 / 往日之苦 / 星之塔：
    # Manifest 里没有对应的无暇 Record（NOT FOUND）—— 这些副本永远不显示 Flawless
}

# 「最后一愿」的证据备注（日志用）：它不在原映射里，本轮按 Manifest 补齐，
# 打印时把证据链写清楚，避免被误读成凭空写死的 hash。
_FLAWLESS_NOTES: dict[str, str] = {
    "最后一愿": (
        "Manifest 补齐：无暇模式「佩特拉运行」，Record 描述明示属于最后一愿；"
        "该 Record state=67 含 Redeemed 位"
    ),
}

# 无暇语义判据（Manifest 证据，非猜测）：
_FLAWLESS_DESC_MARKERS = (
    "不死亡", "不会死亡", "没有任何火力战队成员阵亡", "没有守护者阵亡", "无人阵亡",
)
_FLAWLESS_NAME_MARKERS = ("无瑕", "无暇", "Flawless")
# 已知的「无暇挑战模式」名称别名：这类成就的描述只提模式名，不含「不死亡」字样，
# 但模式本身就要求全程无死亡（任一人死亡即失败并重置）。
_FLAWLESS_MODE_ALIASES = ("佩特拉运行", "Petra's Run")


def _derive_flawless_records(
    records: list[dict[str, Any]], names: list[str]
) -> dict[str, list[dict[str, Any]]]:
    """按 Manifest 证据为每个副本名挑无暇 Record 候选（证据不足不返回）。

    严格三步，避免「名字里有 Flawless 就绑定」：
      1. 记录的名字或描述必须出现该副本名；
      2. 同名嵌套时归属更具体的名字（如「利维坦」的记录若同时提到
         「利维坦，星之塔」则只算星之塔的）；
      3. 必须命中无暇语义（描述含「不死亡…」/名字含「无瑕/无暇/Flawless」）
         或命中已知无暇模式别名。
    """
    out: dict[str, list[dict[str, Any]]] = {n: [] for n in names}
    for rec in records:
        text = f"{rec['name']} {rec['description']}"
        matched = [n for n in names if n in text]
        if not matched:
            continue
        specific = [n for n in matched if not any(n != m and n in m for m in matched)]
        evidence = ""
        if any(w in text for w in _FLAWLESS_DESC_MARKERS + _FLAWLESS_NAME_MARKERS):
            evidence = "描述/名字含无暇语义"
        else:
            alias = next((a for a in _FLAWLESS_MODE_ALIASES if a in text), None)
            if alias:
                evidence = f"无暇模式「{alias}」"
        if not evidence:
            continue
        solo = ("单人" in text) or ("独自" in text)
        for name in specific:
            out[name].append(
                {
                    "hash": rec["hash"],
                    "name": rec["name"],
                    "evidence": evidence,
                    "solo": solo,
                    "desc": rec["description"][:70],
                }
            )
    # 同副本内排序：队伍无暇在前，单人无暇兜底在后
    for name in out:
        out[name].sort(key=lambda r: (r["solo"], r["hash"]))
    return out


async def analyze_flawless(
    raid_bases: list[str] | None,
    dungeon_bases: list[str] | None,
    record_states: dict[int, int],
    kind: str | None = None,
) -> tuple[set[str], set[str]]:
    """突袭 / 地牢两套无暇 Record 映射与状态分析（互不串用）。

    返回 (突袭已无暇集合, 地牢已无暇集合)。按 `kind` **只算需要的那一侧**：
      kind=KIND_RAID    → 只算突袭；地牢一侧返回空集、**不建地牢目录**、不打 DUNGEON 日志
      kind=KIND_DUNGEON → 只算地牢；突袭一侧同理（不打 RAID / LAST WISH 日志）
      kind=None         → 两侧都算（旧行为，留给探针 / 一次性调试）
    被算的那一侧照旧打印：
      [RAID FLAWLESS RECORDS] / [RAID FLAWLESS STATES]
      [DUNGEON FLAWLESS RECORDS] / [DUNGEON FLAWLESS STATES]
      [LAST WISH FLAWLESS]（最后一愿单独一段，属突袭段）
    突袭既有映射照旧使用（只为缺失项补推导）；地牢全部由推导得出。

    ⚠️ 2026-09-26 改动：以前是「缺失的一侧自己 build_catalog 补全」，起因是有过一条
    规格要求 **/raid 的日志里也打印地牢段**。但那只是调试日志需求，代价是每次 /raid
    都要多扫一次 Manifest 建地牢目录，顺带打「图鉴『地牢』发布序」「dungeon 目录构建完成」
    等几十行无关日志。现在改由调用方显式声明要哪一边，/raid 与 /地牢 各算各的。
    """
    want_raid = kind in (None, KIND_RAID)
    want_dungeon = kind in (None, KIND_DUNGEON)
    if not want_raid and not want_dungeon:
        return set(), set()

    records = await manifest_db.list_record_definitions()
    name_of = {r["hash"]: r["name"] for r in records}

    raid_redeemed: set[str] = set()
    dungeon_redeemed: set[str] = set()

    # ---------------- 突袭段 ----------------
    if want_raid:
        if raid_bases is None:
            # 只有这一侧缺失时才补目录；build_catalog 已按 mtime 缓存，且不会回调本函数
            raid_bases = sorted({r["base_name"] for r in await build_catalog(KIND_RAID)})

        raid_targets = sorted(set(raid_bases) | set(_FLAWLESS_RECORDS))
        # 只为既有映射缺失的突袭做推导（不改已正确的 RecordHash）
        derived_raid = {
            b: v for b, v in _derive_flawless_records(records, raid_targets).items()
            if b not in _FLAWLESS_RECORDS
        }

        def raid_entry(base: str) -> dict[str, Any] | None:
            h = _FLAWLESS_RECORDS.get(base)
            if h is not None:
                return {
                    "hash": h,
                    "name": name_of.get(h, "?"),
                    "evidence": _FLAWLESS_NOTES.get(base, "既定映射"),
                    "solo": False,
                }
            cands = derived_raid.get(base) or []
            return cands[0] if cands else None

        logger.info("[RAID FLAWLESS RECORDS]")
        for base in raid_targets:
            entry = raid_entry(base)
            if entry is None:
                logger.info(f"  {base}: NOT FOUND")
            else:
                logger.info(f"  {base}: {entry['hash']} | {entry['name']} | {entry['evidence']}")

        logger.info("[RAID FLAWLESS STATES]")
        for base in raid_targets:
            entry = raid_entry(base)
            if entry is None:
                logger.info(f"  {base}: 无 Record → 不显示 Flawless")
                continue
            state = record_states.get(entry["hash"])
            redeemed = isinstance(state, int) and bool(state & 1)
            logger.info(
                f"  {base}: recordHash={entry['hash']} state={state} "
                f"redeemed={redeemed} → {'显示 Flawless ✅' if redeemed else '不显示'}"
            )
            if redeemed:
                raid_redeemed.add(base)

        # ---- 最后一愿单独一段 ----
        lw = raid_entry("最后一愿")
        if lw is None:
            logger.info("[LAST WISH FLAWLESS] 最后一愿: NOT FOUND")
        else:
            st = record_states.get(lw["hash"])
            logger.info(
                f"[LAST WISH FLAWLESS] 最后一愿: recordHash={lw['hash']} | {lw['name']} | "
                f"state={st} | redeemed={isinstance(st, int) and bool(st & 1)}"
            )

    # ---------------- 地牢段 ----------------
    if want_dungeon:
        if dungeon_bases is None:
            dungeon_bases = sorted({r["base_name"] for r in await build_catalog(KIND_DUNGEON)})
        # 地牢：全量推导（队伍无暇为主，单人无暇兜底）
        derived_dungeon = _derive_flawless_records(records, sorted(set(dungeon_bases)))
        d_targets = sorted(set(dungeon_bases) | {b for b, v in derived_dungeon.items() if v})

        logger.info("[DUNGEON FLAWLESS RECORDS]")
        for base in d_targets:
            cands = derived_dungeon.get(base) or []
            if not cands:
                logger.info(f"  {base}: NOT FOUND")
                continue
            for c in cands:
                kind_label = "单人无暇(兜底)" if c["solo"] else "队伍无暇"
                logger.info(f"  {base} | {kind_label}: {c['hash']} | {c['name']} | {c['evidence']}")

        logger.info("[DUNGEON FLAWLESS STATES]")
        for base in d_targets:
            cands = derived_dungeon.get(base) or []
            if not cands:
                logger.info(f"  {base}: 无 Record → 不显示 Flawless")
                continue
            parts = []
            hit = False
            for c in cands:
                state = record_states.get(c["hash"])
                redeemed = isinstance(state, int) and bool(state & 1)
                hit = hit or redeemed
                parts.append(f"{'单人' if c['solo'] else '队伍'}({c['hash']}) state={state}→{redeemed}")
            logger.info(f"  {base}: " + " | ".join(parts) + f" → {'显示 Flawless ✅' if hit else '不显示'}")
            if hit:
                dungeon_redeemed.add(base)

    return raid_redeemed, dungeon_redeemed


# ---------------------------------------------------------------------------
# 全程最短时间 —— 必须是「完整突袭从开始到最终完成」的一次有效通关（2026-09-22 规格）
# ---------------------------------------------------------------------------
# 活动历史 values 里没有阶段字段（实测全表缺失），「是否从第一阶段开始」的唯一
# 数据结构证据在 PGCR：startingPhaseIndex==0（checkpoint 加入必然 >0），
# activityWasStartedFromBeginning 作辅助佐证（显式 False 即否决）。
# 无法证明全程的记录一律丢弃；一行没有任何有效全程记录 → 不显示（None → 「—」）。
#
# ⚠️ 为什么必须分轮扩容（2026-09-22 实测定论）：checkpoint 速通几乎总比全程通关短，
# 按时长升序的前几十位候选可能全是 checkpoint —— 本账号深岩墓室 82 次通关里，
# 最短 36 位全是 checkpoint 速通，第一个有效全程排在第 37 位（3145s）。
# 只试最短几条会把大量真实打过全程的副本误判成「无有效全程记录」。
# 策略：按行分波次扩容（**每波 4 条**，上限 48 条），找到有效全程的行不再发后续波次。
#
# ★ 波次 12 → 4（2026-09-26）：候选本身**已按时长升序**，某行命中越靠前、波次越大
#   浪费越多（波次 12 时哪怕第 1 条就命中，也要把这一波 12 条全打完）。波次 4 把
#   单行白打上限从 11 条压到 3 条，配合「命中即停」总请求数大幅下降。
#
# ⚠️ 动态波次**试验过但实测无效，已回退**（2026-09-26）：
#   原设想「轮次越多 ⇒ 每轮末尾等最慢请求 ⇒ 白等」，但实测 265 请求的真全冷
#   51.7s → 49.4s，差异落在波动范围内。原因是 `asyncio.gather` + 信号量下
#   **总时间 ≈ 请求数 ÷ 并发 × RTT**，轮次多少几乎不影响耗时；而加大波次反而
#   **增加「命中即停」的白打请求**，一增一减相互抵消。
#   ⇒ 回到固定 4 条/波（它同时把「单行白打上限」压到 3 条）。
#   实测数据与结论见 fullrun-optimization-report.md。
_FULLRUN_BATCH = 4
_FULLRUN_MAX_CANDIDATES = 48
_PGCR_CONCURRENCY = 12  # 全局并发上限，防止一次 /raid 打出几百并发请求


async def compute_full_run_best(rows: list[dict[str, Any]], kind: str) -> None:
    """经 PGCR 阶段证据重算每行 best_seconds（原地写入，无有效全程记录则为 None）。

    候选筛选链（用户规格）：完整全程（PGCR 证据）→ 正常完成（clear 已含
    completed=1 且 completionReason=0）→ 参与人数在 [1, 满编+1]
    （Bungie 人数怪癖 +1，与 Flawless 满编判定同源）。众神殿 3 个入口的
    活动本身就是部分流程（BOSS 段），结构上不存在「完整突袭全程」→ 一律不显示。
    """
    max_players = 6 if kind == KIND_RAID else 3
    # 短时长硬过滤（用户规格）：突袭 <300s / 地牢 <120s 的通关必是 checkpoint 速通，
    # 直接不进候选（activityDurationSeconds 单位就是秒，勿再 /1000）。
    min_duration = 300.0 if kind == KIND_RAID else 120.0
    # 长时长硬过滤（2026-09-26 用户规格）：`activityDurationSeconds` 是**墙钟**时长，
    # 挂机/掉线会留下极长记录（实测见过 137 小时）。这类记录不可能是「完整全程」的有效
    # 计时证据，且会把候选表撑大、让「全程最短」被无意义的极端值干扰。
    # 突袭 >6h / 地牢 >3h 一律不进候选。
    max_duration = 6 * 3600.0 if kind == KIND_RAID else 3 * 3600.0
    states: dict[int, dict[str, Any]] = {}
    for row in rows:
        row["best_seconds"] = None
        if not row.get("completed"):
            continue
        if row["base_name"].startswith("众神殿"):
            logger.info(
                f"[fullrun] {row['base_name']} | 众神殿活动本身是部分流程，"
                f"不存在完整突袭全程 → 不显示最短时间"
            )
            continue
        # 预筛前的原始通关数（只按 clear + 有 instanceId 数，用于对比日志）
        raw_n = sum(
            1
            for e in row.get("entries") or []
            if e.get("clear") and e.get("duration") and e.get("instance_id")
        )
        cands = sorted(
            (
                e for e in row.get("entries") or []
                if e.get("clear")
                and e.get("duration")
                and min_duration <= e["duration"] <= max_duration
                and e.get("instance_id")
            ),
            key=lambda e: e["duration"],
        )
        if cands:
            states[id(row)] = {
                "row": row, "cands": cands, "offset": 0, "best": None,
            }
            # 候选预筛日志（用户规格）：原始 N → 预筛后 M
            logger.info(
                f"[fullrun] 候选预筛 | {row['base_name']} | 原始={raw_n} → 预筛后={len(cands)}"
                f" | 区间 {min_duration:.0f}s~{max_duration / 3600:.0f}h"
            )
        elif raw_n:
            logger.info(
                f"[fullrun] 候选预筛 | {row['base_name']} | 原始={raw_n} → 预筛后=0"
                f"（通关记录全部超出时长上限 {max_duration / 3600:.0f}h）"
            )

    # ⚠️ 这里**本来就是并发的**（信号量 = _PGCR_CONCURRENCY = 12，gather 一次性放出
    # 整轮任务）。2026-09-26 实测 /raid 的 [fullrun] 45s 不是串行造成的，而是
    # **请求量**：28 行 × 每行最多 48 个候选 ≈ 300 次 PGCR，12 并发 × ~1.5s ≈ 37s。
    # 真正的杠杆是缓存（get_pgcr_starting_phase 已补 7 天 DB 缓存）+ 单场失败不拖累全场。
    sem = asyncio.Semaphore(_PGCR_CONCURRENCY)
    started_at = time.perf_counter()
    total_jobs = 0
    failed_jobs = 0

    async def _phase(instance_id: str):
        async with sem:
            return await bungie_api.get_pgcr_starting_phase(instance_id)

    async def _eval(state: dict[str, Any], entry: dict[str, Any], phase) -> None:
        row = state["row"]
        spi, started = phase[0], phase[1]
        duration = entry["duration"]
        players = entry.get("player_count")
        if players is not None and not 1 <= players <= max_players + 1:
            return  # 人数异常
        if spi is None:
            return  # PGCR 无阶段证据，无法证明全程
        if spi != 0 or started is False:
            return  # checkpoint
        if state["best"] is None or duration < state["best"]["duration"]:
            state["best"] = entry
            # 命中位置 = 该候选在**升序候选表**里的序号（1 起），用于统计「命中即停省下」
            try:
                state["best_index"] = state["cands"].index(entry) + 1
            except ValueError:
                state["best_index"] = 0
            logger.info(
                f"[fullrun] {row['base_name']} | instanceId={entry['instance_id']} | "
                f"duration={duration:.0f}s | completionReason=0 | playerCount={players} | "
                f"startingPhaseIndex={spi} | startedFromBeginning={started} | "
                f"✅ 有效完整全程记录"
            )

    # 分轮扩容：每轮对「还没找到有效全程」的行验证下 _FULLRUN_BATCH 条候选
    round_no = 0
    while True:
        pending = [
            s for s in states.values()
            if s["best"] is None and s["offset"] < min(len(s["cands"]), _FULLRUN_MAX_CANDIDATES)
        ]
        if not pending:
            break
        round_no += 1
        jobs: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for state in pending:
            limit = min(len(state["cands"]), _FULLRUN_MAX_CANDIDATES)
            chunk = state["cands"][state["offset"]:limit][: _FULLRUN_BATCH]
            state["offset"] += len(chunk)
            if chunk:
                logger.debug(
                    f"[fullrun] {state['row']['base_name']} | 累计请求={state['offset']}"
                )
            jobs.extend((state, entry) for entry in chunk)
        total_jobs += len(jobs)
        round_started = time.perf_counter()
        # ⚠️ return_exceptions=True：单场 PGCR 炸了只丢这一场，其余照常出结果
        phases = await asyncio.gather(
            *(_phase(entry["instance_id"]) for _, entry in jobs),
            return_exceptions=True,
        )
        safe: list[tuple[dict[str, Any], dict[str, Any], tuple]] = []
        for (state, entry), phase in zip(jobs, phases):
            if isinstance(phase, BaseException):
                failed_jobs += 1
                logger.warning(
                    f"[fullrun] {state['row']['base_name']} | "
                    f"instanceId={entry['instance_id']} | PGCR 拉取失败，跳过该场 | "
                    f"{type(phase).__name__}: {phase}"
                )
                safe.append((state, entry, (None, None)))
            else:
                safe.append((state, entry, phase))
        eval_results = await asyncio.gather(
            *(_eval(state, entry, phase) for state, entry, phase in safe),
            return_exceptions=True,
        )
        for res in eval_results:
            if isinstance(res, BaseException):
                logger.warning(f"[fullrun] 候选评估异常（已跳过）| {type(res).__name__}: {res}")
        logger.debug(
            f"[fullrun] 第 {round_no} 轮 | 待验行={len(pending)} | 本轮请求={len(jobs)} | "
            f"耗时={(time.perf_counter() - round_started) * 1000:.0f}ms"
        )
        # 本轮新命中的行：打印「候选 / 命中位置 / 波次」（命中即停的观测点）
        for state in pending:
            if state["best"] is not None and state.get("hit_round") is None:
                state["hit_round"] = round_no
                logger.info(
                    f"[fullrun] {state['row']['base_name']} | 候选={len(state['cands'])} | "
                    f"命中位置=第 {state.get('best_index', 0)} 条 | 波次={round_no}"
                )

    for state in states.values():
        row = state["row"]
        if state["best"] is not None:
            row["best_seconds"] = state["best"]["duration"]
        else:
            logger.info(f"[fullrun] {row['base_name']} | No valid full-run record → 不显示最短时间")

    # 命中即停省下的请求数 = 命中行「本可继续发到 48 条上限、但没发」的条数
    saved_jobs = 0
    for state in states.values():
        if state["best"] is not None:
            cap = min(len(state["cands"]), _FULLRUN_MAX_CANDIDATES)
            saved_jobs += max(cap - state["offset"], 0)

    logger.info(
        f"[fullrun] 段落完成 | 待验行={len(states)} | PGCR 请求={total_jobs} | "
        f"命中即停省下={saved_jobs} | 失败={failed_jobs} | 轮次={round_no} | "
        f"并发上限={_PGCR_CONCURRENCY} | 耗时={(time.perf_counter() - started_at) * 1000:.0f}ms"
    )


def extract_special_completions(
    rows: list[dict[str, Any]],
    contest_cleared: set[str],
    kind: str,
    record_flawless: set[str] | None = None,
    record_dayone: set[str] | None = None,
    record_contest: set[str] | None = None,
) -> None:
    """给每行生成 tags（原地写入 row["tags"]）。

    判定基于 merge_player_stats 收集的逐局明细（row["entries"]）：
        - DayOne：**只看官方 Record**（record_dayone = analyze_dayone 的结果，
          state&1==Redeemed）——官方只有突袭有首日成就 ⇒ 地牢卡不会出现该标签；
          旧实现「写死首发日 + 24h 窗口比对活动历史」已按 2026-09-22 修正废弃
          （它会漏掉有 Record 的副本、还会给地牢误挂，见文件头说明）；
        - Flawless：**突袭卡只认 Record**（record_flawless = extract_flawless_by_records
          的结果，state&1==Redeemed 才算）——历史死亡数推断已按 2026-09-22 用户规格
          废弃；地牢卡（record_flawless=None）维持原分段死亡数判定；
        - Solo/Solo Flawless/Duo/Duo Flawless/Lowman：按 playerCount + 死亡数，
          组内取最高（突袭卡上带 Flawless 字样的标签同样被 Record 门控：
          未领取无暇 Record 的副本，Solo Flawless 降级显示为 Solo）；
        - Contest（附到标准行 / 首行）：两条来源取并集 ——
            ① 官方成就「以竞赛模式/难度完成”X“」（record_contest，权威）；
            ② 竞赛/挑战变体活动 hash 上通关过（contest_cleared，兜底）；
          地牢侧再套白名单：地牢竞赛只存在于最新 3 个地牢（晚星之主/分离教义/平衡）。
    """
    max_players = 6 if kind == KIND_RAID else 3
    # DayOne / Contest 是副本级荣誉：只挂在标准行（副本组里必存在 —— 基础定义就是标准）
    dayone_rows: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row["canon"] == "标准":
            dayone_rows[row["base_name"]] = row

    for row in rows:
        tags: list[dict[str, str]] = []
        entries = row.get("entries") or []
        # Flawless 只认 Records（record_flawless 必为集合，空集合=该卡没有任何无暇 Record）。
        # 不再有「历史死亡数 == 0 → Flawless」的推断分支（用户规格明令禁止）。
        # ⚠️ 2026-09-26 修复（用户报「地牢把标准无暇也算到大师难度」）：
        #   无暇 Record（如地牢「适者生存」、突袭「完美真相」）反映的是**标准难度**下
        #   无死亡通关，属于**副本级荣誉**，与 DayOne / Contest 同类 ⇒ **只挂标准行**。
        #   旧实现只比 base_name（不看难度）⇒ 同一副本的标准行一旦无暇，大师行
        #   会被一并挂上 Flawless。这里补上与 DayOne/Contest 相同的 canon 门控。
        if row["canon"] == "标准" and row["base_name"] in (record_flawless or set()):
            tags.append({"kind": "flawless", "ico": "✓", "text": "Flawless"})
        eff = None
        for e in entries:
            if not e.get("clear"):
                continue
            candidate = _efficiency_tag(e.get("player_count"), e.get("deaths"), max_players)
            if candidate is not None:
                # 突袭卡：无暇 Record 未领取时，Solo/Duo Flawless 降级为 Solo/Duo
                if (
                    record_flawless is not None
                    and row["base_name"] not in record_flawless
                    and candidate["kind"] == "soloflaw"
                ):
                    candidate = {"kind": "solo", "ico": "◆", "text": "Solo"}
                elif (
                    record_flawless is not None
                    and row["base_name"] not in record_flawless
                    and candidate["kind"] == "duoflaw"
                ):
                    candidate = {"kind": "duo", "ico": "▲", "text": "Duo"}
                # 组内取最高：soloflaw > solo > duoflaw > duo > lowman
                rank = {"soloflaw": 0, "solo": 1, "duoflaw": 2, "duo": 3, "lowman": 4}
                if eff is None or rank[candidate["kind"]] < rank[eff["kind"]]:
                    eff = candidate
        if eff is not None:
            tags.append(eff)
        row["tags"] = tags

    # 观测日志：哪些**非标准难度行**本来会被误挂 Flawless，现已被难度门控剥掉。
    # 有输出即证明修复在真实数据上生效；无输出说明该卡没有「多难度 × 已无暇」的副本（正常）。
    gated = [
        f"{r['name']}（{r['canon']}）"
        for r in rows
        if r["canon"] != "标准" and r["base_name"] in (record_flawless or set())
    ]
    if gated:
        logger.info(
            f"[FLAWLESS 难度门控] 已阻止 {len(gated)} 个非标准行误挂 Flawless：{'、'.join(gated)}"
        )

    for base_name, row in dayone_rows.items():
        # DayOne / Contest 是副本级荣誉，只挂在标准行（副本组里必存在基础定义）。
        # DayOne 走官方 Record，不再看活动历史的通关时间（见 analyze_dayone 说明）。
        if record_dayone and base_name in record_dayone:
            row["tags"] = [_DAYONE_TAG.copy()] + row["tags"]
        contest_hit = base_name in (record_contest or set()) or base_name in contest_cleared
        if contest_hit and (
            kind != KIND_DUNGEON or base_name in _DUNGEON_CONTEST_BASES
        ):
            row["tags"] = row["tags"] + [_CONTEST_TAG.copy()]


# ---------------------------------------------------------------------------
# 三、封面下载与卡片组装
# ---------------------------------------------------------------------------
async def _finalize_covers(rows: list[dict[str, Any]]) -> None:
    """把每行的 cover_path 下载到本地并回填 cover_src（file:// URL）。

    按 cover_path 天然去重（同一副本的不同难度共用同一张图，文件名相同）。
    单张失败只影响那一行（走首字兜底），绝不让整张卡渲染失败。
    ⚠️ 合并行（众神殿）有多张封面（`cover_paths`）⇒ 额外回填 `cover_srcs` 列表，
       卡片按用户规格并排显示成一条（见 raid_card.html 的 .raid-thumb-strip）。
    """
    paths = sorted(
        {
            p
            for r in rows
            for p in (r.get("cover_paths") or ([r["cover_path"]] if r.get("cover_path") else []))
        }
    )
    if not paths:
        return
    mapping = await image_cache.ensure_many(paths, image_cache.KIND_ACTIVITIES)
    for row in rows:
        local = mapping.get(row.get("cover_path") or "")
        row["cover_local"] = local or ""
        row["cover_src"] = Path(local).as_uri() if local else ""
        srcs: list[str] = []
        for p in row.get("cover_paths") or []:
            lp = mapping.get(p)
            if lp:
                srcs.append(Path(lp).as_uri())
        row["cover_srcs"] = srcs


# 导师列取值哨兵（2026-10-14 六次修订后只剩两种语义）：
#   None = 该族没有官方值、该难度也没有自算记录 ⇒ **显示 0**（用户新规格；
#          判定层 None 仍是「无证据」，与真实的 0 靠脚注「另 N 项无法判定」区分）；
#   int  = 人数（有官方值的族 = 官方总数拆到本行；否则 = 该难度的自算下界）。
# ⚠️ 2026-10-13 五次修订：**取消 `str` 占位语义**（原「重算中」）——
#    用户要求「不要显示重算中，每次查询输出的图片都应该完整数据的图片」，
#    卡片层改为等重算跑完再出图（见 sherpa.get_or_schedule），失败时显示「—」。
# ⚠️ 这里**不再**有任何「整卡不显示导师列」的开关 —— 旧 _SHERPA_SKIP 是
#    地牢卡三列布局时代的遗留，早已无人引用（2026-10-13 清理）。
def extract_sherpa_by_row(
    rows: list[dict[str, Any]], kind: str
) -> dict[int, int]:
    """按难度统计「担任导师」次数 —— ⚠️ 已评估，**结论是不可用**，勿接入。

    为什么不能用活动历史推算导师次数（2026-10-08 完整核查记录）
    ============================================================
    用户口径：导师 = 已通关的人带没通关的人，按**没通关的人数**算。

    查证结论：Bungie 官方数据里**没有**「指导局」标记，只能靠当局人数推断
    （满编 6 突袭 / 3 地牢，不满编即在带人）。但该推断与官方指标对不上：

        副本          Metrics  历史不满编局数  Σ缺口人数
        救赎的边缘        18          1           4     ← 差 17 倍
        克洛塔的末日       5         14          41     ← 差 9 倍
        国王的陨落         1          3          12     ← 接近
        梦魇根源         14         16           —     ← 接近
        玻璃拱顶          6          4           —     ← 接近
        利维坦            5          3           4     ← 接近

    4/6 接近、2/6 差一个数量级 ⇒ 官方指标记的是 **Bungie 服务端统计的「带人」
    事件**（含玩家不在场时带人、已删除角色、以及远早于本地历史窗口的记录），
    本地活动历史**复现不出来**。硬接这个函数会让卡片显示明显偏小的错数
    （如救赎的边缘从 18 变成 1），是造假数据。

    附带结论：Metrics 侧确实是**副本族级**、每副本仅一条 career 指标，
    指标名不带难度；遍历全部组件（100~1300）与 7906 条 Records
    （10543 个 objectiveHash）也找不到第二个导师数据源。官方 schema
    （DestinyMetricDefinition）也无 activityHash / 难度字段。
    唯一带难度词的是「永恒沙漠史诗突袭导师」，因为永恒沙漠真有两个难度行。

    ⇒ 该函数在当前 Bungie API 下**不可用**。2026-10-13 用户定稿的显示层方案是：
      **以官方族级总数为总量、按自算下界比例拆到两难度**（和 == 官方值），
      见 `core.sherpa.build_display_counts` 与 build_card_data_for_member
      里 sherpa_map 那段注释 —— 这也正好修掉了上面那句
      「救赎的边缘从 18 变成 1」的错数。

    保留此函数仅作为口径记录与将来 Bungie 开放官方标记时的现成实现。
    """
    max_players = 6 if kind == KIND_RAID else 3
    result: dict[int, int] = {}
    for row in rows:
        count = 0
        for entry in row.get("entries") or []:
            players = entry.get("player_count")
            if players is None or players < 0:
                continue
            # 不满编 = 在带人
            if players < max_players:
                count += 1
        result[id(row)] = count
    logger.info(
        f"[activity_catalog] 导师局统计 | {kind} | 满编={max_players} | "
        + " | ".join(
            f"{r['name']}={result[id(r)]}" for r in rows if result[id(r)]
        )
    )
    return result


def _format_trial_time(seconds: int | None) -> str:
    """时间试炼的显示格式（用户规格）：< 1h 用 mm:ss，≥ 1h 用 h:mm:ss。"""
    if not seconds or seconds <= 0:
        return "—"
    seconds = int(seconds)
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _row_stats(
    row: dict[str, Any], sherpa_count: int | str | None = None
) -> list[dict[str, str]]:
    """行右侧数据列。突袭/地牢统一**四列**：
    完成次数 / 担任导师 / 全程最短 / 最近一次（2026-09-26 按要求去掉「时间试炼」列，
    色条 蓝/紫/青/橙 由模板画）。

    担任导师（2026-10-14 六次修订 · 用户新规格：无数据显示 0）：
      · ``int``  —— 该难度的人数。有官方族级值的族 = **官方总数按自算比例拆到本行**
                    （自算下界之和超过官方总量时，官方总数全额记在基准难度）；
                    没有官方值的族 = 该难度的**自算下界**；
      · ``None`` —— 该族既没有官方值、该难度也没有自算记录 ⇒ **显示 0**。
    ⚠️ 2026-10-14 用户新规格（原话）：导师列无数据显示 0（以前显示「—」）。
      **这只是显示层口径** —— 判定层三态（CLEARED_BEFORE /
      FIRST_CLEAR_VERIFIED / UNVERIFIABLE）语义完全不变，None 仍然表示
      「没有证据」，绝不是「已验证的 0」。两者靠卡片脚注
      「另 N 项无法判定」区分：无证据的 0 会带这条脚注，真实的 0 不带。
    ⚠️ 2026-10-13 五次修订**取消 `str` 占位语义**（原「重算中」）：卡片层改为等重算
      跑完再出图，重算失败/超时也只显示「—」，绝不出占位文案（用户要求每次输出
      都必须是**完整数据**的图片）。
    ⚠️ 官方值**只作族级总量**参与拆分（两行之和 == 官方值），不再单独挂标签；
      自算值本身仍是**下界**。
    ⚠️ 2026-10-14 用户新规格：None（无数据）**显示 0**（显示层口径，判定层 None
      语义不变、仍表示「没有证据」；无证据的 0 与真实的 0 靠脚注「另 N 项无法判定」
      区分）。绝不因为显示成 0 就把无证据的槽位计入任何贡献。

    - 全程最短：compute_full_run_best 经 PGCR 阶段证据确认的完整全程通关最短值
      （单位秒，非毫秒），**独立于时间试炼指标**，没有有效全程记录显示「—」。
    ⚠️ 「时间试炼」行内列已删，但 `row["trial_seconds"]` 这一项**必须保留**——
      生涯汇总的「最快纪录」格（_summary）用的就是它（官方试炼口径）。
    """
    completed = row.get("completed", 0)
    if sherpa_count is None:
        # 2026-10-14 用户新规格：无数据 ⇒ 显示 0（纯显示层；判定层 None/三态不变）
        sherpa_text = "0"
    elif isinstance(sherpa_count, str):
        sherpa_text = sherpa_count
    else:
        sherpa_text = str(sherpa_count)
    return [
        {"label": "完成次数", "value": str(completed)},
        {"label": "担任导师", "value": sherpa_text},
        {"label": "全程最短", "value": _format_trial_time(row.get("best_seconds"))},
        {"label": "最近一次", "value": row.get("last_played") or "—"},
    ]


def _summary(rows: list[dict[str, Any]], kind: str) -> list[dict[str, str]]:
    completed_total = sum(r.get("completed", 0) for r in rows)
    unique_cleared = len({r["base_name"] for r in rows if r.get("completed", 0) > 0})
    # 最快纪录同样只认时间试炼指标（row["trial_seconds"]）
    trials = [r["trial_seconds"] for r in rows if r.get("trial_seconds")]
    best = min(trials) if trials else 0
    total_seconds = sum(r.get("total_seconds") or 0 for r in rows)  # 通关局时长直加
    label = "突袭" if kind == KIND_RAID else "地牢"
    base_names = {r["base_name"] for r in rows}
    return [
        {"label": f"{label}完成总次数", "value": str(completed_total)},
        {"label": "已通关副本", "value": f"{unique_cleared} / {len(base_names)}"},
        {"label": "最快纪录", "value": _format_trial_time(best)},
        {"label": "累计时长(约)", "value": _format_duration(total_seconds) if total_seconds else "—"},
    ]


async def build_card_data(
    session: AsyncSession, user: User, kind: str
) -> dict[str, Any]:
    """组装 /raid 或 /地牢 卡片的完整数据（绑定用户自己的数据）。

    Raises:
        BungieError: 档案接口 / 活动历史接口失败（插件层转成用户可读的提示）。
    """
    if not user.is_bound:
        raise BungieError("尚未绑定 Bungie 档案")

    access_token = await bungie_api.get_fresh_access_token(session, user)
    return await build_card_data_for_member(
        user.bungie_membership_type or 3,
        user.bungie_membership_id or "",
        user.display_name or "守护者",
        kind,
        access_token=access_token,
    )


async def build_card_data_for_member(
    membership_type: int,
    membership_id: str,
    display_name: str,
    kind: str,
    access_token: str = "",
) -> dict[str, Any]:
    """按**指定档案**组装卡片数据 —— /raid 名字#数字 查别人走这里。

    ⚠️ membership_type / membership_id 必须是目标玩家的值（search_player 返回
    或绑定信息），函数内部绝不回头查 SQLite 当前用户（2026-09-22 勘误）。
    公开数据全程无需 token；传了 token 则同时带授权头。
    """
    theme = THEMES[kind]
    timing.step("build开始")
    rows = await build_catalog(kind)
    timing.step("raid目录")

    character_ids = await bungie_api.get_character_ids(
        membership_type, membership_id, access_token,
    )
    timing.step("character_ids")
    # 历史来源：**只拉一次、带模式过滤**（mode=4 突袭 / 82 地牢）。
    # 服务端先按模式过滤 ⇒ 翻 8 页（2000 条/角色）足够翻到该模式历史的尽头。
    #
    # ⚠️ Round 2 定论（2026-09-26）：**不再叠加 mode=None**。
    #   旧代码拉两遍（mode=4 + mode=None）再按 instanceId 去重，前提是
    #   「mode=None 是全模式 ⇒ 必为 mode=4 的超集」。但本项目 MAX_HISTORY_PAGES=8
    #   （每角色最多 2000 条）把这条前提打破了：mode=None 把突袭条目稀释在全模式流里，
    #   实测每角色的 8 页只够覆盖该角色突袭历史的**一部分** ⇒ 全量大集合去重后
    #   mode=4∪mode=None 里，**只有 1287/1420 的突袭实例同时出现在 mode=None**（即
    #   mode=None 反而是子集）。而 mode=4 因服务端过滤，3 个角色全部「8 页内早停」
    #   ⇒ 它是**完整集**（1420 条）。
    #   ⇒ 保留 mode=4、去掉 mode=None：省掉整整一轮翻页（24 页），突袭覆盖不缩水。
    #   验证口径：mode=4 alone 的 `玩家数据合并完成 | 命中=` 必须仍等于旧值 1293。
    history_raw = await bungie_api.get_activity_history(
        membership_type,
        membership_id,
        character_ids,
        access_token,
        _MODE_OF_KIND[kind],
    )
    timing.step("mode=4")
    # 按 instanceId 去重 —— Bungie 对**同一场活动**的多个 checkpoint 段会重复返回
    # （同一 instanceId 多条），不去重会把「一场」算成多次。与改动前的去重口径**完全一致**。
    seen: set[str] = set()
    history: list[dict[str, Any]] = []
    for entry in history_raw:
        iid = str((entry.get("activityDetails") or {}).get("instanceId") or "")
        if iid and iid in seen:
            continue
        if iid:
            seen.add(iid)
        history.append(entry)
    logger.info(
        f"[activity_catalog] 活动历史就绪 | 源=mode={_MODE_OF_KIND[kind]} | "
        f"原始={len(history_raw)} | 去重后={len(history)}"
    )
    contest_cleared = merge_player_stats(rows, history)
    timing.step("合并")
    # 全程最短：经 PGCR 阶段证据重算（完整全程 + 正常完成 + 人数正常，缺证据不显示）
    await compute_full_run_best(rows, kind)
    timing.step("fullrun")
    # Flawless：突袭/地牢**都**只用 Records 组件 900（state&1==Redeemed），
    # 活动历史 / 死亡数推断彻底弃用（普通完成 ≠ 无暇）。
    # ⚠️ 2026-09-26：把 kind 透传进去 —— 只算这一张卡真正需要的那一侧，
    #   /raid 不再顺带建地牢目录、/地牢 也不再顺带建突袭目录（见 analyze_flawless 注释）。
    record_states = await bungie_api.get_profile_records(
        membership_type, membership_id, access_token=access_token
    )
    timing.step("Records")
    raid_bases = [r["base_name"] for r in rows] if kind == KIND_RAID else None
    dungeon_bases = [r["base_name"] for r in rows] if kind == KIND_DUNGEON else None
    raid_flawless, dungeon_flawless = await analyze_flawless(
        raid_bases, dungeon_bases, record_states, kind=kind
    )
    timing.step("FLAWLESS")
    record_flawless = raid_flawless if kind == KIND_RAID else dungeon_flawless
    # DayOne / Contest：同一份 Profile 组件 900（不额外请求）——
    # 官方「N 小时内完成」成就 + 官方「以竞赛模式/难度完成」成就。
    all_bases = {r["base_name"] for r in rows}
    record_dayone = await analyze_dayone(all_bases, record_states)
    timing.step("DAYONE")
    record_contest = await analyze_contest(all_bases, record_states)
    timing.step("CONTEST")
    extract_special_completions(
        rows, contest_cleared, kind, record_flawless, record_dayone, record_contest
    )
    await _finalize_covers(rows)

    # Metrics 公开组件（导师 + 时间试炼 + 完成数兜底共用同一次请求，缓存 5 分钟）：
    #   - 导师列仅突袭卡；「时间试炼」**已不再是行内列**（2026-09-26 删除），但仍被
    #     生涯汇总的「最快纪录」格使用 → trial_map / row["trial_seconds"] 必须保留
    #   - 失败降级为空表 → 对应列显示「—」，不影响出卡
    trial_map: dict[str, int] = {}
    sherpa_map: dict[str, int] = {}
    metrics = await bungie_api.get_metrics(
        membership_type,
        membership_id,
        access_token=access_token,
    )
    timing.step("Metrics")
    # 导师：取值 = **官方族级总数按自算下界比例拆到两个难度**（用户 2026-10-13 定稿，
    # 见下方「导师列最终取值」块）。
    # 重算一次要抓数百场 PGCR ⇒ 走「永久缓存 + 首次就地等待」：
    #   命中缓存即秒回；未命中则**就地等这一轮跑完**再出图（2026-10-13 五次修订，
    #   用户要求「每次查询输出的图片都必须是完整数据的图片」⇒ 不再出「重算中」占位）。
    sherpa_credits: dict[tuple[str, str], int] = {}
    sherpa_source = "off"
    sherpa_mod = None
    try:
        from core import guardian as guardian_mod
        from core import sherpa as sherpa_mod

        # 任务 3（2026-10-14）：档案里的 credit 新鲜（ACTIVE + 24h + 版本戳相符）
        # ⇒ 直接读档出图，**跳过 get_or_schedule 的就地重算**（首查最长等 600s）；
        # miss / 过期 / 版本不符 ⇒ 回落既有路径（行为与改动前一致）。
        profile_credits = await guardian_mod.read_sherpa_credits(
            membership_type, membership_id, kind
        )
        if profile_credits is not None:
            sherpa_credits = sherpa_mod.credits_to_row_map(profile_credits)
            sherpa_source = "profile"
            logger.info(
                f"[activity_catalog] 导师结果读档案（免重算）| kind={kind} | "
                f"条目={len(sherpa_credits)} | mid={membership_id}"
            )
        else:
            sherpa_credits, sherpa_source = await sherpa_mod.get_or_schedule(
                membership_type, membership_id, kind, access_token
            )
    except Exception as exc:  # noqa: BLE001 - 导师列没数也要出卡
        logger.warning(f"[activity_catalog] 导师重算不可用 | {type(exc).__name__}: {exc}")
    timing.step("sherpa")
    if metrics:
        metric_defs = await manifest_db.list_metric_definitions()
        all_bases = {r["base_name"] for r in rows}
        # 官方「担任导师」指标（组件 1100）：突袭 16 个族有；地牢只有
        # 平衡 / 分离教义 / 晚星之主 三个族有（Manifest 实测）。
        # ⚠️ 该指标是**副本族级**、每副本仅一条、指标名不带难度；Manifest 原文是
        #    「带领完成首次『X』的守护者总人数」。穷尽核查（Manifest + 全部组件 +
        #    Records + 官方 schema）确认 Bungie 侧**不存在分难度的导师数据**。
        # ⇒ 用户定稿（2026-10-13，勿再改回）：
        #    这个族级值**就是该副本两个难度之和**，卡片以它为总量、
        #    按 `sherpa.build_display_counts` 的自算下界比例拆到两难度。
        #    拆完两行之和 == 官方值 ⇒ 不会出现「同族两行同一个数」的旧事故，
        #    也不会出现「地牢大部分行没数」的旧事故（没官方值的族退回自算下界）。
        sherpa_map = extract_sherpa_by_raid(metrics, metric_defs, all_bases)
        trial_map = extract_time_trials(metrics, metric_defs, all_bases)
        # 生涯完成数兜底：已删除角色的通关历史拿不到，Metrics 的「完成数」指标
        # 是账号级总数。⚠️ 指标是**副本族级**（不分难度）——绝不能再对每行都
        # max(历史, 指标)，否则标准和大师被同族总数覆盖成一样（2026-09-22 勘误，
        # 实测梦魇根源真实计数 标准73/大师2 曾双双显示 75）。只在「该副本所有
        # 难度行的历史都是 0」（删角色黑洞）时，把族总数挂到标准行/首行。
        clear_map = extract_clear_counts(metrics, metric_defs, all_bases)
        if clear_map:
            groups: dict[str, list[dict[str, Any]]] = {}
            for row in rows:
                groups.setdefault(row["base_name"], []).append(row)
            for base_name, group in groups.items():
                metric_clears = clear_map.get(base_name)
                if not metric_clears:
                    continue
                if any(r.get("completed", 0) > 0 for r in group):
                    continue  # 有历史 → 历史本身就是按 activityHash 精确口径，不动
                target = next(
                    (r for r in group if r["canon"] == "标准"), group[0]
                )
                target["completed"] = metric_clears
                logger.info(
                    f"[activity_catalog] {base_name} | 全难度无历史（删角色黑洞），"
                    f"完成数用 Metrics 族指标兜底 → {metric_clears}（挂标准行）"
                )
    for row in rows:
        row["trial_seconds"] = trial_map.get(row["base_name"])

    # ---------------------------------------------------------------------
    # 导师列最终取值（2026-10-13 三次修订 · 用户定稿）
    # ---------------------------------------------------------------------
    # 口径：**官方族级总数 = 该副本两个难度之和**，卡片以它为总量、
    #       按**自算下界**的比例拆到两行（和恒等于官方值）。
    # 依据：官方「担任导师」指标 Manifest 原文是「带领完成首次『X』的守护者总人数」，
    #       是**副本族级**（每副本一条、不带难度）；穷尽核查（Manifest 全部
    #       DestinyMetricDefinition / 组件 100~1300 / 7906 条 Record / 官方 schema）
    #       确认 Bungie 侧**不存在**分难度的导师数据 ⇒ 只能自己拆。
    # 用户明确授权（原话）：「突袭模块的导师次数可以拿官方做参考，官方的次数是一个
    #       副本 2 个难度的总合」+「两个难度的导师总数是 18」⇒ 这是对第三阶段 §二
    #       「永不按比例拆分」的一次**显式例外**，只放宽「拆分」这一条：
    #         · 两行之和 = 官方值（**不是** 官方值 + 自算值）；
    #         · 自算值本身照旧是**下界**，不因拆分被当成精确值；
    #         · 官方值不再单独挂一遍标签（旧「官方族级 N」已删，避免同数重复）。
    # 没有官方值的族（地牢多数）⇒ 退回纯自算下界，没有证据显示 0
    # （2026-10-14 用户新规格；判定层仍是无证据，脚注「另 N 项无法判定」区分）。
    sherpa_display: dict[tuple[str, str], int] = {}
    if sherpa_mod is not None and sherpa_credits:
        sherpa_display = sherpa_mod.build_display_counts(
            rows, sherpa_credits, sherpa_map
        )

    # ⚠️ 2026-10-13 五次修订（用户要求）：**不再有「重算中」占位**。
    #    用户原话「不要显示重算中……每次查询输出的图片都应该完整数据的图片」。
    #    `get_or_schedule` 现在**等重算跑完**才返回 ⇒ 这里的 `sherpa_credits`
    #    要么是完整结果、要么是空（重算失败/超时）。空的时候列里显示 0
    #    （2026-10-14 用户新规格：无数据显示 0；判定层仍是无证据，脚注区分）。
    #    **绝不显示占位文案**。
    def _sherpa_of(row: dict[str, Any]) -> int | None:
        return sherpa_display.get((row["base_name"], row["canon"]))

    # profile = GuardianProfile 档案直读（任务 3，与 cache 等价：都是完整结果，
    # 只是来源不同；脚注口径一致）
    if sherpa_source in ("cache", "profile"):
        for row in rows:
            official = sherpa_map.get(row["base_name"])
            recalc = sherpa_credits.get((row["base_name"], row["canon"]))
            shown = sherpa_display.get((row["base_name"], row["canon"]))
            if shown is None and official is None and recalc is None:
                continue
            logger.info(
                f"[SHERPA-RECON] {row['name']} | 官方族级总数(拆分总量)="
                f"{'—' if official is None else official}"
                f" | 自算(按难度,下界,拆分权重)={'—' if recalc is None else recalc}"
                f" | 担任导师列显示={shown}"
            )
    else:
        logger.warning(
            f"[activity_catalog] 导师重算未就绪（来源={sherpa_source}）⇒ "
            f"导师列按「无数据」出图（显示 0），kind={kind}"
        )
    logger.info(
        f"[activity_catalog] 导师列口径 | kind={kind} | 出行数="
        f"{len(sherpa_display)} | 官方族级族数={len(sherpa_map)} | 来源={sherpa_source}"
    )

    # 导师列的口径标注（§十：让人一眼知道这数字是什么口径）
    #   · 有官方值的族 = 官方族级总数按自算比例拆到两难度（和 = 官方值）；
    #   · 没有官方值的族 = 纯自算下界（有据可查、可能偏小），没有证据显示 0
    #     （2026-10-14 用户新规格；判定层该槽位仍是「无证据/UNVERIFIABLE」，
    #      绝不是「已验证的 0」）。
    # 无法判定的记录只作**诊断信息**（这里给条数，明细在日志与审计 JSONL 里），
    # 绝不混进正向贡献；无证据的 0 与真实的 0 靠这条脚注区分。
    sherpa_note = ""
    if sherpa_source in ("cache", "profile"):
        sherpa_note = " · 导师列=官方族级总数按自算比例拆分"
        try:
            payload = await sherpa_mod.get_credits(membership_type, membership_id, kind)
            unknown = int((payload or {}).get("unverifiable") or 0)
            if unknown:
                sherpa_note += f" · 另 {unknown} 项无法判定"
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[activity_catalog] 导师诊断读取失败（忽略）| {exc}")
    elif sherpa_source != "off":
        # 重算失败 / 超时（"error"）—— 明说不可用，而不是留一句会被误读成
        # 「这人没带过人」的通用文案。
        sherpa_note = " · 导师列暂不可用（重算失败）"
    # ⚠️ 页脚宽度受限：卡片 800px、左右各 28px 内边距 ⇒ 可用 744px、字号 13px。
    #    左半句「机灵大哥 · 数据来自 Bungie API」约 209px，
    #    所以右侧文案必须**压在 ~500px 以内**，否则 flex 会换行、把卡片顶高一截。
    #    原来那句 `· all difficulties`（约 175px）与 P4 后的「每行就是某个难度」重复，
    #    在有导师注记时让位给注记；没有注记时保持原文案不变。
    footer_right = f"{kind.upper()}{sherpa_note or ' · all difficulties'}"

    # 顶部 banner 改名片样式：徽章 secondaryIcon 铺底 + 光等 / 守护者等级 / 上次在线。
    # 2026-09-22 起这段逻辑下沉到 core/player_stats.build_player_banner ——
    # /智谋、/生涯、/称号 三张卡共用同一份，避免抄几遍后各自漂移。
    banner = await player_stats.build_player_banner(
        membership_type, membership_id, display_name, access_token
    )
    timing.step("banner")

    completed_total = sum(r.get("completed", 0) for r in rows)
    logger.info(
        f"[activity_catalog] 卡面汇总 | {kind} | 行数={len(rows)} | "
        f"副本数={len({r['base_name'] for r in rows})} | 完成合计={completed_total} | "
        f"游玩合计={sum(r.get('plays', 0) for r in rows)}"
    )
    chips = [
        f"共 {len({r['base_name'] for r in rows})} 个{theme['section_title'][:2]}",
        f"完成 {completed_total} {theme['unit']}",
    ]
    if completed_total == 0:
        subtitle = theme["empty_tip"]
    else:
        subtitle = theme["subtitle"]

    data: dict[str, Any] = {
        "title": banner["name"] or display_name or "守护者",
        "subtitle": subtitle,
        "chips": chips,
        "screenshot_src": "",
        "banner_emblem_src": banner["banner_emblem_src"],
        "player_meta": banner["player_meta"],
        "section_title": theme["section_title"],
        "rows": [
            {
                "name": row["name"],
                # 拆分字段（第十五次修订）：模板用「副本名 + 独立难度徽章」渲染，
                # 避免「名字：难度」整串被 ellipsis 截断。缺失时模板回退到 name。
                "name_base": row.get("name_base") or row["name"],
                "difficulty": row.get("difficulty") or "",
                "difficulty_tier": row.get("difficulty_tier") or row.get("canon") or "",
                "tags": row.get("tags") or [],
                "cover_src": row.get("cover_src", ""),
                # 合并行（众神殿）的多张封面；普通行只有一张（或空）
                "cover_srcs": row.get("cover_srcs") or ([row["cover_src"]] if row.get("cover_src") else []),
                "stats": _row_stats(row, _sherpa_of(row)),
                "played": row.get("completed", 0) > 0,
            }
            for row in rows
        ],
        "summary": _summary(rows, kind),
        "footer_left": "机灵大哥 · 数据来自 Bungie API",
        "footer_right": footer_right,
    }
    return data


def _current_command_text(cmd_label: str, arg_text: str) -> str:
    """卡片引导行要回显的「指令原文」（2026-10-14 第七/八次修订）。

    优先取**当前消息正文** —— 最忠实：用户发的是「/生涯 玩家#1234」就拿这一整串，
    连大小写和别名（如「/突袭」）都和用户敲的一模一样。
    取不到（CLI / 定时任务 / 桩事件没有正文）时用 `/{cmd_label} {arg_text}` 兜底 ——
    复用本函数既有的 `cmd_label` 参数，**不新增重复参数**。
    """
    from core import guardian_card

    ctx = guardian_card.current_event()
    if ctx is not None:
        try:
            raw = str(ctx[1].get_plaintext() or "").strip()
        except Exception:  # noqa: BLE001 - 取不到正文就走兜底
            raw = ""
        if raw:
            return raw
    label = str(cmd_label or "").strip()
    arg = str(arg_text or "").strip()
    if not label:
        return ""
    return f"/{label} {arg}".strip()


async def resolve_card_target(
    arg_text: str, qq_id: str, kind: str, cmd_label: str
) -> dict[str, Any]:
    """解析查询目标：带玩家名 → search_player；空 → 自己的绑定档案。

    返回 {membership_id, membership_type, display_name, access_token}，
    并附带三个建档状态字段供调用方决定「要不要出数据图」：

      · ``profile_action`` —— `guardian.ensure_profile` 的 action
        （created/rebuilding/building/refreshing/active/error/none）；
      · ``data_pending``   —— action 是否表示「档案还在建 ⇒ 数据没就绪」
        （`guardian.is_data_pending`）。**为 True 时不要出数据图**：构建中的导师列
        必然读不到，出图就是给用户看一列假 0（2026-10-14 用户规格）；
      · ``building_card_sent`` —— 本轮建档卡片是否真的发出去了（用于「卡片因去重
        没发出去时补一句纯文本」的兜底，避免用户一条回复都收不到）；
      · ``progress_replied``   —— 是否回了一句**引用回复**「正在建档，请稍等」
        （2026-10-14 第七/八次修订：档案 BUILDING 期间用户又来查时的答复，
        60 秒防刷屏；与建档卡片互斥，一次查询只会走其中一条）；
      · ``push_queued``    —— 「建档完成后补推数据图」是否已入队（2026-10-14 第四次
        修订，**第七/八次修订收窄**）。只有注册过 builder 的 kind 才入队
        （见 core/pending_push）⇒ 目前**只有 /raid 与 /地牢**：
        这两个模块的数据图依赖档案里的导师数据，值得等；其余模块不依赖建档数据，
        建好后用户重发指令就是秒出图，让它们等 6 分钟是纯变慢 ⇒ 不自动补图。

    查别人时三个档案字段全部来自 search_player 返回值（公开数据无 token）；
    查自己时来自绑定表 —— 两条路绝不混用（2026-09-22 勘误：查别人曾错拿自己的数据）。

    GuardianProfile：解析成功即确保档案存在（毫秒级建档 + 后台补全 + 刷
    last_query_at），用户零额外等待（见 core/guardian.py）。
    """
    from core.bungie_api import search_player

    arg_text = (arg_text or "").strip()
    result: dict[str, Any]
    if not arg_text:
        from core.database import get_session, get_user

        async with get_session() as session:
            user = await get_user(session, qq_id)
            if user is None or not user.is_bound:
                raise BungieError("尚未绑定 Bungie 档案，请先发 /绑定 完成授权")
            access_token = await bungie_api.get_fresh_access_token(session, user)
            result = {
                "membership_id": user.bungie_membership_id or "",
                "membership_type": user.bungie_membership_type or 3,
                "display_name": user.display_name or "守护者",
                "access_token": access_token,
            }
    else:
        target = await search_player(arg_text)
        logger.info(
            f"[{cmd_label}] 查询目标 | {target['display_name']} | "
            f"{target['membership_id']} | {target['membership_type']}"
        )
        result = {
            "membership_id": target["membership_id"],
            "membership_type": target["membership_type"],
            "display_name": target["display_name"],
            "access_token": "",
        }

    # 建档钩子放在两个 return 汇合之后、session 已关闭处：避免与绑定表读会话
    # 抢同一把写锁；ensure_profile 自身永不抛异常（内部兜底），失败只记日志。
    from core import guardian, guardian_card

    action = (
        await guardian.ensure_profile(
            result["membership_type"],
            result["membership_id"],
            display_name=result["display_name"],
            access_token=result.get("access_token", ""),
            trigger=cmd_label or kind,
        )
    ).get("action")

    # 把建档状态交给调用方：**数据没就绪就不要出数据图**（2026-10-14 用户规格
    # 「第一次查询给出的导师数据是 0 …… 必须弄好后才给图」）。
    # 判定与理由见 core/guardian.is_data_pending 的注释（构建中导师列必然读不到，
    # 因为构建任务占着 sherpa._inflight 的同一把键 ⇒ scan 直接返回空结果）。
    result["profile_action"] = action
    result["data_pending"] = guardian.is_data_pending(action)

    # 「指令原文」给卡片引导行回显（如「/生涯 玩家#1234」，见 _current_command_text）。
    command_text = _current_command_text(cmd_label, arg_text)

    # 建档图片卡片 /「正在建档，请稍等」（2026-10-14 第七/八次修订）
    # ------------------------------------------------------------------
    # **按被查询目标**发卡 —— 查别人时本地新建的是那个人的档案，卡片必须写他的名字
    # （第一版只看「自己绑定档案」的状态，查别人永远不出卡）。
    #
    #   · created / rebuilding = 本次**真的拉起了**全量构建 ⇒ 发**完整建档卡片**；
    #   · building（或本轮卡片已发过）⇒ 用**引用回复**回一句「正在建档，请稍等」，
    #     **不再发第二张完整卡片**（60 秒防刷屏，见 guardian.take_progress_hint_slot）。
    #
    # 判定「本轮已发过」就是复用既有的卡片占坑 KV：占不到坑 = 本轮已经发过。
    # 这样也顺带覆盖了「两个人先后查同一个新玩家」—— 第二个人收到进度提示而不是重复卡片。
    #
    # ⚠️ 第十一次修订（2026-10-14，用户规格「只需要一次，就是在数据出来后回复，
    #    然后这个回复就是@发指令的这个人」）：**push 类指令（注册过 builder，
    #    即 /raid、/地牢）不发建档卡片、也不发进度提示** —— 那次查询的唯一回复
    #    就是建档完成后的**带 @ 数据图**（core/pending_push 主动发出；失败则落库，
    #    用户下次发 /raid·/地牢 时带 @ 补发）。非 push 类指令的卡片不依赖档案、
    #    没有「数据出来后发图」这回事，保持原行为（卡片 + 进度提示）。
    from core import pending_push as _pending_push

    result["building_card_sent"] = False
    result["progress_replied"] = False
    if action in ("created", "rebuilding", "building") and not _pending_push.has_builder(
        kind
    ):
        scene = guardian_card.scene_of_action(action)
        # 场景话术：绑定回调拉起的构建说「已绑定成功」，其余说「第一次查询需要建档」。
        # 为什么要单独记号：action="building" 既可能是「自己刚绑定」，也可能是
        # 「别人先查了这个目标」——从 action 分不出来（见 guardian.mark_bind_hint）。
        if await guardian.has_bind_hint(
            result["membership_type"], result["membership_id"]
        ):
            scene = "bind"
        result["building_card_sent"] = await guardian_card.maybe_send_building_card(
            result["membership_type"],
            result["membership_id"],
            result["display_name"],
            scene=scene,
            command_text=command_text,
        )
        if not result["building_card_sent"]:
            # 本轮建档卡片已发过（典型：用户等不及又查了一次）⇒ 引用回复一句进度，
            # 既不重复发卡、也不静默。60 秒内不重复提示。
            result["progress_replied"] = (
                await guardian_card.maybe_reply_building_progress(
                    result["membership_type"],
                    result["membership_id"],
                    result["display_name"],
                    qq_id=str(qq_id),
                )
            )

    # 「建档完成后补推数据图」入队（2026-10-14 第四次修订，用户规格：
    # 「假设我用 /raid 查询其他人的数据，建档，然后完成后，把这个数据图片发出来，
    #   而不是什么都不发」）。
    # 放在**通用层**：任何 kind 只要注册过 builder（见 core/pending_push）就自动接入，
    # 插件侧零改动；没注册的 kind（卡片不依赖档案的指令）不入队、行为完全不变。
    result["push_queued"] = False
    if result["data_pending"]:
        from core import pending_push

        result["push_queued"] = await pending_push.enqueue(
            kind=kind,
            label=cmd_label,
            arg=arg_text,
            membership_type=result["membership_type"],
            membership_id=result["membership_id"],
            display_name=result["display_name"],
            access_token=result.get("access_token", ""),
        )
    return result


async def build_card_data_for_qq(qq_id: str, kind: str) -> dict[str, Any]:
    """插件入口：按 openid 取绑定用户并组装卡片数据。

    与 build_card_data 的差别只在「自己开 session」，方便两个插件共用。
    """
    from core.database import get_session

    async with get_session() as session:
        user = await get_user(session, qq_id)
        if user is None or not user.is_bound:
            raise BungieError("尚未绑定 Bungie 档案，请先发 /绑定 完成授权")
        return await build_card_data(session, user, kind)
