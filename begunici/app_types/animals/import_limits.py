"""Resource budget shared by the preview and confirmation endpoints."""
from contextvars import ContextVar
from functools import wraps
from time import monotonic
from zipfile import ZipFile

from xml.etree.ElementTree import fromstring, iterparse
from xml.parsers.expat import ParserCreate
from django.db import connection, transaction
from openpyxl.utils.cell import coordinate_to_tuple, range_boundaries
from rest_framework.response import Response

from .operation_errors import PublicInputError, internal_error

FILE_BYTES = 5 * 1024**2
ROWS, COLUMNS, CELLS, SHEETS = 5001, 64, 120000, 8
_deadline = ContextVar("workbook_deadline", default=None)


def check_time():
    if _deadline.get() is not None and monotonic() > _deadline.get():
        raise PublicInputError("Превышено время обработки. Разделите файл на части.")


def dimensions(rows, columns):
    if rows > ROWS or columns > COLUMNS or rows * columns > CELLS:
        raise PublicInputError("Превышены размеры таблицы. Разделите файл на части.")


def _reject_dtd(*_):
    raise PublicInputError("Объявления DTD в XLSX не поддерживаются.")


def _check_xml(archive, file):
    # Check every XML part before openpyxl reads relationships and shared strings.
    parser = ParserCreate()
    parser.StartDoctypeDeclHandler = _reject_dtd
    parser.EntityDeclHandler = _reject_dtd
    with archive.open(file) as stream:
        while chunk := stream.read(65536):
            check_time()
            parser.Parse(chunk, False)
        parser.Parse(b"", True)


def inspect_zip(upload):
    with ZipFile(upload) as archive:
        files = archive.infolist()
        if (len(files) > 160 or sum(f.file_size for f in files) > 25 * 1024**2
                or len({f.filename for f in files}) != len(files)
                or any(f.flag_bits & 1 or f.filename.lower().endswith("vbaproject.bin") for f in files)):
            raise PublicInputError("Недопустимый состав XLSX.")
        for file in files:
            if file.filename.lower().endswith((".xml", ".rels")):
                _check_xml(archive, file)
        sheets = [f for f in files if f.filename.startswith("xl/worksheets/") and f.filename.endswith(".xml")]
        if not 1 <= len(sheets) <= SHEETS:
            raise PublicInputError("Недопустимое число листов.")
        from posixpath import normpath
        relationships = fromstring(archive.read("xl/_rels/workbook.xml.rels"))
        paths = {f.filename for f in sheets}
        for rel in relationships:
            target = rel.get("Target", "")
            if rel.get("Type", "").endswith("/worksheet"):
                path = normpath(target if target.startswith("/") else "xl/" + target).lstrip("/")
                if path not in paths or rel.get("TargetMode") == "External":
                    raise PublicInputError("Нестандартное расположение листа.")
        cells = merged = 0
        for sheet in sheets:
            with archive.open(sheet) as stream:
                for _, el in iterparse(stream):
                    typ = el.tag.rsplit("}", 1)[-1]
                    if typ == "c":
                        cells += 1
                        if cells > CELLS:
                            raise PublicInputError("Слишком много ячеек.")
                        dimensions(*coordinate_to_tuple(el.attrib["r"]))
                    elif typ in ("dimension", "mergeCell"):
                        start_col, start_row, cols, rows = range_boundaries(el.attrib["ref"])
                        if typ == "mergeCell":
                            merged += (cols - start_col + 1) * (rows - start_row + 1)
                            if merged > CELLS:
                                raise PublicInputError("Слишком много объединённых ячеек.")
                        dimensions(rows, cols)
                    elif typ == "row":
                        dimensions(int(el.get("r", "1")), 1)
                        check_time()
                    el.clear()
    upload.seek(0)


def bounded_import(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        try:
            if int(request.META.get("CONTENT_LENGTH") or "0") > FILE_BYTES + 65536:
                return Response({"error": "Размер файла ограничен 5 МБ."}, status=413)
        except ValueError:
            return Response({"error": "Некорректный размер."}, status=400)
        token = _deadline.set(monotonic() + 60)
        try:
            with transaction.atomic(), connection.cursor() as cursor:
                for slot in (1, 2):
                    cursor.execute("SELECT pg_try_advisory_xact_lock(88163, %s)", [slot])
                    if cursor.fetchone()[0]:
                        break
                else:
                    return Response({"error": "Импорт занят. Повторите позднее."}, status=429)
                cursor.execute("SET LOCAL lock_timeout = '10s'")
                cursor.execute("SET LOCAL statement_timeout = '60s'")
                response = view(request, *args, **kwargs)
                check_time()
                return response
        except PublicInputError as exc:
            return Response({"error": str(exc)}, status=400)
        except ValueError as exc:
            return Response(internal_error(exc, __name__), status=500)
        finally:
            _deadline.reset(token)
    return wrapped
