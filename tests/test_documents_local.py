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


@pytest.fixture
def limited_service(tmp_path, monkeypatch):
    """El servicio con MAX_UPLOAD_BYTES=4096 desde el arranque: el tope de la ruta se fija al importarlo."""
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path))
    monkeypatch.setenv("MAX_UPLOAD_BYTES", "4096")
    path = Path(__file__).resolve().parents[1] / "mcp_docs/app/main.py"
    spec = importlib.util.spec_from_file_location("docs_service_limited_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    yield module
    module.provider.shutdown()


@pytest.mark.parametrize("declared", [True, False], ids=["content-length", "chunked"])
def test_oversized_upload_is_cut_before_it_reaches_the_disk(limited_service, raw_upload, declared):
    # Starlette volcaba a un temporal el multipart entero antes de que el endpoint midiera el fichero: con un
    # tope de 4 KiB, una subida de 4 MiB se leía completa (y una de 10 GB llenaba el disco) para dar el mismo 413.
    module = limited_service
    status, _, read = raw_upload(module.app, "/tools/convert_to_markdown", size=4 * 1024 * 1024, declared=declared)
    assert status == 413
    # Con Content-Length no se lee nada; por trozos, como mucho el tope y el trozo que lo pasa.
    assert read == 0 if declared else read <= module.MAX_REQUEST_BYTES + 64 * 1024
    assert list(module.STORAGE.iterdir()) == []


def test_upload_of_exactly_the_limit_still_converts(limited_service, raw_upload):
    module = limited_service
    status, body, _ = raw_upload(module.app, "/tools/convert_to_markdown", size=module.MAX_UPLOAD_BYTES, declared=True)
    assert status == 200, body
    assert [p.suffix for p in module.STORAGE.iterdir()] == [".md"]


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
    response = client.post("/tools/convert_to_markdown", files={"file": ("bomba.docx", payload)})
    assert response.status_code == 413
    # El motivo es lo que declara el ZIP: python-docx no ha llegado a abrirlo (el texto cabe en su tope).
    assert response.json()["detail"] == "DOCX expands to more than 200000 bytes"
    assert list(module.STORAGE.iterdir()) == []


def test_docx_text_past_the_extraction_limit_is_413(service, monkeypatch):
    module, client = service
    monkeypatch.setattr(module, "MAX_EXTRACTED_CHARS", 10)
    response = client.post("/tools/convert_to_markdown", files={"file": ("largo.docx", _docx_bytes("12345678", "12345678"))})
    assert response.status_code == 413
    assert list(module.STORAGE.iterdir()) == []


def test_extraction_limit_counts_the_separators_between_items(service, monkeypatch):
    # Los párrafos y las páginas se unen con "\n\n". Sin contar esos separadores, diez párrafos de un carácter
    # pasaban un tope de 10 caracteres y se guardaban 28.
    import io

    from pypdf import PdfReader

    module, client = service
    monkeypatch.setattr(module, "MAX_EXTRACTED_CHARS", 10)
    response = client.post("/tools/convert_to_markdown", files={"file": ("diez.docx", _docx_bytes(*"abcdefghij"))})
    assert response.status_code == 413
    assert response.json()["detail"] == "Extracted text exceeds 10 characters"
    assert list(module.STORAGE.iterdir()) == []

    # Un texto que mide justo el máximo se acepta ("abcd" + "\n\n" + "efgh" son 10 caracteres); con uno más, no.
    exact = client.post("/tools/convert_to_markdown", files={"file": ("justo.docx", _docx_bytes("abcd", "efgh"))})
    assert exact.status_code == 200
    stored = module.STORAGE / (exact.json()["job_id"] + ".md")
    assert stored.read_text(encoding="utf-8") == "# justo.docx\n\nabcd\n\nefgh"
    over = client.post("/tools/convert_to_markdown", files={"file": ("pasa.docx", _docx_bytes("abcd", "efghi"))})
    assert over.status_code == 413

    # Lo mismo entre las páginas de un PDF.
    pdf = _pdf_document(3, b"BT /F1 12 Tf 72 720 Td (Hola PDF) Tj ET")
    length = len("\n\n".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(pdf)).pages))
    monkeypatch.setattr(module, "MAX_EXTRACTED_CHARS", length)
    assert client.post("/tools/convert_to_markdown", files={"file": ("justo.pdf", pdf)}).status_code == 200
    monkeypatch.setattr(module, "MAX_EXTRACTED_CHARS", length - 1)
    assert client.post("/tools/convert_to_markdown", files={"file": ("pasa.pdf", pdf)}).status_code == 413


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


def _docx_with_document_xml(chunks) -> bytes:
    """Un DOCX válido salvo por su ``word/document.xml``, que pasa a ser la concatenación de ``chunks``."""
    import io
    import zipfile

    target = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(_docx_bytes())) as original, zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as out:
        for item in original.infolist():
            if item.filename != "word/document.xml":
                out.writestr(item.filename, original.read(item.filename))
        with out.open("word/document.xml", "w") as part:
            for chunk in chunks:
                part.write(chunk)
    return target.getvalue()


def _docx_with_empty_paragraphs(count: int) -> bytes:
    head = (
        b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        b'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
    )
    return _docx_with_document_xml([head, b"<w:p/>" * count, b"</w:body></w:document>"])


def _pdf_document(pages: int, content: bytes) -> bytes:
    """Un PDF cuyas ``pages`` páginas comparten un único flujo de contenido (comprimido) y una fuente."""
    import zlib

    packed = zlib.compress(content, 9)
    font = "<< /Font << /F1 << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> >> >>"
    kids = " ".join(f"{3 + number} 0 R" for number in range(pages))
    page = f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Resources {font} /Contents {3 + pages} 0 R >>"
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", f"<< /Type /Pages /Count {pages} /Kids [{kids}] >>".encode()]
    objects += [page.encode()] * pages
    objects.append(b"<< /Length %d /Filter /FlateDecode >>\nstream\n%b\nendstream" % (len(packed), packed))
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%b\nendobj\n" % (number, body)
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return bytes(out)


def _record_processes(monkeypatch) -> list:
    """Los procesos que lance ``subprocess`` durante el test, para comprobar cómo acabaron."""
    import subprocess

    spawned = []

    class Recorded(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            spawned.append(self)

    monkeypatch.setattr(subprocess, "Popen", Recorded)
    return spawned


def test_pdf_and_docx_text_is_the_same_as_the_libraries_give(service):
    # La extracción va ahora en otro proceso: el Markdown debe ser el mismo que daban pypdf y python-docx aquí.
    import io

    from docx import Document
    from pypdf import PdfReader

    module, client = service
    docx = _docx_bytes("Título con ñ", "", "  segundo párrafo  ", "tercero")
    pdf = _pdf_document(2, b"BT /F1 12 Tf 72 720 Td (Hola PDF) Tj ET")
    paragraphs = (paragraph.text.strip() for paragraph in Document(io.BytesIO(docx)).paragraphs)
    in_docx = "\n\n".join(text for text in paragraphs if text)
    in_pdf = "\n\n".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(pdf)).pages)
    assert "segundo párrafo" in in_docx and "Hola PDF" in in_pdf

    for name, payload, expected in (("nota.docx", docx, in_docx), ("nota.pdf", pdf, in_pdf)):
        response = client.post("/tools/convert_to_markdown", files={"file": (name, payload)})
        assert response.status_code == 200
        stored = module.STORAGE / (response.json()["job_id"] + ".md")
        assert stored.read_text(encoding="utf-8") == f"# {name}\n\n{expected}"


@pytest.mark.parametrize("name", ["bomba.docx", "bomba.pdf"])
def test_small_documents_that_are_expensive_to_parse_are_cut_off(service, monkeypatch, name):
    # Caben en todos los topes de tamaño: un DOCX de decenas de KB con un millón de párrafos vacíos y un PDF de
    # pocos KB cuyas páginas comparten un flujo de contenido de 2 MiB tenían un hilo ocupado muchos segundos (y,
    # apurando los topes, minutos u horas). Ahora la extracción va en un proceso que muere al agotar el plazo.
    import os
    import signal
    import time

    module, client = service
    # El PDF: 8 páginas que comparten 60 000 operadores de texto, ~16 s con pypdf 6.21 y con 7.1 (el
    # «q Q» repetido que se usaba antes es barato desde pypdf 7).
    pdf = _pdf_document(8, b"BT /F1 12 Tf 10 10 Td (x) Tj ET\n" * 60_000)
    payload = _docx_with_empty_paragraphs(1_000_000) if name.endswith(".docx") else pdf
    assert len(payload) < 100_000
    monkeypatch.setattr(module, "EXTRACT_TIMEOUT_SECONDS", 1.0, raising=False)
    spawned = _record_processes(monkeypatch)

    started = time.monotonic()
    response = client.post("/tools/convert_to_markdown", files={"file": (name, payload)})

    assert response.status_code == 413
    assert response.json()["detail"] == "Document conversion exceeded the 1 s limit"
    assert time.monotonic() - started < 10
    # El plazo mató al proceso (SIGKILL) y ya está recogido: no queda ningún hijo vivo.
    assert [process.returncode for process in spawned] == [-signal.SIGKILL]
    with pytest.raises(ProcessLookupError):
        os.kill(spawned[0].pid, 0)
    assert list(module.STORAGE.iterdir()) == []


def test_document_that_needs_too_much_memory_is_413(service, monkeypatch):
    # El tope de memoria es del proceso de extracción, no de este servicio: un DOCX de unos 300 KB cuyo
    # document.xml se descomprime a 300 MiB no cabe en los 256 MiB que se le dan y la respuesta es el mismo 413.
    module, client = service
    megabyte = b" " * (1024 * 1024)
    payload = _docx_with_document_xml(megabyte for _ in range(300))
    assert len(payload) < 1024 * 1024
    monkeypatch.setattr(module, "MAX_DOCX_UNCOMPRESSED_BYTES", 2**31)  # que no lo pare la primera barrera
    monkeypatch.setattr(module, "EXTRACT_MEMORY_BYTES", 256 * 1024 * 1024, raising=False)
    spawned = _record_processes(monkeypatch)

    response = client.post("/tools/convert_to_markdown", files={"file": ("grande.docx", payload)})

    assert response.status_code == 413
    assert "memory" in response.json()["detail"]
    assert [process.returncode for process in spawned] == [3]
    assert list(module.STORAGE.iterdir()) == []


def test_conversion_waits_for_a_free_extraction_process_and_then_answers_503(service, monkeypatch):
    import threading

    module, client = service
    slots = threading.BoundedSemaphore(1)
    slots.acquire()
    monkeypatch.setattr(module, "_EXTRACT_SLOTS", slots, raising=False)
    monkeypatch.setattr(module, "EXTRACT_TIMEOUT_SECONDS", 0.1, raising=False)
    response = client.post("/tools/convert_to_markdown", files={"file": ("nota.docx", _docx_bytes("Hola"))})
    assert response.status_code == 503
    assert list(module.STORAGE.iterdir()) == []


HTML_SAMPLE = (
    "<html><body><h1>Informe</h1><p>Texto con <b>negrita</b>, un "
    '<a href="https://example.com/x">enlace</a> y una lista:</p><ul><li>uno</li><li>dos</li></ul>'
    "<blockquote><p>cita</p></blockquote></body></html>"
)


@pytest.mark.parametrize("name", ["nota.html", "nota.htm"])
def test_html_is_converted_in_the_extraction_process_like_markdownify(service, monkeypatch, name):
    # El HTML va ahora al proceso de extracción (con plazo y tope de memoria): el Markdown es el mismo que daba
    # markdownify en el propio servicio.
    from markdownify import markdownify

    module, client = service
    spawned = _record_processes(monkeypatch)
    response = client.post("/tools/convert_to_markdown", files={"file": (name, HTML_SAMPLE.encode())})
    assert response.status_code == 200, response.text
    stored = module.STORAGE / (response.json()["job_id"] + ".md")
    assert stored.read_text(encoding="utf-8") == markdownify(HTML_SAMPLE)
    assert [process.returncode for process in spawned] == [0]


def test_expensive_html_is_cut_off_by_the_timeout(service, monkeypatch):
    # En un hilo de este servicio que no se podía matar: 42 KB de citas anidadas eran 8 s de CPU y 6 MB de
    # Markdown, y el HTML corriente era cuadrático con markdownify 0.14 (4 MB, 46 s). Aquí, 500 KB de saltos de
    # línea (5 s con markdownify 0.14, 3,8 s con 1.2): el plazo mata al proceso de extracción.
    import signal
    import time

    module, client = service
    payload = ("<p>" + "x<br>" * 100_000 + "</p>").encode()
    assert len(payload) < 600_000
    monkeypatch.setattr(module, "EXTRACT_TIMEOUT_SECONDS", 1.0, raising=False)
    spawned = _record_processes(monkeypatch)

    started = time.monotonic()
    response = client.post("/tools/convert_to_markdown", files={"file": ("citas.html", payload)})

    assert response.status_code == 413
    assert response.json()["detail"] == "Document conversion exceeded the 1 s limit"
    assert time.monotonic() - started < 10
    assert [process.returncode for process in spawned] == [-signal.SIGKILL]
    assert list(module.STORAGE.iterdir()) == []


def test_html_that_expands_past_the_extraction_limit_is_413(service, monkeypatch):
    module, client = service
    payload = ("<blockquote>" * 20 + "<p>l</p>" * 200 + "</blockquote>" * 20).encode()  # ~17 KB de Markdown
    monkeypatch.setattr(module, "MAX_EXTRACTED_CHARS", 5_000)
    response = client.post("/tools/convert_to_markdown", files={"file": ("citas.html", payload)})
    assert response.status_code == 413
    assert response.json()["detail"] == "Extracted text exceeds 5000 characters"
    assert list(module.STORAGE.iterdir()) == []


def test_fastmcp_inline_html_reports_the_limit_instead_of_an_internal_error(service, monkeypatch):
    import asyncio

    from mcp.server.fastmcp.exceptions import ToolError

    module, _ = service
    monkeypatch.setattr(module, "MAX_EXTRACTED_CHARS", 5_000)
    content = "<blockquote>" * 20 + "<p>l</p>" * 200 + "</blockquote>" * 20
    with pytest.raises(ToolError) as excinfo:
        asyncio.run(module.mcp.call_tool("convert_to_markdown", {"filename": "a.html", "content": content}))
    assert "Extracted text exceeds 5000 characters" in str(excinfo.value)
    assert list(module.STORAGE.iterdir()) == []
    ok = asyncio.run(module.mcp.call_tool("convert_to_markdown", {"filename": "a.html", "content": HTML_SAMPLE}))
    assert "Informe" in str(ok)


def _pdf_with_to_unicode(mapping: dict[str, str], shown: bytes) -> bytes:
    """PDF mínimo con Helvetica y una CMap ToUnicode que asigna a cada código (hex) el destino UTF-16BE (hex)."""
    entries = b" ".join(b"<%s> <%s>" % (code.encode(), dest.encode()) for code, dest in mapping.items())
    cmap = (
        b"/CIDInit /ProcSet findresource begin 12 dict begin begincmap /CMapName /T def "
        b"1 begincodespacerange <00> <FF> endcodespacerange "
        + b"%d beginbfchar " % len(mapping) + entries + b" endbfchar endcmap "
        b"CMapName currentdict /CMap defineresource pop end end"
    )
    content = b"BT /F1 12 Tf 72 720 Td (" + shown + b") Tj ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /ToUnicode 6 0 R >>",
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
        b"<< /Length %d >>\nstream\n" % len(cmap) + cmap + b"\nendstream",
    ]
    pdf, offsets = bytearray(b"%PDF-1.4\n"), []
    for number, body in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(pdf)
    pdf += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    pdf += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    pdf += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return bytes(pdf)


@pytest.mark.parametrize(
    ("mapping", "shown", "expected"),
    [
        # pypdf decodifica la ToUnicode con surrogatepass: <D800> salía como surrogate suelto, el .md no se
        # podía escribir en UTF-8 y la tool respondía 500 dejando el fichero a medias.
        ({"41": "D800"}, b"HolaA", "Hola�"),
        # Un par partido en dos glifos es un carácter válido: se une.
        ({"41": "D83D", "42": "DE00"}, b"HolaAB", "Hola\U0001f600"),
    ],
)
def test_pdf_text_with_surrogates_is_valid_unicode(service, mapping, shown, expected):
    module, client = service
    pdf = _pdf_with_to_unicode(mapping, shown)
    response = client.post("/tools/convert_to_markdown", files={"file": ("cmap.pdf", pdf, "application/pdf")})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["markdown_preview"] == f"# cmap.pdf\n\n{expected}"
    assert (module.STORAGE / f"{result['job_id']}.md").read_text(encoding="utf-8") == f"# cmap.pdf\n\n{expected}"
    assert [p.name for p in module.STORAGE.iterdir()] == [f"{result['job_id']}.md"]
