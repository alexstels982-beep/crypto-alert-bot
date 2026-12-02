"""Публичные рыночные данные Bybit (USDT-фьючерсы). Ключи API не нужны."""
from __future__ import annotations

import asyncio
import logging
import time

import aiohttp

from conditions import RSI_PERIOD, VOLUME_LOOKBACK, Alert, pct_change, rsi, volume_ratio

log = logging.getLogger("bybit")
BASE = "https://api.bybit.com/v5/market/"


class BybitError(Exception):
    pass


class Bybit:
    def __init__(self, session: aiohttp.ClientSession):
        self.session = session
        self._tickers: dict[str, dict] = {}
        self._tickers_at = 0.0

    async def _get(self, path: str, **params) -> dict:
        for attempt in range(3):
            try:
                async with self.session.get(BASE + path, params=params,
                                            timeout=aiohttp.ClientTimeout(total=15)) as r:
                    data = await r.json(content_type=None)
                if data.get("retCode") == 0:
                    return data["result"]
                raise BybitError(data.get("retMsg", "unknown error"))
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                if attempt == 2:
                    raise BybitError(str(e)) from e
                await asyncio.sleep(1 + attempt)
        raise BybitError("unreachable")

    async def tickers(self, max_age: float = 20) -> dict[str, dict]:
        """Все USDT-фьючерсы одним запросом: цена, фандинг, OI, изменение за 24ч."""
        if time.monotonic() - self._tickers_at > max_age:
            result = await self._get("tickers", category="linear")
            self._tickers = {t["symbol"]: t for t in result["list"]}
            self._tickers_at = time.monotonic()
        return self._tickers

    async def klines(self, symbol: str, interval: str, limit: int) -> list[list[str]]:
        """Свечи от старых к новым; последняя — текущая (незакрытая)."""
        result = await self._get("kline", category="linear", symbol=symbol,
                                 interval=interval, limit=limit)
        return list(reversed(result["list"]))

    async def open_interest(self, symbol: str, limit: int) -> list[float]:
        """OI с шагом 5 минут, от старых к новым."""
        result = await self._get("open-interest", category="linear", symbol=symbol,
                                 intervalTime="5min", limit=limit)
        return [float(x["openInterest"]) for x in reversed(result["list"])]


async def metric(api: Bybit, alert: Alert, cache: dict) -> float | None:
    """Текущее значение показателя, который проверяет алерт. cache — общий на один цикл проверки."""
    tickers = await api.tickers()
    t = tickers.get(alert.symbol)
    if t is None:
        return None
    price = float(t["lastPrice"])

    if alert.kind == "level":
        return price
    if alert.kind == "funding":
        return float(t["fundingRate"]) * 100

    if alert.kind == "change":
        steps = int(alert.period) // 5
        key = ("k", alert.symbol, "5", steps + 1)
        if key not in cache:
            cache[key] = await api.klines(alert.symbol, "5", steps + 1)
        candles = cache[key]
        return pct_change(float(candles[0][1]), price) if candles else None

    if alert.kind == "oi":
        steps = int(alert.period) // 5
        key = ("oi", alert.symbol, steps + 1)
        if key not in cache:
            cache[key] = await api.open_interest(alert.symbol, steps + 1)
        series = cache[key]
        return pct_change(series[0], series[-1]) if len(series) > 1 else None

    if alert.kind in ("rsi", "volume"):
        limit = 200 if alert.kind == "rsi" else VOLUME_LOOKBACK + 2
        key = ("k", alert.symbol, alert.period, limit)
        if key not in cache:
            cache[key] = await api.klines(alert.symbol, alert.period, limit)
        closed = cache[key][:-1]  # только закрытые свечи — без «дрожания» сигнала
        if alert.kind == "rsi":
            return rsi([float(c[4]) for c in closed], RSI_PERIOD)
        return volume_ratio([float(c[5]) for c in closed], VOLUME_LOOKBACK)
    return None
