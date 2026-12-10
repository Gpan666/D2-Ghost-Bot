# -*- coding: utf-8 -*-
"""QQ 发送重试兜底。

背景
----
容器出网 DNS/网络偶发闪断时，``bot.send → post_group_files`` 会抛
``nonebot.adapters.qq.exception.NetworkError``（底层是 httpx 的 DNS/连接错误）。
nonebot 的 ``matcher.finish(message)`` 在发送抛错时，会把异常冒泡成 matcher 失败，
**整条用户消息被丢弃**（用户侧表现为「图片没发出来 / 下载图片失败」）。

10-21 实测：19:32–19:51 容器出网闪断，同一条 DNS 错误同时炸了 Bungie API 拉取和
QQ 上传；其中 ``plugins.weapon`` 的 ``/武器`` 发送因无兜底直接崩，消息被吞。

本模块把「发送」包一层 **重试 + 指数退避**：只有「确实没发出去」的瞬时网络错误才重试，
避免把一条本可送达的消息丢掉。非网络错误（参数错误等）不重试，直接抛。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx
from nonebot.adapters.qq.exception import NetworkError
from nonebot.log import logger

# 瞬时网络错误：DNS 解析失败 / 连接失败 / 连接超时 / 读超时等。
# 这些都是「没发出去」，重试有现实意义。QQ 侧业务错误（4xx/5xx）属于 ActionFailed，
# 不在此列——那通常是参数或权限问题，重试没用。
_RETRYABLE = (NetworkError, httpx.TransportError)


async def safe_finish(
    matcher: Any,
    message: Any,
    *,
    retries: int = 3,
    base_delay: float = 1.5,
) -> None:
    """带重试地 ``finish``（发送消息），遇瞬时网络错误自动退避重试。

    Args:
        matcher: nonebot Matcher 实例（如 ``weapon_cmd``）。
        message: 要发送的消息（``Message`` / ``MessageSegment`` / ``str``）。
        retries: 最大尝试次数（含首次），默认 3。
        base_delay: 退避基数（秒），第 n 次重试前等待 ``base_delay * 2**(n-1)``。

    语义
    ----
    ``matcher.finish(message)`` 内部是「先 send 再 stop」。若 send 抛网络错误，
    消息并未送达、异常冒泡；本函数捕获后重试 ``finish``（会重新 send）。
    send 是单次原子 HTTP 调用，不会「发了一半」，因此重试不会重复发送。
    """
    attempts = max(1, int(retries))
    last_exc: BaseException | None = None
    for attempt in range(1, attempts + 1):
        try:
            await matcher.finish(message)
            return
        except _RETRYABLE as exc:  # 瞬时网络错误：没发出去，重试
            last_exc = exc
            if attempt < attempts:
                delay = base_delay * (2 ** (attempt - 1))
                logger.warning(
                    f"[send_retry] 发送失败(第{attempt}次)，{delay:.1f}s 后重试 | "
                    f"{type(exc).__name__}: {exc}"
                )
                await asyncio.sleep(delay)
                continue
            logger.error(
                f"[send_retry] 发送重试耗尽({attempts}次) | "
                f"{type(exc).__name__}: {exc}"
            )
            raise
    if last_exc is not None:
        raise last_exc
