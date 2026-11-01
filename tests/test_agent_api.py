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


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("¿Qué tiempo hará en Terrassa?", "Terrassa"),
        ("Puede llover en Bilbao", "Bilbao"),
        ("Previsión para Sevilla", "Sevilla"),
    ],
)
def test_infer_location(agent, message, expected):
    module, _, _ = agent
    assert module.infer_location(message) == expected
