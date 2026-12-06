import json
import math
import os
import re
import threading
from pathlib import Path

import anyio
import httpx
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from fastapi.routing import APIRoute
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from pydantic import BaseModel

provider=TracerProvider(); trace.set_tracer_provider(provider)
provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=os.getenv('OTEL_EXPORTER_OTLP_ENDPOINT','http://localhost:4318')+'/v1/traces')))
tracer=trace.get_tracer('agent-api')

# Cuerpos JSON estrictos. Starlette lee el cuerpo con json.loads, que acepta NaN/Infinity (no son JSON) y escapes
# \ud800 sin pareja (una str que no se puede codificar en UTF-8). El 422 de validación repetía ese valor y no se
# podía serializar, y si pasaba la validación la llamada a la tool fallaba al codificarlo: 500 en los dos casos.
# Se rechazan como JSON inválido (422 json_invalid), igual que un JSON mal formado.
_SURROGATE=re.compile('[\ud800-\udfff]')


def strict_json_loads(body: bytes):
    doc=body.decode(json.detect_encoding(body), 'surrogatepass')

    def reject_constant(name: str):
        raise json.JSONDecodeError(f'{name} is not valid JSON', doc, 0)

    def finite_float(literal: str) -> float:
        # "1e999" no es una constante: desborda el float y json.loads lo convierte en inf sin pasar por parse_constant.
        number=float(literal)
        if not math.isfinite(number):
            raise json.JSONDecodeError(f'{literal} is out of range', doc, 0)
        return number

    value=json.loads(doc, parse_constant=reject_constant, parse_float=finite_float)
    pending=[value]
    while pending:
        item=pending.pop()
        if isinstance(item, str):
            if _SURROGATE.search(item):
                raise json.JSONDecodeError('Unpaired surrogate escape: not valid Unicode', doc, 0)
        elif isinstance(item, dict):
            pending.extend(item); pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return value


class StrictJSONRequest(Request):
    async def json(self):
        if not hasattr(self, '_json'):
            self._json=strict_json_loads(await self.body())
        return self._json


class StrictJSONRoute(APIRoute):
    """Patrón de FastAPI para un Request propio: FastAPI convierte el JSONDecodeError en el 422 de siempre."""

    def get_route_handler(self):
        handler=super().get_route_handler()

        async def strict_handler(request: Request):
            return await handler(StrictJSONRequest(request.scope, request.receive))

        return strict_handler


app=FastAPI(title='Agent API using MCP Tools')
app.router.route_class=StrictJSONRoute  # antes de declarar las rutas
FastAPIInstrumentor.instrument_app(app)
WEATHER=os.getenv('MCP_WEATHER_URL','http://localhost:8001')
DOCS=os.getenv('MCP_DOCS_URL','http://localhost:8002')
PUBLIC=os.getenv('PUBLIC_BASE_URL','http://localhost:8000').rstrip('/')
STORAGE=Path(os.getenv('STORAGE_DIR', '/app/storage/converted'))
# Mismo límite que mcp_docs: el documento se lee entero en memoria antes de
# reenviarlo, así que sin tope una subida enorme agotaba la RAM del servicio.
MAX_UPLOAD_BYTES=int(os.getenv('MAX_UPLOAD_BYTES', str(20 * 1024 * 1024)))
# Tope de la petición entera (fichero + envoltura multipart), como en mcp_docs: sin él, Starlette volcaba a un
# temporal la subida completa, fuera del tamaño que fuera, antes de que el endpoint la midiera.
MULTIPART_OVERHEAD_BYTES=64 * 1024
MAX_REQUEST_BYTES=MAX_UPLOAD_BYTES + MULTIPART_OVERHEAD_BYTES
# Tope del cuerpo de /chat: una pregunta ocupa unos cientos de bytes. FastAPI no acota el cuerpo y lo lee entero
# antes de validarlo, también el de una petición simple de otra web (un fetch() con un Blob sin tipo no lleva
# preflight CORS) que luego rechaza por Content-Type: unos GB dejaban al servicio sin memoria. Por encima, 413.
MAX_CHAT_BODY_BYTES=64 * 1024


def upstream_error(exc: httpx.HTTPError) -> HTTPException:
    """Traduce un fallo de una tool MCP a una respuesta HTTP con sentido.

    raise_for_status() sin capturar convertia en 500 tanto un 404 de la tool
    (ciudad no encontrada) como un 400 (extension no soportada) o una tool
    caida. Un 4xx es un problema de la entrada del usuario: se propaga con su
    detalle. Un 5xx o un fallo de red es un 502.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        status=exc.response.status_code
        try:
            body=exc.response.json()
            detail=body.get('detail', body) if isinstance(body, dict) else body
        except ValueError:
            detail=exc.response.text[:500]
        return HTTPException(status if 400 <= status < 500 else 502, detail)
    return HTTPException(502, f'Tool unavailable: {type(exc).__name__}')

class ChatRequest(BaseModel):
    message: str
    location: str | None = None
    days: int = 3

class Agent:
    def __init__(self):
        self.provider=os.getenv('LLM_PROVIDER','mock')
        self.model_id=os.getenv('HF_MODEL_ID','google/flan-t5-small')
        self.pipe=None
        # Una generación a la vez: el modelo ya usa todos los núcleos y la pipeline no se comparte entre hilos.
        self._lock=threading.Lock()
        if self.provider == 'hf':
            try:
                from transformers import pipeline
                self.pipe=pipeline('text2text-generation', model=self.model_id)
            except Exception as e:  # noqa: BLE001  # proveedor HF opcional: si no carga (dependencia, descarga...), se usa mock
                print(f'HF disabled, fallback mock: {e}')
                self.provider='mock'
    def complete(self, prompt:str) -> str:
        if self.pipe:
            with self._lock:
                return self.pipe(prompt, max_new_tokens=180)[0]['generated_text']
        return prompt

agent=Agent()


async def complete(prompt: str) -> str:
    """``agent.complete`` sin bloquear el bucle de eventos.

    Con LLM_PROVIDER=hf la generación de transformers son segundos de CPU, y se llamaba tal cual desde los
    endpoints ``async def``: mientras generaba, el servicio no atendía /health ni ninguna otra petición. Ahora va
    a un hilo. En modo mock es inmediato y no hace falta.
    """
    if agent.pipe is None:
        return agent.complete(prompt)
    return await anyio.to_thread.run_sync(agent.complete, prompt)

# Un nombre de lugar: palabras con mayúscula inicial ("San Sebastián", "L'Hospitalet", "A Coruña") unidas por
# espacios o por las partículas que llevan los topónimos ("Las Palmas de Gran Canaria", "Sant Cugat del Vallès").
_PLACE_WORD = r"(?:d['’])?[A-ZÁÉÍÓÚÑÜÀÈÒÏÇ][^\W\d_]*(?:['’-][^\W\d_]+)*"
_PARTICLES = r"(?:(?:de|del|la|las|los|el)\s+)*"
_ANY_WORD = r"[^\W\d_]+(?:['’-][^\W\d_]+)*"
# Quien escribe solo la primera mayúscula ("San sebastián", "Santiago de compostela") se quedaba con "San" y
# "Santiago". La palabra siguiente es del nombre, vaya como vaya, en dos casos que no son prosa:
# 1) tras una palabra que abre un topónimo y no lo es por sí sola ("San sebastián", "La coruña", "Ciudad de méxico");
_OPENER = r"(?:San|Santa|Santo|Sant|El|La|Las|Los|A|O|Nueva|Nuevo|Buenos|Ciudad|Puerto|Villa)"
_HEAD = rf"(?:{_OPENER}\s+{_PARTICLES}{_ANY_WORD}|{_PLACE_WORD})"
# 2) tras "de"/"del" ("Santiago de compostela", "Jerez de la frontera"), salvo que lo que siga sea una
#    expresión de tiempo ("Madrid de noche", "Vigo del lunes al viernes").
_NOT_A_NAME = (
    r"(?:hoy|mañana|noche|días?|tarde|madrugada|semana|fin|lunes|martes|miércoles|jueves|viernes|sábado|domingo"
    r"|est[aeo]s?|momento|nuevo|la|las|los|el)\b"
)
_AFTER_DE = (
    rf"(?:de|del)\s+(?:(?:la|las|los|el)\s+)?(?!{_NOT_A_NAME})(?:(?i:san|santa|santo|sant|gran)\s+)?{_ANY_WORD}"
)
# shortcut: fuera de esos dos casos, una segunda palabra en minúscula ("Dos hermanas") sigue sin entrar; para
# cubrirlos todos hace falta un nomenclátor o el propio geocodificador, no más expresiones regulares.
_PLACE = rf"{_HEAD}(?:\s+(?:{_PARTICLES}{_HEAD}|{_AFTER_DE}))*"


def infer_location(text: str) -> str:
    # \b: sin él "en"/"de" casaban al final de otra palabra ("puede llover en
    # Bilbao" daba la ubicación "llover en Bilbao").
    # Primero, el nombre con mayúsculas que sigue a la preposición: antes se tomaba todo lo que venía detrás,
    # y "Qué tiempo hará en Terrassa los próximos días" (el ejemplo del README) mandaba al geocodificador
    # "Terrassa los próximos días"; "en Madrid hoy", "Madrid hoy".
    m=re.search(rf'\b(?i:en|de|para)\s+({_PLACE})', text)
    if m:
        return m.group(1)
    # Todo en minúsculas no se puede separar del resto de la frase: como antes.
    m=re.search(r'\b(?:en|de|para)\s+([A-ZÁÉÍÓÚÑa-záéíóúñüÜ\s-]{3,})', text)
    return (m.group(1).strip(' ?.!,') if m else text.strip()) or 'Madrid'

@app.get('/health')
def health(): return {'ok': True, 'service': 'agent-api'}

@app.get('/downloads/{name}')
def proxy_download(name: str):
    # Mismas reglas que mcp_docs: solo los ficheros que genera la tool.
    if not re.fullmatch(r'[0-9a-f]{32}\.md', name): raise HTTPException(404,'Not found')
    path=STORAGE/name
    if path.is_symlink() or not path.is_file(): raise HTTPException(404,'Not found')
    return FileResponse(path, media_type='text/markdown', filename=name)

@app.post('/chat', max_body_size=MAX_CHAT_BODY_BYTES)
async def chat(req: ChatRequest):
    with tracer.start_as_current_span('session.start'):
        wants_weather=any(w in req.message.lower() for w in ['tiempo','meteorolog','clima','weather','forecast','lluvia','temperatura'])
        if not wants_weather:
            return {'intent':'unknown','answer':'Adjunta un documento en /documents/convert o pregunta por meteorología, por ejemplo: ¿Qué tiempo hará en Terrassa?'}
        location=req.location or infer_location(req.message)
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                r=await client.post(f'{WEATHER}/tools/weather_forecast', json={'location':location,'days':req.days}); r.raise_for_status(); data=r.json()
        except httpx.HTTPError as exc:
            raise upstream_error(exc) from exc
        d=data['forecast']['daily']; c=data['forecast'].get('current',{})
        lines=[f"Meteorología para {data['location']['name']} ({data['location']['country']}).", f"Ahora: {c.get('temperature_2m')} °C, viento {c.get('wind_speed_10m')} km/h."]
        for i,date in enumerate(d['time']):
            lines.append(f"{date}: {d['temperature_2m_min'][i]}-{d['temperature_2m_max'][i]} °C, precipitación {d['precipitation_sum'][i]} mm, viento máx. {d['wind_speed_10m_max'][i]} km/h.")
        answer=await complete('\n'.join(lines))
        return {'intent':'weather','tool':'weather_forecast','model_provider':agent.provider,'model_id':agent.model_id,'answer':answer,'raw':data}

@app.post('/documents/convert', max_body_size=MAX_REQUEST_BYTES)
async def convert_document(file: UploadFile=File(...), instruction: str=Form('Convierte este documento a markdown')):
    with tracer.start_as_current_span('session.start'):
        content=await file.read(MAX_UPLOAD_BYTES + 1)
        if len(content) > MAX_UPLOAD_BYTES:
            raise HTTPException(413, f'File too large (max {MAX_UPLOAD_BYTES} bytes)')
        files={'file':(file.filename, content, file.content_type or 'application/octet-stream')}
        try:
            async with httpx.AsyncClient(timeout=60) as client:
                r=await client.post(f'{DOCS}/tools/convert_to_markdown', files=files); r.raise_for_status(); data=r.json()
        except httpx.HTTPError as exc:
            raise upstream_error(exc) from exc
        download_url=f"{PUBLIC}{data['download_path']}"
        summary=await complete(f"Documento convertido a Markdown. Archivo: {data['filename']}. URL: {download_url}")
        return {'intent':'document_conversion','tool':'convert_to_markdown','model_provider':agent.provider,'model_id':agent.model_id,'answer':summary,'download_url':download_url,'markdown_preview':data['markdown_preview']}
