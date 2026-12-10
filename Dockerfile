# ===========================================================================
# 机灵大哥 · 镜像构建文件
#
# Dockerfile（放到仓库根目录）
# 构建上下文：仓库根目录（由 docker-compose.yml 指定）
#
# 目标架构：linux/amd64
#   默认 linux/amd64。ARM 机型请加 --platform=linux/arm64 并用 buildx 构建。
#
# 本文件只负责「环境 + 依赖」；源码通过 docker-compose 以只读方式挂载，
# 好处是改代码不必重建镜像，只有改 requirements.txt / 本文件才需要重新 build。
#
# 层顺序刻意安排为「越少变动的越靠前」：
#   apt 换源 → 字体 → pip 依赖 → Playwright 系统库 → Chromium（约 300 MB，最贵的层）
#   → 最后才 COPY 源码。
# 这样日常改代码只会重建最后两层，不必重新下载 Chromium。
#
# 国内加速（三处，互不依赖）：
#   apt        → mirrors.aliyun.com        （本文件开头那段 sed）
#   pip        → pypi.tuna.tsinghua.edu.cn （ARG PIP_INDEX_URL，compose 可覆盖）
#   Playwright → cdn.npmmirror.com         （ENV PLAYWRIGHT_DOWNLOAD_HOST）
# ===========================================================================

FROM python:3.12-slim

# ---- 运行时环境变量 --------------------------------------------------------
# PYTHONUNBUFFERED  : 日志实时刷出，否则 docker logs 会攒批
# PYTHONDONTWRITEBYTECODE : 源码是只读挂载，禁止写 __pycache__（同时少一堆噪声）
# PIP_NO_CACHE_DIR  : 镜像里不留 pip 缓存，体积更小
# PLAYWRIGHT_BROWSERS_PATH : **必须显式指定**。Playwright 默认把浏览器装在
#   /root/.cache/ms-playwright，而容器以 uid 1000 运行、读不到 /root，
#   结果就是「镜像里确实装了浏览器、运行时却找不到」，所有渲染静默降级为文本。
#   /ms-playwright 是 Playwright 官方镜像的约定路径。
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Asia/Shanghai \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

# ---- apt 源换成国内镜像（阿里云）-------------------------------------------
# python:3.12-slim 基于 Debian 12+（bookworm / trixie 都是这一套），用的是**新格式**
#   /etc/apt/sources.list.d/debian.sources   ← 真正生效的是它
# 而不是老的 /etc/apt/sources.list。两个文件都试一遍，谁在改谁。
#
# 只替换**主机名**，scheme / 路径 / 发行版代号一律不动。这样做的两个好处：
#   ① debian、debian-updates、debian-security 三段 URIs 一起切到阿里云；
#   ② 不写死发行版代号，基础镜像从 bookworm 升到 trixie 也不会改错。
# 不改成 https：此刻 ca-certificates 尚未安装，http 更稳妥，也少一次 TLS 握手。
#
# 位置很关键：必须排在**第一次 apt-get update 之前**。改的是镜像内的
# /etc/apt，是一次性落盘的，后面所有 apt 操作（包括 playwright install-deps）
# 自动受益，不需要在每个 RUN 里重复。
#
# 末尾的 grep 是**构建期闸门**：万一将来基础镜像换了 sources 格式，
# 这里会直接让 build 失败，而不是「静默退回 deb.debian.org、慢一倍还没人发现」。
RUN set -eux; \
    for f in /etc/apt/sources.list.d/debian.sources /etc/apt/sources.list; do \
        if [ -f "$f" ]; then sed -i 's|deb.debian.org|mirrors.aliyun.com|g' "$f"; fi; \
    done; \
    grep -qs 'mirrors.aliyun.com' /etc/apt/sources.list.d/debian.sources /etc/apt/sources.list \
        || { echo "ERROR: apt 源未能替换为 mirrors.aliyun.com（基础镜像的 sources 格式可能已变）" >&2; exit 1; }

# ---- 系统依赖（字体 + 时区）------------------------------------------------
# tzdata        : python:slim 不含时区库，缺它时 Asia/Shanghai 会静默退化为 UTC，
#                 导致 daily 日志切分与「每周重置」判定整体偏移 8 小时。
# fontconfig    : 字体发现与匹配引擎。Chromium 在 Linux 上靠它找字体，
#                 而 fonts-noto-* 并不依赖它 —— 不显式装就可能「装了字体却没人看得见」。
# fonts-noto-cjk: 思源黑体，覆盖简体(SC)/繁体(TC)/日文(JP)/韩文(KR)。
#                 图片卡片能不能显示中文全靠它，**不可省略**。
# fonts-noto-color-emoji : emoji 彩色字体（卡片里出现 emoji 时不至于显示方块）。
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        tzdata \
        ca-certificates \
        fontconfig \
        fonts-noto-cjk \
        fonts-noto-color-emoji \
    && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime \
    && echo $TZ > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

# ---- 工作目录 = 飞牛代码目录（与宿主机同路径）------------------------------
WORKDIR /app

# ---- 先装依赖，再放源码 ----------------------------------------------------
# 单独 COPY requirements.txt 是为了吃 Docker 层缓存：
# 只要依赖清单不变，改代码不会触发重新安装。
#
# pip 源：默认走清华 TUNA 镜像（国内直连 pypi.org 常年几十 KB/s）。
# 默认值只作兜底；实际以 docker-compose.yml 的 build.args.PIP_INDEX_URL 为准 ——
# 这样以后换源只改 compose，不必动本文件。
# 需要临时切回官方源：docker compose build --build-arg PIP_INDEX_URL=https://pypi.org/simple
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
COPY requirements.txt ./
RUN pip install --no-cache-dir --index-url "${PIP_INDEX_URL}" -r requirements.txt

# ---- Playwright 的系统库（libnss3 / libatk / libx11 / libgbm / cairo / pango …）----
# 必须排在 pip install 之后：install-deps 是 playwright CLI 的子命令；
# 而且「到底要哪些库」由 playwright 版本自己说了算，不能手工抄一份清单 ——
# 抄漏一个，运行期的表现是
#   `BrowserType.launch: Target page, context or browser has been closed`
# 这种完全没有指向性的报错。
# --with-deps 会顺带把 Debian 的 fontconfig / fonts-liberation 也补齐。
RUN apt-get update \
    && playwright install-deps chromium \
    && rm -rf /var/lib/apt/lists/*

# ---- Playwright 浏览器下载源换成国内镜像 -----------------------------------
# playwright install 默认从 playwright.azureedge.net 拉浏览器二进制；国内线路极慢，
# 无头 Chromium 约 271 MB，走官方源经常十几分钟起步。
# npmmirror（阿里）镜像了 Playwright 的全套浏览器包，换源后通常快一个数量级。
# 变量名是 Playwright 官方约定，不要改写。
# 用 ENV 而非 RUN 前缀：这一层和运行期都能看到（运行期留着无害，
# 反而让「容器内临时补装浏览器」也走镜像）。
ENV PLAYWRIGHT_DOWNLOAD_HOST=https://cdn.npmmirror.com/binaries/playwright

# ---- 只装 Chromium 内核（不装 Firefox / WebKit）----------------------------
# 上一层的 install-deps 已经装齐系统库，这里**不要**再用 --with-deps，
# 否则会把同一份 apt 依赖清单再跑一遍（在 J4005 上白白多等几分钟）。
#
# 默认只装**无头版**（chromium-headless-shell）：本项目固定 headless=True，
# 用得上的就是它，约 271 MB；而完整 chromium 约 433 MB，在 NAS 上纯属浪费。
# 若日后要跑非无头（调试、与游戏内截图对比），加参数重建即可：
#     docker compose build --build-arg PLAYWRIGHT_BROWSERS=chromium
# chmod：浏览器由 root 装、容器以 uid 1000 跑，必须保证 uid 1000 可读可执行。
ARG PLAYWRIGHT_BROWSERS=chromium-headless-shell
RUN playwright install ${PLAYWRIGHT_BROWSERS} \
    && chmod -R a+rX ${PLAYWRIGHT_BROWSERS_PATH}

# ---- 构建期字体闸门 --------------------------------------------------------
# 「装了字体包」不等于「渲染时认得它」。这里用 fontconfig 自己的解析器验证
# 中文字体族确实能被匹配到：匹配不到就让 build 直接失败，
# 而不是等上线后收到一张满是「□□□」的图再回头查。
RUN fc-cache -f \
    && matched="$(fc-match -f '%{family}' 'Noto Sans CJK SC')" \
    && echo "[build] fc-match 'Noto Sans CJK SC' -> ${matched}" \
    && case "$matched" in *"Noto Sans CJK"*) : ;; \
         *) echo "ERROR: fonts-noto-cjk 未被 fontconfig 识别，中文会渲染成方块" >&2; exit 1 ;; esac

# ---- 源码（构建期可见，运行期被 compose 的只读挂载覆盖）--------------------
COPY . .

# 运行期挂载点：此处只为「独立 docker run 调试」兜底，compose 会覆盖为宿主目录
RUN mkdir -p /app/config /app/data /app/logs

CMD ["python", "bot.py"]
