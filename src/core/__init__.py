# -*- coding: utf-8 -*-
"""机灵大哥 · 基础设施包（core）。

本包只放「跨插件复用的能力」：配置读取、数据库、Bungie API 客户端、OAuth 回调服务。

硬约束：
    **core 包内任何模块都不允许注册 NoneBot matcher**（`on_command` / `on_message` 等）。
    业务指令一律写在 `src/plugins/` 下，一指令一模块。
    原因：`core` 不在 pyproject.toml 的 plugin_dirs 里，NoneBot 不会把它当插件加载；
    一旦在此处注册 matcher，会出现「函数被调用但 matcher 不生效」的静默失效。
"""

from __future__ import annotations

# 刻意不在此处 import 任何子模块：
#   - 避免 `import core` 时连带拉起 SQLAlchemy / FastAPI 等重依赖；
#   - 避免循环导入（database 依赖 models，oauth_server 依赖 database）。
# 使用方按需 `from core.config import ...` 显式导入。
