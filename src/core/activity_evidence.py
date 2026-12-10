# -*- coding: utf-8 -*-
"""机灵大哥 · 活动「完成证据」分类（第三阶段 P0-B）。

问题
----
第二阶段已经证明：PGCR 里**没有**任何 encounter / boss / checkpoint 字段 ——

    · PGCR 顶层字段实测只有 8 个：
      ``activityDetails / activityDifficultyTier / activityWasStartedFromBeginning /
      entries / period / selectedSkullHashes / startingPhaseIndex / teams``；
    · ``startingPhaseIndex`` 在 12 个副本（含 94s / 162s 的检查点局）里**恒为 0**；
    · ``activityWasStartedFromBeginning`` 与时长**无相关性**（9790s 的长局也是 False）；
    · ``activityDifficultyTier`` 实测对同一副本的标准 / 大师**返回同一个值**
      （玻璃拱顶标准与大师都是 -1）⇒ 它**不是难度字段**，不能拿来判难度；
    · 检查点局与主体局**共用同一个 directorActivityHash**。

所以「这一局是不是完整副本通关」在 Bungie 数据里**不可判定**。本模块不猜，
而是把活动**分成若干类**，逐类给出「哪些证据可用、为什么拒绝判定」：

    ``full_clear_capable``  普通突袭 / 地牢：``completed == 1`` 可作为该副本的完成事实。
    ``single_encounter``    已知单遭遇 / 独立活动（众神殿各入口）：``completed == 1``
                            只证明「打赢了这个首领」，**不能**当作完整副本完成。
    ``variant_uncertain``   活动变体、难度或完成语义不确定 ⇒ 一律 UNVERIFIABLE。
    ``needs_extra_data``    需要额外数据源（如 RaidHub 的 encounter 数据）才能确认
                            最终通关 ⇒ 一律 UNVERIFIABLE。

⚠️ 保守原则：无法确认的一律 ``UNVERIFIABLE``（既不当新人也不当老手），
但**不因此排除**已有可靠证据的普通副本 / 尾王检查点通关 —— 业务规则明确
「尾王检查点成功通关可以计入，不要求从头打完整场」，而检查点与完整通关在本项目
采用的证据口径下**一致**（都以 ``completed == 1`` 为准），所以不需要区分。

证据来源（全部为实测，无杜撰）
------------------------------
· Manifest ``DestinyActivityDefinition``：``activityTypeHash`` / ``activityModeTypes`` /
  ``directActivityModeType`` / ``activityLightLevel`` / ``isPlaylist``。
· PGCR 顶层字段全集（见上，实测 8 个）。
· 组件 1100 指标名：众神殿对应的是**遭遇战级**的「众神殿遭遇战完成数 / 导师」
  （不是「XX 副本完成数」）。
"""
from __future__ import annotations

from typing import Any

FULL_CLEAR_CAPABLE = "full_clear_capable"
SINGLE_ENCOUNTER = "single_encounter"
VARIANT_UNCERTAIN = "variant_uncertain"
NEEDS_EXTRA_DATA = "needs_extra_data"

# 理由码（进日志 / reason_hist）
R_SINGLE_ENCOUNTER = "single_encounter_activity"
R_VARIANT_UNCERTAIN = "activity_variant_uncertain"
R_NEEDS_EXTRA = "needs_extra_data_source"

# ---------------------------------------------------------------------------
# 已分类的活动（证据逐条写在 evidence 里）
# ---------------------------------------------------------------------------
# ⚠️ 这里**只登记有明确证据的例外**；目录里的其余活动一律按 full_clear_capable 处理
#    （理由：Manifest 的 activityTypeHash 明确归属突袭 / 地牢，PGCR 的 completed==1
#    可用；且没有任何证据表明它们是单遭遇活动）。
_KNOWN: dict[str, dict[str, Any]] = {
    # ⚠️ 2026-10-13 五次修订：众神殿 3 个入口在目录里**已合并成一行「众神殿」**
    #    （用户规格），所以分类登记也以合并后的 base_name 为准。下面 3 条长名
    #    保留作**证据留档**（它们不再是目录里的行名）。
    "众神殿": {
        "class": SINGLE_ENCOUNTER,
        "evidence": (
            "3 个入口（革命暴动首领 / 超越摩格斯 / 辉煌卡鲁斯）合并后的族名。"
            "Manifest: activityTypeHash=2043403989(突袭) 但 activityModeTypes=None、"
            "directActivityModeType=None、activityLightLevel=0；PGCR 顶层多出 "
            "selectedSkullHashes（仅众神殿出现）；对应 career 指标是**遭遇战级**的"
            "「众神殿遭遇战完成数」（hash 628803538）/「众神殿遭遇战导师」"
            "（hash 3043654438）。单遭遇活动 ⇒ 不参与副本首次通关闭合，"
            "导师列走官方族级指标（实测本账号 = 28）。"
        ),
    },
    "众神殿：革命暴动首领": {
        "class": SINGLE_ENCOUNTER,
        "evidence": (
            "Manifest: activityTypeHash=2043403989(突袭) 但 activityModeTypes=None、"
            "directActivityModeType=None、activityLightLevel=0；PGCR 顶层多出 "
            "selectedSkullHashes（仅众神殿出现）；对应 career 指标是**遭遇战级**的"
            "「众神殿遭遇战完成数 / 众神殿遭遇战导师」。单遭遇活动。"
        ),
    },
    "众神殿：超越摩格斯": {
        "class": SINGLE_ENCOUNTER,
        "evidence": (
            "Manifest: activityTypeHash=2043403989(突袭) 但 activityModeTypes=None、"
            "directActivityModeType=None、activityLightLevel=0；PGCR 顶层多出 "
            "selectedSkullHashes；对应 career 指标是**遭遇战级**的「众神殿遭遇战完成数 / "
            "众神殿遭遇战导师」。单遭遇活动。"
        ),
    },
    "众神殿：辉煌卡鲁斯": {
        "class": SINGLE_ENCOUNTER,
        "evidence": (
            "Manifest: activityTypeHash=2043403989(突袭) 但 activityModeTypes=None、"
            "directActivityModeType=None、activityLightLevel=0；PGCR 顶层多出 "
            "selectedSkullHashes；对应 career 指标是**遭遇战级**的「众神殿遭遇战完成数 / "
            "众神殿遭遇战导师」。单遭遇活动。"
        ),
    },
}


def classify(base_name: str) -> str:
    """活动 base_name → 完成证据类别。未登记 ⇒ full_clear_capable。"""
    entry = _KNOWN.get(base_name)
    if entry:
        return str(entry["class"])
    return FULL_CLEAR_CAPABLE


def evidence_of(base_name: str) -> str:
    entry = _KNOWN.get(base_name)
    if entry:
        return str(entry["evidence"])
    return (
        "Manifest activityTypeHash 明确归属突袭 / 地牢；PGCR completed==1 可作为"
        "本场完成事实（尾王检查点与完整通关在本口径下一致）。无相反证据。"
    )


def allows_credit(base_name: str) -> bool:
    """该活动是否允许产生导师贡献（只有 full_clear_capable 允许）。"""
    return classify(base_name) == FULL_CLEAR_CAPABLE


def reason_of(base_name: str) -> str:
    return reason_of_class(classify(base_name))


def reason_of_class(cls: str) -> str:
    """活动类别 → 理由码（full_clear_capable 无理由码）。"""
    if cls == SINGLE_ENCOUNTER:
        return R_SINGLE_ENCOUNTER
    if cls == VARIANT_UNCERTAIN:
        return R_VARIANT_UNCERTAIN
    if cls == NEEDS_EXTRA_DATA:
        return R_NEEDS_EXTRA
    return ""


def all_known() -> dict[str, dict[str, Any]]:
    return dict(_KNOWN)


# ---------------------------------------------------------------------------
# 难度归属的确定性（第三阶段 P1-B / P4）
# ---------------------------------------------------------------------------
# 目录行只可能落在这些规范难度名上（activity_catalog._canon_of 的产物）。
#
# ⚠️ 2026-10-13 P4（用户规格）：「所有副本都只有 2 个难度：标准/传说 与
#    大师/巅峰，其他都不需要」⇒ 规范难度名收敛为 **标准 / 大师**。
#    activity_catalog.build_catalog 已在**建行阶段**把 canon ∉ 这两个的
#    （专家 / 探索者 / 探索者（匹配）/ 永恒 / 最后通牒 / 等级NN / 首领名）
#    整条跳过 —— 它们连行都不会出现，因此也就没有槽位、不产生贡献。
#    本函数保留为**第二道闸门**：任何绕过目录直接构造的槽位，
#    canon 不在这两个里就仍然判为 `variant_uncertain` ⇒ UNVERIFIABLE。
#
# ⚠️ 明确**不**用 activityLightLevel 推断难度顺序（光等在光能重置后会失真：
#    救赎的边缘标准 / 玻璃拱顶大师 / 深渊机灵大师 的 light 全是 0）。
# ⚠️ 明确**不**用 PGCR 的 activityDifficultyTier 判难度（实测它对同一副本的
#    标准与大师返回同一个值，玻璃拱顶两者都是 -1）。
KNOWN_DIFFICULTIES: tuple[str, ...] = ("标准", "大师")


def difficulty_certain(canon: str) -> bool:
    return canon in KNOWN_DIFFICULTIES


def classify_slot(base_name: str, canon: str) -> str:
    """槽位级活动类别：活动本身类别 + 难度确定性。"""
    cls = classify(base_name)
    if cls == FULL_CLEAR_CAPABLE and not difficulty_certain(canon):
        return VARIANT_UNCERTAIN
    return cls
