# -*- coding: utf-8 -*-
"""机灵大哥 · 图片缓存预热 CLI（**手动执行**，不参与任何启动流程）。

为什么需要它
------------
`/武器` 的卡片要显示真实图标与游戏内截图，而容器**渲染时不联网**，
所有图片都必须提前落到 `IMAGE_CACHE_DIR`（见 core/image_cache.py）。

平时这件事由 `plugins/weapon._build_card_data()` 在**首次查询**时顺手完成，
但首次查询的首响会因此背上「下载十几张图」的延迟（NAS 上大约 1~3 秒）。
这个 CLI 让你可以**提前**把常用武器的图下好，之后群里的 `/武器` 就是秒回。

它也可以当**冒烟工具**：在容器里跑一次，确认「CDN 能通 + API Key 有效 +
落盘目录可写」，比在 QQ 里试要快得多。

用法
----
    # 预热几把武器（图标 + 截图，逗号分隔，中英文逗号都行）
    python -m core.warmup_images --weapons 隼月,加拉尔号角

    # 只看缓存现状，不下载
    python -m core.warmup_images --stats

    # 指定命中条数上限（默认 1：名称可能被多把武器命中，预热只需要它们全部）
    python -m core.warmup_images --weapons 隼月 --limit 3

设计要点
--------
1. **绝不抛异常给用户看堆栈**：单把武器失败只记一行 `[失败]`，继续下一把；
   退出码仍为 0（除非「Manifest 没就绪」这种前置问题，那时返回 2）。
2. **不重复实现图片路径的解析逻辑**：直接复用 `plugins/weapon._build_card_data()`。
   它是「相对路径 → 下载 → 回填 local/src」的唯一真相来源，自己再写一份必然跑偏。
   代价是必须初始化一次 NoneBot（weapon.py 依赖 nonebot 的装饰器）。
3. **只 import 需要的那一个插件**，不调用 `load_from_toml` / `load_plugins` ——
   否则会把 bind / oauth 等插件一起拉起来，预热一个离线任务没必要惊动它们。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

# --- 与 bot.py 一致的入口修正：确保 cwd == src（plugins/core 的相对导入依赖它）---
_SRC_DIR = Path(__file__).resolve().parents[1]
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from nonebot.log import logger  # noqa: E402

from core import config, image_cache, manifest_db  # noqa: E402

# DestinyItemType.Weapon = 3
ITEM_TYPE_WEAPON = 3


def _split_weapons(raw: str) -> list[str]:
    """把 ``--weapons`` 的值切成名称列表（中英文逗号、分号、空白都当分隔符）。"""
    cleaned = (raw or "").replace("，", ",").replace("；", ",").replace(";", ",")
    return [piece.strip() for piece in cleaned.split(",") if piece.strip()]


def _bootstrap_nonebot() -> None:
    """初始化 NoneBot，只为能 import `plugins.weapon`。

    刻意**不**注册适配器、**不**加载插件目录：
      · weapon.py 用的是 `on_command` 装饰器，需要 nonebot 已初始化；
      · 但它不依赖任何适配器（消息段构造只在 handle 里发生，我们只调 _build_card_data）。
    这样预热是「离线 + 无副作用」的：不建数据库、不拉 OAuth 服务、不启动 Manifest 下载。
    """
    import nonebot

    env_files = tuple(str(path) for path in config.ENV_FILES)
    # 与 bot.py 用同一组 env 文件（config/.env + config/.env.{env}），
    # 保证 DRIVER / 语言等设置与线上一致。
    nonebot.init(_env_file=env_files)


async def _warm_one(weapon_module, name: str, limit: int) -> dict[str, object]:
    """预热一把武器，返回统计信息（供汇总打印）。"""
    items = await manifest_db.get_item_by_name(
        name, limit=limit, item_type=ITEM_TYPE_WEAPON
    )
    if not items:
        return {"name": name, "found": 0, "icons": 0, "shots": 0}

    icons = 0
    shots = 0
    for definition in items:
        # 复用线上同一条组装路径 —— 它会顺带把图标与截图下齐并回填 *_local / *_src
        data = await weapon_module._build_card_data(definition)

        if data.get("icon_src"):
            icons += 1
        for pool in data.get("perk_pools") or []:
            icons += sum(1 for perk in pool.get("perks") or [] if perk.get("icon_src"))
        if (data.get("frame") or {}).get("icon_src"):
            icons += 1
        if data.get("screenshot_src"):
            shots += 1

        logger.info(
            "[warmup] {} | hash={} | 图标 {} | 截图 {}".format(
                data.get("name") or name,
                data.get("item_hash"),
                "有" if data.get("icon_src") else "无",
                "有" if data.get("screenshot_src") else "无",
            )
        )

    return {"name": name, "found": len(items), "icons": icons, "shots": shots}


async def _run(names: list[str], limit: int) -> int:
    """主流程：前置检查 → 逐把预热 → 汇总。返回退出码。"""
    if not manifest_db.manifest_ready():
        print("[中止] 本地 Manifest 尚未就绪，无法解析武器。")
        print(f"       当前 MANIFEST_DIR = {config.MANIFEST_DIR}")
        print("       获取方式：cd src && python -m core.manifest_db")
        return 2

    info = manifest_db.manifest_info()
    print(f"Manifest : version={info['version']} 条目={info['item_count']}")
    print(f"缓存目录 : {config.IMAGE_CACHE_DIR}")
    print(f"API Key  : {'已配置' if config.bungie_api_key() else '缺失（CDN 匿名通常也能下，但建议配上）'}")
    print("-" * 66)

    _bootstrap_nonebot()
    import plugins.weapon as weapon  # noqa: E402 - 必须在 nonebot.init() 之后

    total_found = 0
    total_icons = 0
    total_shots = 0
    for name in names:
        try:
            result = await _warm_one(weapon, name, limit)
        except Exception as exc:  # noqa: BLE001 - 单把失败不影响其余
            print(f"[失败] {name} | {type(exc).__name__}: {exc}")
            continue

        found = int(result["found"])
        total_found += found
        total_icons += int(result["icons"])
        total_shots += int(result["shots"])
        if not found:
            print(f"[未找到] 「{name}」没有匹配的武器")
        else:
            print(
                "{} 命中 {} 条 | 图标 {} 张 | 截图 {} 张".format(
                    f"[OK] {name}", found, result["icons"], result["shots"]
                )
            )

    print("-" * 66)
    print(f"合计：命中 {total_found} 条 | 图标 {total_icons} 张 | 截图 {total_shots} 张")
    print(f"缓存规模：{image_cache.cache_stats()}")
    return 0


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m core.warmup_images",
        description="预热武器卡片用到的图片到本地缓存（手动执行，不参与启动流程）。",
    )
    parser.add_argument(
        "--weapons",
        default="",
        help="要预热的武器名，逗号分隔，例如：隼月,加拉尔号角",
    )
    parser.add_argument(
        "--limit", type=int, default=1, help="每个名称最多预热几条（默认 1）"
    )
    parser.add_argument("--stats", action="store_true", help="只打印缓存规模，不下载")
    args = parser.parse_args(argv)

    if args.stats:
        print(f"缓存目录 : {config.IMAGE_CACHE_DIR}")
        print(image_cache.cache_stats())
        return 0

    names = _split_weapons(args.weapons)
    if not names:
        parser.error("请用 --weapons 指定至少一个武器名（或用 --stats 只看缓存规模）")

    limit = max(1, args.limit)
    return asyncio.run(_run(names, limit))


if __name__ == "__main__":  # pragma: no cover
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    except Exception:
        pass
    raise SystemExit(_main())
