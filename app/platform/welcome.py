"""Time-aware greeting and city-level weather for the signed-in dashboard."""

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from time import monotonic
from typing import Annotated, Literal

import httpx
from pydantic import BaseModel, Field

_log = logging.getLogger(__name__)
_CST = timezone(timedelta(hours=8))
_TIMEZONE = "Asia/Shanghai"
_TTL_SECONDS = 600
_RETRY_SECONDS = 60
_TIMEOUT_SECONDS = 3.0

# Only predefined city centres may be sent upstream, never a user's coordinates.
CITIES = {
    "shenzhen": ("深圳", 22.5431, 114.0579),
    "hangzhou": ("杭州", 30.2741, 120.1551),
    "chengdu": ("成都", 30.5728, 104.0668),
    "beijing": ("北京", 39.9042, 116.4074),
    "shanghai": ("上海", 31.2304, 121.4737),
    "guangzhou": ("广州", 23.1291, 113.2644),
    "dongguan": ("东莞", 23.0207, 113.7518),
    "nanjing": ("南京", 32.0603, 118.7969),
    "suzhou": ("苏州", 31.2989, 120.5853),
    "wuhan": ("武汉", 30.5928, 114.3055),
    "xian": ("西安", 34.3416, 108.9398),
    "chongqing": ("重庆", 29.5630, 106.5516),
    "changsha": ("长沙", 28.2282, 112.9388),
    "hefei": ("合肥", 31.8206, 117.2272),
    "tianjin": ("天津", 39.0842, 117.2009),
    "harbin": ("哈尔滨", 45.8038, 126.5350),
}

# WMO codes from https://open-meteo.com/en/docs (current.weather_code).
_CONDITIONS = {
    0: ("晴", "clear"),
    1: ("晴间多云", "cloudy"),
    2: ("多云", "cloudy"),
    3: ("阴", "cloudy"),
    45: ("雾", "fog"),
    48: ("冻雾", "fog"),
    51: ("细雨", "rain"),
    53: ("毛毛雨", "rain"),
    55: ("密集细雨", "rain"),
    56: ("冻毛毛雨", "rain"),
    57: ("冻毛毛雨", "rain"),
    61: ("小雨", "rain"),
    63: ("中雨", "rain"),
    65: ("大雨", "rain"),
    66: ("冻雨", "rain"),
    67: ("冻雨", "rain"),
    71: ("小雪", "snow"),
    73: ("中雪", "snow"),
    75: ("大雪", "snow"),
    77: ("米雪", "snow"),
    80: ("阵雨", "rain"),
    81: ("阵雨", "rain"),
    82: ("强阵雨", "rain"),
    85: ("阵雪", "snow"),
    86: ("强阵雪", "snow"),
    95: ("雷雨", "storm"),
    96: ("雷雨伴冰雹", "storm"),
    97: ("强雷雨", "storm"),
    99: ("强雷雨伴冰雹", "storm"),
}
Temperature = Annotated[float, Field(strict=True, ge=-100, le=80)]


class Weather(BaseModel):
    temperature: Temperature
    low: Temperature
    high: Temperature
    condition: str
    kind: Literal["clear", "cloudy", "fog", "rain", "snow", "storm"]
    observed_at: datetime
    source: str = "Open-Meteo"
    source_url: str = "https://open-meteo.com/"
    stale: bool = False


class Welcome(BaseModel):
    now: datetime
    timezone: str = _TIMEZONE
    greeting: str
    scene: Literal["day", "night"]
    city: str
    cities: list[dict[str, str]]
    weather: Weather | None


def _now() -> datetime:
    return datetime.now(_CST)


def _parse_weather(data: dict, now: datetime) -> Weather:
    current, daily = data["current"], data["daily"]
    observed = datetime.strptime(current["time"], "%Y-%m-%dT%H:%M").replace(tzinfo=_CST)
    code = current["weather_code"]
    if (
        data["utc_offset_seconds"] != 28800
        or daily["time"] != [now.date().isoformat()]
        or observed.date() != now.date()
        or not timedelta(0) <= now - observed <= timedelta(minutes=30)
        or type(code) is not int
    ):
        raise ValueError("Invalid weather timestamp or code")
    condition, kind = _CONDITIONS[code]
    weather = Weather(
        temperature=current["temperature_2m"],
        low=daily["temperature_2m_min"][0],
        high=daily["temperature_2m_max"][0],
        condition=condition,
        kind=kind,
        observed_at=observed,
    )
    if weather.low > weather.high:
        raise ValueError("Invalid forecast range")
    return weather


async def _fetch(city: str) -> Weather:
    _, latitude, longitude = CITIES[city]
    async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
        response = await client.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": latitude,
                "longitude": longitude,
                "current": "temperature_2m,weather_code",
                "daily": "temperature_2m_min,temperature_2m_max",
                "temperature_unit": "celsius",
                "timezone": _TIMEZONE,
                "forecast_days": 1,
            },
        )
    response.raise_for_status()
    return _parse_weather(response.json(), _now())


@dataclass
class _CityCache:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    weather: Weather | None = None
    day: date | None = None
    retry_at: float = 0

    async def read(self, city: str) -> Weather | None:
        # Coalesce requests for the same city, including when the provider fails.
        async with self.lock:
            today = _now().date()
            if self.day != today or monotonic() >= self.retry_at:
                try:
                    async with asyncio.timeout(_TIMEOUT_SECONDS):
                        self.weather = await _fetch(city)
                except (
                    httpx.HTTPError,
                    OSError,
                    ValueError,
                    TypeError,
                    LookupError,
                ) as exc:
                    _log.warning(
                        "Weather unavailable for %s (%s)", city, type(exc).__name__
                    )
                    if self.weather:
                        self.weather = self.weather.model_copy(update={"stale": True})
                    self.retry_at = monotonic() + _RETRY_SECONDS
                else:
                    self.retry_at = monotonic() + _TTL_SECONDS
                self.day = today
            now = _now()
            if self.weather and (
                self.weather.observed_at.date() != now.date()
                or not timedelta(0)
                <= now - self.weather.observed_at
                <= timedelta(hours=1)
            ):
                self.weather = None
            return self.weather


_CACHE = {city: _CityCache() for city in CITIES}


async def get_welcome(city: str) -> Welcome:
    weather = await _CACHE[city].read(city)
    now = _now()
    if 6 <= now.hour < 11:
        greeting = "早上好"
    elif 11 <= now.hour < 14:
        greeting = "中午好"
    elif 14 <= now.hour < 18:
        greeting = "下午好"
    else:
        greeting = "晚上好"
    return Welcome(
        now=now,
        greeting=greeting,
        scene="day" if 6 <= now.hour < 18 else "night",
        city=city,
        cities=[{"id": key, "name": value[0]} for key, value in CITIES.items()],
        weather=weather,
    )
