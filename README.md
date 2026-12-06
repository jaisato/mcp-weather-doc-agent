# MCP Weather + Document Agent

Proyecto completo con stack Docker/WSL2:

- `mcp-weather`: servicio MCP tool para meteorología usando Open-Meteo.
- `mcp-docs`: servicio MCP tool para convertir documentos `.txt`, `.md`, `.html`, `.pdf`, `.docx` a Markdown.
- `agent-api`: API FastAPI que actúa como agente, decide la tool MCP y devuelve respuesta al usuario.
- OTEL Collector básico para trazas `session.start` y `tool.invoke`.

Open-Meteo es una API pública open-source con repositorio en GitHub y no requiere API key para prototipos.

## Requisitos

- Windows 11 + Docker Desktop con integración WSL2.
- Ubuntu en WSL2.
- Recomendado: clonar en `/home/<usuario>/projects`, no en `/mnt/c`, para evitar I/O lento.

## Arranque local

```bash
cp .env.example .env
docker compose -f docker-compose.wsl2.yml up --build
```

Servicios:

- API agente: `http://localhost:8000`
- MCP Weather: `http://localhost:8001`
- MCP Docs: `http://localhost:8002`
- OTEL Collector metrics: `http://localhost:8889/metrics`

## Uso: meteorología

```bash
curl -X POST http://localhost:8000/chat \
  -H 'content-type: application/json' \
  -d '{"message":"Qué tiempo hará en Terrassa los próximos días", "location":"Terrassa", "days":3}'
```

También puedes invocar la tool directamente:

```bash
curl -X POST http://localhost:8001/tools/weather_forecast \
  -H 'content-type: application/json' \
  -d '{"location":"Barcelona", "days":3}'
```

## Uso: convertir documento a Markdown

```bash
printf '<h1>Demo</h1><p>Documento HTML</p>' > demo.html
curl -X POST http://localhost:8000/documents/convert \
  -F "file=@demo.html" \
  -F "instruction=Convierte a markdown"
```

La respuesta incluye `download_url`, por ejemplo:

```text
http://localhost:8000/downloads/<job>.md
```

## LLM Hugging Face

Por defecto `LLM_PROVIDER=mock` para que funcione rápido en CPU. Para probar Hugging Face local:

```bash
LLM_PROVIDER=hf HF_MODEL_ID=google/flan-t5-small docker compose -f docker-compose.wsl2.yml up --build
```

`LLM_PROVIDER` se pasa también como argumento de build: `transformers` y `torch` solo se instalan en la imagen de `agent-api` con `LLM_PROVIDER=hf` (con `--build`); la imagen por defecto (`mock`) no los incluye. Todos los puertos del compose se publican solo en `127.0.0.1`.

Para producción o GPU, sustituye el modelo por uno más potente o usa un endpoint externo. El agente conserva el contrato de API.

## Tests smoke

Con los servicios levantados:

```bash
python -m venv .venv
source .venv/bin/activate
pip install pytest httpx
pytest -q
```

## Despliegue Docker básico

```bash
docker build -t mcp-weather ./mcp_weather
docker build -t mcp-docs ./mcp_docs
docker build -t mcp-agent-api ./agent_api
```

En VPS barato puedes ejecutar el mismo compose detrás de Nginx/Caddy y definir `PUBLIC_BASE_URL=https://tu-dominio`.

## Seguridad y límites

- La conversión PDF usa extracción de texto, no OCR.
- No ejecutes archivos subidos; solo se leen/parsing.
- Las subidas se limitan a `MAX_UPLOAD_BYTES` (20 MiB por defecto) en `agent-api` y `mcp-docs`; por encima responden 413. Añade autenticación antes de exponerlo públicamente.
- Lo que se extrae también está acotado en `mcp-docs`, porque un DOCX o un PDF pequeños pueden expandirse a cientos de MB: un DOCX cuyas entradas declaran más de `MAX_DOCX_UNCOMPRESSED_BYTES` (100 MiB), un PDF de más de `MAX_PDF_PAGES` páginas (2000) o un texto extraído de más de `MAX_EXTRACTED_CHARS` caracteres (`MAX_UPLOAD_BYTES` por defecto) responden 413 sin dejar ficheros.
- Esos topes no miden lo que cuesta interpretar el documento: un DOCX de 41 KB con cientos de miles de párrafos vacíos o un PDF de pocos KB cuyas páginas comparten un flujo de contenido enorme caben en todos y piden segundos o minutos de CPU y cientos de MB. Con HTML pasa lo mismo: markdownify 0.14 era cuadrático con HTML corriente (4 MB, 46 s; la 1.2 fijada ahora tarda 5 s), BeautifulSoup ocupa unas 50 veces el documento y unas citas anidadas multiplican el Markdown. Por eso `mcp-docs` extrae el texto de PDF y DOCX, y convierte el HTML a Markdown, en un proceso aparte (también el HTML en línea de la tool FastMCP): se mata al pasar de `EXTRACT_TIMEOUT_SECONDS` (20 s por defecto), no puede ocupar más de `EXTRACT_MEMORY_BYTES` de memoria (512 MiB) y no corren más de `EXTRACT_MAX_WORKERS` a la vez (uno por CPU). Agotar el plazo o la memoria es un 413, igual que pasar de un tope; si todos los procesos siguen ocupados durante ese mismo plazo, 503 para reintentar más tarde.
- Open-Meteo free tier es apropiado para prototipos; revisa licencia/condiciones para uso comercial.

## Licencia

[MIT](LICENSE).
