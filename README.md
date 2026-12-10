# 机灵大哥 · Destiny 2 QQ 机器人

[![Python](https://img.shields.io/badge/Python-3.12-blue.svg)](https://www.python.org/)
[![Docker](https://img.shields.io/badge/Docker-Compose-2496ED.svg)](https://docs.docker.com/compose/)
[![License](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

基于 NoneBot2 的命运2QQ机器人，采用 QQ 开放平台官方 Webhook 模式（无需 NapCat 等协议端），集成 Bungie API 实现角色档案、装备查询、熔炉竞技场统计、Bungie OAuth 绑定等功能。图片卡片通过 Playwright 无头浏览器渲染。

## 功能

- 角色档案 / 装备卡片 / Perk 查询
- 突袭 / 地牢 / 熔炉竞技场战绩与"导师"统计
- Bungie OAuth 三步绑定（独立回调服务）
- QQ 开放平台 Webhook 接入（Ed25519 签名校验）
- Nginx 路径分发：Webhook 与 OAuth 回调共用一个域名

## 效果预览

以下卡片均由真实 Bungie 数据渲染（示例账号，仅用于展示）。点击图片查看大图。

<table>
<tr>
<td align="center"><b>/PVP</b><br><a href="docs/screenshots/pvp_card-real.png"><img src="docs/screenshots/pvp_card-real.png" width="240"></a></td>
<td align="center"><b>/raid</b><br><a href="docs/screenshots/raid_card-real.png"><img src="docs/screenshots/raid_card-real.png" width="240"></a></td>
<td align="center"><b>/地牢</b><br><a href="docs/screenshots/dungeon_card-real.png"><img src="docs/screenshots/dungeon_card-real.png" width="240"></a></td>
</tr>
<tr>
<td align="center"><b>/生涯</b><br><a href="docs/screenshots/career_card-real.png"><img src="docs/screenshots/career_card-real.png" width="240"></a></td>
<td align="center"><b>/称号</b><br><a href="docs/screenshots/titles_card-real.png"><img src="docs/screenshots/titles_card-real.png" width="240"></a></td>
<td align="center"><b>/智谋</b><br><a href="docs/screenshots/gambit_card-real.png"><img src="docs/screenshots/gambit_card-real.png" width="240"></a></td>
</tr>
<tr>
<td align="center"><b>/周常</b><br><a href="docs/screenshots/weekly_card-real.png"><img src="docs/screenshots/weekly_card-real.png" width="240"></a></td>
<td align="center"><b>/热力图</b><br><a href="docs/screenshots/heatmap_card-real.png"><img src="docs/screenshots/heatmap_card-real.png" width="240"></a></td>
<td align="center"><b>/配装</b><br><a href="docs/screenshots/loadout_card-real.png"><img src="docs/screenshots/loadout_card-real.png" width="240"></a></td>
</tr>
</table>

<details>
<summary>点击查看全部指令列表</summary>

| 指令 | 别名 | 功能 |
|---|---|---|
| `/武器` | — | 按名称查武器卡片 |
| `/武器筛选` | `/筛选武器`、`/筛选` | 按属性筛选武器 |
| `/perk查询` | `/perk`、`/特性查询` | 特性资料与拥有该特性的武器 |
| `/raid` | `/突袭` | 团队突袭统计 |
| `/地牢` | `/dungeon` | 地牢统计 |
| `/智谋` | `/gambit` | 智谋生涯统计 |
| `/PVP` | `/pvp`、`/熔炉` | 熔炉竞技场统计 |
| `/生涯` | `/career` | 生涯总览 |
| `/周常` | `/weekly` | 周常进度 |
| `/称号` | `/titles`、`/封印` | 称号与封印 |
| `/热力图` | `/heatmap` | 游玩时长热力图 |
| `/护甲` | `/armor` | 护甲查询 |
| `/套装查询` | `/armorset` | 套装查询 |
| `/职业金` | `/zyn`、`/异域护甲` | 职业异域护甲 |
| `/配装` | `/loadout` | 配装查询 |
| `/仓库搜索` | `/vault`、`/仓库` | 仓库搜索 |
| `/红框` | `/redframe` | 红框武器 |
| `/红框获取` | `/redframeguide` | 红框获取指南 |
| `/老九` | `/xur` | 周末商人 |
| `/绑定` | `/bind` | 绑定 Bungie 账号 |
| `/解绑` | `/unbind` | 解绑账号 |
| `/我的绑定` | `/mybind` | 查看绑定状态 |

</details>

## 目录结构

```
.
├── docker-compose.yml          # 双服务编排（NoneBot + Nginx）
├── Dockerfile                  # python:3.12-slim + 中文字体 + Playwright
├── nginx/conf.d/default.conf   # /qq/webhook 与 /callback 路径分发
├── .env.example                # 全部环境变量示例（脱敏）
├── src/                        # 机器人源码
│   ├── bot.py                  # 入口
│   ├── core/                   # 配置、Bungie API、数据库、渲染等
│   ├── plugins/                # 功能插件
│   ├── scripts/                # 辅助脚本
│   └── templates/              # HTML 卡片模板与样式
└── config/ data/ logs/         # 运行时生成，不入库
```

## 快速开始

### 1. 准备密钥

```bash
mkdir -p config data logs
cp .env.example config/.env
cp .env.example config/.env.prod
# 编辑 config/.env.prod 填入真实密钥
chmod 600 config/.env.prod
```

需要准备的凭据：

| 项目 | 获取方式 |
|---|---|
| `QQ_BOTS` | QQ 开放平台创建机器人后获得 AppID / AppSecret |
| `BUNGIE_API_KEY` | https://www.bungie.net/en/Application 创建 Web 应用 |
| `BUNGIE_CLIENT_ID` / `BUNGIE_CLIENT_SECRET` | 同上，OAuth 应用的客户端凭据 |
| `DESTINY_OAUTH_REDIRECT_URI` | 必须与 Bungie 开发者门户填写的重定向 URL 逐字符一致 |
| `ONEBOT_ACCESS_TOKEN` | `openssl rand -hex 24` 生成（仅需 OneBot 时） |
| `OAUTH_STATE_SECRET` | `openssl rand -hex 32` 生成 |
| `SUPERUSERS` | 超管 QQ 号 JSON 数组 |

### 2. 构建并启动

```bash
docker compose build
docker compose up -d
docker compose ps                # STATUS 应为 healthy
docker compose logs -f
```

### 3. 选择接入方式

QQ 开放平台官方机器人支持两种事件接入方式，二选一：

| 方式 | 需要公网域名 | 原理 | 适用场景 |
|---|---|---|---|
| **Webhook**（本项目默认） | ✅ 需要 | QQ 服务器主动把事件 POST 到你的回调地址 | 有域名/反代，配置一次即可 |
| **WebSocket** | ❌ 不需要 | 机器人启动后主动连接 QQ 网关 `wss://api.sgroup.qq.com` | 内网环境、无公网 IP |

> **重要：WebSocket 只能省掉 QQ 事件的公网回调，省不掉 Bungie OAuth 的回调。**
> `/绑定` 功能需要 Bungie 在用户授权后跳回 `DESTINY_OAUTH_REDIRECT_URI`，
> 这个地址必须是公网 HTTPS。所以只要用到账号绑定，仍然需要一个域名 + 反代来接收 `/callback`。
> 如果完全不用绑定功能，则 WebSocket 模式下可以不需要任何公网资源。

#### 方式 A：Webhook（默认）

在 QQ 开放平台 → 开发设置 → 事件订阅与回调：

| 配置项 | 值 |
|---|---|
| 接入方式 | Webhook |
| 回调地址 | `https://<YOUR_DOMAIN>/qq/webhook` |
| 接收事件配置 | 全部接收 |

反向代理需把以下路径转发到本机：

- `/qq/webhook` → `http://127.0.0.1:18080`
- `/callback` → `http://127.0.0.1:18765`（Bungie OAuth 用）

> 回调校验排障：官方会先发 op=13 验证请求，适配器用 `QQ_BOTS.secret` 派生 Ed25519 私钥签名回包。若显示"回调校验失败"，检查域名路径是否逐字符一致、反代是否转发到 18080、`QQ_BOTS.secret` 是否正确。
>
> 自测：`curl -i -X POST http://127.0.0.1:18080/qq/webhook -d '{}'` 应返回应用层 403/400，而不是连接被拒绝。

#### 方式 B：WebSocket（无需 QQ 回调域名）

1. 在 QQ 开放平台 → 开发设置 → 事件订阅与回调，把接入方式改为 **WebSocket**。
2. 在 `config/.env.prod` 的 `QQ_BOTS` 里，给每个机器人加上 `use_websocket: true`：

   ```json
   [{"id":"<APPID>","secret":"<APPSECRET>","sandbox":false,"use_websocket":true}]
   ```

3. 给驱动加 WebSocket 支持。修改 `.env` 的 `DRIVER`，在原有基础上追加 `~websockets`：

   ```
   DRIVER=~fastapi+~httpx+~websockets
   ```

4. 重新安装依赖并重启：

   ```bash
   docker compose build && docker compose up -d
   ```

> 切到 WebSocket 后，`docker-compose.yml` 里的 Nginx 服务和 18080 端口映射可以保留（不影响），
> 但不再需要为 `/qq/webhook` 配置反代。若同时使用绑定功能，`/callback` 的反代仍需保留。

## 日常维护

| 场景 | 操作 |
|---|---|
| 改代码 | 直接改 `src/` → `docker compose restart` |
| 改配置 | 改 `config/.env*` → `docker compose restart` |
| 改依赖 | 改 `src/requirements.txt` → `docker compose build && docker compose up -d` |
| 看日志 | `docker compose logs -f` 或 `logs/` 目录 |
| 备份 | 备份 `config/` 和 `data/` 即可复原全部状态 |

## 安全说明

- `.env.prod`、数据库、运行日志、图片缓存均不入库，`.gitignore` 已排除
- 容器以 uid 1000 运行，`read_only: true`，仅保留启动瞬间所需能力
- Webhook 签名校验和 OAuth state 签名均已启用
- 请将 `.env.prod` 权限设为 `chmod 600`

## 已知事项

- `docker compose build` 会打印 `path ... is not portable` 警告，这是相对路径构建上下文的例行提示，可忽略
- `DRIVER` 必须是 `~fastapi+~httpx`，Official 适配器要求 driver 同时具备 ASGI 服务端与 HTTP 客户端能力
- ARM 机型需在 build 时加 `--platform=linux/arm64`
- 默认只装 Playwright 无头 Chromium；如需完整浏览器，构建时传 `--build-arg PLAYWRIGHT_BROWSERS=chromium`

## 部署架构

```
QQ 开放平台 --Webhook--> 反向代理 --:18888--> Nginx
                                              |-- /qq/webhook --> NoneBot :18080
                                              `-- /callback    --> OAuth :18765

Bungie API <--HTTPS--> NoneBot2 (Docker) <--只读挂载--> src/
                            |
                            `-- data/ (Manifest DB / 玩家绑定 / 缓存)
```

- **无协议端**：直接使用 QQ 开放平台官方 Webhook，不需要 NapCat / go-cqhttp
- **配置与代码分离**：源码只读挂载，改代码不用重建镜像
- **离线渲染**：Playwright 无头 Chromium + Noto CJK 字体，在容器内生成图片卡片

## 致谢

- [NoneBot2](https://github.com/nonebot/nonebot2) — 机器人框架
- [Bungie API](https://www.bungie.net/en/Help) — 命运2数据源
- [Playwright](https://playwright.dev/) — 卡片渲染

## 许可证

MIT License — 详见 [LICENSE](LICENSE)
