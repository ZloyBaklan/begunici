import uuid
from datetime import timedelta
from functools import wraps
from urllib.parse import urlencode
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.http import JsonResponse, FileResponse, Http404, HttpResponseBadRequest
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.views.decorators.http import require_GET, require_http_methods
from django.utils import timezone
from io import BytesIO

from . import barn_forecast, barn_week, barns, map_closing, views
from .models import FeedProduct, BarnFeedDocument, BarnFeedPeriod
from begunici.app_types.inventory.permissions import can_manage_inventory, can_view_inventory, require_inventory


def access(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        barns.require_supply(request.user, write=request.method not in {"GET", "HEAD", "OPTIONS"})
        try:
            return view(request, *args, **kwargs)
        except ValidationError as exc:
            return HttpResponseBadRequest("; ".join(exc.messages))
    return wrapped


def page(request, template, **context):
    return render(request, "feed_inventory/barns/" + template + ".html", {
        "section": "feeds", "can_finance": can_manage_inventory(request.user),
        "can_supply": barns.can_supply(request.user), "barn_history_available": True, **context})


def _barn_tab_url(barn, month=None):
    params = {"month": month.strftime("%Y-%m")} if month else {}
    params["barn"] = barn
    return f"{reverse('feed_inventory:analytics')}?{urlencode(params)}#feed-actual"


@require_GET
@access
def overview(request):
    return _render_analytics(request, default_barn=1)


@require_GET
@access
def map_data(request):
    return JsonResponse(barn_week.map_summary(request.GET.get("week"), capture_plan=barns.can_supply(request.user)))


@require_http_methods(["GET", "POST"])
@access
def detail(request, barn):
    barn = barns.barn_number(barn)
    if request.method == "POST":
        return _render_history(request, barn)
    return redirect(_barn_tab_url(barn))


@require_http_methods(["GET", "POST"])
@access
def history(request):
    value = request.GET.get("barn")
    return _render_history(request, barns.barn_number(value) if value else None)


def _render_history(request, selected):
    if request.method == "POST":
        try:
            document = barns.reverse(request.user, request.POST.get("document"), request.POST.get("reason"))
            messages.success(request, "Сторно выполнено. История сохранена.")
            url = reverse("feed_inventory:barn-history")
            query = f"?{urlencode({'barn': selected})}" if selected else ""
            return redirect(f"{url}{query}#barn-doc-{document.pk}")
        except ValidationError as exc:
            views.error(request, exc)

    documents = BarnFeedDocument.objects.select_related("created_by", "reversal")
    if selected:
        documents = documents.filter(barn=selected)
    entries = Paginator(documents, 30).get_page(request.GET.get("page"))
    return page(request, "history", movement_tab="history", documents=entries,
                selected_barn=selected, barn_numbers=range(1, 5))


@require_http_methods(["GET", "POST"])
@access
def move(request, barn, kind):
    barn = barns.barn_number(barn)
    if kind not in {"delivery", "return", "writeoff"}:
        raise Http404
    if kind == "writeoff":
        require_inventory(request.user, write=request.method == "POST")
    month = barns.month_date(request.GET["month"]) if request.GET.get("month") else None
    barn_url = _barn_tab_url(barn, month)
    products = list(FeedProduct.objects.all())
    if request.method == "POST":
        try:
            if request.POST.get("verified") != "yes":
                raise ValidationError("Подтвердите проверку количеств.")
            doc = barns.move(request.user, barn, kind, request.POST.get("date"), views.posted_lines(request, products),
                request.POST.get("note"), request.POST.get("token"), request.FILES.get("file"))
            messages.success(request, f"Операция № {doc.pk} проведена. Остатки обновлены.")
            return redirect(barn_url)
        except ValidationError as exc:
            views.error(request, exc)
    return page(request, "move", barn=barn, kind=kind, form=request.POST, barn_url=barn_url,
        rows=views.editor_rows(request, products, show_available=kind == "delivery"), token=request.POST.get("token") or uuid.uuid4())


@require_http_methods(["GET", "POST"])
@access
def close(request, barn):
    require_inventory(request.user, write=request.method == "POST")
    barn = barns.barn_number(barn)
    previous = timezone.localdate().replace(day=1) - timedelta(days=1)
    month = barns.month_date(request.POST.get("month") or request.GET.get("month") or previous.isoformat())
    if request.method == "POST":
        try:
            _confirm_close(request, barn, month)
            return redirect(_barn_tab_url(barn, month))
        except ValidationError as exc:
            views.error(request, exc)
    return page(request, "close", barn=barn, month=month.strftime("%Y-%m"),
                reconciliation=reconciliation_context(barn, month, request.POST))


def _confirm_close(request, barn, month):
    if request.POST.get("verified") != "yes":
        raise ValidationError("Подтвердите проверку фактических остатков.")
    values = {str(p.pk): {"amount": request.POST.get(f"closing_{p.pk}"), "packages": request.POST.get(f"packs_{p.pk}", "")}
              for p in FeedProduct.objects.all() if f"closing_{p.pk}" in request.POST}
    barns.close_month(request.user, barn, month, values, request.POST.get("note"), request.POST.get("token"))
    messages.success(request, "Фактический расход за месяц подтверждён.")


def reconciliation_context(barn, month, form):
    end = barns.month_end(month)
    today = timezone.localdate()
    ended = end < today
    last_completed_month = (today.replace(day=1) - timedelta(days=1)).replace(day=1)
    rows = barns.closing_rows(barn, month, end)
    period = BarnFeedPeriod.objects.filter(barn=barn, month=month).select_related("closing").first()
    estimate = None
    closed = {}
    if period and period.closing_id:
        closed = map_closing.reconciliation_details(barn, month, end)
    elif ended:
        estimate = barn_forecast.consumption_estimate(barn, month, end, rows, period.plan if period else None)
    for row in rows:
        row["closing_value"] = form.get(f"closing_{row['product'].pk}", "")
        row["packs_value"] = form.get(f"packs_{row['product'].pk}", "0")
    return {"barn": barn, "month": month.strftime("%Y-%m"), "rows": rows, "period": period, "estimate": estimate,
            "closed_rows": closed.get("rows", []), "comparison": closed.get("comparison"),
            "form": form, "token": form.get("token") or uuid.uuid4(), "ended": ended,
            "action_month": min(month, last_completed_month).strftime("%Y-%m")}


@require_http_methods(["GET", "POST"])
@access
def analytics(request):
    return _render_analytics(request)


def _render_analytics(request, *, default_barn=None):
    is_post = request.method == "POST"
    params = request.POST if is_post else request.GET
    month = barns.month_date(params.get("month"))
    selected = default_barn
    reconciliation_error = None
    if params.get("barn") or is_post:
        selected = barns.barn_number(params.get("barn"))
    if is_post:
        require_inventory(request.user)
        try:
            _confirm_close(request, selected, month)
            return redirect(_barn_tab_url(selected, month))
        except ValidationError as exc:
            reconciliation_error = " ".join(exc.messages)
    if barns.can_supply(request.user):
        for i in range(1, 5):
            barns.ensure_period(i)
    return page(request, "analytics", comparison=barns.comparison(month), active_barn=selected,
                tabs_url=reverse("feed_inventory:analytics") if default_barn else "",
                barn_tabs=range(1, 5), stock_summary=barns.summary(selected) if selected else None,
                reconciliation_error=reconciliation_error,
                reconciliation=reconciliation_context(selected, month, request.POST)
                if selected and can_view_inventory(request.user) else None,
                can_edit=can_manage_inventory(request.user))


@require_GET
@access
def attachment(request, pk):
    doc = get_object_or_404(BarnFeedDocument, pk=pk)
    if not doc.filename:
        raise Http404
    import hashlib
    if hashlib.sha256(bytes(doc.content)).hexdigest() != doc.sha256:
        raise ValidationError("Контрольная сумма не совпадает.")
    return FileResponse(BytesIO(bytes(doc.content)), as_attachment=True, filename=doc.filename, content_type=doc.content_type)
