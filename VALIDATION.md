# Validacion

STORAGE_DIR permite elegir la carpeta de resultados (por defecto /app/storage/converted). Las fuentes se eliminan al terminar o fallar la conversion. Las descargas solo sirven resultados UUID.md y rechazan enlaces simbolicos. Pruebas locales: python -m pytest tests/test_documents_local.py -q; las pruebas smoke requieren servicios y acceso meteorologico.
