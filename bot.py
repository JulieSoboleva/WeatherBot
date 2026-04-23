import hashlib
import html
import logging
import os
import re
import threading
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

import telebot
from dotenv import load_dotenv
from telebot import apihelper, types
from telebot.apihelper import ApiTelegramException

# Middleware (notify_on_incoming_update) требует флаг до создания TeleBot
apihelper.ENABLE_MIDDLEWARE = True

from storage import (
    get_user_record,
    iter_subscribers_with_coordinates,
    set_user_location,
    set_user_pending,
    update_user_record,
)
from weather_app import (
    analyze_air_pollution,
    get_air_pollution,
    get_city_location,
    get_current_weather,
    get_forecast_5d3h,
    get_onecall_bundle,
)

load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise ValueError("Не установлен BOT_TOKEN")
bot = telebot.TeleBot(BOT_TOKEN)

# --- Константы интерфейса (Reply keyboard) — эмодзи как в макете ---
BTN_NOW = "🌤️ Текущая погода"
BTN_FORECAST = "📅 Прогноз на 5 дней"
BTN_EXTENDED = "📊 Расширенные данные"
BTN_GEO_HINT = "📍 Отправить местоположение"
BTN_COMPARE = "⚖️ Сравнить города"
BTN_NOTIFY = "🔔 Уведомления"
BTN_HELP = "❓ Помощь"

WEEKDAYS_RU = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")
WEEKDAYS_FULL_RU = (
    "Понедельник",
    "Вторник",
    "Среда",
    "Четверг",
    "Пятница",
    "Суббота",
    "Воскресенье",
)

# Кэш последнего прогноза для inline-навигации: chat_id -> данные API + список дней
FORECAST_UI_CACHE: dict[int, dict[str, Any]] = {}

# Планировщик: тик потока (сек) — грубая «имитация»; точный период у каждого пользователя в часах
NOTIFY_TICK_SEC = 20
NOTIFY_HOURS_MIN = 0.5
NOTIFY_HOURS_MAX = 48.0
NOTIFY_HOUR_PRESETS = (1, 2, 3, 6, 12, 24)

logger = logging.getLogger("weatherbot")
_notify_user_locks: dict[int, threading.Lock] = defaultdict(threading.Lock)


def main_reply_keyboard() -> types.ReplyKeyboardMarkup:
    kb = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    kb.row(BTN_NOW, BTN_FORECAST)
    kb.row(BTN_GEO_HINT, BTN_NOTIFY)
    kb.row(BTN_COMPARE, BTN_EXTENDED)
    kb.row(BTN_HELP)
    return kb


def _local_dt(unix_ts: int, offset_sec: int) -> datetime:
    utc = datetime.fromtimestamp(unix_ts, tz=timezone.utc)
    return utc + timedelta(seconds=offset_sec)


def _forecast_slot_emoji(hour: int) -> str:
    """Ночь / утро / день / вечер для слотов 3ч прогноза."""
    if 0 <= hour < 6:
        return "🌙"
    if 6 <= hour < 12:
        return "🌅"
    if 12 <= hour < 18:
        return "☀️"
    return "🌇"


def fmt_wind_deg(deg: Any) -> str:
    try:
        d = float(deg) % 360
    except (TypeError, ValueError):
        return ""
    dirs = (
        "С", "СВ", "В", "ЮВ", "Ю", "ЮЗ", "З", "СЗ", "С"
    )
    idx = int((d + 22.5) // 45) % 8
    return dirs[idx]


def format_now_weather(w: dict[str, Any]) -> str:
    name = w.get("name") or "Место"
    name_esc = html.escape(str(name))
    weather = (w.get("weather") or [{}])[0]
    desc = str(weather.get("description", "")).capitalize()
    main = w.get("main") or {}
    wind = w.get("wind") or {}
    clouds = w.get("clouds") or {}
    tz = int(w.get("timezone") or 0)
    t = main.get("temp")
    feels = main.get("feels_like")
    hum = main.get("humidity")
    pr = main.get("pressure")
    vis = w.get("visibility")
    gust = wind.get("gust")
    wdeg = fmt_wind_deg(wind.get("deg"))
    wind_s = wind.get("speed")
    cloud_pct = clouds.get("all")

    lines: list[str] = [
        "🌤️ <b>Текущая погода</b>",
        f"📍 <b>{name_esc}</b>",
    ]
    if t is not None:
        t_line = f"🌡️ <b>Температура:</b> {t}°C"
        if feels is not None:
            t_line += f" (ощущается как {feels}°C)"
        lines.append(t_line)
    if hum is not None:
        lines.append(f"💧 <b>Влажность:</b> {hum}%")
    if pr is not None:
        lines.append(f"📊 <b>Давление:</b> {pr} гПа")
    if wind_s is not None:
        extra_w = f" ({wdeg})" if wdeg else ""
        lines.append(f"🌪️ <b>Ветер:</b> {wind_s} м/с{extra_w}")
    if gust is not None:
        lines.append(f"💨 <b>Порывы:</b> {gust} м/с")
    if cloud_pct is not None:
        lines.append(f"☁️ <b>Облачность:</b> {cloud_pct}%")
    if vis is not None:
        lines.append(f"👁️ <b>Видимость:</b> {vis/1000:.1f} км")

    sys_ = w.get("sys") or {}
    sr, ss = sys_.get("sunrise"), sys_.get("sunset")
    if sr and ss:
        lines.append(
            f"🌅 <b>Восход:</b> {_local_dt(int(sr), tz).strftime('%H:%M')} · "
            f"🌇 <b>Закат:</b> {_local_dt(int(ss), tz).strftime('%H:%M')}"
        )

    lines.append("")
    lines.append(f"☁️ <b>Условия:</b> {html.escape(desc)}")

    return "\n".join(lines)


def group_forecast_days(forecast: dict[str, Any]) -> list[tuple[str, list[dict[str, Any]]]]:
    tz = int(forecast.get("city", {}).get("timezone") or 0)
    by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for it in forecast.get("list") or []:
        ts = int(it["dt"])
        local = _local_dt(ts, tz)
        key = local.strftime("%Y-%m-%d")
        by_day[key].append(it)
    for k in by_day:
        by_day[k].sort(key=lambda x: int(x["dt"]))
    ordered = sorted(by_day.items(), key=lambda x: x[0])
    return ordered[:5]


def day_pretty_label(day_key: str) -> str:
    d = date.fromisoformat(day_key)
    return f"📅 {WEEKDAYS_RU[d.weekday()]} {d.day:02d}.{d.month:02d}"


def format_day_slots(
    place: str, day_key: str, items: list[dict[str, Any]], tz: int
) -> str:
    d = date.fromisoformat(day_key)
    date_s = d.strftime("%d.%m.%Y")
    wday = WEEKDAYS_FULL_RU[d.weekday()]
    pl = html.escape(place)
    lines: list[str] = [
        "📅 <b>Подробный прогноз</b>",
        f"📍 <b>{pl}</b>",
        f"🗓️ <b>{date_s} — {wday}</b>",
        "",
    ]
    for it in items:
        local = _local_dt(int(it["dt"]), tz)
        hour = local.hour
        em = _forecast_slot_emoji(hour)
        wt = (it.get("weather") or [{}])[0]
        desc = str(wt.get("description", "")).capitalize()
        mn = it.get("main") or {}
        t = mn.get("temp")
        tim = local.strftime("%H:%M")
        t_str = f"{t}°C" if t is not None else "—"
        lines.append(f"{em} {tim}: {t_str}, {html.escape(desc)}")
    return "\n".join(lines)


def format_compare_block(
    user_name_a: str, w_a: dict[str, Any], user_name_b: str, w_b: dict[str, Any]
) -> str:
    """
    Таблица в <pre>: в заголовках — названия, как ввёл пользователь (user_name_a/b).
    """
    ma, mb = w_a.get("main") or {}, w_b.get("main") or {}
    t_a, t_b = ma.get("temp"), mb.get("temp")
    f_a, f_b = ma.get("feels_like"), mb.get("feels_like")
    h_a, h_b = ma.get("humidity"), mb.get("humidity")
    p_a, p_b = ma.get("pressure"), mb.get("pressure")

    c_a = [str(t_a), str(f_a), str(h_a), str(p_a)]
    c_b = [str(t_b), str(f_b), str(h_b), str(p_b)]
    e_a, e_b = html.escape(user_name_a), html.escape(user_name_b)
    label_w = 10
    col2 = max(len(e_a), max((len(x) for x in c_a), default=0), 6)
    col3 = max(len(e_b), max((len(x) for x in c_b), default=0), 6)
    sep_w = label_w + col2 + col3 + 2
    sep = "─" * min(sep_w, 48)
    row_head = f"{'':<{label_w}} {e_a:>{col2}}  {e_b:>{col3}}\n"
    r1 = f"{'t, °C':<{label_w}} {c_a[0]:>{col2}}  {c_b[0]:>{col3}}\n"
    r2 = f"{'ощущ.':<{label_w}} {c_a[1]:>{col2}}  {c_b[1]:>{col3}}\n"
    r3 = f"{'влажн. %':<{label_w}} {c_a[2]:>{col2}}  {c_b[2]:>{col3}}\n"
    r4 = f"{'гПа':<{label_w}} {c_a[3]:>{col2}}  {c_b[3]:>{col3}}"
    return f"<pre>{row_head}{sep}\n{r1}{r2}{r3}{r4}</pre>"


# Порядок и подписи веществ (как в макете карточки «качество воздуха»)
_POLL_ORDER = ("so2", "no2", "pm10", "pm2_5", "o3", "co")
_POLL_DISPLAY = {
    "so2": "SO₂",
    "no2": "NO₂",
    "pm10": "PM₁₀",
    "pm2_5": "PM₂.₅",
    "o3": "O₃",
    "co": "CO",
}


def _uv_index_label_ru(uvi: float) -> str:
    if uvi < 0:
        return "—"
    if uvi < 3:
        return "Низкий"
    if uvi < 6:
        return "Умеренный"
    if uvi < 8:
        return "Высокий"
    if uvi < 11:
        return "Очень высокий"
    return "Экстремальный"


def format_extended_report(
    lat: float, lon: float, place: str, w: dict[str, Any]
) -> str:
    """Карточка «Расширенные данные о погоде» (эмодзи + жирные подписи, как в макете)."""
    name = str(w.get("name") or place or "Место")
    name_esc = html.escape(name)
    weather = (w.get("weather") or [{}])[0]
    desc = str(weather.get("description", "")).capitalize()
    main = w.get("main") or {}
    wind = w.get("wind") or {}
    clouds = w.get("clouds") or {}
    tz = int(w.get("timezone") or 0)
    t = main.get("temp")
    feels = main.get("feels_like")
    hum = main.get("humidity")
    pr = main.get("pressure")
    vis = w.get("visibility")
    ws = wind.get("speed")
    cloud_pct = clouds.get("all")
    sys_ = w.get("sys") or {}
    sr, ss = sys_.get("sunrise"), sys_.get("sunset")

    lines: list[str] = [
        "📊 <b>Расширенные данные о погоде</b>",
        f"📍 <b>{name_esc}</b>",
    ]
    if t is not None:
        t_line = f"🌡️ <b>Температура:</b> {t}°C"
        if feels is not None:
            t_line += f" (ощущается как {feels}°C)"
        lines.append(t_line)
    if hum is not None:
        lines.append(f"💧 <b>Влажность:</b> {hum}%")
    if pr is not None:
        lines.append(f"📊 <b>Давление:</b> {pr} гПа")
    if ws is not None:
        lines.append(f"🌪️ <b>Ветер:</b> {ws} м/с")
    if vis is not None:
        lines.append(f"👁️ <b>Видимость:</b> {vis/1000:.1f} км")
    if cloud_pct is not None:
        lines.append(f"☁️ <b>Облачность:</b> {cloud_pct}%")
    if sr and ss:
        lines.append(
            f"🌅 <b>Восход:</b> {_local_dt(int(sr), tz).strftime('%H:%M')}"
        )
        lines.append(
            f"🌇 <b>Закат:</b> {_local_dt(int(ss), tz).strftime('%H:%M')}"
        )

    one, oerr, _ = get_onecall_bundle(lat, lon)
    uvi_val: Optional[float] = None
    if not oerr and one and isinstance(one.get("current"), dict):
        raw_uv = one["current"].get("uvi")
        if raw_uv is not None:
            try:
                uvi_val = float(raw_uv)
            except (TypeError, ValueError):
                uvi_val = None
    if uvi_val is not None:
        u_l = _uv_index_label_ru(uvi_val)
        lines.append(
            f"☀️ <b>UV индекс:</b> {uvi_val} ({html.escape(u_l)})"
        )

    lines.append("")
    ap, aerr, _ = get_air_pollution(lat, lon)
    if not aerr and ap and ap.get("list"):
        comp = ap["list"][0].get("components") or {}
        summ = analyze_air_pollution(comp, extended=True)
        lines.append("🏭 <b>Качество воздуха:</b>")
        lines.append(
            f"Общий статус воздуха: {html.escape(summ['overall_label'])}"
        )
        pollutants: dict[str, Any] = summ.get("pollutants") or {}
        above_lines: list[str] = []
        for key in _POLL_ORDER:
            p = pollutants.get(key)
            if not p or p.get("in_good_range", True):
                continue
            title = _POLL_DISPLAY.get(key, key)
            v = p.get("value")
            lab = p.get("label_ru", "")
            try:
                v_str = f"{float(v):.2f}"
            except (TypeError, ValueError):
                v_str = str(v)
            above_lines.append(
                f"{title}: {v_str} мкг/м³ - {html.escape(lab)}"
            )
        lines.append("Превышения нормы:")
        if above_lines:
            lines.extend(above_lines)
        else:
            lines.append("нет")
    elif aerr:
        lines.append(
            f"🏭 <b>Качество воздуха:</b> не удалось загрузить ({html.escape(aerr)})"
        )
    else:
        lines.append("🏭 <b>Качество воздуха:</b> нет данных")

    lines.append("")
    lines.append(f"☁️ <b>Условия:</b> {html.escape(desc)}")

    return "\n".join(lines)


def _is_rain_code(wid: int) -> bool:
    return 200 <= wid < 600


def _forecast_rain_tomorrow(forecast: dict[str, Any]) -> bool:
    tz = int(forecast.get("city", {}).get("timezone") or 0)
    now_loc = datetime.now(timezone.utc) + timedelta(seconds=tz)
    tomorrow = (now_loc.date() + timedelta(days=1))
    for it in forecast.get("list") or []:
        local = _local_dt(int(it["dt"]), tz)
        if local.date() != tomorrow:
            continue
        wid = int((it.get("weather") or [{}])[0].get("id") or 0)
        pop = float(it.get("pop") or 0)
        if pop >= 0.35 or _is_rain_code(wid):
            return True
    return False


def _clamp_notify_interval_hours(h: float) -> float:
    if h != h:  # NaN
        return 2.0
    return max(NOTIFY_HOURS_MIN, min(NOTIFY_HOURS_MAX, float(h)))


def _is_notify_due(rec: dict[str, Any]) -> bool:
    if not rec.get("notify"):
        return False
    if rec.get("lat") is None or rec.get("lon") is None:
        return False
    last = rec.get("notify_last_check_ts")
    if last is None:
        return True
    sec = _clamp_notify_interval_hours(float(rec.get("notify_interval_hours") or 2.0)) * 3600.0
    return (time.time() - float(last)) >= sec


def _do_weather_notify_check_unlocked(chat_id: int, rec: dict[str, Any]) -> None:
    """Одна проверка: API, рассылка, обновление last_* (при удачном current)."""
    lat, lon = rec.get("lat"), rec.get("lon")
    if lat is None or lon is None:
        return
    w, werr, _ = get_current_weather(float(lat), float(lon))
    fc, ferr, _ = get_forecast_5d3h(float(lat), float(lon))
    if werr or not w:
        logger.debug("notify check skip: no current weather chat=%s err=%s", chat_id, werr)
        return
    wid = int((w.get("weather") or [{}])[0].get("id") or 0)
    wmain = str((w.get("weather") or [{}])[0].get("main") or "")
    place = rec.get("place_label") or w.get("name") or "точка"
    last_id = rec.get("last_weather_id")
    last_main = str(rec.get("last_weather_main") or "")
    msgs: list[str] = []
    new_rain_date: Optional[str] = None

    if last_id is not None and (wid != int(last_id) or wmain.lower() != last_main.lower()):
        msgs.append(
            f"Погода сейчас изменилась ({html.escape(place)}): {html.escape(wmain)}."
        )

    if not ferr and fc:
        ftz = int(fc.get("city", {}).get("timezone") or 0)
        now_loc = datetime.now(timezone.utc) + timedelta(seconds=ftz)
        today_s = now_loc.strftime("%Y-%m-%d")
        if _forecast_rain_tomorrow(fc) and rec.get("last_rain_alert_date") != today_s:
            msgs.append(
                f"В ближайшее время ожидаются осадки в зоне «{html.escape(place)}» "
                f"(по прогнозу на завтра)."
            )
            new_rain_date = today_s

    for m in msgs:
        try:
            bot.send_message(chat_id, m, parse_mode="HTML")
        except Exception as e:
            logger.exception("notifier: send chat=%s: %s", chat_id, e)

    fields: dict[str, Any] = {
        "last_weather_id": wid,
        "last_weather_main": wmain,
        "notify_last_check_ts": time.time(),
    }
    if new_rain_date is not None:
        fields["last_rain_alert_date"] = new_rain_date
    update_user_record(chat_id, **fields)


def try_notify_due_for_chat(chat_id: int) -> None:
    """Проверка по «расписанию» при входящем апдейте (middleware)."""
    u = get_user_record(chat_id)
    if not _is_notify_due(u):
        return
    with _notify_user_locks[chat_id]:
        u2 = get_user_record(chat_id)
        if not _is_notify_due(u2):
            return
        _do_weather_notify_check_unlocked(chat_id, u2)


def notifier_loop() -> None:
    time.sleep(15)
    while True:
        try:
            subs = iter_subscribers_with_coordinates()
            if subs:
                logger.debug("notifier tick: подписчиков %d", len(subs))
            for chat_id, rec in subs:
                if not _is_notify_due(rec):
                    continue
                with _notify_user_locks[chat_id]:
                    rec2 = get_user_record(chat_id)
                    if not _is_notify_due(rec2):
                        continue
                    _do_weather_notify_check_unlocked(chat_id, rec2)
        except Exception as e:
            logger.exception("notifier_loop: %s", e)
        time.sleep(NOTIFY_TICK_SEC)


def _notify_settings_caption(u: dict[str, Any]) -> str:
    on = bool(u.get("notify"))
    h = _clamp_notify_interval_hours(float(u.get("notify_interval_hours") or 2.0))
    st = "✅ включены" if on else "⏸ выключены"
    return (
        f"🔔 <b>Уведомления о погоде</b>\n"
        f"📡 <b>Статус:</b> {st}\n"
        f"⏱ <b>Интервал:</b> {h:g} ч\n\n"
        "🌧 Сообщения при: <b>дожде на завтра</b> в прогнозе или <b>смене</b> текущей погоды.\n"
        f"⏰ Проверка: тик раз в {NOTIFY_TICK_SEC} с и при вашем сообщении в боте "
        "(если срок истёк)."
    )


def _notify_settings_keyboard(u: dict[str, Any]) -> types.InlineKeyboardMarkup:
    on = bool(u.get("notify"))
    cur = _clamp_notify_interval_hours(float(u.get("notify_interval_hours") or 2.0))
    kb = types.InlineKeyboardMarkup(row_width=3)
    kb.row(
        types.InlineKeyboardButton(
            "✓ Вкл" if on else "Вкл",
            callback_data="nfy:on",
        ),
        types.InlineKeyboardButton(
            "✓ Выкл" if not on else "Выкл",
            callback_data="nfy:off",
        ),
    )
    row1: list[types.InlineKeyboardButton] = []
    row2: list[types.InlineKeyboardButton] = []
    for i, p in enumerate(NOTIFY_HOUR_PRESETS):
        mark = "✓ " if abs(cur - float(p)) < 0.01 else ""
        btn = types.InlineKeyboardButton(
            f"{mark}{p} ч",
            callback_data=f"nfy:h:{p}",
        )
        (row1 if i < 3 else row2).append(btn)
    kb.row(*row1)
    kb.row(*row2)
    return kb


def _parse_two_cities(text: str) -> Optional[tuple[str, str]]:
    t = text.strip()
    for sep in ("|", ";", "/", "—", "–", "-"):
        if sep in t:
            a, b = t.split(sep, 1)
            a, b = a.strip(), b.strip()
            if len(a) >= 2 and len(b) >= 2:
                return a, b
    m = re.match(
        r"^\s*([^,]+?)\s*,\s*(.+?)\s*$",
        t,
    )
    if m:
        a, b = m.group(1).strip(), m.group(2).strip()
        if len(a) >= 2 and len(b) >= 2:
            return a, b
    return None


def _inline_weather_result_parts(w: dict[str, Any]) -> tuple[str, str, str]:
    """title (≤64), description, HTML-текст сообщения."""
    name = str(w.get("name") or "Погода")
    wt = (w.get("weather") or [{}])[0]
    desc = str(wt.get("description", "")).capitalize()
    main = w.get("main") or {}
    t = main.get("temp")
    t_str = f"{t} °C" if t is not None else "—"
    title = f"{name} · {t_str}"[:64]
    desc_line = (desc or "—")[:200]
    owid = w.get("id")
    link = (
        f"https://openweathermap.org/city/{owid}" if owid is not None else
        "https://openweathermap.org/weather-map"
    )
    body = (
        f"<b>{html.escape(name)}</b>\n"
        f"{html.escape(t_str)} — {html.escape(desc)}\n"
        f'<a href="{link}">Прогноз и карта (OpenWeatherMap)</a>'
    )
    return title, desc_line, body


# --- Handlers ---


@bot.message_handler(commands=["start"])
def cmd_start(message: types.Message) -> None:
    logger.info("cmd /start chat=%s user=%s", message.chat.id, message.from_user)
    get_user_record(message.chat.id)
    bot.send_message(
        message.chat.id,
        "☀️ <b>Текущая погода</b> в любом городе\n"
        "📅 <b>Прогноз на 5 дней</b> вперёд\n"
        "📍 <b>Погода по вашему местоположению</b>\n"
        "🔔 <b>Погодные уведомления</b>\n"
        "⚖️ <b>Сравнение погоды</b> в разных городах\n"
        "📊 <b>Расширенная информация</b> о погоде\n\n"
        "Выберите действие из меню ниже или откройте /help.",
        parse_mode="HTML",
        reply_markup=main_reply_keyboard(),
    )


@bot.message_handler(commands=["help"])
def cmd_help(message: types.Message) -> None:
    logger.info("cmd /help chat=%s", message.chat.id)
    bot.send_message(
        message.chat.id,
        "🌤️ <b>Текущая погода</b> — введите город после кнопки.\n"
        "📅 <b>Прогноз</b> — сначала сохраните место: 🌤️ + город или 📍 геолокация.\n"
        "📊 <b>Расширенные данные</b> — подробная карточка (в т.ч. УФ, воздух).\n"
        "⚖️ <b>Сравнение</b> — <code>Москва, Казань</code> или <code>Париж | Берлин</code>\n"
        "🔔 <b>Уведомления</b> — интервал и вкл/выкл (нужны координаты).\n"
        "📍 <b>Местоположение</b> — через 📎 вложения → «Геолокация».\n"
        "💬 <b>Inline</b> — <code>@username_вашего_бота Город</code> в любом чате.\n",
        parse_mode="HTML",
        reply_markup=main_reply_keyboard(),
    )


@bot.message_handler(func=lambda m: m.text == BTN_HELP)
def on_help_btn(message: types.Message) -> None:
    cmd_help(message)


@bot.message_handler(func=lambda m: m.text == BTN_GEO_HINT or m.text == BTN_NOTIFY)
def on_geo_hint(message: types.Message) -> None:
    if message.text == BTN_GEO_HINT:
        logger.info("button geo hint chat=%s", message.chat.id)
        bot.send_message(
            message.chat.id,
            "📍 <b>Как отправить точку</b>\n"
            "Нажмите 📎 → «Геолокация» и выберите место на карте — "
            "я сохраню координаты для прогноза и уведомлений.",
            parse_mode="HTML",
        )
        return
    u = get_user_record(message.chat.id)
    if u.get("lat") is None:
        bot.send_message(
            message.chat.id,
            "🌤️ Сначала укажите город (кнопка «Текущая погода») или "
            "📍 отправьте геолокацию.",
        )
        return
    logger.info("open notify settings chat=%s", message.chat.id)
    bot.send_message(
        message.chat.id,
        _notify_settings_caption(u),
        parse_mode="HTML",
        reply_markup=_notify_settings_keyboard(u),
    )


@bot.message_handler(func=lambda m: m.text == BTN_NOW)
def on_now_city(message: types.Message) -> None:
    logger.info("button current weather (await city) chat=%s", message.chat.id)
    set_user_pending(message.chat.id, "city_now")
    bot.send_message(
        message.chat.id,
        "🌤️ <b>Текущая погода</b>\n"
        "Введите <b>название города</b> (по-русски или по-английски):",
        parse_mode="HTML",
        reply_markup=main_reply_keyboard(),
    )


@bot.message_handler(func=lambda m: m.text == BTN_EXTENDED)
def on_extended(message: types.Message) -> None:
    logger.info("button extended report chat=%s", message.chat.id)
    set_user_pending(message.chat.id, "extended")
    bot.send_message(
        message.chat.id,
        "📊 <b>Расширенные данные</b>\n"
        "Введите <b>город</b> или отправьте <b>📍 геолокацию</b> — в отчёте: "
        "температура, ветер, УФ, загрязнение воздуха и ссылка на OWM.",
        parse_mode="HTML",
        reply_markup=main_reply_keyboard(),
    )


@bot.message_handler(func=lambda m: m.text == BTN_COMPARE)
def on_compare(message: types.Message) -> None:
    logger.info("button compare cities chat=%s", message.chat.id)
    set_user_pending(message.chat.id, "compare")
    bot.send_message(
        message.chat.id,
        "⚖️ <b>Сравнение городов</b>\n"
        "Введите два города, например:\n"
        "<code>Москва, Лондон</code> или <code>Париж | Берлин</code>",
        parse_mode="HTML",
        reply_markup=main_reply_keyboard(),
    )


@bot.message_handler(func=lambda m: m.text == BTN_FORECAST)
def on_forecast_btn(message: types.Message) -> None:
    logger.info("button 5d forecast chat=%s", message.chat.id)
    u = get_user_record(message.chat.id)
    lat, lon = u.get("lat"), u.get("lon")
    if lat is None or lon is None:
        bot.send_message(
            message.chat.id,
            "🌤️ Сначала сохраните место: кнопка «Текущая погода» + город "
            "или 📍 «Отправить местоположение».",
        )
        return
    place = u.get("place_label") or "ваше место"
    forecast, err, _ = get_forecast_5d3h(float(lat), float(lon))
    if err or not forecast:
        bot.send_message(message.chat.id, err or "Нет данных прогноза.")
        return
    days = group_forecast_days(forecast)
    if not days:
        bot.send_message(message.chat.id, "Пустой прогноз.")
        return
    FORECAST_UI_CACHE[message.chat.id] = {
        "forecast": forecast,
        "days": days,
        "place": place,
    }
    kb = types.InlineKeyboardMarkup(row_width=3)
    for i, (dk, _) in enumerate(days):
        kb.add(
            types.InlineKeyboardButton(
                day_pretty_label(dk),
                callback_data=f"fc:i:{i}",
            )
        )
    tz = int(forecast.get("city", {}).get("timezone") or 0)
    head = (
        f"📅 <b>Прогноз на 5 дней</b>\n"
        f"📍 {html.escape(place)}\n"
        f"Выберите день (UTC{tz//3600:+d})."
    )
    bot.send_message(
        message.chat.id,
        head,
        parse_mode="HTML",
        reply_markup=kb,
    )


@bot.message_handler(content_types=["location"])
def on_location(message: types.Message) -> None:
    logger.info(
        "location chat=%s lat=%s lon=%s",
        message.chat.id,
        getattr(message.location, "latitude", None),
        getattr(message.location, "longitude", None),
    )
    loc = message.location
    if not loc:
        return
    lat_f = float(loc.latitude)
    lon_f = float(loc.longitude)
    rec = get_user_record(message.chat.id)
    pending = rec.get("pending")

    w, err, _ = get_current_weather(lat_f, lon_f)
    if err or not w:
        bot.send_message(message.chat.id, err or "Ошибка погоды")
        return

    label = "Геолокация"
    nm = w.get("name")
    if nm:
        label = str(nm)
    set_user_location(message.chat.id, lat_f, lon_f, label)
    set_user_pending(message.chat.id, None)

    if pending == "extended":
        txt = format_extended_report(lat_f, lon_f, label, w)
        bot.send_message(
            message.chat.id,
            txt,
            parse_mode="HTML",
            reply_markup=main_reply_keyboard(),
        )
        return

    bot.send_message(
        message.chat.id,
        f"📍 <b>Координаты сохранены</b> ({html.escape(label)})\n\n"
        + format_now_weather(w),
        parse_mode="HTML",
        reply_markup=main_reply_keyboard(),
    )


@bot.callback_query_handler(func=lambda c: c.data and c.data.startswith("fc:"))
def on_forecast_cb(call: types.CallbackQuery) -> None:
    chat_id = call.message.chat.id
    parts = (call.data or "").split(":")
    cache = FORECAST_UI_CACHE.get(chat_id)
    if not cache:
        bot.answer_callback_query(
            call.id, "Сначала откройте прогноз: кнопка «📅 Прогноз на 5 дней»."
        )
        return
    forecast = cache["forecast"]
    days: list[tuple[str, list[dict[str, Any]]]] = cache["days"]
    place = str(cache.get("place") or "Место")
    tz = int(forecast.get("city", {}).get("timezone") or 0)

    if len(parts) >= 2 and parts[1] == "m":
        logger.info("callback forecast menu chat=%s", chat_id)
        kb = types.InlineKeyboardMarkup(row_width=3)
        for i, (dk, _) in enumerate(days):
            kb.add(
                types.InlineKeyboardButton(
                    day_pretty_label(dk),
                    callback_data=f"fc:i:{i}",
                )
            )
        head = (
            f"📅 <b>Прогноз на 5 дней</b>\n"
            f"📍 {html.escape(place)}\n"
            f"Выберите день (UTC{tz//3600:+d})."
        )
        bot.edit_message_text(
            head,
            chat_id,
            call.message.message_id,
            parse_mode="HTML",
            reply_markup=kb,
        )
        bot.answer_callback_query(call.id)
        return

    if len(parts) >= 3 and parts[1] == "i":
        try:
            idx = int(parts[2])
        except ValueError:
            bot.answer_callback_query(call.id)
            return
        if idx < 0 or idx >= len(days):
            bot.answer_callback_query(call.id)
            return
        logger.info("callback forecast day=%s chat=%s", idx, chat_id)
        dk, items = days[idx]
        text = format_day_slots(place, dk, items, tz)
        kb = types.InlineKeyboardMarkup()
        kb.add(
            types.InlineKeyboardButton(
                "◀️ Назад к выбору дня", callback_data="fc:m"
            )
        )
        bot.edit_message_text(
            text,
            chat_id,
            call.message.message_id,
            parse_mode="HTML",
            reply_markup=kb,
        )
        bot.answer_callback_query(call.id)
        return

    bot.answer_callback_query(call.id)


@bot.callback_query_handler(func=lambda c: c.data and c.data.startswith("nfy:"))
def on_notify_settings_cb(call: types.CallbackQuery) -> None:
    if not call.message or not call.message.chat:
        bot.answer_callback_query(call.id)
        return
    chat_id = call.message.chat.id
    data = (call.data or "").strip()
    parts = data.split(":")
    if len(parts) < 2:
        bot.answer_callback_query(call.id)
        return
    if parts[1] == "on":
        update_user_record(chat_id, notify=True)
        logger.info("notify set ON chat=%s", chat_id)
    elif parts[1] == "off":
        update_user_record(chat_id, notify=False)
        logger.info("notify set OFF chat=%s", chat_id)
    elif parts[1] == "h" and len(parts) >= 3:
        try:
            h = _clamp_notify_interval_hours(float(parts[2]))
        except (TypeError, ValueError):
            bot.answer_callback_query(call.id, "Некорректный интервал")
            return
        update_user_record(chat_id, notify_interval_hours=h)
        logger.info("notify interval chat=%s -> %s h", chat_id, h)
    u = get_user_record(chat_id)
    try:
        bot.edit_message_text(
            _notify_settings_caption(u),
            chat_id,
            call.message.message_id,
            parse_mode="HTML",
            reply_markup=_notify_settings_keyboard(u),
        )
    except ApiTelegramException as e:
        if e.error_code == 400 and e.description and "message is not modified" in e.description:
            pass
        else:
            raise
    bot.answer_callback_query(call.id)


@bot.message_handler(
    func=lambda m: m.content_type == "text"
    and get_user_record(m.chat.id).get("pending") == "compare"
)
def handle_compare_text(message: types.Message) -> None:
    pair = _parse_two_cities(message.text or "")
    if not pair:
        bot.send_message(
            message.chat.id,
            "Не разобрал два города. Пример: <code>Москва, Сочи</code>",
            parse_mode="HTML",
        )
        return
    set_user_pending(message.chat.id, None)
    a, b = pair
    display_a, display_b = a.strip(), b.strip()
    ca, ea, _la, _ = get_city_location(a)
    cb, eb, _lb, _ = get_city_location(b)
    if ea or not ca:
        logger.warning("compare: city1 geocode fail chat=%s err=%s", message.chat.id, ea)
        bot.send_message(message.chat.id, ea or "Ошибка первого города")
        return
    if eb or not cb:
        logger.warning("compare: city2 geocode fail chat=%s err=%s", message.chat.id, eb)
        bot.send_message(message.chat.id, eb or "Ошибка второго города")
        return
    wa, wea, _ = get_current_weather(ca[0], ca[1])
    wb, web, _ = get_current_weather(cb[0], cb[1])
    if wea or not wa:
        logger.warning("compare: weather1 fail chat=%s err=%s", message.chat.id, wea)
        bot.send_message(message.chat.id, wea or "Погода (1)")
        return
    if web or not wb:
        logger.warning("compare: weather2 fail chat=%s err=%s", message.chat.id, web)
        bot.send_message(message.chat.id, web or "Погода (2)")
        return
    text = format_compare_block(display_a, wa, display_b, wb)
    title = (
        f"⚖️ <b>Сравнение городов</b>\n"
        f"📍 {html.escape(display_a)} — {html.escape(display_b)}\n"
    )
    logger.info(
        "compare ok chat=%s %r vs %r",
        message.chat.id,
        display_a,
        display_b,
    )
    bot.send_message(
        message.chat.id,
        title + text,
        parse_mode="HTML",
        reply_markup=main_reply_keyboard(),
    )


@bot.message_handler(
    func=lambda m: m.content_type == "text"
    and get_user_record(m.chat.id).get("pending") == "extended"
)
def handle_extended_text(message: types.Message) -> None:
    set_user_pending(message.chat.id, None)
    city = (message.text or "").strip()
    logger.info("extended (city) chat=%s city=%r", message.chat.id, city[:80])
    if len(city) < 2:
        bot.send_message(message.chat.id, "Слишком короткое название.")
        return
    coords, err, label, _ = get_city_location(city)
    if err or not coords:
        bot.send_message(message.chat.id, err or "Город не найден.")
        return
    lat, lon = coords
    set_user_location(message.chat.id, lat, lon, label or city)
    w, werr, _ = get_current_weather(lat, lon)
    if werr or not w:
        bot.send_message(message.chat.id, werr or "Ошибка погоды")
        return
    txt = format_extended_report(lat, lon, label or city, w)
    bot.send_message(
        message.chat.id,
        txt,
        parse_mode="HTML",
        reply_markup=main_reply_keyboard(),
    )


@bot.message_handler(
    func=lambda m: m.content_type == "text"
    and get_user_record(m.chat.id).get("pending") == "city_now"
)
def handle_city_now(message: types.Message) -> None:
    set_user_pending(message.chat.id, None)
    city = (message.text or "").strip()
    logger.info("current weather city chat=%s city=%r", message.chat.id, city[:80])
    if len(city) < 2:
        bot.send_message(message.chat.id, "Введите хотя бы 2 символа.")
        return
    coords, err, label, _ = get_city_location(city)
    if err or not coords:
        bot.send_message(message.chat.id, err or "Ошибка.")
        return
    lat, lon = coords
    set_user_location(message.chat.id, lat, lon, label or city)
    w, werr, _ = get_current_weather(lat, lon)
    if werr or not w:
        bot.send_message(message.chat.id, werr or "Ошибка погоды")
        return
    bot.send_message(
        message.chat.id,
        format_now_weather(w),
        parse_mode="HTML",
        reply_markup=main_reply_keyboard(),
    )


@bot.message_handler(content_types=["text"])
def fallback_text(message: types.Message) -> None:
    if message.text and message.text.startswith("/"):
        return
    bot.send_message(
        message.chat.id,
        "👇 Выберите сценарий <b>кнопками меню</b> внизу или наберите /help.",
        parse_mode="HTML",
        reply_markup=main_reply_keyboard(),
    )


@bot.inline_handler(func=lambda _q: True)
def handle_inline_weather(inline_q: types.InlineQuery) -> None:
    """@bot <город> — карточка: место, температура, описание, ссылка на OWM."""
    text = (inline_q.query or "").strip()
    if len(text) < 2:
        try:
            bot.answer_inline_query(inline_q.id, [], cache_time=1, is_personal=True)
        except Exception as e:
            logger.debug("answer_inline_query (empty): %s", e)
        return
    logger.info("inline query %r user=%s", text[:100], inline_q.from_user)
    try:
        coords, err, _label, _ = get_city_location(text)
        if err or not coords:
            em = err or "Город не найден"
            res = types.InlineQueryResultArticle(
                id="e0",
                title=em[:64],
                description="Попробуйте другое название",
                input_message_content=types.InputTextMessageContent(
                    f"❌ {html.escape(em)}",
                ),
            )
            bot.answer_inline_query(inline_q.id, [res], cache_time=20, is_personal=True)
            return
        lat, lon = coords
        w, werr, _ = get_current_weather(lat, lon)
        if werr or not w:
            em = werr or "Нет ответа API"
            res = types.InlineQueryResultArticle(
                id="e1",
                title=em[:64],
                input_message_content=types.InputTextMessageContent(html.escape(em)),
            )
            bot.answer_inline_query(inline_q.id, [res], cache_time=20, is_personal=True)
            return
        title, description, body = _inline_weather_result_parts(w)
        res_id = hashlib.sha256(
            f"{round(lat, 4)},{round(lon, 4)},{text}".encode("utf-8")
        ).hexdigest()[:20]
        res = types.InlineQueryResultArticle(
            id=res_id,
            title=title,
            description=description,
            input_message_content=types.InputTextMessageContent(
                body,
                parse_mode="HTML",
            ),
        )
        bot.answer_inline_query(inline_q.id, [res], cache_time=60, is_personal=False)
    except Exception as e:
        logger.exception("inline query: %s", e)
        try:
            bot.answer_inline_query(inline_q.id, [], is_personal=True)
        except Exception:
            pass


@bot.middleware_handler()
def notify_on_incoming_update(_bot: telebot.TeleBot, update: types.Update) -> None:
    """Дополнительная проверка расписания при любом входящем update (как «пинг»)."""
    try:
        chat_id: Optional[int] = None
        if update.message and update.message.chat:
            chat_id = update.message.chat.id
        elif update.edited_message and update.edited_message.chat:
            chat_id = update.edited_message.chat.id
        elif update.callback_query and update.callback_query.message and update.callback_query.message.chat:
            chat_id = update.callback_query.message.chat.id
        if chat_id is not None:
            try_notify_due_for_chat(chat_id)
    except Exception as e:
        logger.debug("notify_on_incoming_update: %s", e)


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    logger.info("Старт бота, polling…")
    t = threading.Thread(target=notifier_loop, daemon=True, name="weather-notify")
    t.start()
    bot.infinity_polling(skip_pending=True, interval=0, timeout=60)
