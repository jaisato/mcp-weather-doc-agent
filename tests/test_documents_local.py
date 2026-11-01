import importlib.util
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    path = Path(__file__).resolve().parents[1] / "mcp_docs/app/main.py"
    spec = importlib.util.spec_from_file_location("docs_service_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with TestClient(module.app, raise_server_exceptions=False) as client:
        yield module, client
    module.provider.shutdown()


@pytest.mark.parametrize("filename", ["../escape.txt", "C:\\uploads\\document.txt", "plain.txt"])
def test_upload_names_are_normalized_and_sources_removed(service, filename):
    module, client = service
    response = client.post("/tools/convert_to_markdown", files={"file": (filename, b"hello", "text/plain")})
    assert response.status_code == 200
    result = response.json()
    assert "/" not in result["filename"] and "\\" not in result["filename"]
    assert client.get(result["download_path"]).status_code == 200
    assert [p.name for p in module.STORAGE.iterdir()] == [result["job_id"] + ".md"]


def test_unsupported_upload_leaves_no_files(service):
    module, client = service
    assert client.post("/tools/convert_to_markdown", files={"file": ("bad.exe", b"x")}).status_code == 400
    assert list(module.STORAGE.iterdir()) == []


@pytest.mark.parametrize("filename", ["bad.pdf", "bad.docx"])
def test_failed_conversion_is_422_and_removes_temporary_source(service, filename):
    module, client = service
    response = client.post("/tools/convert_to_markdown", files={"file": (filename, b"invalid")})
    assert response.status_code == 422
    assert list(module.STORAGE.iterdir()) == []


def test_download_rejects_other_files_and_symlinks(service, tmp_path):
    module, client = service
    (module.STORAGE / "private.txt").write_text("private")
    assert client.get("/downloads/private.txt").status_code == 404
    name = "a" * 32 + ".md"
    (module.STORAGE / name).symlink_to(module.STORAGE / "private.txt")
    assert client.get("/downloads/" + name).status_code == 404


def test_fastmcp_docs_server_exposes_and_executes_tool(service):
    import asyncio

    module, _ = service
    tools = asyncio.run(module.mcp.list_tools())
    assert any(t.name == "convert_to_markdown" for t in tools)
    content, _ = asyncio.run(
        module.mcp.call_tool(
            "convert_to_markdown",
            {"filename": "nota.txt", "content": "Texto de prueba MCP " + ("x" * 1200)},
        )
    )
    assert content
    assert "Texto de prueba MCP" in content[0].text
    assert "x" * 1100 in content[0].text


def test_oversized_upload_is_413_and_leaves_no_files(service, monkeypatch):
    module, client = service
    monkeypatch.setattr(module, "MAX_UPLOAD_BYTES", 10)
    response = client.post("/tools/convert_to_markdown", files={"file": ("big.txt", b"x" * 11, "text/plain")})
    assert response.status_code == 413
    assert list(module.STORAGE.iterdir()) == []
    ok = client.post("/tools/convert_to_markdown", files={"file": ("ok.txt", b"x" * 10, "text/plain")})
    assert ok.status_code == 200


def test_fastmcp_rejects_oversized_inline_content(service, monkeypatch):
    import asyncio

    from mcp.server.fastmcp.exceptions import ToolError

    module, _ = service
    monkeypatch.setattr(module, "MAX_UPLOAD_BYTES", 10)
    with pytest.raises(ToolError):
        asyncio.run(module.mcp.call_tool("convert_to_markdown", {"filename": "a.txt", "content": "x" * 11}))
    assert list(module.STORAGE.iterdir()) == []


def test_upload_endpoint_does_not_block_the_event_loop(service):
    import inspect

    module, _ = service
    # pypdf/python-docx y la copia del fichero son bloqueantes: el endpoint debe
    # ser síncrono para que FastAPI lo ejecute en el threadpool.
    assert not inspect.iscoroutinefunction(module.convert_to_markdown)
