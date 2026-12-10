# -*- coding: utf-8 -*-
"""缓存/载荷结构版本号的**唯一来源**（2026-10-14 任务 5：集中管理，防漂移）。

为什么要有这个文件
------------------
这些版本号散落在 `sherpa.py` / `sherpa_verify.py` / `sherpa_closure.py` /
`bungie_api.py` 四个模块里，各自管一类缓存或载荷。它们有两个共同点：

1. **版本号写在缓存键里**（`...:v{n}:...`）或**写进 payload 的 ``v`` 字段**；
2. **升版本 = 让旧数据按「未命中」处理**，从而被自然重抓、绝不被误读
   （§10.1 版本契约：口径一变旧结果必须作废）。

因此一处改错、或改了常量却忘了改读取端校验，会直接产生**静默误读**（历史上
最严重的一次：`_METRICS_VERSION` 的旧键 ``<族>|巅峰`` 与新键 ``<族>|大师``
对不上 ⇒ 难度闭合静默失效、凭空造出 W > C）。集中到这里之后：

  · 各模块用 ``from core.cache_versions import X as _X`` 取别名，**语义不变**；
  · `_verify_sherpa3.py` 有防漂移断言（集中常量 == 模块别名 == payload 实际 v）；
  · 升版本时只改本文件 + 这里的一行「何时升」注释，不用在四个模块里找。

各版本管什么 / 何时升（**改值前必须先看这条**）
----------------------------------------------
``EV_VERSION``（3）—— **事件**（PGCR 名单）结构，写进 payload ``v``。
    升：事件字段增删（如 v2 加 membershipType、v3 难度名收敛为 标准/大师）。
    代价大：作废要重抓 800+ 场 PGCR（~3 分钟 + 大量配额）。

``RESULT_VERSION``（5）—— **判定结果 / 卡片取值**（credit）口径，写进 payload ``v``。
    升：判定标准或取值口径变（逐槽位闭合、导师列按官方族级值拆分、大师槽位
    不再拿族级 W 去比族级 C …）。**事件没变** ⇒ 只作废结果，不重抓 PGCR。

``PRIOR_VERSION``（2）—— 队友**历史 prior** payload 结构，进键 + payload ``v``。
    升：条目去重方式、完成数后缀口径等影响 W 的算法变更。
    代价大：上千份已抓好的队友历史会全部失效重抓。

``METRICS_VERSION``（2）—— **生涯完成数** payload 结构，进键 + payload ``v``。
    升：``difficulty`` 字典键的规范难度名口径变更（P4：巅峰 → 大师）。
    ⚠️ 与 prior **互不影响**（refs 只存 hash→场次，不存规范难度）。

``ROSTER_VERSION``（2）—— PGCR **精简名单**结构，只进缓存键。
    升：名单字段增删（v2 加 membershipType / from_beginning / kills）。

``REGISTRY_VERSION``（1）—— 闭合注册表（`sherpa_closure_rules.json`）结构。
    升：规则文件字段结构变化（文件内容本身由人工维护，版本只管结构）。
"""

from __future__ import annotations

#: 事件（PGCR 名单）结构版本 —— 见模块 docstring
EV_VERSION = 3

#: 判定结果 / credit 口径版本 —— 见模块 docstring
RESULT_VERSION = 5

#: 队友历史 prior payload 版本 —— 见模块 docstring
PRIOR_VERSION = 2

#: 生涯完成数 metrics payload 版本 —— 见模块 docstring
METRICS_VERSION = 2

#: PGCR 精简名单结构版本 —— 见模块 docstring
ROSTER_VERSION = 2

#: 闭合注册表结构版本 —— 见模块 docstring
REGISTRY_VERSION = 1

#: 集中表（供运维/自检/测试遍历，避免漏项）
ALL_VERSIONS: dict[str, int] = {
    "EV_VERSION": EV_VERSION,
    "RESULT_VERSION": RESULT_VERSION,
    "PRIOR_VERSION": PRIOR_VERSION,
    "METRICS_VERSION": METRICS_VERSION,
    "ROSTER_VERSION": ROSTER_VERSION,
    "REGISTRY_VERSION": REGISTRY_VERSION,
}
