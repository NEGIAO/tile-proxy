import asyncio
from dataclasses import dataclass
import logging
import re
import time
from typing import Dict, Optional, Set, Tuple
from urllib.parse import urlsplit, urlunsplit

import httpx
from httpx import AsyncClient

from config import get_int

from ...infra.http_headers import BROWSER_USER_AGENT, build_browser_headers_no_br, referer_headers_for

logger = logging.getLogger(__name__)

_async_client: Optional[AsyncClient] = None

# 单次 fetch_tile 最大重试次数（共 MAX_RETRIES + 1 = 3 次尝试，覆盖 3 个不同兄弟节点）。
# 配合同源健康度熔断 + 零等待切节点 + 较短源片超时（connect=2s, read=5s），
# 总最坏耗时仍受外层 RECTIFY_TOTAL_TIMEOUT_SECONDS=20s 硬上界约束。
MAX_RETRIES = 2

# 保留旧正则/池以兼容外部引用（如单测或脚本直接调用 _rotate_amap_host）
_AMAP_HOST_RE = re.compile(r"^(webst|webrd)0(\d)(\.is\.autonavi\.com)$", re.IGNORECASE)
_AMAP_FALLBACKS = {
    "webst": ["webst01", "webst02", "webst03", "webst04"],
    "webrd": ["webrd01", "webrd02", "webrd03", "webrd04"],
}

# 多域名同源节点池（均只替换 netloc，不动 path/query；同一批 CDN 入口，瓦片内容一致）
_HOST_POOLS: Tuple[Tuple[str, ...], ...] = (
    tuple(f"webrd0{i}.is.autonavi.com" for i in range(1, 5)),
    tuple(f"webst0{i}.is.autonavi.com" for i in range(1, 5)),
    tuple(f"wprd0{i}.is.autonavi.com" for i in range(1, 5)),
    tuple(f"maponline{i}.bdimg.com" for i in range(0, 4)),
    tuple(f"mt{i}.google.com" for i in range(0, 4)),
)
_HOST_TO_POOL: Dict[str, Tuple[str, ...]] = {
    host: pool for pool in _HOST_POOLS for host in pool
}

# 主机健康追踪（纯内存，按小写 netloc 索引）：
# 高德 webst01/webrd02 等节点会阶段性解析到高丢包 IP（实测 webst01 8 个 IP 5 个超时，
# 而 webrd01 仅 3–11ms、webst03/04 仅 114–469ms）。记录失败冷却与 EWMA 延迟，
# 让后续请求直接绕开坏节点并优先走快节点。
_COOLDOWN_BASE_S = 60.0
_COOLDOWN_MAX_S = 120.0
_DEFAULT_EWMA_MS = 200.0
_SLOW_HOST_MS = 1500.0
_MIN_SAMPLES_FOR_SLOW_SKIP = 3
_EWMA_RATIO_THRESHOLD = 3.0


@dataclass
class _HostHealth:
    cooldown_until: float = 0.0
    ewma_ms: Optional[float] = None
    consecutive_fails: int = 0
    samples: int = 0


_HOST_HEALTH: Dict[str, _HostHealth] = {}


class _NonRetryableUpstreamError(RuntimeError):
    """4xx 等不可重试上游错误（不惩罚节点）。"""


class _RetryableUpstreamError(RuntimeError):
    """5xx 等可重试上游错误（记录失败并切换兄弟节点）。"""


def reset_host_health() -> None:
    """清空节点健康状态（供单测隔离使用）。"""
    _HOST_HEALTH.clear()


def _record_host_failure(netloc: str) -> None:
    host = (netloc or "").lower()
    if not host:
        return
    state = _HOST_HEALTH.get(host)
    if state is None:
        state = _HOST_HEALTH[host] = _HostHealth()
    state.consecutive_fails += 1
    cooldown = min(_COOLDOWN_MAX_S, _COOLDOWN_BASE_S * (2 ** min(state.consecutive_fails - 1, 1)))
    state.cooldown_until = time.monotonic() + cooldown


def _record_host_success(netloc: str, elapsed_ms: float) -> None:
    host = (netloc or "").lower()
    if not host:
        return
    state = _HOST_HEALTH.get(host)
    if state is None:
        state = _HOST_HEALTH[host] = _HostHealth()
    state.consecutive_fails = 0
    state.cooldown_until = 0.0
    state.samples += 1
    if state.ewma_ms is None:
        state.ewma_ms = elapsed_ms
    else:
        state.ewma_ms = state.ewma_ms * 0.7 + elapsed_ms * 0.3


def _record_host_slow(netloc: str, elapsed_ms: float) -> None:
    """对冲落败时把已等待耗时混入 EWMA（不置冷却），让持续慢节点自然排到后面。"""
    host = (netloc or "").lower()
    if not host:
        return
    state = _HOST_HEALTH.get(host)
    if state is None:
        state = _HOST_HEALTH[host] = _HostHealth()
    state.samples += 1
    if state.ewma_ms is None:
        state.ewma_ms = elapsed_ms
    else:
        state.ewma_ms = state.ewma_ms * 0.7 + elapsed_ms * 0.3


def _replace_netloc(url: str, new_netloc: str) -> str:
    parts = urlsplit(url)
    if parts.netloc == new_netloc:
        return url
    return urlunsplit((parts.scheme, new_netloc, parts.path, parts.query, parts.fragment))


def _select_candidate_url(url: str, tried_hosts: Set[str]) -> str:
    """按节点健康状态与 EWMA 延迟从同源池挑选最优候选 URL。"""
    try:
        parts = urlsplit(url)
        orig_host = (parts.netloc or "").lower()
        pool = _HOST_TO_POOL.get(orig_host)
        if not pool:
            return url

        now = time.monotonic()
        candidates = [h for h in pool if h not in tried_hosts] or list(pool)

        # 原始 host 尚未尝试且未冷却：只有样本足够 (>=3) 且确实显著慢于阈值/兄弟节点
        # 才主动绕开，避免单次冷 TLS 握手把正常快节点误切换走。
        orig_state = _HOST_HEALTH.get(orig_host)
        orig_in_cooldown = orig_state is not None and orig_state.cooldown_until > now
        if orig_host not in tried_hosts and not orig_in_cooldown:
            if (
                orig_state is None
                or orig_state.ewma_ms is None
                or orig_state.samples < _MIN_SAMPLES_FOR_SLOW_SKIP
            ):
                return url
            fastest_healthy = min(
                (
                    s.ewma_ms
                    for h in pool
                    if (s := _HOST_HEALTH.get(h)) is not None
                    and s.cooldown_until <= now
                    and s.ewma_ms is not None
                ),
                default=orig_state.ewma_ms,
            )
            if (
                orig_state.ewma_ms <= _SLOW_HOST_MS
                or orig_state.ewma_ms <= fastest_healthy * _EWMA_RATIO_THRESHOLD
            ):
                return url

        def _sort_key(host: str) -> Tuple[bool, float, float]:
            st = _HOST_HEALTH.get(host)
            if st is None:
                return (False, 0.0, _DEFAULT_EWMA_MS)
            in_cd = st.cooldown_until > now
            return (
                in_cd,
                st.cooldown_until if in_cd else 0.0,
                st.ewma_ms if st.ewma_ms is not None else _DEFAULT_EWMA_MS,
            )

        best_host = min(candidates, key=_sort_key)
        return _replace_netloc(url, best_host)
    except Exception:  # noqa: BLE001 - 选路异常绝不破坏正常请求
        return url


def _rotate_amap_host(url: str, attempt: int) -> str:
    """仅在重试时把高德域名轮换到备用入口；非高德 URL 原样返回。

    保留供向后兼容；内部请求已改用基于健康度/EWMA 的 `_select_candidate_url`。
    """
    if attempt <= 0:
        return url
    try:
        parts = urlsplit(url)
        m = _AMAP_HOST_RE.match(parts.netloc or "")
        if not m:
            return url
        prefix, _digit, suffix = m.groups()
        pool = _AMAP_FALLBACKS.get(prefix.lower())
        if not pool or len(pool) < 2:
            return url
        current = (prefix + "0" + _digit).lower()
        if current not in pool:
            return url
        idx = (pool.index(current) + attempt) % len(pool)
        new_netloc = pool[idx] + suffix
        return urlunsplit((parts.scheme, new_netloc, parts.path, parts.query, parts.fragment))
    except Exception:  # noqa: BLE001 - 轮换失败就用原 URL，绝不让容灾逻辑破坏正常请求
        return url


def get_async_client() -> AsyncClient:
    """Get or create a module-level async HTTP client."""
    global _async_client
    if _async_client is None:
        _read_timeout = max(1, get_int("PROXY_HTTP_TIMEOUT_SECONDS", 8))
        _connect_timeout = max(1, get_int("PROXY_HTTP_CONNECT_TIMEOUT_SECONDS", 2))
        _async_client = AsyncClient(
            timeout=httpx.Timeout(
                connect=float(_connect_timeout),
                read=float(_read_timeout),
                write=float(_read_timeout),
                pool=float(_connect_timeout),
            ),
            limits=httpx.Limits(
                max_connections=80,
                max_keepalive_connections=40,
                keepalive_expiry=30.0,
            ),
            headers={"User-Agent": BROWSER_USER_AGENT},
        )
    return _async_client


def reset_async_client() -> None:
    """Reset the module-level HTTP client."""
    global _async_client
    _async_client = None


async def close_async_client_async() -> None:
    """Close the module-level HTTP client if it exists."""
    global _async_client
    if _async_client is not None:
        await _async_client.aclose()
        _async_client = None


def close_async_client() -> None:
    """Close the module-level HTTP client (sync wrapper)."""
    global _async_client
    if _async_client is not None:
        try:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                loop = asyncio.new_event_loop()
                try:
                    loop.run_until_complete(_async_client.aclose())
                finally:
                    loop.close()
        except Exception:
            pass
        finally:
            _async_client = None


_RETRYABLE_NET_ERRORS = (
    httpx.TimeoutException,
    httpx.ConnectTimeout,
    httpx.ConnectError,
    httpx.RemoteProtocolError,
    httpx.ReadError,
)


async def _cancel_task(task: Optional[asyncio.Task]) -> None:
    if task is None or task.done():
        return
    task.cancel()
    try:
        await task
    except BaseException:  # noqa: BLE001 - 吞掉取消与迟到网络异常，防止未回收任务警告
        pass


async def _fetch_once(
    active_client: AsyncClient,
    target_url: str,
    tile_timeout: httpx.Timeout,
) -> Tuple[bytes, float]:
    """执行单次上游 GET，返回 (响应字节, 耗时ms)。

    4xx 抛 `_NonRetryableUpstreamError`；5xx 抛 `_RetryableUpstreamError`。
    """
    t0 = time.monotonic()
    # 完整浏览器特征头（本面需 httpx 解压响应体 → 不广告 br/zstd，
    # 见 core/http_headers.build_browser_headers_no_br 注释）
    # + 白名单防盗链 Referer（非白名单源不附加）
    headers = build_browser_headers_no_br()
    referer_headers = referer_headers_for(target_url)
    if referer_headers:
        headers.update(referer_headers)
    async with active_client.stream("GET", target_url, headers=headers, timeout=tile_timeout) as response:
        status = response.status_code
        if status != 200:
            if status >= 500:
                raise _RetryableUpstreamError(f"upstream returned {status} for {target_url}")
            raise _NonRetryableUpstreamError(f"upstream returned {status} for {target_url}")
        data = await response.aread()
        return data, (time.monotonic() - t0) * 1000.0


async def _try_sequential_siblings(
    url: str,
    client: Optional[AsyncClient],
    tile_timeout: httpx.Timeout,
    tried_hosts: Set[str],
    remaining_attempts: int,
    last_exception: Optional[BaseException],
) -> bytes:
    """在剩余兄弟节点上按顺序快速切换（切兄弟零等待，同节点重试才短暂退避）。"""
    for attempt in range(remaining_attempts):
        active_client = client or get_async_client()
        current_url = _select_candidate_url(url, tried_hosts)
        current_netloc = (urlsplit(current_url).netloc or "").lower()
        tried_hosts.add(current_netloc)

        if current_url != url:
            logger.info("源节点择优/故障切换：%s → %s", urlsplit(url).netloc, current_netloc)

        try:
            data, elapsed_ms = await _fetch_once(active_client, current_url, tile_timeout)
            _record_host_success(current_netloc, elapsed_ms)
            return data
        except _NonRetryableUpstreamError as exc:
            raise RuntimeError(str(exc)) from exc
        except Exception as exc:
            last_exception = exc
            message = str(exc)
            is_retryable = isinstance(exc, _RetryableUpstreamError) or isinstance(exc, _RETRYABLE_NET_ERRORS)
            is_event_loop_error = (
                "Event loop is closed" in message
                or "Cannot run the event loop while another loop is running" in message
            )

            if is_retryable:
                _record_host_failure(current_netloc)
                if attempt + 1 < remaining_attempts:
                    next_url = _select_candidate_url(url, tried_hosts)
                    next_netloc = (urlsplit(next_url).netloc or "").lower()
                    if next_netloc == current_netloc:
                        wait_time = 0.25 * (attempt + 1)
                        logger.debug(
                            "Request failed (%s), retrying same host in %.2fs (%d/%d): %s",
                            type(exc).__name__, wait_time, attempt + 1, remaining_attempts, current_url,
                        )
                        await asyncio.sleep(wait_time)
                    else:
                        logger.info(
                            "源节点失败(%s)，立即切换备用：%s → %s",
                            type(exc).__name__, current_netloc, next_netloc,
                        )
                    continue
                if isinstance(exc, _RetryableUpstreamError):
                    raise RuntimeError(str(exc)) from exc
                raise

            if client is None and is_event_loop_error and attempt + 1 < remaining_attempts:
                logger.debug(
                    "Event loop closed, resetting client and retrying (%d/%d)",
                    attempt + 1, remaining_attempts,
                )
                reset_async_client()
                continue

            raise

    raise last_exception or RuntimeError(f"Failed to fetch tile after {MAX_RETRIES} retries: {url}")


async def fetch_tile(url: str, client: Optional[AsyncClient] = None) -> bytes:
    """Fetch a tile image from the upstream URL with health-aware sibling failover and hedging.

    - 多域名同源池（高德/百度/Google）默认使用更紧的读超时（3s）与保守对冲（700ms）：
      主节点 700ms 内返回则零额外请求；超过 700ms 仍无响应才并发拉取兄弟节点并取消慢的一方。
    - 非池单域名源保持 5s 读超时与顺序重试，不误杀慢第三方。
    """
    orig_host = (urlsplit(url).netloc or "").lower()
    in_pool = orig_host in _HOST_TO_POOL

    connect_s = float(get_int("GCJRE_CONNECT_TIMEOUT_SECONDS", 2, minimum=1, maximum=15))
    if in_pool:
        read_s = float(get_int("GCJRE_POOL_READ_TIMEOUT_SECONDS", 3, minimum=1, maximum=30))
    else:
        read_s = float(get_int("GCJRE_READ_TIMEOUT_SECONDS", 5, minimum=1, maximum=30))
    tile_timeout = httpx.Timeout(connect=connect_s, read=read_s, write=read_s, pool=connect_s)

    hedge_delay_ms = get_int("GCJRE_HEDGE_DELAY_MS", 700, minimum=0, maximum=3000)
    hedge_enabled = in_pool and hedge_delay_ms > 0 and (hedge_delay_ms >= 200)

    tried_hosts: Set[str] = set()

    if not hedge_enabled:
        return await _try_sequential_siblings(
            url, client, tile_timeout, tried_hosts, MAX_RETRIES + 1, None
        )

    # ---- 首轮带对冲（多域名池） ----
    url_1 = _select_candidate_url(url, tried_hosts)
    host_1 = (urlsplit(url_1).netloc or "").lower()
    tried_hosts.add(host_1)
    if url_1 != url:
        logger.info("源节点择优/故障切换：%s → %s", orig_host, host_1)

    t0_1 = time.monotonic()
    active_client = client or get_async_client()
    t1: asyncio.Task = asyncio.create_task(_fetch_once(active_client, url_1, tile_timeout))
    t2: Optional[asyncio.Task] = None
    host_2 = ""
    last_exc: Optional[BaseException] = None
    used_attempts = 1

    try:
        done, _pending = await asyncio.wait({t1}, timeout=hedge_delay_ms / 1000.0)
        if t1 in done:
            try:
                data, elapsed_ms = t1.result()
                _record_host_success(host_1, elapsed_ms)
                return data
            except _NonRetryableUpstreamError as exc:
                raise RuntimeError(str(exc)) from exc
            except Exception as exc:
                is_retryable = isinstance(exc, _RetryableUpstreamError) or isinstance(exc, _RETRYABLE_NET_ERRORS)
                if not is_retryable:
                    raise
                _record_host_failure(host_1)
                last_exc = exc
                remaining = MAX_RETRIES + 1 - used_attempts
                return await _try_sequential_siblings(
                    url, client, tile_timeout, tried_hosts, remaining, last_exc
                )

        # t1 超过 hedge_delay_ms 仍未完成：并发对冲最优未试兄弟节点
        url_2 = _select_candidate_url(url, tried_hosts)
        host_2 = (urlsplit(url_2).netloc or "").lower()
        if host_2 == host_1:
            # 无可用兄弟节点，直接等 t1 结束
            data, elapsed_ms = await t1
            _record_host_success(host_1, elapsed_ms)
            return data

        tried_hosts.add(host_2)
        used_attempts = 2
        logger.info("源节点超过 %dms 未响应，启动对冲：%s ‖ %s", hedge_delay_ms, host_1, host_2)
        t2 = asyncio.create_task(_fetch_once(active_client, url_2, tile_timeout))
        task_host = {t1: host_1, t2: host_2}
        pending = {t1, t2}

        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for finished in done:
                f_host = task_host[finished]
                try:
                    data, elapsed_ms = finished.result()
                except _NonRetryableUpstreamError as exc:
                    for p in pending:
                        await _cancel_task(p)
                    raise RuntimeError(str(exc)) from exc
                except Exception as exc:
                    is_retryable = isinstance(exc, _RetryableUpstreamError) or isinstance(exc, _RETRYABLE_NET_ERRORS)
                    if not is_retryable:
                        for p in pending:
                            await _cancel_task(p)
                        raise
                    _record_host_failure(f_host)
                    last_exc = exc
                else:
                    for p in pending:
                        await _cancel_task(p)
                    _record_host_success(f_host, elapsed_ms)
                    if finished is t2:
                        _record_host_slow(host_1, (time.monotonic() - t0_1) * 1000.0)
                    return data

        # t1 与 t2 均失败（可重试），再试第 3 个未试兄弟
        remaining = MAX_RETRIES + 1 - used_attempts
        if remaining > 0:
            return await _try_sequential_siblings(
                url, client, tile_timeout, tried_hosts, remaining, last_exc
            )
        if isinstance(last_exc, _RetryableUpstreamError):
            raise RuntimeError(str(last_exc)) from last_exc
        assert last_exc is not None
        raise last_exc
    finally:
        await _cancel_task(t1)
        await _cancel_task(t2)
