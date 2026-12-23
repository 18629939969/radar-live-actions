"""K 线数据源：Bitget U 本位合约（默认）/ 币安 U 本位合约（原脚本），统一输出币安 klines 行格式。

返回值与原脚本 `requests.get(fapi/v1/klines).json()` 同构：
    [[open_time, open, high, low, close, volume, close_time, quote_vol, trades, taker_base, taker_quote, ignore], ...]
按时间升序，最后一根为当前正在形成的 K 线。

稳定性：所有请求 timeout=(连接 5s, 读取 10s)；每线程独立 Session；全局限速；Bitget 不存在的合约直接跳过。
"""
from __future__ import annotations

import threading
import time

import requests

TIMEOUT = (5, 10)                       # (connect_timeout, read_timeout)
BINANCE_KLINES_URL = "https://fapi.binance.com/fapi/v1/klines"
BITGET_CANDLES_URL = "https://api.bitget.com/api/v2/mix/market/candles"
BITGET_HISTORY_URL = "https://api.bitget.com/api/v2/mix/market/history-candles"
BITGET_CONTRACTS_URL = "https://api.bitget.com/api/v2/mix/market/contracts"
# Bitget 最新 K 线接口只返回最近约 90 天（如 1d 仅 90 根），不足部分用 history-candles 按 90 天窗口向前翻页补齐
BITGET_PAGE_WINDOW_MS = 90 * 86_400_000
BITGET_MAX_PAGES = 8
# 1Dutc = UTC 0 点切日，与币安日线对齐
BITGET_GRANULARITY = {"15m": "15m", "1h": "1H", "4h": "4H", "1d": "1Dutc"}
INTERVAL_MS = {"15m": 900_000, "1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000}

_local = threading.local()


def thread_session() -> requests.Session:
    s = getattr(_local, "session", None)
    if s is None:
        s = _local.session = requests.Session()
        s.headers["User-Agent"] = "radar-live/1.0"
    return s


class SourceBlocked(Exception):
    """接口不可达：IP 地域拦截（HTTP 451/403）、TLS 被断开、DNS/连接失败。"""


class SymbolUnsupported(Exception):
    """该交易所不存在此合约。"""


class RateLimited(Exception):
    """触发限频（HTTP 429/418）。"""


class RateLimiter:
    """跨线程的简单限速：两次请求之间至少间隔 1/per_sec 秒。"""

    def __init__(self, per_sec: float):
        self.gap = 1.0 / per_sec if per_sec else 0.0
        self.lock = threading.Lock()
        self.next = 0.0

    def wait(self):
        if not self.gap:
            return
        with self.lock:
            now = time.monotonic()
            t = max(now, self.next)
            self.next = t + self.gap
        if t > now:
            time.sleep(t - now)


def fetch_binance(session, symbol: str, interval: str, limit: int = 500, timeout=TIMEOUT) -> list:
    try:
        r = session.get(BINANCE_KLINES_URL, params={"symbol": symbol, "interval": interval, "limit": limit},
                        timeout=timeout)
    except (requests.exceptions.SSLError, requests.exceptions.ConnectionError) as e:
        raise SourceBlocked(f"币安连接失败：{type(e).__name__}") from e
    if r.status_code in (451, 403):
        raise SourceBlocked(f"币安拒绝访问 HTTP {r.status_code}（疑似 IP 地域限制）")
    if r.status_code in (418, 429):
        raise RateLimited(f"币安限频 HTTP {r.status_code}")
    if r.status_code == 400 and '"code":-1121' in r.text.replace(" ", ""):
        raise SymbolUnsupported(f"币安无此合约：{symbol}")
    r.raise_for_status()
    return r.json()


def fetch_bitget(session, symbol: str, interval: str, limit: int = 500, timeout=TIMEOUT, end_ms: int | None = None,
                 start_ms: int | None = None) -> list:
    """end_ms 为空：最新 K 线接口（含当前未收盘 K 线）；否则走 history-candles 取 [start_ms, end_ms] 的历史 K 线。"""
    params = {"symbol": symbol, "productType": "USDT-FUTURES", "granularity": BITGET_GRANULARITY[interval],
              "limit": limit}
    url = BITGET_CANDLES_URL
    if end_ms is not None:
        url = BITGET_HISTORY_URL
        params["limit"] = min(limit, 200)
        params["endTime"] = int(end_ms)
        if start_ms is not None:
            params["startTime"] = int(start_ms)
    try:
        r = session.get(url, params=params, timeout=timeout)
    except (requests.exceptions.SSLError, requests.exceptions.ConnectionError) as e:
        raise SourceBlocked(f"Bitget 连接失败：{type(e).__name__}") from e
    if r.status_code in (451, 403):
        raise SourceBlocked(f"Bitget 拒绝访问 HTTP {r.status_code}")
    if r.status_code == 429:
        raise RateLimited("Bitget 限频 HTTP 429")
    try:
        body = r.json()
    except ValueError:
        r.raise_for_status()
        raise
    code = str(body.get("code"))
    if code != "00000":
        msg = str(body.get("msg", ""))
        if "symbol" in msg.lower() or "exist" in msg.lower() or code in ("40034", "40019"):
            raise SymbolUnsupported(f"Bitget 无此合约：{symbol}（{code} {msg}）")
        raise RuntimeError(f"Bitget 返回异常 {code}: {msg}")
    step = INTERVAL_MS[interval]
    rows = []
    for c in sorted(body.get("data") or [], key=lambda x: int(x[0])):
        ts = int(c[0])
        rows.append([ts, c[1], c[2], c[3], c[4], c[5], ts + step - 1, c[6] if len(c) > 6 else "0", 0, "0", "0", "0"])
    return rows


def bitget_listed_symbols(session, timeout=TIMEOUT) -> set[str]:
    r = session.get(BITGET_CONTRACTS_URL, params={"productType": "USDT-FUTURES"}, timeout=timeout)
    body = r.json()
    if str(body.get("code")) != "00000":
        raise RuntimeError(f"Bitget 合约列表获取失败：{str(body)[:200]}")
    return {c["symbol"] for c in body.get("data") or []
            if str(c.get("symbolStatus", "normal")).lower() in ("normal", "listed")}


class KlineSource:
    """mode: bitget（默认）/ binance / auto（优先币安，被拦截时降级 Bitget 并冷却）。线程安全。"""

    def __init__(self, mode: str, state: dict, log, cooldown_min: float = 30, timeout=TIMEOUT,
                 symbol_map: dict | None = None, rate_per_sec: float = 10, listing_ttl_h: float = 12,
                 bitget_unlisted: set[str] | None = None):
        self.mode = mode
        self.state = state
        self.log = log
        self.cooldown_ms = int(cooldown_min * 60_000)
        self.timeout = timeout
        self.symbol_map = symbol_map or {}
        self.rate = RateLimiter(rate_per_sec)
        self.listing_ttl_ms = int(listing_ttl_h * 3600_000)
        self.manual_unlisted = bitget_unlisted or set()
        self.used: set[str] = set()
        self._listed = None
        self._listed_loaded = False
        self._lock = threading.Lock()

    def bitget_listed(self) -> set[str] | None:
        """Bitget 合约列表（缓存在 runtime 状态里 listing_ttl_h 小时）；获取失败返回 None（不过滤）。"""
        with self._lock:
            if self._listed_loaded:
                return self._listed
            self._listed_loaded = True
            cache = self.state.get("bitget_listing") or {}
            now = int(time.time() * 1000)
            if cache.get("symbols") and now - cache.get("ts", 0) < self.listing_ttl_ms:
                self._listed = set(cache["symbols"])
                return self._listed
            try:
                self.rate.wait()
                self._listed = bitget_listed_symbols(thread_session(), self.timeout)
                self.state["bitget_listing"] = {"ts": now, "symbols": sorted(self._listed)}
            except Exception as e:  # noqa: BLE001
                self.log(f"⚠️ Bitget 合约列表获取失败（本轮不做预过滤）：{type(e).__name__}: {e}")
                self._listed = None
            return self._listed

    def _bitget(self, symbol: str, interval: str, limit: int) -> list:
        sym = self.symbol_map.get(symbol, symbol)
        if sym in self.manual_unlisted:
            raise SymbolUnsupported(f"{symbol} 在 Bitget 上不存在（配置标记），已跳过")
        listed = self.bitget_listed()
        if listed is not None and sym not in listed:
            raise SymbolUnsupported(f"{symbol} 不在 Bitget U 本位合约列表中，已跳过")
        self.used.add("bitget")
        self.rate.wait()
        rows = fetch_bitget(thread_session(), sym, interval, limit, self.timeout)
        # 最新接口返回不足 limit 根（如日线仅 90 根）：按 90 天窗口向前翻页补齐
        pages = 0
        while rows and len(rows) < limit and pages < BITGET_MAX_PAGES:
            pages += 1
            end = int(rows[0][0]) - 1
            self.rate.wait()
            older = fetch_bitget(thread_session(), sym, interval, limit - len(rows), self.timeout,
                                 end_ms=end, start_ms=end - BITGET_PAGE_WINDOW_MS)
            older = [r for r in older if int(r[0]) < int(rows[0][0])]
            if not older:
                break                       # 已到合约上线起点
            rows = older + rows
        return rows[-limit:]

    def _binance(self, symbol: str, interval: str, limit: int) -> list:
        self.used.add("binance")
        self.rate.wait()
        return fetch_binance(thread_session(), symbol, interval, limit, self.timeout)

    def fetch(self, symbol: str, interval: str, limit: int = 500) -> list:
        if self.mode == "bitget":
            return self._bitget(symbol, interval, limit)
        if self.mode == "binance":
            return self._binance(symbol, interval, limit)
        now = int(time.time() * 1000)
        if self.state.get("binance_blocked_until", 0) > now:
            return self._bitget(symbol, interval, limit)
        try:
            return self._binance(symbol, interval, limit)
        except SourceBlocked as e:
            self.state["binance_blocked_until"] = now + self.cooldown_ms
            self.log(f"⚠️ {e} → 自动降级为 Bitget（{self.cooldown_ms // 60_000} 分钟内不再尝试币安）")
            return self._bitget(symbol, interval, limit)
