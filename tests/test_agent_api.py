import importlib.util
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def agent(tmp_path, monkeypatch):
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    path = Path(__file__).resolve().parents[1] / "agent_api/app/main.py"
    spec = importlib.util.spec_from_file_location("agent_api_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    real = httpx.AsyncClient

    def use(handler):
        monkeypatch.setattr(module.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))

    with TestClient(module.app, raise_server_exceptions=False) as client:
        yield module, client, use
    module.provider.shutdown()


def test_tool_4xx_se_propaga(agent):
    _, client, use = agent
    use(lambda req: httpx.Response(404, json={"detail": "Location not found: Xyz"}))
    r = client.post("/chat", json={"message": "tiempo en Xyz"})
    assert r.status_code == 404
    assert "Xyz" in r.json()["detail"]


def test_extension_no_soportada_es_400(agent):
    _, client, use = agent
    use(lambda req: httpx.Response(400, json={"detail": "Unsupported file extension"}))
    r = client.post("/documents/convert", files={"file": ("x.exe", b"x")})
    assert r.status_code == 400


def test_tool_caida_es_502(agent):
    _, client, use = agent

    def down(req):
        raise httpx.ConnectError("refused", request=req)

    use(down)
    assert client.post("/chat", json={"message": "tiempo en Madrid"}).status_code == 502
    use(lambda req: httpx.Response(500, text="boom"))
    assert client.post("/chat", json={"message": "tiempo en Madrid"}).status_code == 502


def test_download_solo_ficheros_generados(agent, tmp_path):
    _, client, _ = agent
    name = "a" * 32 + ".md"
    (tmp_path / name).write_text("# ok")
    (tmp_path / "private.txt").write_text("private")
    assert client.get("/downloads/" + name).status_code == 200
    assert client.get("/downloads/private.txt").status_code == 404
    assert client.get("/downloads/..").status_code == 404


def test_documento_demasiado_grande_es_413_sin_llamar_a_la_tool(agent, monkeypatch):
    module, client, use = agent
    monkeypatch.setattr(module, "MAX_UPLOAD_BYTES", 10)
    calls = []
    use(lambda req: calls.append(req) or httpx.Response(500))
    r = client.post("/documents/convert", files={"file": ("big.txt", b"x" * 11)})
    assert r.status_code == 413
    assert calls == []


@pytest.mark.parametrize("declared", [True, False], ids=["content-length", "chunked"])
def test_subida_enorme_se_corta_sin_leerla_entera(tmp_path, monkeypatch, raw_upload, declared):
    # El 413 del endpoint llegaba después de que Starlette volcara a un temporal la subida completa: con un tope
    # de 4 KiB se leían los 4 MiB enteros. Ahora la ruta corta en cuanto se pasa del tope (o sin leer nada si
    # Content-Length ya lo dice), y la tool no se llama.
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("MAX_UPLOAD_BYTES", "4096")
    path = Path(__file__).resolve().parents[1] / "agent_api/app/main.py"
    spec = importlib.util.spec_from_file_location("agent_api_limited_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    calls = []
    real = httpx.AsyncClient
    handler = httpx.MockTransport(lambda req: calls.append(req) or httpx.Response(500))
    monkeypatch.setattr(module.httpx, "AsyncClient", lambda **kw: real(transport=handler, **kw))
    try:
        status, _, read = raw_upload(module.app, "/documents/convert", size=4 * 1024 * 1024, declared=declared)
    finally:
        module.provider.shutdown()
    assert status == 413
    assert read == 0 if declared else read <= module.MAX_REQUEST_BYTES + 64 * 1024
    assert calls == []


@pytest.mark.parametrize("declared", [True, False], ids=["content-length", "chunked"])
def test_chat_enorme_es_413_sin_leerlo_entero(agent, raw_post, declared):
    # Una pregunta ocupa unos cientos de bytes, pero FastAPI leía entero cualquier cuerpo antes de validarlo, también
    # el de una petición simple de otra web (sin preflight CORS) que luego rechaza por Content-Type.
    module, _, use = agent
    calls = []
    use(lambda req: calls.append(req) or httpx.Response(500))
    chunk = b" " * (64 * 1024)
    body = [b'{"message": "tiempo en Madrid"', *([chunk] * 64)]
    status, _, read = raw_post(module.app, "/chat", body, declared=declared)
    assert status == 413
    assert read == 0 if declared else read <= module.MAX_CHAT_BODY_BYTES + len(chunk)
    assert calls == []


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("¿Qué tiempo hará en Terrassa?", "Terrassa"),
        ("Puede llover en Bilbao", "Bilbao"),
        ("Previsión para Sevilla", "Sevilla"),
        # La ciudad seguida de más palabras: antes iban todas al geocodificador.
        ("Qué tiempo hará en Terrassa los próximos días", "Terrassa"),
        ("Qué tiempo hace en Madrid hoy", "Madrid"),
        ("¿Lloverá en Bilbao mañana?", "Bilbao"),
        ("tiempo en San Sebastián este fin de semana", "San Sebastián"),
        ("Temperatura de mañana en Valencia", "Valencia"),
        ("¿Cómo está el clima en Las Palmas de Gran Canaria?", "Las Palmas de Gran Canaria"),
        ("el tiempo en A Coruña", "A Coruña"),
        ("Tiempo en L'Hospitalet de Llobregat el lunes", "L'Hospitalet de Llobregat"),
        ("Para Sevilla, ¿lloverá?", "Sevilla"),
        # Sin mayúsculas no hay forma de separar la ciudad del resto: se conserva lo de antes.
        ("tiempo en madrid", "madrid"),
        ("qué tiempo hace", "qué tiempo hace"),
        # Solo la primera palabra con mayúscula: el nombre se quedaba en "San" y en "Santiago".
        ("tiempo en San sebastián", "San sebastián"),
        ("tiempo en Santiago de compostela", "Santiago de compostela"),
        ("tiempo en Jerez de la frontera", "Jerez de la frontera"),
        ("el tiempo en La coruña", "La coruña"),
        # ...sin volver a llevarse la frase que sigue a la ciudad.
        ("¿Lloverá en San sebastián mañana?", "San sebastián"),
        ("tiempo en Santiago de compostela este fin de semana", "Santiago de compostela"),
        ("Qué tiempo hace en Las palmas de gran canaria hoy", "Las palmas de gran canaria"),
        # "de" seguido de una expresión de tiempo no es parte del nombre.
        ("Qué tiempo hace en Madrid de noche", "Madrid"),
        ("tiempo en Bilbao de la semana que viene", "Bilbao"),
        ("tiempo en Vigo del lunes al viernes", "Vigo"),
    ],
)
def test_infer_location(agent, message, expected):
    module, _, _ = agent
    assert module.infer_location(message) == expected


FORECAST = {
    "location": {"name": "Madrid", "country": "España", "latitude": 40.4, "longitude": -3.7},
    "forecast": {
        "daily": {
            "time": ["2026-11-26"], "temperature_2m_min": [5], "temperature_2m_max": [15],
            "precipitation_sum": [0], "wind_speed_10m_max": [10],
        },
        "current": {"temperature_2m": 12, "wind_speed_10m": 5},
    },
    "source": "Open-Meteo",
}


def test_hf_generation_does_not_block_the_event_loop(agent):
    # Con LLM_PROVIDER=hf la pipeline de transformers tarda segundos: llamada desde el endpoint async, el
    # servicio dejaba de responder (también /health) hasta que terminaba de generar.
    import asyncio
    import time

    module, _, use = agent
    real_client = httpx.AsyncClient  # antes de que `use` lo sustituya para las llamadas a la tool

    def slow_pipe(prompt, max_new_tokens):
        time.sleep(1.5)
        return [{"generated_text": "Respuesta generada"}]

    module.agent.pipe = slow_pipe
    module.agent.provider = "hf"
    use(lambda req: httpx.Response(200, json=FORECAST))

    async def scenario():
        transport = httpx.ASGITransport(app=module.app)
        async with real_client(transport=transport, base_url="http://agent.test") as client:
            started = time.perf_counter()
            chat = asyncio.create_task(client.post("/chat", json={"message": "tiempo en Madrid"}))
            await asyncio.sleep(0.3)  # /chat ya está generando (si bloquease el bucle, esto tardaría 1,5 s)
            health = await client.get("/health")
            elapsed, generating = time.perf_counter() - started, not chat.done()
            return health, elapsed, generating, await chat

    health, elapsed, generating, chat = asyncio.run(scenario())
    assert health.status_code == 200
    assert generating, "/health no respondió hasta que terminó la generación"
    assert elapsed < 1.0, f"/health tardó {elapsed:.2f} s"
    assert chat.status_code == 200
    assert chat.json()["answer"] == "Respuesta generada"


@pytest.mark.parametrize(
    "body",
    [
        # json.loads acepta NaN y escapes \ud800 sin pareja: el 422 de `days` no se podía serializar y un
        # surrogate en el mensaje o la ubicación rompía la llamada a la tool; 500 en todos los casos.
        '{"message": "tiempo en Madrid", "days": NaN}',
        '{"message": "tiempo en Madrid", "days": Infinity}',
        '{"message": "tiempo en Mad\\ud800"}',
        '{"message": "tiempo", "location": "\\udc80"}',
        # 1e999 no es una constante: desborda el float y json.loads lo deja en inf.
        '{"message": "tiempo en Madrid", "days": 1e999}',
        '{"message": "tiempo", "location": -1e999}',
    ],
)
def test_chat_json_that_cannot_be_answered_is_422_not_500(agent, body):
    _, client, use = agent
    calls = []
    use(lambda req: calls.append(req) or httpx.Response(200, json=FORECAST))
    r = client.post("/chat", content=body, headers={"content-type": "application/json"})
    assert r.status_code == 422, r.text
    assert r.json()["detail"][0]["type"] == "json_invalid"
    assert calls == []


def test_chat_with_escaped_emoji_still_reaches_the_tool(agent):
    _, client, use = agent
    sent = []
    use(lambda req: sent.append(req.content) or httpx.Response(200, json=FORECAST))
    body = '{"message": "tiempo en Madrid \\ud83d\\ude00", "location": "Madrid"}'
    r = client.post("/chat", content=body, headers={"content-type": "application/json"})
    assert r.status_code == 200, r.text
    assert sent and b'"location":"Madrid"' in sent[0]
