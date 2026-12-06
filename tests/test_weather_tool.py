import importlib.util
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def weather(monkeypatch):
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    path = Path(__file__).resolve().parents[1] / "mcp_weather/app/main.py"
    spec = importlib.util.spec_from_file_location("weather_tool_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    real = httpx.AsyncClient

    def use(handler):
        monkeypatch.setattr(module.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))

    with TestClient(module.app, raise_server_exceptions=False) as client:
        yield client, use
    module.provider.shutdown()


GEO = {"results": [{"name": "Madrid", "country": "España", "latitude": 40.4, "longitude": -3.7}]}


def test_forecast_ok(weather):
    client, use = weather
    use(lambda req: httpx.Response(200, json=GEO if "geocoding" in req.url.host else {"daily": {"time": []}}))
    r = client.post("/tools/weather_forecast", json={"location": "Madrid"})
    assert r.status_code == 200
    assert r.json()["location"]["name"] == "Madrid"


def test_location_not_found_is_404(weather):
    client, use = weather
    use(lambda req: httpx.Response(200, json={}))
    assert client.post("/tools/weather_forecast", json={"location": "Xyz"}).status_code == 404


@pytest.mark.parametrize(
    ("handler", "status"),
    [
        (lambda req: (_ for _ in ()).throw(httpx.ConnectTimeout("slow", request=req)), 504),
        (lambda req: (_ for _ in ()).throw(httpx.ConnectError("refused", request=req)), 502),
        (lambda req: httpx.Response(503, text="maintenance"), 502),
        (lambda req: httpx.Response(200, json=GEO) if "geocoding" in req.url.host else httpx.Response(500), 502),
    ],
)
def test_provider_failures_are_gateway_errors(weather, handler, status):
    client, use = weather
    use(handler)
    r = client.post("/tools/weather_forecast", json={"location": "Madrid"})
    assert r.status_code == status
    assert "open-meteo" not in r.text


@pytest.mark.parametrize("location", ["", "x" * 101])
def test_location_is_bounded(weather, location):
    client, use = weather
    use(lambda req: pytest.fail("the provider must not be called"))
    assert client.post("/tools/weather_forecast", json={"location": location}).status_code == 422


@pytest.mark.parametrize(
    "body",
    [
        # El 422 de validación repetía el valor y no se podía serializar: 500.
        '{"location": "Madrid", "days": NaN}',
        '{"location": "Mad\\ud800rid"}',
        # 1e999 no es una constante: desborda el float y json.loads lo deja en inf.
        '{"location": "Madrid", "days": 1e999}',
    ],
)
def test_json_that_cannot_be_answered_is_422_not_500(weather, body):
    client, use = weather
    use(lambda req: pytest.fail("no debe llamar a Open-Meteo"))
    r = client.post("/tools/weather_forecast", content=body, headers={"content-type": "application/json"})
    assert r.status_code == 422, r.text
    assert r.json()["detail"][0]["type"] == "json_invalid"


@pytest.mark.parametrize("declared", [True, False], ids=["content-length", "chunked"])
def test_oversized_body_is_413_without_reading_it_whole(weather, raw_post, declared):
    # Una petición válida ocupa unos cientos de bytes, pero FastAPI leía entero cualquier cuerpo antes de validarlo.
    client, use = weather
    use(lambda req: pytest.fail("Open-Meteo must not be called"))
    route = next(r for r in client.app.routes if getattr(r, "path", "") == "/tools/weather_forecast")
    chunk = b" " * (64 * 1024)
    status, _, read = raw_post(client.app, "/tools/weather_forecast", [b'{"location": "Madrid"', *([chunk] * 64)], declared=declared)
    assert status == 413
    assert read == 0 if declared else read <= route.max_body_size + len(chunk)
