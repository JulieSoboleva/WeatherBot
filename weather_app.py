import hashlib
import json
import os
import pprint
import time
import urllib.parse
from pathlib import Path
from typing import Any, Optional

import requests
from dotenv import load_dotenv

load_dotenv()

API_KEY = os.getenv("OW_API_KEY")
RETRY_BACKOFF_SEC = (1, 2, 4)

# Кэш ответов OWM: ./.cache/<sha256>.json, TTL 10 мин, ключ внутри payload
_CACHE_DIR = Path(__file__).resolve().parent / ".cache"
_CACHE_TTL_SEC = 600

_EP_GEO = "geo_1.0_direct"
_EP_WEATHER = "weather_2.5"
_EP_FORECAST = "forecast_2.5"
_EP_AIR = "air_pollution_2.5"
_EP_ONECALL = "onecall_3.0"


def _owm_cache_path(lat: float, lon: float, endpoint: str) -> Path:
    key = f"{round(lat, 5)},{round(lon, 5)},{endpoint}"
    h = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return _CACHE_DIR / f"{h}.json"


def _owm_cache_read(lat: float, lon: float, endpoint: str) -> Optional[Any]:
    path = _owm_cache_path(lat, lon, endpoint)
    if not path.is_file():
        return None
    try:
        with open(path, encoding="utf-8") as f:
            rec: Any = json.load(f)
    except (OSError, ValueError, json.JSONDecodeError, TypeError):
        return None
    ts = rec.get("fetched_at")
    if ts is None or (time.time() - float(ts)) > _CACHE_TTL_SEC:
        return None
    return rec.get("json")


def _owm_cache_write(lat: float, lon: float, endpoint: str, json_data: Any) -> None:
    try:
        _CACHE_DIR.mkdir(parents=True, exist_ok=True)
        path = _owm_cache_path(lat, lon, endpoint)
        payload = {
            "fetched_at": time.time(),
            "key": {"lat": round(lat, 5), "lon": round(lon, 5), "endpoint": endpoint},
            "json": json_data,
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    except OSError:
        pass


def _geo_cache_coords_and_endpoint(city: str) -> tuple[float, float, str]:
    h = hashlib.sha256(city.strip().lower().encode("utf-8")).hexdigest()[:20]
    return 0.0, 0.0, f"{_EP_GEO}_{h}"


def _parse_owm_error_message(response: requests.Response) -> Optional[str]:
    try:
        data = response.json()
        if isinstance(data, dict) and "message" in data:
            return str(data["message"])
    except (ValueError, TypeError):
        pass
    return None


def request_with_retry(url: str) -> tuple[Optional[requests.Response], Optional[str], bool]:
    """
    Возвращает (response, сообщение_об_ошибке, предлагать_кэш).
    Кэш предлагают при исчерпании повторов по сети/429/5xx.
    """
    last_err: Optional[str] = None
    offer_cache = False
    for attempt in range(4):
        try:
            response = requests.get(url, timeout=30)
            if response.status_code == 401:
                extra = _parse_owm_error_message(response)
                msg = "Неверный API-ключ. Проверьте переменную API_KEY в файле .env."
                if extra:
                    msg = f"{msg} ({extra})"
                return None, msg, False
            if response.status_code == 429 or response.status_code >= 500:
                last_err = (
                    f"Сервис временно недоступен или перегружен (код {response.status_code}). "
                    "Повторите запрос позже."
                )
                offer_cache = True
                if attempt < 3:
                    time.sleep(RETRY_BACKOFF_SEC[attempt])
                    continue
                return None, last_err, offer_cache
            if response.status_code != 200:
                extra = _parse_owm_error_message(response)
                msg = f"Ошибка запроса: код {response.status_code}."
                if extra:
                    msg = f"{msg} {extra}"
                return None, msg, False
            return response, None, False
        except requests.RequestException as e:
            last_err = f"Сетевая ошибка: {e}"
            offer_cache = True
            if attempt < 3:
                time.sleep(RETRY_BACKOFF_SEC[attempt])
                continue
            return None, last_err, offer_cache
    return None, last_err or "Не удалось выполнить запрос.", offer_cache


def get_city_location(
    city: str, limit: int = 1
) -> tuple[Optional[tuple[float, float]], Optional[str], Optional[str], bool]:
    """
    Геокодинг города: (широта, долгота), ошибка, человекочитаемое название, предлагать_кэш.
    """
    clat, clon, gep = _geo_cache_coords_and_endpoint(city)
    cached: Any = _owm_cache_read(clat, clon, gep)
    if isinstance(cached, list):
        data: Any = cached
    else:
        q = urllib.parse.quote(city.strip())
        url = f"https://api.openweathermap.org/geo/1.0/direct?q={q}&appid={API_KEY}&limit={limit}&lang=ru"
        response, err, offer_cache = request_with_retry(url)
        if err:
            return None, err, None, offer_cache
        try:
            data = response.json()
        except ValueError:
            return None, "Не удалось разобрать ответ геокодинга (некорректный JSON).", None, False
        _owm_cache_write(clat, clon, gep, data)
    if not isinstance(data, list) or len(data) == 0:
        return None, "Город не найден. Проверьте написание или попробуйте другое название.", None, False
    item = data[0]
    lat, lon = float(item["lat"]), float(item["lon"])
    loc_names = item.get("local_names")
    name: Optional[str] = None
    if isinstance(loc_names, dict):
        name = loc_names.get("ru") or loc_names.get("en")
    if not name:
        name = str(item.get("name") or city.strip())
    state = str(item.get("state") or "").strip()
    country = str(item.get("country") or "").strip()
    parts: list[str] = [name]
    if state:
        parts.append(state)
    if country:
        parts.append(country)
    label = ", ".join(parts)
    return (lat, lon), None, label, False


def get_coordinates(
    city: str, limit: int=1
) -> tuple[Optional[tuple[float, float]], Optional[str], bool]:
    coords, err, _, offer_cache = get_city_location(city, limit)
    return coords, err, offer_cache


def get_current_weather(
    lat: float, lon: float
) -> tuple[Optional[dict], Optional[str], bool]:
    hit = _owm_cache_read(lat, lon, _EP_WEATHER)
    if isinstance(hit, dict):
        return hit, None, False
    url = (
        "https://api.openweathermap.org/data/2.5/weather"
        f"?lat={lat}&lon={lon}&appid={API_KEY}&units=metric&lang=ru"
    )
    response, err, offer_cache = request_with_retry(url)
    if err:
        return None, err, offer_cache
    try:
        j = response.json()
    except ValueError:
        return None, "Не удалось разобрать ответ о погоде (некорректный JSON).", False
    _owm_cache_write(lat, lon, _EP_WEATHER, j)
    return j, None, False

# Получение прогноза погоды на 5 дней с шагом 3 часа
def get_forecast_5d3h(lat: float, lon: float) -> list[dict]:
    hit = _owm_cache_read(lat, lon, _EP_FORECAST)
    if isinstance(hit, dict):
        return hit, None, False
    url = f"https://api.openweathermap.org/data/2.5/forecast?lat={lat}&lon={lon}&appid={API_KEY}&units=metric&lang=ru"
    response, err, offer_cache = request_with_retry(url)
    if err:
        return None, err, offer_cache
    try:
        j = response.json()
    except ValueError:
        return None, "Не удалось разобрать ответ о погоде (некорректный JSON).", False
    _owm_cache_write(lat, lon, _EP_FORECAST, j)
    return j, None, False


def get_air_pollution(lat: float, lon: float) -> dict:
    hit = _owm_cache_read(lat, lon, _EP_AIR)
    if isinstance(hit, dict):
        return hit, None, False
    url = f"https://api.openweathermap.org/data/2.5/air_pollution?lat={lat}&lon={lon}&appid={API_KEY}&units=metric&lang=ru"
    response, err, offer_cache = request_with_retry(url)
    if err:
        return None, err, offer_cache
    try:
        j = response.json()
    except ValueError:
        return None, "Не удалось разобрать ответ о загрязнении воздуха (некорректный JSON).", False
    _owm_cache_write(lat, lon, _EP_AIR, j)
    return j, None, False


def get_onecall_bundle(
    lat: float, lon: float
) -> tuple[Optional[dict[str, Any]], Optional[str], bool]:
    """
    One Call API 3.0 (текущие данные в поле current, в т.ч. uvi).
    Может быть недоступен для ключа без подписки — тогда вернётся ошибка.
    """
    url = (
        "https://api.openweathermap.org/data/3.0/onecall"
        f"?lat={lat}&lon={lon}&exclude=minutely,hourly,daily,alerts&appid={API_KEY}"
        "&units=metric&lang=ru"
    )
    hit = _owm_cache_read(lat, lon, _EP_ONECALL)
    if isinstance(hit, dict):
        data: Any = hit
    else:
        response, err, offer_cache = request_with_retry(url)
        if err:
            return None, err, offer_cache
        try:
            data = response.json()
        except ValueError:
            return None, "Не удалось разобрать ответ One Call (некорректный JSON).", False
        _owm_cache_write(lat, lon, _EP_ONECALL, data)
    if not isinstance(data, dict):
        return None, "Пустой ответ One Call.", False
    return data, None, False


# Шкала OpenWeather (μg/m³): уровни 1–4 — полуинтервалы [a; b), уровень 5 — ≥ последней границы.
_POLLUTANT_UPPER_BOUNDS: dict[str, tuple[float, float, float, float]] = {
    "so2": (20, 80, 250, 350),
    "no2": (40, 70, 150, 200),
    "pm10": (20, 50, 100, 200),
    "pm2_5": (10, 25, 50, 75),
    "o3": (60, 100, 140, 180),
    "co": (4400, 9400, 12400, 15400),
}
_QUAL_LEVEL_RU: dict[int, str] = {
    1: "Хорошо",
    2: "Приемлемо",
    3: "Умеренно",
    4: "Плохо",
    5: "Очень плохо",
}
_QUAL_LEVEL_EN: dict[int, str] = {
    1: "Good",
    2: "Fair",
    3: "Moderate",
    4: "Poor",
    5: "Very Poor",
}
_POLLUTANT_TITLE: dict[str, str] = {
    "so2": "SO2",
    "no2": "NO2",
    "pm10": "PM10",
    "pm2_5": "PM2.5",
    "o3": "O3",
    "co": "CO",
}
_SCALE_KEYS = ("so2", "no2", "pm10", "pm2_5", "o3", "co")
_EXTRA_KEYS = ("no", "nh3")


def _component_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _pollutant_level_index(value: float, upper_bounds: tuple[float, float, float, float]) -> int:
    """Индекс 1–5 по верхним границам уровней 1–4 (полуинтервалы [a; b))."""
    if value < 0:
        return 1
    for i, ub in enumerate(upper_bounds):
        if value < ub:
            return i + 1
    return 5


def analyze_air_pollution(components: dict, extended: bool = False) -> dict:
    """
    Сопоставляет концентрации (μg/m³) со шкалой OpenWeather.
    Общий статус — максимальный индекс среди SO2, NO2, PM10, PM2.5, O3 и CO.
    «Норма» = уровень 1 (Good); выше — всё, что с индексом 2–5.
    """
    per_index: dict[str, dict[str, Any]] = {}
    indices: list[int] = []

    for key in _SCALE_KEYS:
        val = _component_float(components.get(key))
        idx = _pollutant_level_index(val, _POLLUTANT_UPPER_BOUNDS[key])
        indices.append(idx)
        per_index[key] = {
            "value": val,
            "index": idx,
            "label_ru": _QUAL_LEVEL_RU[idx],
            "label_en": _QUAL_LEVEL_EN[idx],
            "in_good_range": idx == 1,
        }

    overall = max(indices) if indices else 1

    result: dict[str, Any] = {
        "overall_index": overall,
        "overall_label": _QUAL_LEVEL_RU[overall],
        "overall_label_en": _QUAL_LEVEL_EN[overall],
    }

    if extended:
        within_norm: list[str] = []
        above_norm: list[str] = []
        for key in _SCALE_KEYS:
            p = per_index[key]
            title = _POLLUTANT_TITLE[key]
            if p["in_good_range"]:
                within_norm.append(
                    f"{title}: {p['value']:.2g} мкг/м3 - в норме (уровень {p['index']})"
                )
            else:
                above_norm.append(
                    f"{title}: {p['value']:.2g} мкг/м3 - выше нормы (уровень {p['index']}, "
                    f"{p['label_ru']})"
                )
        extra: dict[str, float] = {}
        for key in _EXTRA_KEYS:
            if key in components:
                extra[key] = _component_float(components[key])
        result["pollutants"] = per_index
        result["within_norm"] = within_norm
        result["above_norm"] = above_norm
        if extra:
            result["not_in_scale"] = extra

    return result


if __name__ == "__main__":
    data, err, oc = get_air_pollution(55.7558, 37.6173)
    if not err and data and data.get("list"):
        comp = data["list"][0]["components"]
        summary = analyze_air_pollution(comp, extended=True)
        pprint.pprint(summary)