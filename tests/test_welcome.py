"""Deterministic, offline checks for the web greeting and forecast."""

import asyncio
from datetime import datetime, timedelta
from unittest.mock import Mock
from uuid import UUID

import httpx
import pytest
from fastapi.testclient import TestClient

from app.db import get_session
from app.main import app
from app.platform import welcome

NOW = datetime.fromisoformat("2026-02-01T10:59:00+08:00")


def _forecast():
    return {
        "utc_offset_seconds": 28800,
        "current": {
            "time": "2026-02-01T10:45",
            "weather_code": 80,
            "temperature_2m": 0,
        },
        "daily": {
            "time": ["2026-02-01"],
            "temperature_2m_min": [-5.6],
            "temperature_2m_max": [2.1],
        },
    }


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(welcome, "_now", lambda: NOW)
    monkeypatch.setattr(
        welcome, "_CACHE", {city: welcome._CityCache() for city in welcome.CITIES}
    )


def test_welcome_requires_web_session_and_limits_outbound_data(monkeypatch):
    session = Mock()
    session.execute.return_value.scalar_one.return_value = {
        "user_id": UUID(int=1),
        "session_id": UUID(int=2),
        "username": "example",
        "display_name": "测试成员",
    }
    monkeypatch.setitem(app.dependency_overrides, get_session, lambda: session)
    requests = []

    async def forecast(self, url, *, params):
        session.close.assert_called_once()
        assert url == "https://api.open-meteo.com/v1/forecast"
        assert params == {
            "latitude": 22.5431,
            "longitude": 114.0579,
            "current": "temperature_2m,weather_code",
            "daily": "temperature_2m_min,temperature_2m_max",
            "temperature_unit": "celsius",
            "timezone": "Asia/Shanghai",
            "forecast_days": 1,
        }
        requests.append(params)
        return httpx.Response(200, json=_forecast(), request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx.AsyncClient, "get", forecast)
    client = TestClient(app)
    path = "/api/v1/welcome"
    assert client.get(path).status_code == 401
    client.cookies.set("apex_session", "aps_" + "x" * 40)
    assert client.get(path, params={"city": "unknown"}).status_code == 422
    assert not requests
    session.reset_mock()
    response = client.get(path)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    data = response.json()
    assert data["city"] == "shenzhen"
    assert {"id": "hangzhou", "name": "杭州"} in data["cities"]
    assert data["now"] == NOW.isoformat()
    assert data["timezone"] == "Asia/Shanghai"
    assert data["weather"] == {
        "temperature": 0,
        "low": -5.6,
        "high": 2.1,
        "condition": "阵雨",
        "kind": "rain",
        "observed_at": "2026-02-01T10:45:00+08:00",
        "source": "Open-Meteo",
        "source_url": "https://open-meteo.com/",
        "stale": False,
    }


@pytest.mark.parametrize(
    "hour, greeting, scene",
    [
        (0, "晚上好", "night"),
        (5, "晚上好", "night"),
        (6, "早上好", "day"),
        (10, "早上好", "day"),
        (11, "中午好", "day"),
        (13, "中午好", "day"),
        (14, "下午好", "day"),
        (17, "下午好", "day"),
        (18, "晚上好", "night"),
    ],
)
def test_clock_still_works_when_weather_is_unavailable(
    monkeypatch, hour, greeting, scene
):
    async def offline(city):
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(welcome, "_fetch", offline)
    monkeypatch.setattr(welcome, "_now", lambda: NOW.replace(hour=hour, minute=0))
    data = asyncio.run(welcome.get_welcome("chengdu"))
    assert data.weather is None
    assert (data.greeting, data.scene) == (greeting, scene)


def test_cache_coalesces_by_city_and_rechecks_greeting_on_every_request(monkeypatch):
    calls = []
    elapsed = 0
    monkeypatch.setattr(welcome, "monotonic", lambda: elapsed)
    monkeypatch.setattr(welcome, "_now", lambda: NOW + timedelta(seconds=elapsed))

    async def forecast(city):
        calls.append(city)
        await asyncio.sleep(0)
        if elapsed or city != "shenzhen":
            raise TimeoutError
        return welcome._parse_weather(_forecast(), NOW)

    monkeypatch.setattr(welcome, "_fetch", forecast)

    async def exercise():
        nonlocal elapsed
        first, second = await asyncio.gather(
            welcome.get_welcome("shenzhen"), welcome.get_welcome("shenzhen")
        )
        assert first.greeting == "早上好" and first.weather == second.weather
        assert (await welcome.get_welcome("hangzhou")).weather is None
        elapsed = 60
        cached = await welcome.get_welcome("shenzhen")
        assert cached.greeting == "中午好" and cached.weather == first.weather
        elapsed = 600
        assert (await welcome.get_welcome("shenzhen")).weather.stale
        elapsed = 650
        assert (await welcome.get_welcome("shenzhen")).weather.stale
        assert calls == ["shenzhen", "hangzhou", "shenzhen"]
        elapsed = 3601
        assert (await welcome.get_welcome("shenzhen")).weather is None

    asyncio.run(exercise())


def test_yesterdays_forecast_is_not_returned_after_midnight(monkeypatch):
    now = NOW.replace(hour=23, minute=59)
    monkeypatch.setattr(welcome, "_now", lambda: now)

    async def forecast(city):
        if now.hour == 0:
            raise TimeoutError
        data = _forecast()
        data["current"]["time"] = "2026-02-01T23:45"
        return welcome._parse_weather(data, now)

    monkeypatch.setattr(welcome, "_fetch", forecast)
    assert asyncio.run(welcome.get_welcome("shenzhen")).weather
    now += timedelta(minutes=1)
    assert asyncio.run(welcome.get_welcome("shenzhen")).weather is None


@pytest.mark.parametrize(
    "section,field,value",
    [
        ("current", "temperature_2m", None),
        ("current", "temperature_2m", float("nan")),
        ("current", "weather_code", 500),
        ("current", "time", "2026-02-01T03:00"),
        ("daily", "time", ["2025-12-31"]),
        ("daily", "temperature_2m_min", []),
        ("daily", "temperature_2m_min", [20]),
    ],
)
def test_bad_provider_data_is_not_shown(monkeypatch, section, field, value):
    async def forecast(city):
        data = _forecast()
        data[section][field] = value
        return welcome._parse_weather(data, NOW)

    monkeypatch.setattr(welcome, "_fetch", forecast)
    assert asyncio.run(welcome.get_welcome("shenzhen")).weather is None
