# 机灵大哥 · 插件目录

所有以 `/` 开头的指令（`/raid`、`/地牢`、`/PVP` …）在这里按一个指令一个模块的方式实现。

## 约定

- 目录在 `pyproject.toml` 的 `[tool.nonebot].plugin_dirs` 中声明，启动时自动加载，**不要**在 `bot.py` 里手写 import。
- 以 `_` 开头的模块不会被加载（可用于放暂时停用的实现、草稿）。
- 一个指令 = 一个目录（或单个 `.py` 文件），内部再分 `__init__.py` / `handlers.py` / `render.py`。
- 所有 matcher 必须显式声明 `rule=` / 指令前缀，禁止无前缀的 `on_message`，否则会破坏「非指令消息一律不回复」这条硬约束。

## 适配器约定（QQ 开放平台官方机器人 · Webhook）

写新插件时注意这几点，与 OneBot 时代不同：

1. **取用户标识用 `event.get_user_id()`**，不要用 `event.user_id` ——
   官方适配器的事件对象上没有 `user_id` 属性，会 AttributeError。
2. **拿不到 QQ 号**，只有 openid（与机器人绑定的匿名且稳定的标识）。
   数据库 `users.qq_id` 列名保留，但存的值是 openid。
3. **群聊消息只在 @ 机器人时才会推送**（事件类型 `GROUP_AT_MESSAGE_CREATE`）。
   单聊（C2C）无需 @。适配器已自动摘掉 @ 段落并 lstrip 正文，
   所以在群里「@机灵大哥 /绑定」即可命中 `on_command("绑定")`。
4. **不能主动推送消息**。只能被动回复（带 msg_id、有时效与条数上限）。
   因此任何「稍后主动通知用户」的需求，都要改成「用户下次说话时顺带告知」。
5. 发消息统一用 `nonebot.adapters.qq.Message` / `MessageSegment`，
   回复直接 `matcher.send(...)` / `matcher.finish(...)`，适配器会自动按
   事件类型选择 C2C / 群 / 子频道 的发送接口。
6. **发本地图片字节要用 `MessageSegment.file_image(png_bytes, "名字.png")`**，
   不要写 `MessageSegment.image(...)` —— 后者只接受 URL 字符串，
   传 bytes 会得到一张裂图或直接报错。`file_image` 内部会把内容 base64 后
   以 `file_type=1` 走富媒体接口（见 adapters/qq/bot.py 的 `_extract_qq_media`）。
7. 出图统一走 `core.img_renderer`（模板放 `src/templates/`），**不要**在插件里
   直接 `launch()` Chromium —— 全局复用同一个 browser 实例是有意为之
   （NAS 内存小，每页新起一个进程会被 OOM killer 干掉）。

## 目录规划与实现状态

约定：**一个指令一个模块**（不再按子目录分组），模块名 = 指令的英文名。
标 ⬜ 的指令目前只有 `src/templates/` 里的卡片模板与 `core/card_samples.py`
里的离线示例数据，尚未接插件（发指令不会有人应答）。

| 模块 | 覆盖指令 | 状态 |
|---|---|---|
| `bind.py` | `/绑定` `/解绑` `/我的绑定`（其他指令的公共前置） | ✅ 已实现 |
| `weapon.py` | `/武器`（按名称查武器 → **图片卡片**，数据来自本地 Manifest，离线） | ✅ 已实现（含文本降级） |
| `weapon_filter.py` | `/武器筛选 类型=手炮 稀有度=异域`（本地 Manifest，条目不限） | ✅ 已实现 |
| `perk_query.py` | `/perk查询 回转弹药`（特性资料 + 拥有该特性的武器） | ✅ 已实现 |
| `raid.py` | `/raid` 团队突袭统计（含导师/试炼/全程最短） | ✅ 已实现 |
| `dungeon.py` | `/地牢` | ✅ 已实现 |
| `gambit.py` | `/智谋` 智谋生涯（mode=63） | ✅ 已实现 |
| `grandmaster.py` | `/宗师` 宗师征服 + 镀金进度 | ✅ 已实现 |
| `career.py` | `/生涯` 生涯总览（赛季历程 / 职业明细 / 活动类型三区块） | ✅ 已实现 |
| `titles.py` | `/称号` 现有称号 / 传承称号（证章走 `data/images/records/`） | ✅ 已实现 |
| `lao_jiu.py` | `/老九` 商人售卖（需授权，仅绑定用户） | ✅ 已实现 |
| `pvp` | `/PVP` 熔炉竞技场生涯 | ⬜ 模板已就绪 |
| `heatmap` | `/热力图` | ⬜ 模板已就绪 |
| `armor` | `/护甲` | ⬜ 模板已就绪 |
| `loadout` | `/配装` | ⬜ 模板已就绪 |
| `redborder` | `/红框`、`/红框获取` | ⬜ 模板已就绪 |
| `maps` | `/地图`、`/掉落` | ⬜ 模板已就绪 |
| `weekly` | `/进度机器人` | ⬜ 模板已就绪 |

> 派生索引：`core/gear_catalog.py` 会为「特性→武器」「称号目录」建全量索引并落盘到
> `data/manifest/*.json`（键 = Manifest 指纹）。`bot.py` 启动后会在后台预热这两份索引，
> 避免首次 `/perk查询`、`/称号` 卡住 QQ 的 Webhook 回执。
>
> ⚠️ `/生涯` 要翻 3 角色 × 最多 8 页全模式活动历史（冷启动 ~15s），
> 结果按账号在 `core/player_stats.py` 里 TTL 缓存 10 分钟；热调用 ~1s。
> 图片缓存子目录：`icons/` `records/`（称号证章）`seasons/`（赛季海报）
> `weapons/`（武器截图）`activities/` `emblems/` `items/`。
