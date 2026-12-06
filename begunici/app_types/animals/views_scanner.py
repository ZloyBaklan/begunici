import json
from dataclasses import asdict
from urllib.parse import urlencode

from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import HttpResponse, HttpResponseForbidden, JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_POST
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

from .models import ProgrammerOperation
from .programmer_archive import (
    FdxRangeError,
    ProgrammerCode,
    fdx_memory_code,
    fdx_memory_for_code,
    is_memory_word,
    programmer_code,
    valid_snapshot,
)
from .scanner_service import (
    RfidConversionError,
    ScannerError,
    build_scanner_rows,
    find_animals_by_farm_tag,
    find_animals_by_programmer_code,
    read_scanner_history,
)
from .utils_permissions import can_access_admin_panel


SCANNER_SESSION_KEY = "scanner_last_rows"


def _scanner_access_denied_response(request):
    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        return JsonResponse({"error": "Нет прав доступа к сканеру"}, status=403)
    return HttpResponseForbidden("У вас нет прав доступа к сканеру")


@login_required
@ensure_csrf_cookie
def scanner_page(request, programmer=False):
    if not can_access_admin_panel(request.user):
        return _scanner_access_denied_response(request)

    return render(request, "scanner.html", {"programmer": programmer})


def _json_object(request):
    try:
        data = json.loads(request.body)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _programmer_tag_lookup(tag):
    animals = find_animals_by_farm_tag(tag)
    number = ProgrammerCode("")
    warning = ""
    if not animals:
        warning = "Животное с такой фермерской биркой не найдено."
    elif len(animals) > 1:
        warning = "По бирке найдено несколько карточек. Сверьте номер животного."
    elif animals[0]["is_archived"]:
        warning = "Животное с этой биркой в архиве."
    elif not animals[0]["rshn_tag"].strip():
        warning = "Животное найдено. РСХН в карточке не указан."
    else:
        try:
            number = programmer_code(animals[0]["rshn_tag"])
        except FdxRangeError as exc:
            number = ProgrammerCode("", exc.rshn_tag)
            warning = str(exc)
        except RfidConversionError:
            warning = "Животное найдено. Проверьте РСХН в его карточке."
    return JsonResponse({**asdict(number), "animals": animals, "warning": warning})


@login_required
@require_POST
def programmer_convert_api(request):
    if not can_access_admin_panel(request.user):
        return JsonResponse({"error": "Нет прав доступа к программатору"}, status=403)
    data = _json_object(request)
    code = data.get("code")
    lookup = data.get("lookup")
    if lookup == "tag":
        if not isinstance(code, str) or not code.strip() or len(code) > 100:
            return JsonResponse({"error": "Введите номер фермерской бирки."}, status=400)
        return _programmer_tag_lookup(code.strip())
    if not isinstance(code, str) or not code.strip() or len(code) > 32:
        return JsonResponse({"error": "Введите РСХН или 15-значный код чипа."}, status=400)

    try:
        number = programmer_code(code)
    except FdxRangeError as exc:
        if lookup == "account" and exc.rshn_tag:
            animals = find_animals_by_programmer_code("", exc.rshn_tag)
            return JsonResponse({
                **asdict(ProgrammerCode("", exc.rshn_tag)),
                "animals": animals,
                "warning": str(exc),
            })
        return JsonResponse({"error": str(exc)}, status=400)
    except RfidConversionError as exc:
        return JsonResponse({"error": str(exc)}, status=400)

    if lookup == "account":
        animals = find_animals_by_programmer_code(number.digital_id, number.rshn_tag)
        return JsonResponse({**asdict(number), "animals": animals})
    return JsonResponse(asdict(number))


@login_required
@require_POST
def programmer_prepare_api(request):
    if not can_access_admin_panel(request.user):
        return JsonResponse({"error": "Нет прав доступа к программатору"}, status=403)
    data = _json_object(request)
    action = data.get("action")
    words = data.get("words")
    uid = data.get("uid")
    if action not in ProgrammerOperation.Action.values or not is_memory_word(uid) or not valid_snapshot(words):
        return JsonResponse({"error": "Некорректные данные памяти метки."}, status=400)

    before = fdx_memory_code(words)
    if before.digital_id != data.get("current_code"):
        return JsonResponse({"error": "Код в памяти не совпал с выбранной меткой. Считайте её заново."}, status=409)

    after = ProgrammerCode("")
    replacement = [0, 0, 0, 0]
    if action == ProgrammerOperation.Action.WRITE:
        code = data.get("code")
        if not isinstance(code, str) or not code.strip() or len(code) > 32:
            return JsonResponse({"error": "Введите РСХН или 15-значный код чипа."}, status=400)
        try:
            after = programmer_code(code)
        except RfidConversionError as exc:
            return JsonResponse({"error": str(exc)}, status=400)
        replacement = fdx_memory_for_code(after.digital_id, words)

    if replacement == words:
        return JsonResponse({"error": "В памяти метки уже нужные данные."}, status=409)

    record = ProgrammerOperation.objects.create(
        action=action,
        operator=request.user.get_username(),
        chip_uid=uid,
        code_before=before.digital_id,
        rshn_before=before.rshn_tag,
        code_after=after.digital_id,
        rshn_after=after.rshn_tag,
        words_before=words,
    )
    return JsonResponse(
        {
            "words": replacement,
            "finish_url": reverse("programmer_finish_api", args=[record.pk]),
            **asdict(after),
        },
        status=201,
    )


@login_required
@require_POST
def programmer_finish_api(request, operation_id):
    if not can_access_admin_panel(request.user):
        return JsonResponse({"error": "Нет прав доступа к программатору"}, status=403)
    outcome = _json_object(request).get("outcome")
    if outcome not in (
        ProgrammerOperation.Outcome.COMPLETED,
        ProgrammerOperation.Outcome.UNCHANGED,
        ProgrammerOperation.Outcome.UNCERTAIN,
    ):
        return JsonResponse({"error": "Некорректный результат операции."}, status=400)

    records = ProgrammerOperation.objects.filter(pk=operation_id, operator=request.user.get_username())
    updated = records.filter(outcome=ProgrammerOperation.Outcome.PENDING).update(
        outcome=outcome, finished_at=timezone.now()
    )
    if updated or records.filter(outcome=outcome).exists():
        return HttpResponse(status=204)
    return JsonResponse({"error": "Запись архива отсутствует или уже закрыта с другим результатом."}, status=409)


@login_required
@require_GET
def programmer_archive_page(request):
    if not can_access_admin_panel(request.user):
        return _scanner_access_denied_response(request)

    filters = {name: request.GET.get(name, "").strip()[:32] for name in ("date", "code", "rshn")}
    records = ProgrammerOperation.objects.all()
    if filters["date"]:
        try:
            day = parse_date(filters["date"])
        except ValueError:
            day = None
        records = records.filter(created_at__date=day) if day else records.none()
    if filters["code"]:
        records = records.filter(Q(code_before__contains=filters["code"]) | Q(code_after__contains=filters["code"]))
    if filters["rshn"]:
        records = records.filter(Q(rshn_before__icontains=filters["rshn"]) | Q(rshn_after__icontains=filters["rshn"]))

    return render(request, "scanner.html", {
        "programmer": True,
        "programmer_archive": True,
        "history_page": Paginator(records, 25).get_page(request.GET.get("page")),
        "archive_filters": filters,
        "archive_query": urlencode({name: value for name, value in filters.items() if value}),
    })


@login_required
@require_POST
def scanner_read_api(request):
    if not can_access_admin_panel(request.user):
        return JsonResponse({"error": "Нет прав доступа к сканеру"}, status=403)

    try:
        records, scanner_warnings = read_scanner_history()
    except ScannerError as exc:
        return JsonResponse({"error": str(exc)}, status=400)

    rows, conversion_warnings = build_scanner_rows(records)
    request.session[SCANNER_SESSION_KEY] = rows
    request.session.modified = True

    return JsonResponse(
        {
            "count": len(rows),
            "results": rows,
            "warnings": scanner_warnings + conversion_warnings,
        }
    )


def _tag_display_for_export(row):
    animals = row.get("animals") or []
    if not animals:
        return ""
    return ", ".join(str(animal.get("display_name") or "") for animal in animals)


@login_required
@require_GET
def scanner_export_excel(request):
    if not can_access_admin_panel(request.user):
        return _scanner_access_denied_response(request)

    rows = request.session.get(SCANNER_SESSION_KEY, [])

    wb = Workbook()
    ws = wb.active
    ws.title = "Сканер"

    headers = ["Чип", "Бирка"]
    ws.append(headers)

    header_fill = PatternFill("solid", fgColor="4472C4")
    header_font = Font(color="FFFFFF", bold=True)
    for cell in ws[1]:
        cell.fill = header_fill
        cell.font = header_font

    for row in rows:
        ws.append([row.get("chip") or "", _tag_display_for_export(row)])

    for column_index, width in enumerate((22, 28), start=1):
        ws.column_dimensions[get_column_letter(column_index)].width = width

    filename = f"scanner_{timezone.localtime(timezone.now()).strftime('%Y-%m-%d_%H-%M-%S')}.xlsx"
    response = HttpResponse(
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    wb.save(response)
    return response
