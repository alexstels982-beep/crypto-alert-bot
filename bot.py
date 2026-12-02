"""Telegram-бот крипто-алертов по данным Bybit.

Запуск:  python bot.py [--config config.json]
"""
from __future__ import annotations

import argparse
import asyncio
import html
import json
import logging
from datetime import datetime, timedelta
from pathlib import Path

import aiohttp
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, KeyboardButton, Message, ReplyKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bybit import Bybit, BybitError, metric
from conditions import (COOLDOWNS, KINDS,NEEDS_TIMEFRAME, NEEDS_WINDOW, TIMEFRAMES, WINDOWS, Alert,
                        check, describe, fmt_price, fmt_value, normalize_symbol,
                        parse_funding, parse_number, parse_rsi, parse_signed_percent)
from storage import Storage

log = logging.getLogger("alert-bot")
router = Router()

BTN_NEW = "➕ Новый алерт"
BTN_LIST = "📋 Мои алерты"
BTN_PRICE = "💹 Цена монеты"
BTN_HELP = "ℹ️ Помощь"
MENU = {BTN_NEW, BTN_LIST, BTN_PRICE, BTN_HELP}
EXAMPLES = {
    "level": "<code>65000</code> или <code>0.52</code>",
    "change": "<code>3</code>, <code>+3</code> или <code>-3</code>",
    "oi": "<code>5</code>, <code>+5</code> или <code>-5</code>",
    "funding": "<code>0.05</code> или <code>-0.03</code>",
    "volume": "<code>3</code> (от 1 до 100)",
    "rsi": "<code>&gt;70</code> или <code>&lt;30</code>",
}

PROMPTS = {
    "level": "Введите уровень цены. Сейчас {coin}: <b>{price}</b>",
    "change": "На сколько процентов? <code>3</code> — в любую сторону, "
              "<code>+3</code> — только рост, <code>-3</code> — только падение.",
    "oi": "На сколько процентов изменится открытый интерес? <code>5</code>, <code>+5</code> или <code>-5</code>.",
    "funding": "Порог фандинга в %. Сейчас: <b>{funding}</b>\n"
               "<code>0.05</code> — сработает при фандинге ≥ 0.05%, <code>-0.03</code> — при ≤ −0.03%.",
    "volume": "Во сколько раз объём свечи должен превысить средний за 20 свечей? Например, <code>3</code>.",
    "rsi": "Порог RSI: <code>&gt;70</code> — перекупленность, <code>&lt;30</code> — перепроданность.",
}


class NewAlert(StatesGroup):
    symbol = State()
    threshold = State()


class Quote(StatesGroup):
    symbol = State()


class KindCB(CallbackData, prefix="kind"):
    kind: str


class PeriodCB(CallbackData, prefix="per"):
    value: str


class RepeatCB(CallbackData, prefix="rep"):
    repeat: bool


class CooldownCB(CallbackData, prefix="cd"):
    minutes: int


class DeleteCB(CallbackData, prefix="del"):
    id: int


def main_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=BTN_NEW), KeyboardButton(text=BTN_LIST)],
                  [KeyboardButton(text=BTN_PRICE), KeyboardButton(text=BTN_HELP)]],
        resize_keyboard=True,
    )


async def quote_text(api: Bybit, symbol: str) -> str | None:
    t = (await api.tickers()).get(symbol)
    if not t:
        return None
    change = float(t["price24hPcnt"]) * 100
    oi_usd = float(t.get("openInterestValue") or 0)
    turnover = float(t.get("turnover24h") or 0)
    return (f"<b>{symbol}</b>\n"
            f"Цена: <b>{fmt_price(float(t['lastPrice']))}</b> ({change:+.2f}% за 24ч)\n"
            f"Фандинг: {float(t['fundingRate']) * 100:+.4f}%\n"
            f"Открытый интерес: ${oi_usd / 1e6:,.1f} млн\n"
            f"Оборот 24ч: ${turnover / 1e6:,.1f} млн").replace(",", " ")


# ---------- меню ----------

@router.message(CommandStart())
async def start(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer(
        "Привет! Я слежу за крипто-рынком (фьючерсы Bybit) и пишу, когда срабатывает ваше условие:\n\n"
        "🎯 цена дошла до уровня\n📈 цена изменилась на N% за период\n💸 фандинг выше/ниже порога\n"
        "📊 открытый интерес резко изменился\n🔊 всплеск объёма\n〰️ RSI в зоне перекупленности/перепроданности\n\n"
        "Нажмите «➕ Новый алерт».",
        reply_markup=main_menu(),
    )


@router.message(F.text == BTN_HELP)
@router.message(Command("help"))
async def help_(message: Message, cfg: dict) -> None:
    await message.answer(
        "<b>Как это работает</b>\n"
        f"Бот проверяет рынок каждые {cfg['check_interval_seconds']} секунд.\n\n"
        "• <b>Один раз</b> — алерт удаляется после срабатывания.\n"
        f"• <b>Повторять</b> — сработает снова, когда условие сначала перестанет выполняться, "
        "и не чаще выбранного интервала (15 мин, 1 час, 4 часа или раз в день).\n"
        "• RSI и объём считаются по закрытым свечам.\n\n"
        "Быстрая цена: отправьте <code>/p btc</code>.\n\n"
        "<i>Бот присылает уведомления о рынке и не является инвестиционной рекомендацией.</i>")


@router.message(F.text == BTN_PRICE)
async def price_ask(message: Message, state: FSMContext) -> None:
    await state.set_state(Quote.symbol)
    await message.answer("Какая монета? Например: <code>btc</code>, <code>eth</code>, <code>sol</code>")


@router.message(Command("p"))
async def price_cmd(message: Message, api: Bybit) -> None:
    parts = (message.text or "").split(maxsplit=1)
    await _send_quote(message, api, parts[1] if len(parts) > 1 else "btc")


@router.message(Quote.symbol, F.text, ~F.text.in_(MENU))
async def price_symbol(message: Message, state: FSMContext, api: Bybit) -> None:
    await state.clear()
    await _send_quote(message, api, message.text)


async def _send_quote(message: Message, api: Bybit, text: str) -> None:
    try:
        q = await quote_text(api, normalize_symbol(text))
    except BybitError:
        await message.answer("Биржа сейчас не отвечает, попробуйте через минуту.")
        return
    await message.answer(q or "Такой монеты нет среди фьючерсов Bybit.")


# ---------- новый алерт ----------

@router.message(F.text == BTN_NEW)
async def new_alert(message: Message, state: FSMContext, db: Storage, cfg: dict) -> None:
    await state.clear()
    if db.count(message.from_user.id) >= cfg["max_alerts_per_user"]:
        await message.answer(f"У вас уже {cfg['max_alerts_per_user']} алертов — удалите лишние в «📋 Мои алерты».")
        return
    await state.set_state(NewAlert.symbol)
    await message.answer("Какая монета? Например: <code>btc</code>, <code>eth</code>, <code>sol</code>")


@router.message(NewAlert.symbol, F.text, ~F.text.in_(MENU))
async def got_symbol(message: Message, state: FSMContext, api: Bybit) -> None:
    symbol = normalize_symbol(message.text)
    try:
        tickers = await api.tickers()
    except BybitError:
        await message.answer("Биржа сейчас не отвечает, попробуйте через минуту.")
        return
    if symbol not in tickers:
        await message.answer("Не нашёл такую монету среди фьючерсов Bybit. Попробуйте ещё раз, например <code>btc</code>.")
        return
    await state.update_data(symbol=symbol)
    kb = InlineKeyboardBuilder()
    for kind, title in KINDS.items():
        kb.button(text=title, callback_data=KindCB(kind=kind))
    kb.adjust(1)
    await message.answer(f"<b>{symbol}</b> · {fmt_price(float(tickers[symbol]['lastPrice']))}\n"
                         "Что отслеживать?", reply_markup=kb.as_markup())


@router.callback_query(KindCB.filter())
async def got_kind(cb: CallbackQuery, callback_data: KindCB, state: FSMContext, api: Bybit) -> None:
    data = await state.get_data()
    if "symbol" not in data:
        await cb.answer("Начните заново: «➕ Новый алерт»", show_alert=True)
        return
    kind = callback_data.kind
    await state.update_data(kind=kind)
    await cb.message.edit_text(f"<b>{data['symbol']}</b> · {KINDS[kind]}")
    if kind in NEEDS_WINDOW or kind in NEEDS_TIMEFRAME:
        options = WINDOWS if kind in NEEDS_WINDOW else TIMEFRAMES
        kb = InlineKeyboardBuilder()
        for value, title in options.items():
            kb.button(text=title, callback_data=PeriodCB(value=value))
        kb.adjust(4)
        question = "За какой период?" if kind in NEEDS_WINDOW else "Какой таймфрейм?"
        await cb.message.answer(question, reply_markup=kb.as_markup())
    else:
        await _ask_threshold(cb.message, state, api)
    await cb.answer()


@router.callback_query(PeriodCB.filter())
async def got_period(cb: CallbackQuery, callback_data: PeriodCB, state: FSMContext, api: Bybit) -> None:
    data = await state.get_data()
    if "kind" not in data:
        await cb.answer("Начните заново: «➕ Новый алерт»", show_alert=True)
        return
    await state.update_data(period=callback_data.value)
    title = WINDOWS.get(callback_data.value) or TIMEFRAMES.get(callback_data.value)
    await cb.message.edit_text(f"Период: <b>{title}</b>")
    await _ask_threshold(cb.message, state, api)
    await cb.answer()


async def _ask_threshold(message: Message, state: FSMContext, api: Bybit) -> None:
    data = await state.get_data()
    t = (await api.tickers())[data["symbol"]]
    await state.set_state(NewAlert.threshold)
    await message.answer(PROMPTS[data["kind"]].format(
        coin=data["symbol"], price=fmt_price(float(t["lastPrice"])),
        funding=f"{float(t['fundingRate']) * 100:+.4f}%"))


@router.message(NewAlert.threshold, F.text, ~F.text.in_(MENU))
async def got_threshold(message: Message, state: FSMContext, api: Bybit) -> None:
    data = await state.get_data()
    kind, text = data["kind"], message.text
    if kind == "level":
        value = parse_number(text)
        if not value or value <= 0:
            await message.answer("Нужно число, например <code>65000</code> или <code>0.52</code>.")
            return
        price = float((await api.tickers())[data["symbol"]]["lastPrice"])
        parsed = (value, "up" if value > price else "down")
    elif kind in ("change", "oi"):
        parsed = parse_signed_percent(text)
    elif kind == "funding":
        parsed = parse_funding(text)
    elif kind == "rsi":
        parsed = parse_rsi(text)
    else:  # volume
        value = parse_number(text)
        parsed = (value, "up") if value and 1 < value <= 100 else None
    if parsed is None:
        await message.answer("Не понял значение. Пример: " + EXAMPLES[kind])
        return
    await state.update_data(threshold=parsed[0], direction=parsed[1])
    kb = InlineKeyboardBuilder()
    kb.button(text="Один раз", callback_data=RepeatCB(repeat=False))
    kb.button(text="🔁 Повторять", callback_data=RepeatCB(repeat=True))
    preview = Alert(0, 0, data["symbol"], kind, parsed[0], parsed[1], data.get("period", ""))
    await message.answer(f"{describe(preview)}\n\nКак часто уведомлять?", reply_markup=kb.as_markup())


@router.callback_query(RepeatCB.filter())
async def got_repeat(cb: CallbackQuery, callback_data: RepeatCB, state: FSMContext,
                     db: Storage, api: Bybit) -> None:
    data = await state.get_data()
    if "threshold" not in data:
        await cb.answer("Начните заново: «➕ Новый алерт»", show_alert=True)
        return
    if not callback_data.repeat:
        await _save_alert(cb, state, db, api, repeat=False, cooldown=0)
        return
    kb = InlineKeyboardBuilder()
    for minutes, title in COOLDOWNS.items():
        kb.button(text=title, callback_data=CooldownCB(minutes=minutes))
    kb.adjust(4)
    preview = Alert(0, 0, data["symbol"], data["kind"], data["threshold"], data["direction"],
                    data.get("period", ""))
    await cb.message.edit_text(f"{describe(preview)}\n\n🔁 Повторять не чаще, чем:",
                               reply_markup=kb.as_markup())
    await cb.answer()


@router.callback_query(CooldownCB.filter())
async def got_cooldown(cb: CallbackQuery, callback_data: CooldownCB, state: FSMContext,
                       db: Storage, api: Bybit) -> None:
    if "threshold" not in await state.get_data():
        await cb.answer("Начните заново: «➕ Новый алерт»", show_alert=True)
        return
    await _save_alert(cb, state, db, api, repeat=True, cooldown=callback_data.minutes)


def repeat_label(a: Alert) -> str:
    return f"🔁 {COOLDOWNS.get(a.cooldown, f'{a.cooldown} мин')}" if a.repeat else "один раз"


async def _save_alert(cb: CallbackQuery, state: FSMContext, db: Storage, api: Bybit, *,
                      repeat: bool, cooldown: int) -> None:
    data = await state.get_data()
    await state.clear()
    alert_id = db.add(user_id=cb.from_user.id, symbol=data["symbol"], kind=data["kind"],
                      threshold=data["threshold"], direction=data["direction"],
                      period=data.get("period", ""), repeat=repeat, cooldown=cooldown,
                      now=datetime.now())
    alert = Alert(alert_id, cb.from_user.id, data["symbol"], data["kind"], data["threshold"],
                  data["direction"], data.get("period", ""), repeat, cooldown)
    text = f"✅ Алерт создан\n{describe(alert)}\n{repeat_label(alert)}"
    try:
        current = await metric(api, alert, {})
        if current is not None:
            text += f"\n\nСейчас: <b>{fmt_value(alert.kind, current)}</b>"
    except BybitError:
        pass
    await cb.message.edit_text(text)
    await cb.answer()


# ---------- список ----------

@router.message(F.text == BTN_LIST)
async def list_alerts(message: Message, db: Storage) -> None:
    alerts = db.user_alerts(message.from_user.id)
    if not alerts:
        await message.answer("Алертов пока нет. Нажмите «➕ Новый алерт».")
        return
    kb = InlineKeyboardBuilder()
    lines = []
    for i, a in enumerate(alerts, 1):
        lines.append(f"{i}. {html.escape(describe(a))} · {repeat_label(a)}")
        kb.button(text=f"🗑 {i}", callback_data=DeleteCB(id=a.id))
    kb.adjust(5)
    await message.answer("<b>Ваши алерты</b>\n\n" + "\n".join(lines) + "\n\nУдалить:",
                         reply_markup=kb.as_markup())


@router.callback_query(DeleteCB.filter())
async def delete_alert(cb: CallbackQuery, callback_data: DeleteCB, db: Storage) -> None:
    ok = db.delete(callback_data.id, cb.from_user.id)
    await cb.answer("Удалено" if ok else "Уже удалён")
    alerts = db.user_alerts(cb.from_user.id)
    if not alerts:
        await cb.message.edit_text("Алертов больше нет.")
        return
    kb = InlineKeyboardBuilder()
    lines = []
    for i, a in enumerate(alerts, 1):
        lines.append(f"{i}. {html.escape(describe(a))} · {repeat_label(a)}")
        kb.button(text=f"🗑 {i}", callback_data=DeleteCB(id=a.id))
    kb.adjust(5)
    await cb.message.edit_text("<b>Ваши алерты</b>\n\n" + "\n".join(lines) + "\n\nУдалить:",
                               reply_markup=kb.as_markup())


# ---------- проверка условий ----------

async def checker(bot: Bot, api: Bybit, db: Storage, cfg: dict) -> None:
    disarmed: set[int] = set()  # повторяющиеся алерты ждут, пока условие перестанет выполняться
    while True:
        started = asyncio.get_running_loop().time()
        cache: dict = {}
        for alert in db.active():
            try:
                value = await metric(api, alert, cache)
            except BybitError as e:
                log.warning("Нет данных для %s: %s", alert.symbol, e)
                continue
            hit = check(alert, value)
            if not hit:
                disarmed.discard(alert.id)
                continue
            if alert.id in disarmed:
                continue
            now = datetime.now()
            last = db.last_fired(alert.id)
            if alert.repeat and last and now - last < timedelta(minutes=alert.cooldown):
                continue
            text = (f"🔔 <b>{alert.symbol}</b>\n{html.escape(describe(alert))}\n"
                    f"Сейчас: <b>{fmt_value(alert.kind, value)}</b>")
            if alert.kind != "level":
                price = float((await api.tickers())[alert.symbol]["lastPrice"])
                text += f"\nЦена: {fmt_price(price)}"
            text += "\n\n🔁 Алерт продолжает работать" if alert.repeat else "\n\nАлерт выполнен и удалён"
            try:
                await bot.send_message(alert.user_id, text)
            except Exception as e:
                log.warning("Не отправлено %s: %s", alert.user_id, e)
            db.fired(alert, now)
            disarmed.add(alert.id)
        spent = asyncio.get_running_loop().time() - started
        await asyncio.sleep(max(5.0, cfg["check_interval_seconds"] - spent))


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default="config.json")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = {"check_interval_seconds": 60, "repeat_cooldown_minutes": 60,
           "max_alerts_per_user": 20, "db_path": "alerts.db"}
    cfg.update(json.loads(Path(args.config).read_text(encoding="utf-8-sig")))

    db = Storage(cfg["db_path"])
    bot = Bot(cfg["token"], default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    async with aiohttp.ClientSession() as session:
        api = Bybit(session)
        dp = Dispatcher()
        dp.workflow_data.update(cfg=cfg, db=db, api=api)
        dp.include_router(router)
        task = asyncio.create_task(checker(bot, api, db, cfg))
        try:
            log.info("Бот запущен")
            await dp.start_polling(bot)
        finally:
            task.cancel()
            db.close()


if __name__ == "__main__":
    asyncio.run(main())
