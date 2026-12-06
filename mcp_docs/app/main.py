import math
import os
import re
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from uuid import uuid4

import anyio
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from mcp.server.fastmcp import FastMCP
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

provider=TracerProvider(); trace.set_tracer_provider(provider)
provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=os.getenv('OTEL_EXPORTER_OTLP_ENDPOINT','http://localhost:4318')+'/v1/traces')))
tracer=trace.get_tracer('mcp-docs')
app=FastAPI(title='MCP Document Converter Tool')
FastAPIInstrumentor.instrument_app(app)
STORAGE=Path(os.getenv('STORAGE_DIR', '/app/storage/converted')).resolve(); STORAGE.mkdir(parents=True, exist_ok=True)
# Tamaño máximo de un documento subido (bytes). Sin límite, una subida enorme
# llenaba el disco del volumen compartido antes de intentar convertirla.
MAX_UPLOAD_BYTES=int(os.getenv('MAX_UPLOAD_BYTES', str(20 * 1024 * 1024)))
# Tope de la petición entera: el fichero más la envoltura multipart (límites y cabeceras de cada parte). Starlette
# lee y vuelca a un temporal todo el multipart antes de que el endpoint mida el fichero, así que una subida de
# 10 GB llegaba entera al disco del contenedor para acabar en el mismo 413; con este tope la ruta corta en cuanto
# se pasa (o sin leer nada si Content-Length ya lo dice) y el endpoint sigue midiendo el fichero exacto.
MULTIPART_OVERHEAD_BYTES=64 * 1024
MAX_REQUEST_BYTES=MAX_UPLOAD_BYTES + MULTIPART_OVERHEAD_BYTES
# Un DOCX es un ZIP y python-docx descomprime todas sus partes en memoria: un
# fichero de 250 KB puede declarar 200 MB de XML (430 MB de RSS medidos) y los
# 20 MB que admite la subida, decenas de GB. zipfile no entrega nunca más bytes
# de los que declara cada entrada, así que basta con sumar lo declarado.
MAX_DOCX_UNCOMPRESSED_BYTES=int(os.getenv('MAX_DOCX_UNCOMPRESSED_BYTES', str(100 * 1024 * 1024)))
# Un PDF también se expande: pypdf acota cada stream a 75 MB, pero no cuántos hay.
MAX_PDF_PAGES=int(os.getenv('MAX_PDF_PAGES', '2000'))
# Texto extraído de un PDF o DOCX: no más del que admitiría una subida en texto plano.
MAX_EXTRACTED_CHARS=int(os.getenv('MAX_EXTRACTED_CHARS', str(MAX_UPLOAD_BYTES)))
# El HTML pasa por el mismo proceso: markdownify 0.14.1 era cuadrático con HTML corriente (1 MB 4,4 s, 4 MB 46 s;
# los 20 MB que admite la subida, minutos) y BeautifulSoup ocupa unas 50 veces el documento (20 MB, ~1 GB), todo
# en un hilo de este servicio y sin tope de memoria; 42 KB de citas anidadas daban 8 s y 6 MB de Markdown. La 1.2
# es lineal (20 MB, 26 s) pero la memoria y la amplificación siguen ahí.
# Esos topes no bastan, porque lo que cuesta un documento no depende de su tamaño: un DOCX de 41 KB con 874 000
# párrafos vacíos (5,8 MiB declarados) son 8 s de CPU y 395 MB, con 10 millones (123 KB) no acaba en 90 s, y un
# PDF de 43 KB cuyas 200 páginas comparten un flujo de contenido de 2 MiB, tampoco. Un hilo no se puede matar,
# así que pypdf y python-docx se ejecutan en otro proceso (extract_worker.py) con plazo y con tope de memoria.
# El plazo por defecto deja margen a un PDF de 1500 páginas de texto (8 s) y, sumada la espera de turno, cabe
# en los 60 s que agent-api espera a este servicio; en 512 MiB cabe un DOCX con 7 millones de caracteres.
EXTRACT_TIMEOUT_SECONDS=max(0.1, float(os.getenv('EXTRACT_TIMEOUT_SECONDS', '20')))
EXTRACT_MEMORY_BYTES=int(os.getenv('EXTRACT_MEMORY_BYTES', str(512 * 1024 * 1024)))
# Procesos de extracción a la vez; el resto espera turno (hasta el mismo plazo).
EXTRACT_MAX_WORKERS=max(1, int(os.getenv('EXTRACT_MAX_WORKERS', str(os.cpu_count() or 2))))
_EXTRACT_SLOTS=threading.BoundedSemaphore(EXTRACT_MAX_WORKERS)
_EXTRACT_WORKER=Path(__file__).with_name('extract_worker.py')
_EXTRACT_REJECTED=3  # código de salida de extract_worker.py cuando el documento pasa de algún tope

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
        return _extract('html', path)
    if ext in ('.pdf', '.docx'):
        return f'# {filename}\n\n' + _extract(ext[1:], path)
    raise HTTPException(400, f'Unsupported file extension: {ext}')


def _extract(kind: str, path: Path) -> str:
    """El texto de un PDF o DOCX (o el Markdown de un HTML), de extract_worker.py en un proceso que muere al agotar el plazo.

    413 si el documento pasa de alguno de los topes, incluidos el plazo y la memoria; 503 si todos los procesos
    siguen ocupados durante ese mismo plazo.
    """
    limit=EXTRACT_TIMEOUT_SECONDS
    if not _EXTRACT_SLOTS.acquire(timeout=limit):
        raise HTTPException(503, 'All document converters are busy; retry later')
    try:
        # Programa fijo y sin shell; del documento solo viaja la ruta del temporal, que elige este servicio.
        done=subprocess.run(
            [sys.executable, '-P', str(_EXTRACT_WORKER), kind, str(path), str(EXTRACT_MEMORY_BYTES),
             str(math.ceil(limit) + 1), str(MAX_EXTRACTED_CHARS), str(MAX_PDF_PAGES), str(MAX_DOCX_UNCOMPRESSED_BYTES)],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=limit, check=False,
        )
    except subprocess.TimeoutExpired:
        # subprocess.run ya ha matado y recogido el proceso.
        raise HTTPException(413, f'Document conversion exceeded the {limit:g} s limit') from None
    finally:
        _EXTRACT_SLOTS.release()
    if done.returncode == 0:
        return done.stdout.decode('utf-8', 'surrogatepass')
    if done.returncode == _EXTRACT_REJECTED:
        raise HTTPException(413, done.stdout.decode('utf-8', 'replace') or 'Document exceeds the conversion limits')
    if done.returncode < 0:
        # Lo mató una señal: sin memoria dentro de una librería en C, su tope de CPU o el OOM killer.
        raise HTTPException(413, 'Document conversion exceeded its memory or CPU limits')
    # Documento ilegible: quien llama lo responde como 422.
    raise ValueError(f'extract_worker.py exited with code {done.returncode}')

# Endpoint síncrono a propósito: la copia del fichero y el parseo con pypdf o
# python-docx son E/S y CPU bloqueantes. Como `async def` se ejecutaban en el
# bucle de eventos y un PDF grande dejaba al servicio sin atender /health ni
# otras peticiones; con `def` FastAPI lo lleva al threadpool.
@app.post('/tools/convert_to_markdown', max_body_size=MAX_REQUEST_BYTES)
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
        try:
            markdown = to_markdown(original, clean_name)
        except HTTPException as exc:
            # Topes de la extracción del HTML (413: plazo, memoria, tamaño) o procesos ocupados (503): el
            # motivo es para el cliente MCP, no un error interno.
            raise ValueError(str(exc.detail)) from exc
        except ValueError as exc:
            raise ValueError(f"Could not parse {extension} content") from exc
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
