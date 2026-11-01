import os

import httpx
from fastapi import FastAPI, HTTPException
from mcp.server.fastmcp import FastMCP
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from pydantic import BaseModel, Field

provider=TracerProvider(); trace.set_tracer_provider(provider)
provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=os.getenv('OTEL_EXPORTER_OTLP_ENDPOINT','http://localhost:4318')+'/v1/traces')))
tracer=trace.get_tracer('mcp-weather')
app=FastAPI(title='MCP Weather Tool')
FastAPIInstrumentor.instrument_app(app)

class WeatherRequest(BaseModel):
    location: str = Field(min_length=1, max_length=100)
    days: int = 3


def upstream_error(exc: httpx.HTTPError) -> HTTPException:
    """Fallo de Open-Meteo como 504/502 en vez de un 500 con traza.

    Antes cualquier timeout, error de red o 5xx de la API externa salía de la
    tool como 500 "Internal Server Error"; el agente lo veía igual que un bug
    de la propia tool.
    """
    if isinstance(exc, httpx.TimeoutException):
        return HTTPException(504, 'Weather provider timed out')
    if isinstance(exc, httpx.HTTPStatusError):
        return HTTPException(502, f'Weather provider responded {exc.response.status_code}')
    return HTTPException(502, f'Weather provider unavailable: {type(exc).__name__}')

@app.get('/health')
def health(): return {'ok': True, 'service': 'mcp-weather'}

@app.get('/.well-known/mcp.json')
def manifest():
    return {'name':'mcp-weather','tools':[{'name':'weather_forecast','description':'Forecast by city using Open-Meteo','input_schema':WeatherRequest.model_json_schema()}]}

async def geocode(location: str):
    async with httpx.AsyncClient(timeout=20) as client:
        r=await client.get('https://geocoding-api.open-meteo.com/v1/search', params={'name':location,'count':1,'language':'es','format':'json'})
        r.raise_for_status(); data=r.json()
    if not data.get('results'): raise HTTPException(404, f'Location not found: {location}')
    return data['results'][0]

@app.post('/tools/weather_forecast')
async def weather_forecast(req: WeatherRequest):
    with tracer.start_as_current_span('tool.invoke', attributes={'tool.name':'weather_forecast','mcp.service':'weather'}):
        try:
            return await _forecast(req)
        except httpx.HTTPError as exc:
            raise upstream_error(exc) from exc


async def _forecast(req: WeatherRequest) -> dict:
    loc=await geocode(req.location)
    params={'latitude':loc['latitude'],'longitude':loc['longitude'],'daily':'temperature_2m_max,temperature_2m_min,precipitation_sum,wind_speed_10m_max','current':'temperature_2m,weather_code,wind_speed_10m','timezone':'auto','forecast_days':max(1,min(req.days,7))}
    async with httpx.AsyncClient(timeout=20) as client:
        r=await client.get('https://api.open-meteo.com/v1/forecast', params=params); r.raise_for_status(); forecast=r.json()
    return {'location':{'name':loc.get('name'),'country':loc.get('country'),'latitude':loc['latitude'],'longitude':loc['longitude']},'forecast':forecast,'source':'Open-Meteo'}


mcp = FastMCP("mcp-weather")


@mcp.tool(name="weather_forecast", description="Forecast by city using Open-Meteo")
async def weather_forecast_mcp(location: str, days: int = 3) -> dict:
    return await weather_forecast(WeatherRequest(location=location, days=days))


if __name__ == "__main__":
    mcp.run(transport="stdio")
