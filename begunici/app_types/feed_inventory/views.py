import uuid
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.db.models import Sum
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_GET
from io import BytesIO

from begunici.app_types.inventory.permissions import access_required, can_manage_inventory
from begunici.app_types.inventory.version_files import checked_content
from . import services
from .models import FeedDocument, FeedMovement, FeedOrder, FeedProduct, FeedVersion
from .plan import build_plan, feed_plan_response


def page(request, template, *, movement_tab=None, **context):
    return render(request, f"feed_inventory/{template}.html", {
        "section": "feeds", "can_finance": can_manage_inventory(request.user),
        "movement_tab": movement_tab if movement_tab in {"receipt", "writeoff"} else None, **context,
    })


def error(request, exc):
    request._stock_audit_error = "; ".join(exc.messages) if isinstance(exc, ValidationError) else "Запись уже изменилась. Обновите страницу и проверьте данные."
    messages.error(request, request._stock_audit_error)


def posted_lines(request, products):
    return [{"product": p.pk, "amount": request.POST.get(f"amount_{p.pk}", ""),
             "unit_amount": request.POST.get(f"unit_amount_{p.pk}", ""),
             "packages": request.POST.get(f"packages_{p.pk}", "")} for p in products]


def editor_rows(request, products, initial=None, show_available=False):
    initial = {int(row["product"]): row for row in initial or []}
    stock = services.balances() if show_available else {}
    rows = []
    for product in products:
        row = initial.get(product.pk, {})
        available, available_packages = stock.get(product.pk, (Decimal(0), Decimal(0)))
        rows.append({"product": product,
                     "unit_amount": request.POST.get(f"unit_amount_{product.pk}", row.get("unit_amount", "") if row else product.package_weight or ""),
                     "available": available, "available_packages": available_packages,
                     "deficit": available < 0 or available_packages < 0,
                     "amount": request.POST.get(f"amount_{product.pk}", row.get("amount", "")),
                     "packages": request.POST.get(f"packages_{product.pk}", row.get("packages", ""))})
    return rows


@require_GET
@access_required()
def home(request):
    plan = build_plan()
    today = timezone.localdate()
    stock = services.stock_rows(plan)
    written_off = {row["product_id"]: -row["amount"] for row in
                   FeedMovement.objects.filter(document__kind="writeoff", document__state="posted", document__date=today)
                   .values("product_id").annotate(amount=Sum("amount"))}
    from .packaging import group_map
    mapping = group_map()
    def grouped(values):
        result = {}
        for pk, value in values.items():
            result[mapping[pk]] = result.get(mapping[pk], Decimal(0)) + value
        return result
    written_off = grouped(written_off)
    issued = grouped({row["product_id"]: -row["amount"] for row in FeedMovement.objects.filter(
        document__kind__in=["transfer", "barn_return"], document__state="posted", document__date=today).values("product_id").annotate(amount=Sum("amount"))})
    for row in stock:
        row["issued"] = issued.get(row["id"], Decimal(0))
        row["written_off"] = written_off.get(row["id"], Decimal(0))
    deficits = [row for row in editor_rows(request, FeedProduct.objects.all(), show_available=True) if row["deficit"]]
    return page(request, "home", stock=stock, plan=plan, deficits=deficits,
                documents=FeedDocument.objects.select_related("created_by", "order")[:30])


@require_http_methods(["GET", "POST"])
@access_required()
def orders(request):
    products = list(FeedProduct.objects.all())
    if request.method == "POST":
        try:
            order = services.create_order(request.user, request.POST.get("supplier"), request.POST.get("note"),
                                          posted_lines(request, products), request.POST.get("token"))
            return redirect("feed_inventory:order", pk=order.pk)
        except (ValidationError, IntegrityError) as exc:
            error(request, exc)
    entries = [{"order": order, "progress": services.order_progress(order)} for order in FeedOrder.objects.order_by("-pk")]
    return page(request, "orders", movement_tab="receipt", orders=entries, rows=editor_rows(request, products),
                form=request.POST, token=request.POST.get("token") or uuid.uuid4())


@require_GET
@access_required()
def order_detail(request, pk):
    order = get_object_or_404(FeedOrder, pk=pk)
    return page(request, "order", movement_tab="receipt", order=order,
                progress=services.order_progress(order), documents=order.feeddocument_set.all())


@require_http_methods(["GET", "POST"])
@access_required(write=True)
def document_new(request, kind, order_id=None):
    if kind not in {"receipt", "consume", "writeoff"}:
        raise Http404
    order = get_object_or_404(FeedOrder, pk=order_id) if kind == "receipt" else None
    plan = build_plan()
    products = list(FeedProduct.objects.filter(pk__in=[r["product"] for r in order.lines]) if order else FeedProduct.objects.all())
    initial = ([{"product": r["product"], "amount": str(r["missing"]), "packages": str(r["missing_packages"])}
                for r in services.order_progress(order)["rows"]] if order else
               [{"product": p["id"], "amount": p["daily"], "packages": "0"} for p in plan["products"]])
    if kind == "writeoff":
        initial = []
    if request.method == "POST":
        try:
            document = services.create_document(request.user, kind, request.POST.get("date"), request.POST.get("number"),
                posted_lines(request, products), request.POST.get("note"), request.POST.get("token"),
                order_id=order_id, upload=request.FILES.get("file"), reason=request.POST.get("reason"))
            return redirect("feed_inventory:document", pk=document.pk)
        except (ValidationError, IntegrityError) as exc:
            error(request, exc)
    return page(request, "document_form", movement_tab=kind, kind=kind, order=order, plan=plan, form=request.POST,
                reasons=services.WRITEOFF_REASONS, show_available=kind == "writeoff",
                date=request.POST.get("date", timezone.localdate().isoformat()),
                token=request.POST.get("token") or uuid.uuid4(), rows=editor_rows(request, products, initial, kind == "writeoff"))


@require_http_methods(["GET", "POST"])
@access_required()
def document_detail(request, pk):
    document = get_object_or_404(FeedDocument.objects.select_related("order", "created_by", "posted_by", "reversal_of"), pk=pk)
    version = document.versions.first()
    products = list(FeedProduct.objects.filter(pk__in=[r["product"] for r in document.order.lines]) if document.order_id else FeedProduct.objects.all())
    if request.method == "POST":
        try:
            action = request.POST.get("action")
            if action == "confirm":
                if request.POST.get("verified") != "yes":
                    raise ValidationError("Подтвердите проверку номенклатуры и количеств.")
                services.confirm_document(request.user, pk, request.POST.get("revision"))
            elif action == "edit":
                services.edit_draft(request.user, pk, request.POST.get("revision"), posted_lines(request, products),
                    request.POST.get("note"), request.FILES.get("file"), request.POST.get("replace") == "yes", request.POST.get("reason"))
            elif action == "cancel":
                services.cancel_draft(request.user, pk, request.POST.get("revision"))
            elif action == "reverse":
                reversal = services.reverse_document(request.user, pk, request.POST.get("reason"))
                return redirect("feed_inventory:document", pk=reversal.pk)
            else:
                raise ValidationError("Неизвестное действие.")
            return redirect("feed_inventory:document", pk=pk)
        except (ValidationError, IntegrityError) as exc:
            error(request, exc)
    return page(request, "document", movement_tab=(document.reversal_of or document).kind,
                document=document, version=version,
                reasons=services.WRITEOFF_REASONS, show_available=document.kind == "writeoff",
                versions=document.versions.select_related("created_by"),
                form=request.POST, editing=request.POST.get("action") == "edit",
                rows=editor_rows(request, products, version.payload["lines"], document.kind == "writeoff"))


@require_GET
@access_required()
def writeoffs(request):
    from django.core.paginator import Paginator
    documents = FeedDocument.objects.filter(kind="writeoff").select_related("created_by")
    entries = Paginator(documents, 30).get_page(request.GET.get("page"))
    return page(request, "writeoffs", movement_tab="writeoff", documents=entries)


@require_GET
@access_required()
def writeoff_print(request, pk):
    version = get_object_or_404(FeedVersion.objects.select_related("document", "created_by"), pk=pk, document__kind="writeoff")
    return render(request, "feed_inventory/writeoff_print.html", {"version": version, "document": version.document})


@require_GET
@access_required()
def version_download(request, pk):
    version = get_object_or_404(FeedVersion, pk=pk)
    if not version.filename:
        raise Http404
    try:
        content = checked_content(version)
    except ValidationError:
        return HttpResponse("Контрольная сумма документа не совпадает. Файл не выдан.", status=409)
    response = FileResponse(BytesIO(content), as_attachment=True, filename=version.filename,
                            content_type=version.content_type)
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response


@require_http_methods(["GET", "POST"])
@access_required()
def products(request, catalog_mode=True):
    if request.method == "POST":
        try:
            services.create_product(request.user, request.POST.get("name"), request.POST.get("category"),
                                    request.POST.get("unit"), request.POST.get("package"), package_weight=request.POST.get("package_weight", ""), plan_product=request.POST.get("plan_product", ""))
            request._inventory_logged = True
            messages.success(request, "Номенклатура добавлена. Нормы можно задать в кормовом плане на главной.")
            return redirect("inventory_catalog:feed-products" if catalog_mode else "feed_inventory:products")
        except (ValidationError, IntegrityError) as exc:
            error(request, exc)
    return page(request, "products", products=FeedProduct.objects.all(), form=request.POST,
                plan_products=FeedProduct.objects.filter(plan_product__isnull=True),
                catalog_mode=catalog_mode, feed_base_template="inventory/catalog/base.html" if catalog_mode else "inventory/base.html",
                product_edit_route="inventory_catalog:feed-product-edit" if catalog_mode else "feed_inventory:product-edit",
                categories=FeedProduct._meta.get_field("category").choices, units=FeedProduct._meta.get_field("unit").choices)


@require_http_methods(["GET", "POST"])
@access_required()
def product_edit(request, pk, catalog_mode=True):
    product = get_object_or_404(FeedProduct, pk=pk)
    if request.method == "POST":
        try:
            services.update_product(request.user, pk, request.POST.get("revision"), request.POST.get("name"),
                request.POST.get("category"), request.POST.get("unit"), request.POST.get("package"), package_weight=request.POST.get("package_weight", ""), plan_product=request.POST.get("plan_product", ""))
            request._inventory_logged = True
            messages.success(request, "Номенклатура изменена. Ранее оформленные документы сохранены без изменений.")
            return redirect("inventory_catalog:feed-products" if catalog_mode else "feed_inventory:products")
        except (ValidationError, IntegrityError) as exc:
            error(request, exc)
    values = request.POST if request.method == "POST" else {
        "name": product.name, "category": product.category, "unit": product.unit,
        "package": product.package, "revision": product.revision,
        "package_weight": product.package_weight, "plan_product": str(product.plan_product_id or ""),
    }
    return page(request, "product_edit", product=product, form=values,
                plan_products=FeedProduct.objects.filter(plan_product__isnull=True).exclude(pk=product.pk),
                catalog_mode=catalog_mode, feed_base_template="inventory/catalog/base.html" if catalog_mode else "inventory/base.html",
                products_route="inventory_catalog:feed-products" if catalog_mode else "feed_inventory:products",
                **services.product_restrictions(product),
                categories=FeedProduct._meta.get_field("category").choices, units=FeedProduct._meta.get_field("unit").choices)


@require_http_methods(["POST"])
@access_required()
def norms(request):
    try:
        services.save_norms(request.user, request.POST.get("revision"), request.POST)
        messages.success(request, "Нормы сохранены. Кормовой план и Excel пересчитаны.")
        return redirect("/#feed-plan")
    except (ValidationError, IntegrityError) as exc:
        error(request, exc)
    plan = build_plan(include_unclassified=True)
    for row in plan["rows"]:
        for cell in row["cells"]:
            cell["norm"] = request.POST.get(f"norm_{cell['product_id']}_{row['group']}", cell["norm"])
    # Keep the submitted revision: a stale form must not overwrite another edit.
    plan["revision"] = request.POST.get("revision", "")
    return page(request, "norms", plan=plan, can_edit=True, editing=True)


@require_GET
@login_required
def export(request):
    from datetime import date
    from .excel_report import historical_feed_response
    from .feed_calendar import MIN_MONTH

    today = timezone.localdate()
    raw_month = request.GET.get("month")
    if raw_month:
        try:
            month = date.fromisoformat(f"{raw_month}-01")
        except ValueError:
            raise Http404("Некорректный месяц")
        if not MIN_MONTH <= month <= today.replace(day=1):
            raise Http404("Некорректный месяц")
        if month < today.replace(day=1):
            return historical_feed_response(month)
    period = "yearly" if not raw_month and request.GET.get("period") == "yearly" else "monthly"
    return feed_plan_response(as_of_date=today, period=period)


@login_required
@require_GET
def calendar_day(request):
    from datetime import date
    from django.core.exceptions import PermissionDenied
    from begunici.app_types.animals.utils_permissions import can_view_dashboard_plans
    from .feed_calendar import MIN_MONTH, day_panel

    if not can_view_dashboard_plans(request.user):
        raise PermissionDenied
    today = timezone.localdate()
    try:
        day = date.fromisoformat(request.GET.get("day", ""))
    except ValueError:
        raise Http404("Некорректная дата")
    if day < MIN_MONTH or day > today:
        raise Http404("Некорректная дата")
    return render(request, "feed_inventory/feed_calendar_day.html", {"detail": day_panel(day, today)})
