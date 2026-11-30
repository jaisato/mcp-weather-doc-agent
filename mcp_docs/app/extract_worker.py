"""Extrae el texto de un PDF o un DOCX, o convierte un HTML a Markdown, y lo escribe en la salida estándar.

No lo importa nadie: ``main.py`` lo ejecuta en un proceso aparte (``python -P extract_worker.py ...``) y lo mata
si agota su plazo, porque pypdf, python-docx y markdownify no acotan ni su CPU ni su memoria y un documento de
pocos KB puede pedir minutos y GB (las medidas están en ``main.py``). Aquí dentro el proceso se pone además un
tope de memoria y otro de CPU.

Uso: ``extract_worker.py pdf|docx|html RUTA MEMORIA_BYTES CPU_SEGUNDOS MAX_CARACTERES MAX_PAGINAS MAX_DOCX_BYTES``.
Código de salida 0 y el texto en stdout (UTF-8 válido, sin surrogates); 3 y el motivo en stdout si el documento pasa de algún tope,
incluido el de memoria; cualquier otro si no se pudo interpretar.
"""
import os
import re
import resource
import sys
import zipfile

REJECTED = 3  # el mismo valor que _EXTRACT_REJECTED en main.py


class Rejected(Exception):
    """El documento pasa de alguno de los topes."""


SEPARATOR = "\n\n"  # entre párrafos y entre páginas


def bounded(texts, max_chars):
    """Los textos tal cual, hasta que unidos con ``SEPARATOR`` pasarían de ``max_chars``."""
    total = 0
    for index, text in enumerate(texts):
        # El separador que precede a cada texto menos al primero también se guarda: sin contarlo, diez
        # párrafos de un carácter pasaban un tope de 10 y salían 28.
        total += len(text) + (len(SEPARATOR) if index else 0)
        if total > max_chars:
            raise Rejected(f"Extracted text exceeds {max_chars} characters")
        yield text


_SURROGATE = re.compile("[\ud800-\udfff]")


def valid_unicode(text):
    """``text`` sin surrogates: los pares partidos se unen y cada uno suelto pasa a ser U+FFFD.

    pypdf decodifica las CMap ToUnicode con ``surrogatepass``: un PDF de unos cientos de bytes que asigna a un
    glifo ``<D800>`` devolvía un surrogate suelto, que viajaba hasta ``main.py`` y no se podía escribir en UTF-8
    (la tool respondía 500 y dejaba el .md a medias). Un par partido en dos glifos (``<D83D>``, ``<DE00>``) es
    un carácter válido y se conserva.
    """
    if not _SURROGATE.search(text):
        return text
    return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def pdf_texts(path, max_pages):
    from pypdf import PdfReader

    reader = PdfReader(path)
    # pypdf acota cada stream a 75 MB, pero no cuántos hay ni cuántas páginas.
    if len(reader.pages) > max_pages:
        raise Rejected(f"PDF has more than {max_pages} pages")
    return ((page.extract_text() or "") for page in reader.pages)


def docx_texts(path, max_bytes):
    # Un DOCX es un ZIP y python-docx descomprime todas sus partes en memoria. zipfile no entrega nunca más
    # bytes de los que declara cada entrada, así que basta con sumar lo declarado antes de abrirlo.
    with zipfile.ZipFile(path) as archive:
        declared = sum(info.file_size for info in archive.infolist())
    if declared > max_bytes:
        raise Rejected(f"DOCX expands to more than {max_bytes} bytes")
    from docx import Document

    paragraphs = (paragraph.text.strip() for paragraph in Document(path).paragraphs)
    return (text for text in paragraphs if text)


def html_texts(path):
    """El HTML convertido a Markdown con markdownify, como un único texto (lo acota ``bounded``)."""
    from markdownify import markdownify

    with open(path, encoding="utf-8", errors="ignore") as source:
        return [markdownify(source.read())]


def peak_address_space():
    """Bytes de espacio de direcciones que ha llegado a ocupar este proceso: lo que acota ``RLIMIT_AS``."""
    try:
        with open("/proc/self/status") as status:
            for line in status:
                if line.startswith("VmPeak:"):
                    return int(line.split()[1]) * 1024
    except OSError:
        pass
    return 0


def ran_out_of_memory(exc, memory):
    """Si el fallo ``exc`` es por haber llegado al tope de memoria.

    No siempre llega como MemoryError: pypdf lo puede envolver en otra excepción, y cuando la memoria se acaba
    dentro de una librería en C (lxml leyendo el XML) sale como «XMLSyntaxError: unknown error». En ese caso lo
    que delata la causa es cuánto había llegado a ocupar el proceso: una reserva grande falla antes de rozar el
    tope, así que basta con que pasara de la mitad.
    """
    while exc is not None:
        if isinstance(exc, MemoryError):
            return True
        exc = exc.__cause__ or exc.__context__
    return peak_address_space() >= memory // 2


def main(kind, path, memory, cpu_seconds, max_chars, max_pages, max_docx_bytes):
    memory = int(memory)
    resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
    # El plazo lo vigila quien lanza este proceso; si muere antes de matarlo, el tope de CPU lo acaba igual.
    resource.setrlimit(resource.RLIMIT_CPU, (int(cpu_seconds), int(cpu_seconds)))
    try:
        if kind == "pdf":
            texts = pdf_texts(path, int(max_pages))
        elif kind == "docx":
            texts = docx_texts(path, int(max_docx_bytes))
        else:
            texts = html_texts(path)
        data = valid_unicode(SEPARATOR.join(bounded(texts, int(max_chars)))).encode("utf-8")
    except Rejected as exc:
        sys.stdout.buffer.write(str(exc).encode())
        return REJECTED
    except Exception as exc:
        if not ran_out_of_memory(exc, memory):
            raise
        # Sin memoria no se puede ni formatear un mensaje: bytes ya construidos y salida inmediata.
        os.write(1, b"Document needs more memory than allowed to be converted")
        os._exit(REJECTED)
    sys.stdout.buffer.write(data)
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
