import asyncio

import pytest

BOUNDARY = b"limite-de-prueba"


@pytest.fixture
def raw_post():
    """POST de ``chunks`` llamando a la app ASGI directamente.

    TestClient lee el cuerpo entero antes de entregarlo, así que no sirve para ver cuánto lee la app. Aquí se
    cuenta: devuelve ``(status, cuerpo de la respuesta, bytes del cuerpo que la app llegó a leer)``. Con
    ``declared`` se envía ``Content-Length``; sin él, el cuerpo va por trozos (chunked).
    """

    def post(app, path, chunks, *, content_type=b"application/json", declared=False):
        parts = list(chunks)
        total = sum(len(part) for part in parts)
        read = 0
        sent = []

        async def receive():
            nonlocal read
            if not parts:
                return {"type": "http.disconnect"}
            body = parts.pop(0)
            read += len(body)
            return {"type": "http.request", "body": body, "more_body": bool(parts)}

        async def send(message):
            sent.append(message)

        framing = (b"content-length", str(total).encode()) if declared else (b"transfer-encoding", b"chunked")
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
            "scheme": "http", "path": path, "raw_path": path.encode(), "root_path": "", "query_string": b"",
            "headers": [(b"content-type", content_type), framing],
            "client": ("127.0.0.1", 50000), "server": ("testserver", 80), "state": {},
        }
        asyncio.run(app(scope, receive, send))
        status = next(m["status"] for m in sent if m["type"] == "http.response.start")
        body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
        return status, body, read

    return post


@pytest.fixture
def raw_upload(raw_post):
    """Sube un fichero ``big.txt`` de ``size`` bytes en un multipart, con ``raw_post``."""

    def upload(app, path, *, size, declared=False, chunk=64 * 1024):
        head = (
            b"--" + BOUNDARY + b'\r\nContent-Disposition: form-data; name="file"; filename="big.txt"\r\n'
            b"Content-Type: text/plain\r\n\r\n"
        )
        tail = b"\r\n--" + BOUNDARY + b"--\r\n"
        parts = [head, *(b"x" * min(chunk, size - start) for start in range(0, size, chunk)), tail]
        content_type = b"multipart/form-data; boundary=" + BOUNDARY
        return raw_post(app, path, parts, content_type=content_type, declared=declared)

    return upload
