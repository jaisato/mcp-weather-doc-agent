FROM python:3.11-slim
ARG UID=1000
ARG GID=1000
RUN groupadd -g ${GID} app && useradd -m -u ${UID} -g ${GID} app
WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY app /app/app
RUN mkdir -p /app/storage && chown -R app:app /app
USER app
# Proveedor opcional: solo con LLM_PROVIDER=hf (docker compose lo pasa como build arg).
# Antes se instalaba siempre (y con `|| true`), metiendo en la imagen por defecto
# una version de transformers con vulnerabilidades conocidas que el modo mock no usa.
ARG LLM_PROVIDER=mock
RUN if [ "$LLM_PROVIDER" = "hf" ]; then \
      pip install --no-cache-dir torch --index-url https://download.pytorch.org/whl/cpu \
      && pip install --no-cache-dir transformers==4.43.3; \
    fi
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
