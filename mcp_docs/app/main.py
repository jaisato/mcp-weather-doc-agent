import os
import re
import tempfile
import zipfile
from pathlib import Path
from uuid import uuid4

import anyio
from docx import Document
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from markdownify import markdownify as md
from mcp.server.fastmcp import FastMCP
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from pypdf import PdfReader

provider=TracerProvider(); trace.set_tracer_provider(provider)
provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=os.getenv('OTEL_EXPORTER_OTLP_ENDPOINT','http://localhost:4318')+'/v1/traces')))
tracer=trace.get_tracer('mcp-docs')
app=FastAPI(title='MCP Document Converter Tool')
FastAPIInstrumentor.instrument_app(app)
STORAGE=Path(os.getenv('STORAGE_DIR', '/app/storage/converted')).resolve(); STORAGE.mkdir(parents=True, exist_ok=True)
# Tamaño máximo de un documento subido (bytes). Sin límite, una subida enorme
# llenaba el disco del volumen compartido antes de intentar convertirla.
MAX_UPLOAD_BYTES=int(os.getenv('MAX_UPLOAD_BYTES', str(20 * 1024 * 1024)))
# Un DOCX es un ZIP y python-docx descomprime todas sus partes en memoria: un
# fichero de 250 KB puede declarar 200 MB de XML (430 MB de RSS medidos) y los
# 20 MB que admite la subida, decenas de GB. zipfile no entrega nunca más bytes
# de los que declara cada entrada, así que basta con sumar lo declarado.
MAX_DOCX_UNCOMPRESSED_BYTES=int(os.getenv('MAX_DOCX_UNCOMPRESSED_BYTES', str(100 * 1024 * 1024)))
# Un PDF también se expande: pypdf acota cada stream a 75 MB, pero no cuántos hay.
MAX_PDF_PAGES=int(os.getenv('MAX_PDF_PAGES', '2000'))
# Texto extraído de un PDF o DOCX: no más del que admitiría una subida en texto plano.
MAX_EXTRACTED_CHARS=int(os.getenv('MAX_EXTRACTED_CHARS', str(MAX_UPLOAD_BYTES)))

@app.get('/health')
def health(): return {'ok': True, 'service': 'mcp-docs'}

@app.get('/.well-known/mcp.json')
def manifest():
    return {'name':'mcp-docs','tools':[{'name':'convert_to_markdown','description':'Convert txt/html/md/pdf/docx to markdown. Upload multipart field file.'}]}

def to_markdown(path: Path, filename: str) -> str:
    ext=path.suffix.lower()
    if ext in ['.md','.markdown']:
        return path.read_text(encoding='utf-8', errors='ignore')
    if ext == '.txt':
        return '# Documento convertido\n\n' + path.read_text(encoding='utf-8', errors='ignore')
    if ext in ['.html','.htm']:
        return md(path.read_text(encoding='utf-8', errors='ignore'))
    if ext == '.pdf':
        reader=PdfReader(str(path))
        if len(reader.pages) > MAX_PDF_PAGES:
            raise HTTPException(413, f'PDF has more than {MAX_PDF_PAGES} pages')
        return f'# {filename}\n\n' + '\n\n'.join(_bounded((p.extract_text() or '') for p in reader.pages))
    if ext == '.docx':
        _check_docx_expansion(path)
        doc=Document(str(path))
        paragraphs=(p.text.strip() for p in doc.paragraphs)
        return f'# {filename}\n\n' + '\n\n'.join(_bounded(text for text in paragraphs if text))
    raise HTTPException(400, f'Unsupported file extension: {ext}')


def _check_docx_expansion(path: Path) -> None:
    """413 si las entradas del ZIP declaran más de MAX_DOCX_UNCOMPRESSED_BYTES."""
    with zipfile.ZipFile(path) as archive:
        declared=sum(info.file_size for info in archive.infolist())
    if declared > MAX_DOCX_UNCOMPRESSED_BYTES:
        raise HTTPException(413, f'DOCX expands to more than {MAX_DOCX_UNCOMPRESSED_BYTES} bytes')


def _bounded(texts):
    """Los textos tal cual, con 413 en cuanto su suma pasa de MAX_EXTRACTED_CHARS."""
    total=0
    for text in texts:
        total+=len(text)
        if total > MAX_EXTRACTED_CHARS:
            raise HTTPException(413, f'Extracted text exceeds {MAX_EXTRACTED_CHARS} characters')
        yield text

# Endpoint síncrono a propósito: la copia del fichero y el parseo con pypdf o
# python-docx son E/S y CPU bloqueantes. Como `async def` se ejecutaban en el
# bucle de eventos y un PDF grande dejaba al servicio sin atender /health ni
# otras peticiones; con `def` FastAPI lo lleva al threadpool.
@app.post('/tools/convert_to_markdown')
def convert_to_markdown(file: UploadFile=File(...)):
    with tracer.start_as_current_span('tool.invoke', attributes={'tool.name':'convert_to_markdown','mcp.service':'docs'}):
        filename = (file.filename or "").replace("\\", "/").rsplit("/", 1)[-1]
        extension = Path(filename).suffix.lower()
        if extension not in {".md", ".markdown", ".txt", ".html", ".htm", ".pdf", ".docx"}:
            raise HTTPException(400, "Unsupported file extension")
        job = uuid4().hex
        with tempfile.TemporaryDirectory(prefix=job + "_", dir=STORAGE) as temporary:
            original = Path(temporary) / ("source" + extension)
            with original.open("wb") as output:
                copied = 0
                while chunk := file.file.read(1024 * 1024):
                    copied += len(chunk)
                    if copied > MAX_UPLOAD_BYTES:
                        raise HTTPException(413, f"File too large (max {MAX_UPLOAD_BYTES} bytes)")
                    output.write(chunk)
            try:
                markdown = to_markdown(original, filename)
            except HTTPException:
                raise
            except Exception as exc:  # pypdf/python-docx/zipfile lanzan tipos dispares ante un fichero corrupto
                # Un PDF o DOCX ilegible es un error de la entrada, no de la tool:
                # con un 500 el agente lo traducia a 502 "tool caida".
                raise HTTPException(422, f"Could not parse {extension} file") from exc
        out = STORAGE / f"{job}.md"
        out.write_text(markdown, encoding="utf-8")
        return {"job_id": job, "filename": filename, "markdown_preview": markdown[:1000],
                "download_path": f"/downloads/{job}.md"}

@app.get('/downloads/{name}')
def download(name: str):
    if not re.fullmatch(r"[0-9a-f]{32}\.md", name):
        raise HTTPException(404, "Not found")
    path=STORAGE/name
    if path.is_symlink() or not path.is_file(): raise HTTPException(404,'Not found')
    return FileResponse(path, media_type='text/markdown', filename=name)


mcp = FastMCP("mcp-docs")


@mcp.tool(name="convert_to_markdown", description="Convert inline text/HTML/Markdown content to stored Markdown")
async def convert_to_markdown_mcp(filename: str, content: str) -> dict[str, str]:
    # FastMCP 1.x ejecuta las tools síncronas en el propio bucle de eventos: pasar
    # 20 MB de HTML por markdownify dejaba al servidor sin atender pings ni
    # cancelaciones. Mismo motivo por el que el endpoint HTTP es síncrono.
    try:
        return await anyio.to_thread.run_sync(_convert_inline, filename, content)
    except ValueError:
        raise
    except Exception as exc:
        # FastMCP devuelve str(exc) al cliente y un fallo de E/S lleva la ruta de STORAGE.
        raise RuntimeError("Internal error while converting the document") from exc


def _convert_inline(filename: str, content: str) -> dict[str, str]:
    clean_name = (filename or "document.txt").replace("\\", "/").rsplit("/", 1)[-1]
    extension = Path(clean_name).suffix.lower()
    if extension not in {".md", ".markdown", ".txt", ".html", ".htm"}:
        raise ValueError(f"Unsupported inline file extension: {extension}")
    if len(content.encode("utf-8")) > MAX_UPLOAD_BYTES:
        raise ValueError(f"Content too large (max {MAX_UPLOAD_BYTES} bytes)")
    job = uuid4().hex
    with tempfile.TemporaryDirectory(prefix=job + "_", dir=STORAGE) as temporary:
        original = Path(temporary) / ("source" + extension)
        original.write_text(content, encoding="utf-8")
        markdown = to_markdown(original, clean_name)
    out = STORAGE / f"{job}.md"
    out.write_text(markdown, encoding="utf-8")
    return {
        "job_id": job,
        "filename": clean_name,
        "markdown": markdown,
        "markdown_preview": markdown[:1000],
        "download_path": f"/downloads/{job}.md",
    }


if __name__ == "__main__":
    mcp.run(transport="stdio")
