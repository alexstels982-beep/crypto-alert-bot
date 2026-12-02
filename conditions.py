"""Типы алертов, разбор ввода пользователя и проверка условий. Чистые функции."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

# kind → (название в меню, нужен ли выбор периода/таймфрейма)
KINDS = {
    "level": "🎯 Цена дойдёт до уровня",
    "change": "📈 Цена изменится на %",
    "funding": "💸 Фандинг",
    "oi": "📊 Открытый интерес изменится на %",
    "volume": "🔊 Всплеск объёма",
    "rsi": "〰️ RSI",
}
WINDOWS = {"15": "15 мин", "60": "1 час", "240": "4 часа", "1440": "24 часа"}  # минуты
TIMEFRAMES = {"15": "15м", "60": "1ч", "240": "4ч", "D": "1д"}  # интервалы Bybit
COOLDOWNS = {15: "15 мин", 60: "1 час", 240: "4 часа", 1440: "раз в день"}
NEEDS_WINDOW = {"change", "oi"}
NEEDS_TIMEFRAME = {"volume", "rsi"}
RSI_PERIOD = 14
VOLUME_LOOKBACK = 20


@dataclass
class Alert:
    id: int
    user_id: int
    symbol: str
    kind: str
    threshold: float
    direction: str  # up | down | any
    period: str = ""  # окно (минуты) или таймфрейм
    repeat: bool = False
    cooldown: int = 60  # минут между повторными уведомлениями
    params: dict = field(default_factory=dict)


# ---------- разбор ввода ----------

def normalize_symbol(text: str) -> str:
    """'btc' → 'BTCUSDT', 'eth/usdt' → 'ETHUSDT', 'SOLUSDT' → 'SOLUSDT'."""
    s = re.sub(r"[^A-Za-z0-9]", "", text).upper()
    if not s:
        return ""
    return s if s.endswith("USDT") or s.endswith("USDC") else s + "USDT"


def parse_number(text: str) -> float | None:
    t = text.strip().replace(",", ".").replace("%", "").replace(" ", "").replace(" ", "")
    try:
        return float(t)
    except ValueError:
        return None


def parse_signed_percent(text: str) -> tuple[float, str] | None:
    """'3' → (3, any), '+3' → (3, up), '-2.5' → (2.5, down)."""
    t = text.strip()
    value = parse_number(t)
    if value is None or value == 0:
        return None
    if t.startswith("+"):
        return abs(value), "up"
    if t.startswith("-"):
        return abs(value), "down"
    return abs(value), "any"


def parse_rsi(text: str) -> tuple[float, str] | None:
    """'>70' или '70' → (70, up); '<30' или '30' → (30, down)."""
    t = text.strip()
    value = parse_number(t.lstrip("<>="))
    if value is None or not 0 < value < 100:
        return None
    if t.startswith(">"):
        return value, "up"
    if t.startswith("<"):
        return value, "down"
    return value, "up" if value >= 50 else "down"


def parse_funding(text: str) -> tuple[float, str] | None:
    """'0.05' → фандинг ≥ 0.05%; '-0.03' → фандинг ≤ −0.03%."""
    value = parse_number(text)
    if value is None or value == 0 or abs(value) > 5:
        return None
    return value, "up" if value > 0 else "down"


# ---------- расчёты ----------

def pct_change(old: float, new: float) -> float:
    return (new - old) / old * 100 if old else 0.0


def rsi(closes: list[float], period: int = RSI_PERIOD) -> float | None:
    """RSI Уайлдера. closes — от старых к новым."""
    if len(closes) <= period:
        return None
    gains, losses = 0.0, 0.0
    for a, b in zip(closes[:period], closes[1:period + 1]):
        d = b - a
        gains += max(d, 0)
        losses += max(-d, 0)
    avg_gain, avg_loss = gains / period, losses / period
    for a, b in zip(closes[period:], closes[period + 1:]):
        d = b - a
        avg_gain = (avg_gain * (period - 1) + max(d, 0)) / period
        avg_loss = (avg_loss * (period - 1) + max(-d, 0)) / period
    if avg_loss == 0:
        return 100.0
    return 100 - 100 / (1 + avg_gain / avg_loss)


def volume_ratio(volumes: list[float], lookback: int = VOLUME_LOOKBACK) -> float | None:
    """Объём последней закрытой свечи к среднему за lookback свечей до неё. volumes — от старых к новым."""
    if len(volumes) < lookback + 1:
        return None
    base = sum(volumes[-lookback - 1:-1]) / lookback
    return volumes[-1] / base if base else None


def crossed(value: float, threshold: float, direction: str) -> bool:
    if direction == "up":
        return value >= threshold
    if direction == "down":
        return value <= threshold
    return abs(value) >= threshold


def check(alert: Alert, value: float | None) -> bool:
    """value — текущее значение метрики алерта (цена, % изменения, фандинг в %, RSI, кратность объёма)."""
    if value is None:
        return False
    if alert.kind == "change" or alert.kind == "oi":
        if alert.direction == "up":
            return value >= alert.threshold
        if alert.direction == "down":
            return value <= -alert.threshold
        return abs(value) >= alert.threshold
    if alert.kind == "volume":
        return value >= alert.threshold
    return crossed(value, alert.threshold, alert.direction)


# ---------- тексты ----------

def fmt_price(x: float) -> str:
    if x >= 1000:
        return f"{x:,.0f}".replace(",", " ")
    if x >= 1:
        return f"{x:.2f}".rstrip("0").rstrip(".")
    return f"{x:.8f}".rstrip("0").rstrip(".")


def _arrow(direction: str) -> str:
    return {"up": "≥", "down": "≤"}.get(direction, "±")


def describe(a: Alert) -> str:
    coin = a.symbol
    if a.kind == "level":
        side = "поднимется до" if a.direction == "up" else "опустится до"
        return f"{coin}: цена {side} {fmt_price(a.threshold)}"
    if a.kind in ("change", "oi"):
        what = "цена" if a.kind == "change" else "открытый интерес"
        sign = {"up": "+", "down": "−"}.get(a.direction, "±")
        return f"{coin}: {what} {sign}{a.threshold:g}% за {WINDOWS.get(a.period, a.period)}"
    if a.kind == "funding":
        return f"{coin}: фандинг {_arrow(a.direction)} {a.threshold:g}%"
    if a.kind == "volume":
        return f"{coin}: объём свечи {TIMEFRAMES.get(a.period, a.period)} ≥ {a.threshold:g}× от среднего"
    if a.kind == "rsi":
        return f"{coin}: RSI {TIMEFRAMES.get(a.period, a.period)} {_arrow(a.direction)} {a.threshold:g}"
    return coin


def fmt_value(kind: str, value: float) -> str:
    if kind == "level":
        return fmt_price(value)
    if kind in ("change", "oi"):
        return f"{value:+.2f}%"
    if kind == "funding":
        return f"{value:+.4f}%"
    if kind == "volume":
        return f"{value:.1f}×"
    return f"{value:.1f}"
