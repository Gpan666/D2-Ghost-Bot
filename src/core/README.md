# 机灵大哥 · 基础设施层

与「指令」无关的公共能力放这里，被 `plugins/` 下的业务模块复用。

## 模块清单

| 模块 | 状态 | 职责 |
|---|---|---|
| `config.py` | ✅ 已实现 | 统一读 `config/.env`，路径/密钥/开关集中定义，缺失目录自愈 |
| `database.py` | ✅ 已实现 | SQLite 异步引擎 / 会话工厂（`sqlite+aiosqlite`），建表与迁移入口 |
| `models.py` | ✅ 已实现 | ORM 模型：玩家绑定、缓存表（表名用复数 snake_case） |
| `bungie_oauth.py` | ✅ 已实现 | Bungie OAuth 授权 URL / token 交换 / 会员类型解析 |
| `oauth_server.py` | ✅ 已实现 | 独立 uvicorn 回调服务（`/callback`），state 验签 + 绑定落库 |
| `manifest_db.py` | ✅ 已实现 | 本地 Manifest（离线世界库）：下载解压 → SQLite + 名称索引 → 按名/哈希批量查询定义 |
| `img_renderer.py` | ✅ 已实现 | 图片渲染底座：Jinja2 模板 + Playwright 无头 Chromium → PNG bytes |
| `bungie.py` | ⬜ 待实现 | 封装的 Bungie API 客户端（单例、重试、超时、本地缓存读写） |
| `render.py` | ⬜ 待实现 | 统一的图文渲染与消息组装（`{ success, data, message, timestamp }` 风格） |
| `permissions.py` | ⬜ 待实现 | 指令准入与超管判定 |
| `errors.py` | ⬜ 待实现 | 统一异常与降级文案 |

> `manifest_db.py` 说明：数据来自 Bungie Manifest 的 `mobileWorldContentPaths.zh-chs`，
> 解压得 347MB 级 SQLite（约 3.9 万条物品定义），再抽取窄表 `item_name_index`
> （约 3.6 万行）供中文名模糊查询。**哈希有符号/无符号两种存法**，查询时两者都试。
> 查询为纯本地读（只读 URI 打开），不联网，典型延迟 3~20ms。

## 硬约束

- 本目录**不得**注册任何 matcher（不 import `on_command` 等），只提供函数与类。
- 所有 Bungie API 调用必须走 `bungie.py` 单例，禁止各插件自行 new 客户端，
  否则会重复触发限流。
- 数据库访问一律通过 `database.py` 的会话，禁止在插件里直接拼 SQL 字符串。
