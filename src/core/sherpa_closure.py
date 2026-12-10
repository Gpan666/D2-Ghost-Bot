# -*- coding: utf-8 -*-
"""机灵大哥 · 副本族「生涯完成数闭合」规则注册表（第三阶段 P0）。

为什么需要这个模块
------------------
:mod:`core.sherpa_verify` 的 ``FIRST_CLEAR_VERIFIED`` 建立在一个等式上：

    W（窗口内该副本族 completed==1 的次数） == C（组件 1100 的生涯完成数）
        ⇒ 他这辈子的通关全在窗口里
        ⇒ 窗口里没看到他更早通关 = 他真的没通关过

这个推理**只在下面全部成立时**才有效：

    1. W 与 C 的活动范围完全一致；
    2. W 与 C 的「完成」定义一致（同一批活动、同一套难度口径）；
    3. 所有角色的历史都覆盖到了，没有漏页、没有重复计数；
    4. 副本族的所有难度/变体归并正确；
    5. 单遭遇 / 独立活动（众神殿等）没有混进普通副本完成数；
    6. C 的指标映射正确（没有把名字相似、语义不同的指标合并）；
    7. 该指标包含全部难度。

第二阶段**默认这 7 条都成立**——那是一个未经证实的假设。第三阶段实测把它证伪了：

    真实缓存 812 份队友历史里，「W > C」在多个副本族上反复出现，且已用**实时 API
    逐条复核**（例：玩家 4611686018491266150 的「最后一愿」在窗口内实测 15 次
    completed==1，而官方 career 指标只有 14）⇒ 两套「完成」定义**确实不一致**。
    这类副本族一旦闭合，就会把「其实早就通关过的人」判成新人。

所以本模块的做法是：**按副本族逐个登记闭合规则的适用状态**，
默认 ``UNVALIDATED``（不可闭合），只有拿到可复现证据的副本族才升到 ``SUPPORTED``。

三态（**族级登记状态**；真正决定单个槽位能否闭合的是它 + 该玩家自己的 W/C）
----
``SUPPORTED``    证据充分（指标存在、映射唯一、实测从未出现 W > C，且 W == C 的
                 样本量足够）。
``UNVALIDATED``  指标存在、也没观测到 W > C，但样本量不足以支撑结论。
``UNSUPPORTED``  已证明不可闭合：无指标 / 实测出现 W > C（定义不一致）/ 活动本身是
                 单遭遇活动。

⚠️ **2026-10-13 三次修订：状态不再是「整族一票否决」**
-----------------------------------------------------
上面三态只描述「族级证据」，**不直接等于「该族全部槽位一律 UNVERIFIABLE」**。
是否在**族级**封禁，改由 :func:`family_closure_block` 判定，只有三类仍在族级封禁：
无指标 / 单遭遇 / 注册表缺失；其余（含 ``defs_mismatch``、证据不足）**降级到逐槽位**，
由 :func:`core.sherpa_verify.judge` 用**该玩家自己的** W 与 C 定夺。

原因见 :func:`family_closure_block` 的注释（线上实测：整族封禁把 19 个突袭族里的
14 个全部清零，而没被封的族算出来与官方几乎吻合 ⇒ 是粒度错了，不是方法错了）。

注册表来源
----------
``src/core/sherpa_closure_rules.json``（由 ``_audit_closure.py`` 依据真实数据生成，
含验证账号、观测计数与失败原因）。文件缺失或损坏 ⇒ **全部按 UNVALIDATED 处理**
（安全方向：宁可全判「无法确认」，也不造假数）。

⚠️ 改判定标准前先读这里：本模块的存在就是为了**不让「W == C」单独成为结论**。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from nonebot.log import logger

from core.cache_versions import REGISTRY_VERSION
# ---------------------------------------------------------------------------
# 三态（对外契约）
# ---------------------------------------------------------------------------
SUPPORTED = "SUPPORTED"
UNVALIDATED = "UNVALIDATED"
UNSUPPORTED = "UNSUPPORTED"

# ---------------------------------------------------------------------------
# 不可闭合的理由码（进日志 / reason_hist）
# ---------------------------------------------------------------------------
R_NO_METRIC = "no_career_metric"          # 该副本族没有可用的生涯完成数指标
R_DEFS_MISMATCH = "defs_mismatch"         # 实测 W > C：两套「完成」定义不一致
R_SINGLE_ENCOUNTER = "single_encounter"   # 活动本身是单遭遇 / 独立活动
R_INSUFFICIENT = "closure_unvalidated"    # 指标在、无 W>C，但证据量不足
R_RULE_MISSING = "closure_rule_missing"   # 该副本族未登记（默认 UNVALIDATED）

# 生成注册表时的判定阈值
#   MIN_EQUAL_EVIDENCE —— 至少要有这么多份「W == C」的样本，才认为该族的窗口
#   「有能力覆盖完整生涯」，进而把「从未出现 W > C」当作正面证据。
#   低于此数 ⇒ UNVALIDATED（不够，不是不行）。
MIN_EQUAL_EVIDENCE = 20

#   MAX_DEFS_MISMATCH_OBSERVATIONS —— 容忍几例「W > C」。
#   默认 **0**：只要实测出现过一次 W > C，就把该族的**族级状态**记为
#   ``UNSUPPORTED / defs_mismatch``（表示「这个族的证据不足以证明定义一致」）。
#
#   ⚠️ 2026-10-13 三次修订后，这个状态**不再导致整族槽位被封禁** ——
#      :func:`family_closure_block` 把 ``defs_mismatch`` 降级为**逐槽位判定**：
#      只有**该玩家自己** W > C 时他的那一槽位才不可判定，W == C 的照常闭合。
#      实测（目标账号）该改动把突袭侧可用槽位从 220 / 938 提到接近全量，
#      且没被封的族原本就与官方吻合（梦魇根源 14 == 官方 14）。
#      所以这里保留阈值 0 只影响**诊断标签**，不再影响卡片数字。
#
#   ⚠️ 实测（**773 个账号**离线全量样本，P4 口径之后）里仍有 19 个族被这条卡住，
#      其中 克洛塔的末日 / 永恒沙漠 / 门徒誓约 **只差 1 例**（gt 均为 1，
#      eq 分别 375 / 205 / 406）。形态几乎全是 `W = C + 1`：
#      某一场完成被活动历史计入、却不被生涯指标计入。
#      其中两类成因已被**定位并修掉**（留在状态标签上，供后续复核）：
#        · P3：非难度变体（专家 / 探索者 / 探索者（匹配）/ 最后通牒 / 永恒）
#          **不被族级指标统计**，却曾被并进标准/大师行 ⇒ 凭空造出 W > C。
#          该修复让 深渊机灵 / 守望者尖塔 / 国王的陨落 三族 gt 归零并转为 SUPPORTED。
#        · P4：难度规范名收敛为 标准/大师 两档（巅峰 → 大师、传说 → 标准），
#          非难度后缀整条不显示（见 `activity_catalog._SUFFIX_CANON`）。
#          受控 A/B（同一份 1064 条 prior 样本，仅换口径）证明：
#          **30 个族的状态变化为 0**，唯一差异是 克洛塔的末日 把 24 场「传说」
#          计入标准行后 eq 304→375、lt 147→76（闭合证据显著变强）。
#      剩下的是**真实的两套定义差异**（Bungie 未公布定义，无法进一步归因）——
#      现在不再整族封禁，而是交给逐槽位判定兜住。
MAX_DEFS_MISMATCH_OBSERVATIONS = 0

# 注册表版本：结构一变就 +1 —— 常量已集中在 core/cache_versions.py，
# 这里通过上面的 import 直接暴露为 `sherpa_closure.REGISTRY_VERSION`（语义不变）。

_RULES_FILE = Path(__file__).with_name("sherpa_closure_rules.json")

_registry: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# 注册表装载
# ---------------------------------------------------------------------------
def _load() -> dict[str, Any]:
    """装载注册表（进程内缓存一次）。任何异常都退化为「空表 = 全部 UNVALIDATED」。"""
    global _registry
    if _registry is not None:
        return _registry
    empty: dict[str, Any] = {"version": REGISTRY_VERSION, "families": {}, "loaded": False}
    try:
        raw = json.loads(_RULES_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        logger.warning(
            f"[sherpa_closure] 闭合规则注册表缺失（{_RULES_FILE.name}）"
            f"⇒ 所有副本族按 UNVALIDATED 处理"
        )
        _registry = empty
        return _registry
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[sherpa_closure] 闭合规则注册表解析失败 ⇒ 全部 UNVALIDATED | {exc}")
        _registry = empty
        return _registry
    if not isinstance(raw, dict) or not isinstance(raw.get("families"), dict):
        logger.warning("[sherpa_closure] 闭合规则注册表结构异常 ⇒ 全部 UNVALIDATED")
        _registry = empty
        return _registry
    raw["loaded"] = True
    _registry = raw
    logger.info(
        f"[sherpa_closure] 闭合规则注册表已装载 | 族数={len(raw['families'])} | "
        f"生成时间={raw.get('generated_at') or '—'}"
    )
    return _registry


def reset_cache() -> None:
    """测试用：清掉进程内缓存，强制下次重新读文件。"""
    global _registry
    _registry = None


def families() -> dict[str, dict[str, Any]]:
    return _load().get("families") or {}


def rule_for(base_name: str, kind: str = "") -> dict[str, Any]:
    """取某个副本族的闭合规则；未登记 ⇒ UNVALIDATED。"""
    entry = families().get(base_name)
    if not isinstance(entry, dict):
        return {
            "base_name": base_name, "status": UNVALIDATED,
            "reason": R_RULE_MISSING, "metric_name": None, "metric_hash": None,
            "standard_only": False,
            "evidence": {}, "note": "未登记 ⇒ 默认不可闭合",
        }
    if kind and entry.get("kind") and entry["kind"] != kind:
        # 同一 base_name 在两种目录里都出现时，以 kind 匹配的那条为准；
        # 不匹配说明注册表与目录不一致，保守回 UNVALIDATED。
        return {
            "base_name": base_name, "status": UNVALIDATED,
            "reason": R_RULE_MISSING, "metric_name": None, "metric_hash": None,
            "standard_only": False,
            "evidence": {}, "note": f"注册表登记的 kind={entry.get('kind')} 与查询的 {kind} 不一致",
        }
    return entry


def status_for(base_name: str, kind: str = "") -> str:
    return str(rule_for(base_name, kind).get("status") or UNVALIDATED)


def reason_for(base_name: str, kind: str = "") -> str:
    return str(rule_for(base_name, kind).get("reason") or R_RULE_MISSING)


def reason_of_status(status: str) -> str:
    """状态 → 兜底理由码（judge 里 closure 不通过时用）。"""
    if status == UNSUPPORTED:
        return R_DEFS_MISMATCH
    return R_INSUFFICIENT


# ---------------------------------------------------------------------------
# 族级封禁判定（2026-10-13 三次修订）
# ---------------------------------------------------------------------------
# ⚠️ 为什么把 defs_mismatch 从「整族一票否决」降级为「逐槽位判定」
# ---------------------------------------------------------------
# 旧口径：``MAX_DEFS_MISMATCH_OBSERVATIONS = 0`` ⇒ 族内只要出现过 **1 例** W > C，
# 整族判 UNSUPPORTED，该族**全部槽位**一律 UNVERIFIABLE。
#
# 线上实测（目标账号 4611686018500214086，2026-10-13，真实 PGCR 重放）：
#   19 个突袭族里 **14 个**被这样整族封禁，首通数**全是 0** ——
#     深岩墓室 159 槽位 / 救赎花园 137 / 玻璃拱顶 84 / 门徒誓约 59 /
#     最后一愿 57 / 忧愁王冠 44 / 永恒沙漠 40 / 克洛塔的末日 35 / 利维坦 31 …
#   而**没被封**的族算出来几乎与官方吻合（梦魇根源 14 == 官方 14、
#   永恒沙漠（史诗）24 ≤ 官方 41）⇒ 方法论没问题，是**粒度**错了。
#
# 新口径：W > C 是**单个玩家**的现象（他那一场完成被活动历史计入、却不被生涯
# 指标计入）。它对**那个玩家**成立，不构成「整族不能闭合」的理由 ⇒ 降级到逐槽位：
#   · 该玩家 W > C ⇒ 只废他这一槽位（理由码仍是 defs_mismatch）；
#   · 该玩家 W == C ⇒ 照常闭合（窗口内没看到他更早通关 ⇒ 真首次）；
#   · 该玩家 W < C ⇒ 窗口外还有通关 ⇒ 不可判定。
#
# 仍然在**族级**封禁的只剩三类（逐槽位补不回来）：
#   · no_career_metric —— 没有锚点，W 无从比较；
#   · single_encounter —— 活动本身不是完整副本（completed==1 不能证明完成）；
#   · closure_rule_missing —— 注册表缺失 / 该族未登记 ⇒ 安全方向，一律封禁。
#     ⚠️ 这条同时保住了老的安全语义：**注册表文件丢失 ⇒ 全部不可闭合**。
_FAMILY_BLOCKING_REASONS = frozenset({R_NO_METRIC, R_SINGLE_ENCOUNTER, R_RULE_MISSING})


def family_closure_block(rule: dict[str, Any]) -> tuple[bool, str]:
    """该副本族是否在**族级**就禁止闭合。返回 ``(是否封禁, 理由码)``。

    只有「没有锚点 / 活动不是完整副本 / 注册表缺失」三类在族级封禁；
    其余（含 ``defs_mismatch``、证据不足）一律降级为**逐槽位判定** ——
    由 :func:`core.sherpa_verify.judge` 用该玩家自己的 W / C 定夺。
    """
    status = str(rule.get("status") or UNVALIDATED)
    reason = str(rule.get("reason") or "")
    if status == SUPPORTED:
        return False, ""
    if reason in _FAMILY_BLOCKING_REASONS:
        return True, reason
    return False, ""


# ---------------------------------------------------------------------------
# 注册表生成（纯函数，可单测；由 _audit_closure.py 调用）
# ---------------------------------------------------------------------------
def build_registry(
    observations: dict[tuple[str, str], dict[str, Any]],
    *,
    activity_classes: dict[str, str] | None = None,
    generated_at: str = "",
    criteria_notes: str = "",
    audited_accounts: int = 0,
) -> dict[str, Any]:
    """把「逐族观测计数」折成注册表。

    Args:
        observations: {(base_name, kind): {
            "metric_name": str | None, "metric_hash": int | None,
            "eq": int, "lt": int, "gt": int, "no_metric": int,
            "examples": [...], "note": str,
        }}
        activity_classes: {base_name: 活动类别}（单遭遇活动直接 UNSUPPORTED）。
        generated_at: ISO 时间戳。
        criteria_notes: 阈值说明，写进文件便于审计。
        audited_accounts: 参与审计的玩家数（写进文件）。

    Returns:
        注册表 dict（含 ``families``）。
    """
    classes = activity_classes or {}
    fam: dict[str, dict[str, Any]] = {}
    for (base_name, kind), obs in sorted(observations.items()):
        metric_name = obs.get("metric_name")
        metric_hash = obs.get("metric_hash")
        eq = int(obs.get("eq") or 0)
        gt = int(obs.get("gt") or 0)
        no_metric = int(obs.get("no_metric") or 0)
        cls = classes.get(base_name, "")
        # 族级指标是否**只覆盖标准难度**（P2）。由审计按真实数据判定：
        # 当该族存在难度专项指标、且实测 W(标准) 恒等于族级 C 时登记为 True。
        standard_only = bool(obs.get("standard_only"))
        evidence = {
            "eq_windows_covered": eq,
            "lt_window_short": int(obs.get("lt") or 0),
            "gt_defs_mismatch": gt,
            "no_metric_observations": no_metric,
            "standard_only_observations": int(obs.get("standard_only_eq") or 0),
            "difficulty_metric_observations": int(obs.get("difficulty_metric") or 0),
            "examples": list(obs.get("examples") or [])[:5],
        }
        if cls == "single_encounter":
            status, reason = UNSUPPORTED, R_SINGLE_ENCOUNTER
            note = "活动为单遭遇 / 独立活动，completed==1 不能当完整副本完成"
        elif not metric_name:
            status, reason = UNSUPPORTED, R_NO_METRIC
            note = "未在 Manifest 找到语义匹配的生涯完成数指标"
        elif gt > MAX_DEFS_MISMATCH_OBSERVATIONS:
            status, reason = UNSUPPORTED, R_DEFS_MISMATCH
            note = (
                f"实测 {gt} 例 W > C（容忍上限 {MAX_DEFS_MISMATCH_OBSERVATIONS}），"
                f"两套「完成」定义不一致 ⇒ 拒绝闭合"
            )
        elif eq >= MIN_EQUAL_EVIDENCE:
            status, reason = SUPPORTED, ""
            note = f"实测从未出现 W > C，且 W == C 样本 {eq} 例 ⇒ 允许闭合"
        else:
            status, reason = UNVALIDATED, R_INSUFFICIENT
            note = f"W == C 样本仅 {eq} 例（阈值 {MIN_EQUAL_EVIDENCE}）⇒ 证据不足"
        fam[base_name] = {
            "kind": kind,
            "status": status,
            "reason": reason,
            "metric_name": metric_name,
            "metric_hash": metric_hash,
            "standard_only": standard_only,
            "evidence": evidence,
            "note": note,
        }
    return {
        "version": REGISTRY_VERSION,
        "generated_at": generated_at,
        "audited_accounts": audited_accounts,
        "criteria": criteria_notes,
        "families": fam,
    }
