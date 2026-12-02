from datetime import datetime

import pytest

from conditions import (Alert, check, describe, fmt_price, normalize_symbol, parse_funding,
                        parse_rsi, parse_signed_percent, pct_change, rsi, volume_ratio)
from storage import Storage


@pytest.mark.parametrize("text,symbol", [("btc", "BTCUSDT"), (" Eth/USDT ", "ETHUSDT"),
                                         ("SOLUSDT", "SOLUSDT"), ("1000pepe", "1000PEPEUSDT"), ("", "")])
def test_normalize_symbol(text, symbol):
    assert normalize_symbol(text) == symbol


def test_parsers():
    assert parse_signed_percent("3") == (3, "any")
    assert parse_signed_percent("+2,5%") == (2.5, "up")
    assert parse_signed_percent("-4") == (4, "down")
    assert parse_signed_percent("0") is None and parse_signed_percent("abc") is None
    assert parse_rsi(">70") == (70, "up") and parse_rsi("<30") == (30, "down")
    assert parse_rsi("75") == (75, "up") and parse_rsi("25") == (25, "down")
    assert parse_rsi("150") is None
    assert parse_funding("0.05") == (0.05, "up") and parse_funding("-0.03") == (-0.03, "down")
    assert parse_funding("10") is None


def test_rsi_known_values():
    assert rsi([float(x) for x in range(1, 30)]) == 100.0  # только рост
    assert rsi([float(x) for x in range(30, 1, -1)]) == pytest.approx(0.0)
    flat_wave = [100, 101] * 20
    assert 40 < rsi(flat_wave) < 60
    assert rsi([1.0] * 5) is None  # мало данных


def test_volume_and_change():
    assert volume_ratio([10.0] * 20 + [30.0]) == pytest.approx(3.0)
    assert volume_ratio([10.0] * 5) is None
    assert pct_change(100, 103) == pytest.approx(3.0)


def a(kind, threshold, direction, period=""):
    return Alert(1, 1, "BTCUSDT", kind, threshold, direction, period)


def test_check():
    assert check(a("level", 65000, "up"), 65010) and not check(a("level", 65000, "up"), 64990)
    assert check(a("level", 60000, "down"), 59990)
    assert check(a("change", 3, "any", "60"), -3.2) and not check(a("change", 3, "up", "60"), -3.2)
    assert check(a("change", 3, "down", "60"), -3.2)
    assert check(a("oi", 5, "up", "60"), 5.1)
    assert check(a("funding", 0.05, "up"), 0.06) and check(a("funding", -0.03, "down"), -0.04)
    assert check(a("volume", 3, "up", "60"), 3.5) and not check(a("volume", 3, "up", "60"), 2.0)
    assert check(a("rsi", 70, "up", "240"), 72) and check(a("rsi", 30, "down", "240"), 28)
    assert not check(a("rsi", 30, "down", "240"), None)


def test_describe_and_format():
    assert describe(a("level", 65000, "up")) == "BTCUSDT: цена поднимется до 65 000"
    assert describe(a("change", 3, "down", "60")) == "BTCUSDT: цена −3% за 1 час"
    assert describe(a("rsi", 70, "up", "240")) == "BTCUSDT: RSI 4ч ≥ 70"
    assert fmt_price(0.00001234) == "0.00001234" and fmt_price(2.5) == "2.5"


def test_storage_lifecycle():
    db = Storage(":memory:")
    now = datetime(2026, 12, 2, 12)
    once = db.add(user_id=7, symbol="BTCUSDT", kind="level", threshold=65000, direction="up",
                  period="", repeat=False, now=now)
    rep = db.add(user_id=7, symbol="ETHUSDT", kind="rsi", threshold=70, direction="up",
                 period="240", repeat=True, cooldown=240, now=now)
    assert {x.id: x.cooldown for x in db.active()}[rep] == 240
    assert db.count(7) == 2
    alerts = {x.id: x for x in db.active()}
    db.fired(alerts[once], now)
    db.fired(alerts[rep], now)
    assert [x.id for x in db.user_alerts(7)] == [rep]  # одноразовый удалён, повторяющийся остался
    assert db.last_fired(rep) == now
    assert db.delete(rep, user_id=999) is False  # чужой алерт не удалить
    assert db.delete(rep, user_id=7) is True and db.count(7) == 0
