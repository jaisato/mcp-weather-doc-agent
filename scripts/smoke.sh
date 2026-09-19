#!/usr/bin/env bash
set -euo pipefail
curl -fsS http://localhost:8000/health
curl -fsS -X POST http://localhost:8000/chat -H 'content-type: application/json' -d '{"message":"tiempo en Madrid","location":"Madrid","days":1}'
echo '<h1>Hola</h1><p>MCP docs</p>' > /tmp/demo.html
curl -fsS -X POST http://localhost:8000/documents/convert -F file=@/tmp/demo.html
