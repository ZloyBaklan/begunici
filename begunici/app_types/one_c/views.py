from datetime import date, datetime
from urllib.parse import urlencode

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError
from django.db.models import Count, Q
from django.db.models.fields.json import KT
from django.db.models.functions import Substr
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from begunici.app_types.animals.feed_plan import MONTH_NAMES
from begunici.app_types.feed_inventory.models import FeedDocument
from begunici.app_types.vet_inventory.models import VetTreatment

from . import catalog
from .imports import confirm, preview
from .models import FAMILIES, ImportBatch, Receipt, SyncState
from .permissions import require_access

REPORTS = (
    ("feed", "Расход кормов", "СП-20, МХ-20а"),
    ("vet", "Ветеринарный отчёт", "МХ-20а"),
    ("meat", "Мясо и субпродукты", "МХ-20а"),
)


def _error(request, exc):
    messages.error(request, " ".join(exc.messages) if isinstance(exc, ValidationError)
                   else "Данные уже изменились. Обновите страницу и повторно проверьте файл.")


def _page(request, tab, **data):
    return render(request, "one_c/" + tab + ".html", dict(tab=tab, today=timezone.localdate(), **data))


def _catalog_redirect(request):
    params = {k: request.POST[k][:100] for k in ("group", "state", "q", "page") if request.POST.get(k)}
    return redirect(reverse("one_c:index") + ("?" + urlencode(params) if params else ""))


@never_cache
@require_access
@require_GET
def index(request):
    state = SyncState.objects.filter(pk=1).first()
    items = catalog.active_items().order_by("name", "code", "uid")
    total = items.count()
    available = catalog.products()
    group = request.GET.get("group", "feed")
    if group not in {*FAMILIES, "all"}:
        group = "all"
    if group == "feed" and "group" not in request.GET and not items.filter(group="Корма").exists():
        group = "vet" if items.filter(group="Ветпрепараты").exists() else "all"
    groups = [(key, label, items.filter(group=label).count()) for key, label in FAMILIES.items()]
    if group != "all":
        items = items.filter(group=FAMILIES[group])
    link_filter = request.GET.get("state", "")
    search = request.GET.get("q", "").strip()[:100].casefold()
    rows = []
    for item in items:
        product = catalog.lookup(item, available)
        condition = "linked" if product else "skip" if item.family == "skip" else "new"
        if link_filter in ("new", "linked", "skip") and condition != link_filter:
            continue
        if search and search not in " ".join([item.name, item.group, item.code, str(item.uid),
                                              product.name if product else ""]).casefold():
            continue
        rows.append((item, product, condition))
    page = Paginator(rows, 25).get_page(request.GET.get("page"))
    query = urlencode({"group": group, "state": link_filter, "q": search})
    return _page(request, "catalog", total=total, sync=state, groups=groups, group=group, q=search,
                 selected=link_filter, page=page, query=query,
                 targets=[(k, FAMILIES[k], list(items.values())) for k, items in available.items()])


@require_access
@require_POST
def save_link(request, uid):
    try:
        catalog.link(request.user, uid, request.POST)
    except ValidationError as exc:
        _error(request, exc)
    else:
        messages.success(request, "Изменения сохранены.")
    return _catalog_redirect(request)


@never_cache
@require_access
@require_GET
def receipts(request):
    sync = SyncState.objects.filter(pk=1).first()
    history = Receipt.objects.select_related("feed", "vet", "batch__user")
    return _page(request, "receipts", sync=sync, has_items=catalog.active_items().exists(),
                 last=ImportBatch.objects.filter(kind="receipts", applied__isnull=False).order_by("-applied").first(),
                 page=Paginator(history, 25).get_page(request.GET.get("page")))


def _destination(kind):
    return "one_c:receipts" if kind == "receipts" else "one_c:index"


@never_cache
@require_access
@require_POST
def upload(request, kind):
    if kind not in ("catalog", "receipts"):
        raise Http404
    since = None
    if kind == "receipts":
        try:
            since = date.fromisoformat(request.POST.get("since", ""))
        except ValueError:
            messages.error(request, "Укажите дату начала импорта.")
            return redirect("one_c:receipts")
    try:
        if len(request.FILES.getlist("xml")) != 1:
            raise ValidationError("Выберите один XML-файл.")
        batch, results = preview(request.user, request.FILES["xml"], kind, since)
    except ValidationError as exc:
        _error(request, exc)
        return redirect(_destination(kind))
    if kind == "receipts":
        priority = ("risk", "ready", "changed", "blocked", "known")
        results.sort(key=lambda row: priority.index(row["status"]))
        for row in results:
            row["date"] = date.fromisoformat(row["day"])
            if row.get("incoming_day"):
                row["incoming_day"] = date.fromisoformat(row["incoming_day"])
    return render(request, "one_c/preview.html", dict(
        tab=kind, batch=batch, counts=batch.summary, entries=results,
        cancel=reverse(_destination(kind)), today=timezone.localdate(),
    ))


@require_access
@require_POST
def apply_batch(request, pk):
    kind = ImportBatch.objects.filter(pk=pk, user=request.user).values_list("kind", flat=True).first()
    if request.POST.get("confirm") != "yes":
        messages.error(request, "Требуется подтверждение загрузки.")
        return redirect(_destination(kind))
    try:
        batch = confirm(request.user, pk, request.POST.getlist("approved"))
    except (ValidationError, IntegrityError) as exc:
        _error(request, exc)
    else:
        if batch.kind == "catalog":
            messages.success(request, "Номенклатура обновлена")
        else:
            messages.success(request, f'Принято документов — {batch.summary["imported"]}.')
    return redirect(_destination(kind))


def _month(request):
    today = timezone.localdate().replace(day=1)
    try:
        value = datetime.strptime(request.GET.get("month", today.strftime("%Y-%m")), "%Y-%m").date()
        if date(1900, 1, 1) <= value <= today:
            return value
    except ValueError:
        pass
    return None


@never_cache
@require_access
@require_GET
def reports(request):
    month = _month(request)
    if month is None:
        messages.error(request, "Выберите прошедший или текущий месяц.")
        return redirect("one_c:reports")
    # The month can change in the dialog without another page request.
    pending = (
        VetTreatment.objects.filter(
            state="pending", snapshot__date__gte="1900-01-01",
            snapshot__date__lte=timezone.localdate().isoformat(),
        )
        .order_by()
        .values(period=Substr(KT("snapshot__date"), 1, 7))
        .annotate(total=Count("pk"))
        .values_list("period", "total")
    )
    return _page(request, "reports", reports=REPORTS, month=month,
                 months=MONTH_NAMES, pending=dict(pending))


@never_cache
@require_access
@require_GET
def download(request, kind):
    from .feed_report import build_feed_report
    from .stock_reports import build_meat_report, build_vet_report

    builder = {"feed": build_feed_report, "vet": build_vet_report, "meat": build_meat_report}.get(kind)
    if not builder:
        raise Http404
    month = _month(request)
    if not month:
        messages.error(request, "Выберите прошедший или текущий месяц.")
        return redirect("one_c:reports")
    try:
        content = builder(month)
    except ValidationError as exc:
        _error(request, exc)
        return redirect("one_c:reports")
    response = HttpResponse(content, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    response["Content-Disposition"] = f'attachment; filename="begunici-{kind}-{month:%Y-%m}.xlsx"'
    return response


@require_access
@require_POST
def legacy_feed(request, key):
    """The existing feed page still links to the retired outbound XML form."""
    if key != "consume":
        raise Http404
    target = reverse("one_c:reports")
    pk = request.POST.get("source_pk", "")
    if pk.isdecimal() and len(pk) <= 18:
        day = FeedDocument.objects.filter(pk=pk, kind="consume").values_list("date", flat=True).first()
        if day:
            target += f"?month={day:%Y-%m}"
    messages.info(request, "Выгрузку XML заменил месячный отчёт по расходу кормов.")
    return redirect(target)
