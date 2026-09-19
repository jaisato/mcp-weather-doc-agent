from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel
from pathlib import Path
import os, httpx, re
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

provider=TracerProvider(); trace.set_tracer_provider(provider)
provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=os.getenv('OTEL_EXPORTER_OTLP_ENDPOINT','http://localhost:4318')+'/v1/traces')))
tracer=trace.get_tracer('agent-api')
app=FastAPI(title='Agent API using MCP Tools')
FastAPIInstrumentor.instrument_app(app)
WEATHER=os.getenv('MCP_WEATHER_URL','http://localhost:8001')
DOCS=os.getenv('MCP_DOCS_URL','http://localhost:8002')
PUBLIC=os.getenv('PUBLIC_BASE_URL','http://localhost:8000').rstrip('/')

class ChatRequest(BaseModel):
    message: str
    location: str | None = None
    days: int = 3

class Agent:
    def __init__(self):
        self.provider=os.getenv('LLM_PROVIDER','mock')
        self.model_id=os.getenv('HF_MODEL_ID','google/flan-t5-small')
        self.pipe=None
        if self.provider == 'hf':
            try:
                from transformers import pipeline
                self.pipe=pipeline('text2text-generation', model=self.model_id)
            except Exception as e:
                print(f'HF disabled, fallback mock: {e}')
                self.provider='mock'
    def complete(self, prompt:str) -> str:
        if self.pipe:
            return self.pipe(prompt, max_new_tokens=180)[0]['generated_text']
        return prompt

agent=Agent()

def infer_location(text: str) -> str:
    m=re.search(r'(?:en|de|para)\s+([A-ZÁÉÍÓÚÑa-záéíóúñüÜ\s-]{3,})', text)
    return (m.group(1).strip(' ?.!,') if m else text.strip()) or 'Madrid'

@app.get('/health')
def health(): return {'ok': True, 'service': 'agent-api'}

@app.get('/downloads/{name}')
def proxy_download(name: str):
    path=Path('/app/storage/converted')/name
    if not path.exists(): raise HTTPException(404,'Not found')
    return FileResponse(path, media_type='text/markdown', filename=name)

@app.post('/chat')
async def chat(req: ChatRequest):
    with tracer.start_as_current_span('session.start'):
        wants_weather=any(w in req.message.lower() for w in ['tiempo','meteorolog','clima','weather','forecast','lluvia','temperatura'])
        if not wants_weather:
            return {'intent':'unknown','answer':'Adjunta un documento en /documents/convert o pregunta por meteorología, por ejemplo: ¿Qué tiempo hará en Terrassa?'}
        location=req.location or infer_location(req.message)
        async with httpx.AsyncClient(timeout=30) as client:
            r=await client.post(f'{WEATHER}/tools/weather_forecast', json={'location':location,'days':req.days}); r.raise_for_status(); data=r.json()
        d=data['forecast']['daily']; c=data['forecast'].get('current',{})
        lines=[f"Meteorología para {data['location']['name']} ({data['location']['country']}).", f"Ahora: {c.get('temperature_2m')} °C, viento {c.get('wind_speed_10m')} km/h."]
        for i,date in enumerate(d['time']):
            lines.append(f"{date}: {d['temperature_2m_min'][i]}-{d['temperature_2m_max'][i]} °C, precipitación {d['precipitation_sum'][i]} mm, viento máx. {d['wind_speed_10m_max'][i]} km/h.")
        answer=agent.complete('\n'.join(lines))
        return {'intent':'weather','tool':'weather_forecast','model_provider':agent.provider,'model_id':agent.model_id,'answer':answer,'raw':data}

@app.post('/documents/convert')
async def convert_document(file: UploadFile=File(...), instruction: str=Form('Convierte este documento a markdown')):
    with tracer.start_as_current_span('session.start'):
        files={'file':(file.filename, await file.read(), file.content_type or 'application/octet-stream')}
        async with httpx.AsyncClient(timeout=60) as client:
            r=await client.post(f'{DOCS}/tools/convert_to_markdown', files=files); r.raise_for_status(); data=r.json()
        download_url=f"{PUBLIC}{data['download_path']}"
        summary=agent.complete(f"Documento convertido a Markdown. Archivo: {data['filename']}. URL: {download_url}")
        return {'intent':'document_conversion','tool':'convert_to_markdown','model_provider':agent.provider,'model_id':agent.model_id,'answer':summary,'download_url':download_url,'markdown_preview':data['markdown_preview']}
