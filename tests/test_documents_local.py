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


def _docx_bytes(*paragraphs: str) -> bytes:
    import io

    from docx import Document

    document = Document()
    for text in paragraphs:
        document.add_paragraph(text)
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _pdf_bytes(pages: int) -> bytes:
    import io

    from pypdf import PdfWriter

    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=200, height=200)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def test_docx_is_converted(service):
    _, client = service
    response = client.post("/tools/convert_to_markdown", files={"file": ("nota.docx", _docx_bytes("Hola", "Mundo"))})
    assert response.status_code == 200
    assert "Hola\n\nMundo" in response.json()["markdown_preview"]


def test_docx_that_expands_past_the_limit_is_413_before_parsing(service, monkeypatch):
    # Un ZIP pequeño puede declarar cientos de MB de XML: se mira lo declarado
    # antes de que python-docx lo descomprima en memoria.
    module, client = service
    payload = _docx_bytes("a" * 300_000)
    assert len(payload) < 100_000  # se comprime muy bien: es la gracia del ataque
    monkeypatch.setattr(module, "MAX_DOCX_UNCOMPRESSED_BYTES", 200_000)

    def must_not_parse(*_args, **_kwargs):
        raise AssertionError("python-docx no debe llegar a abrir el fichero")

    monkeypatch.setattr(module, "Document", must_not_parse)
    response = client.post("/tools/convert_to_markdown", files={"file": ("bomba.docx", payload)})
    assert response.status_code == 413
    assert list(module.STORAGE.iterdir()) == []


def test_docx_text_past_the_extraction_limit_is_413(service, monkeypatch):
    module, client = service
    monkeypatch.setattr(module, "MAX_EXTRACTED_CHARS", 10)
    response = client.post("/tools/convert_to_markdown", files={"file": ("largo.docx", _docx_bytes("12345678", "12345678"))})
    assert response.status_code == 413
    assert list(module.STORAGE.iterdir()) == []


def test_pdf_with_too_many_pages_is_413(service, monkeypatch):
    module, client = service
    monkeypatch.setattr(module, "MAX_PDF_PAGES", 1)
    response = client.post("/tools/convert_to_markdown", files={"file": ("paginas.pdf", _pdf_bytes(2))})
    assert response.status_code == 413
    assert list(module.STORAGE.iterdir()) == []
    monkeypatch.setattr(module, "MAX_PDF_PAGES", 2)
    assert client.post("/tools/convert_to_markdown", files={"file": ("paginas.pdf", _pdf_bytes(2))}).status_code == 200


def test_fastmcp_tool_runs_off_the_event_loop_and_hides_internal_errors(service, monkeypatch):
    import asyncio
    import inspect

    from mcp.server.fastmcp.exceptions import ToolError

    module, _ = service
    assert inspect.iscoroutinefunction(module.convert_to_markdown_mcp)

    def broken(path, filename):
        raise PermissionError(f"[Errno 13] Permission denied: '{module.STORAGE}/x.md'")

    monkeypatch.setattr(module, "to_markdown", broken)
    with pytest.raises(ToolError) as excinfo:
        asyncio.run(module.mcp.call_tool("convert_to_markdown", {"filename": "a.txt", "content": "hola"}))
    assert str(module.STORAGE) not in str(excinfo.value)
    assert "Internal error" in str(excinfo.value)
