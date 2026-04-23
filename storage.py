import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

CACHE_FILE = Path(__file__).resolve().parent / "weather_cache.json"
USER_DATA_FILE = Path(__file__).resolve().parent / "User_Data.json"
CACHE_MAX_AGE_SEC = 3 * 3600


def save_cache(
    city: Optional[str], lat: float, lon: float, weather: dict[str, Any]
) -> None:
    payload = {
        "city": city,
        "lat": lat,
        "lon": lon,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "weather": weather,
    }
    try:
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    except OSError as e:
        print(f"Не удалось сохранить кэш: {e}")


def load_cache() -> Optional[dict[str, Any]]:
    try:
        with open(CACHE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError, json.JSONDecodeError):
        return None


def cache_is_fresh(fetched_at: str) -> bool:
    try:
        raw = fetched_at.strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        ts = datetime.fromisoformat(raw)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - ts).total_seconds()
        return 0 <= age < CACHE_MAX_AGE_SEC
    except (ValueError, TypeError, OSError):
        return False


def _load_raw_user_file() -> dict[str, Any]:
    if not USER_DATA_FILE.is_file():
        return {"users": {}}
    try:
        with open(USER_DATA_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {"users": {}}
        if "users" not in data or not isinstance(data["users"], dict):
            data["users"] = {}
        return data
    except (OSError, ValueError, json.JSONDecodeError):
        return {"users": {}}


def _save_raw_user_file(root: dict[str, Any]) -> None:
    try:
        with open(USER_DATA_FILE, "w", encoding="utf-8") as f:
            json.dump(root, f, ensure_ascii=False, indent=2)
    except OSError as e:
        print(f"Не удалось сохранить {USER_DATA_FILE}: {e}")


_USER_DEFAULTS: dict[str, Any] = {
    "lat": None,
    "lon": None,
    "place_label": "",
    "notify": False,
    "notify_interval_hours": 2.0,
    "notify_last_check_ts": None,
    "last_weather_id": None,
    "last_weather_main": "",
    "last_rain_alert_date": "",
    "pending": None,
}


def get_user_record(chat_id: int) -> dict[str, Any]:
    root = _load_raw_user_file()
    key = str(chat_id)
    old_d = root["users"].get(key)
    old_d = dict(old_d) if isinstance(old_d, dict) else {}
    merged: dict[str, Any] = {**_USER_DEFAULTS, **old_d}
    need_save = any(k not in old_d for k in _USER_DEFAULTS)
    root["users"][key] = merged
    if need_save:
        _save_raw_user_file(root)
    return merged


def update_user_record(chat_id: int, **fields: Any) -> None:
    u = get_user_record(chat_id)
    for k, v in fields.items():
        u[k] = v
    root = _load_raw_user_file()
    root["users"][str(chat_id)] = u
    _save_raw_user_file(root)


def set_user_location(
    chat_id: int, lat: float, lon: float, place_label: str = ""
) -> None:
    update_user_record(chat_id, lat=lat, lon=lon, place_label=place_label or "")


def set_user_notify(chat_id: int, enabled: bool) -> None:
    update_user_record(chat_id, notify=bool(enabled))


def set_user_pending(chat_id: int, mode: Optional[str]) -> None:
    update_user_record(chat_id, pending=mode)


def iter_subscribers_with_coordinates() -> list[tuple[int, dict[str, Any]]]:
    """Пользователи с включенными уведомлениями и сохранёнными координатами."""
    root = _load_raw_user_file()
    out: list[tuple[int, dict[str, Any]]] = []
    for key, v in root.get("users", {}).items():
        if not isinstance(v, dict):
            continue
        if not v.get("notify"):
            continue
        if v.get("lat") is None or v.get("lon") is None:
            continue
        try:
            cid = int(key)
        except (TypeError, ValueError):
            continue
        out.append((cid, v))
    return out
