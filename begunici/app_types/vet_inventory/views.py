import uuid
from decimal import Decimal

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.db.models import Q
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_GET
from io import BytesIO

from begunici.app_types.inventory.permissions import can_manage_inventory, require_inventory
from begunici.app_types.veterinary.vet_models import VeterinaryCare, Veterinary
from .permissions import (
    access_required, can_edit_document, can_receive, can_treat, require_document_editor, require_receiving,
)
from begunici.app_types.inventory.version_files import checked_content
from . import services
from .models import VetDocument, VetMovement, VetOrder, VetProduct, VetVersion, VetNorm, VetTreatment
from . import rules, treatments
from .unit_conversion import load_conversions, project_totals
from .catalog_edits import document_lines
from . import quantities as q


def page(request, template, **context):
    return render(request, f"vet_inventory/{template}.html", {
        "can_finance": can_manage_inventory(request.user), "can_treat": can_treat(request.user),
        "can_receive": can_receive(request.user),
        "technical_care_tab": "norms" if template in {"norms", "norm_edit"} else "", **context})


def paginate_settings(request, queryset):
    from django.core.paginator import Paginator
    page_obj = Paginator(queryset, 10).get_page(request.GET.get("page"))
    query = request.GET.copy()
    query.pop("page", None)
    return {"page_obj": page_obj, "pagination_query": query.urlencode()}


def search_terms(query):
    return query.casefold().replace(",", ".").split()


def matches_search(terms, *labels):
    # The PostgreSQL C locale does not case-fold Cyrillic names.
    keys = ["".join(search_terms(label or "")) for label in labels]
    return all(any(term in key for key in keys) for term in terms)


def error(request, exc):
    request._stock_audit_error = "; ".join(exc.messages) if isinstance(exc, ValidationError) else "Запись уже изменилась. Обновите страницу и проверьте данные."
    messages.error(request, request._stock_audit_error)


def posted_lines(request, products):
    if "line_product" in request.POST:
        columns = [request.POST.getlist(key) for key in ("line_product", "line_amount", "line_packages", "line_size")]
        if len({len(column) for column in columns}) != 1 or len(columns[0]) > 200:
            raise ValidationError("Проверьте строки номенклатуры.")
        allowed = {str(p.pk) for p in products}
        if any(pk not in allowed for pk in columns[0]):
            raise ValidationError("Номенклатура отсутствует в этой форме или заявке.")
        return [dict(product=p, amount=a, packages=n, package_size=s) for p, a, n, s in zip(*columns)]
    return [{"product": p.pk, "amount": request.POST.get(f"amount_{p.pk}", ""),
             "packages": request.POST.get(f"packages_{p.pk}", "")} for p in products]


def posted_group_expenses(request):
    if "expense_group" not in request.POST:
        return None
    columns = [request.POST.getlist(key) for key in ("expense_group", "expense_variant", "expense_quantity")]
    if len({len(column) for column in columns}) != 1 or len(columns[0]) > 200:
        raise ValidationError("Проверьте строки группового расхода.")
    return [dict(group=g, variant=v, amount=q) for g, v, q in zip(*columns)]


def group_editor(request, products, initial=None):
    groups = services.expense_groups(products)
    try:
        rows = posted_group_expenses(request) if request.method == "POST" else None
    except ValidationError:
        rows = None
    rows = rows if rows is not None else initial or [{}]
    references = {variant["id"]: group["id"] for group in groups for variant in group["variants"]}
    return {"expense_groups": groups, "group_expense_rows": [
        {**row, "group": references.get(str(row.get("group")), str(row.get("group") or ""))} for row in rows]}


def physical_editor(request, products, initial=None, single=False, weight_requirements=None):
    groups = services.product_groups(products)
    if weight_requirements is not None:
        for group in groups:
            for variant in group["variants"]:
                variant["requires_weight"] = bool(weight_requirements.get(variant["id"], False))
    references = {variant["id"]: group["id"] for group in groups for variant in group["variants"]}
    if request.method == "POST" and single:
        rows = [{"product": request.POST.get("product"), "amount": request.POST.get("quantity", "")}]
    elif request.method == "POST" and "line_product" in request.POST:
        rows = [{"product": pk, "amount": qty} for pk, qty in zip(request.POST.getlist("line_product"), request.POST.getlist("line_amount"))]
    else:
        rows = initial or [{}]
    return {"physical_groups": groups, "physical_rows": [{**row, "product": str(row.get("product") or ""),
        "group": references.get(str(row.get("product")), "")} for row in rows], "single_expense": single,
        "weight_required": any((weight_requirements or {}).get(str(row.get("product")), False) for row in rows)}


def editor_rows(request, products, initial=None, show_available=False):
    from collections import defaultdict
    values = defaultdict(list)
    try:
        raw = posted_lines(request, products) if request.method == "POST" and (
            "line_product" in request.POST or any(f"amount_{p.pk}" in request.POST for p in products)) else initial or []
    except ValidationError:
        raw = initial or []
    for row in raw:
        values[int(row["product"])].append(row)
    stock = services.balances() if show_available else {}
    rows = []
    for product in products:
        for row in values.get(product.pk, [{}]):
            default_size = services.number(product.package_size) if product.package_size else ""
            size = row.get("package_size", default_size if not row else "")
            rows.append({"product": product,
                     "available": stock.get(product.pk, (Decimal(0), Decimal(0)))[0],
                     "amount": row.get("amount", ""), "packages": row.get("packages", ""),
                     "package_size": size,
                     "exact_size": row.get("package_size_exact") or (product.exact_package_size if size == default_size else "")})
    return rows


def posted_product_details(request, product=None):
    unit = request.POST.get("unit")
    concentration_unit = services.DEFAULT_CONCENTRATION_UNITS.get(unit, "")
    if product and product.concentration_unit:
        concentration_unit = product.concentration_unit
    elif product and unit == "pcs":
        concentration_unit = "percent_wv"
    return {
        "package_size": request.POST.get("package_size", getattr(product, "package_size", None)),
        "concentration": request.POST.get("concentration", getattr(product, "concentration", None)),
        "concentration_unit": concentration_unit,
    }


def product_form_options(product=None):
    units = list(services.CATALOG_UNITS)
    if product and product.unit not in dict(units):
        units.append((product.unit, product.get_unit_display() + " (сохранённое значение)"))
    legacy_concentration_unit = ""
    if product and product.concentration_unit and not product.concentration_unit.startswith("percent_"):
        legacy_concentration_unit = product.get_concentration_unit_display()
    return {"units": units, "legacy_concentration_unit": legacy_concentration_unit,
            "categories": VetProduct._meta.get_field("category").choices}


@require_GET
@access_required()
def home(request):
    today = timezone.localdate()
    movements = VetMovement.objects.filter(document__state="posted", document__date=today)
    conversions = load_conversions()
    def totals(rows):
        amounts = {pk: -amount for pk, (amount, _) in services.movement_totals(rows).items()}
        return {pk: q.displayed(amount) for pk, amount in project_totals(amounts, conversions).items()}
    actual = totals(movements.filter(document__kind__in=["consume", "treatment"]))
    written_off = totals(movements.filter(document__kind="writeoff"))
    stock = services.stock_rows(include_retired=actual.keys() | written_off.keys())
    for row in stock:
        row["actual"] = actual.get(row["id"], Decimal(0))
        row["written_off"] = written_off.get(row["id"], Decimal(0))
    return page(request, "home", stock=stock, stock_groups=services.group_stock_rows(stock), pending=VetTreatment.objects.filter(state="pending").count(),
                documents=VetDocument.objects.select_related("created_by", "order")[:30])


@require_http_methods(["GET", "POST"])
@access_required()
def orders(request):
    products = list(VetProduct.objects.active())
    if request.method == "POST":
        require_receiving(request.user)
        try:
            order = services.create_order(request.user, request.POST.get("supplier"), request.POST.get("note"),
                                          posted_lines(request, products), request.POST.get("token"))
            return redirect("vet_inventory:order", pk=order.pk)
        except (ValidationError, IntegrityError) as exc:
            error(request, exc)
    conversions = load_conversions()
    entries = [{"order": order, "progress": services.order_progress(order, conversions=conversions)}
               for order in VetOrder.objects.order_by("-pk")]
    return page(request, "orders", orders=entries, rows=editor_rows(request, products),
                form=request.POST, token=request.POST.get("token") or uuid.uuid4())


@require_GET
@access_required()
def order_detail(request, pk):
    order = get_object_or_404(VetOrder, pk=pk)
    progress = services.order_progress(order, show_current=True)
    receipt_rows = progress.get("original_rows", progress["rows"]) if progress["complete"] else progress["rows"]
    can_add_receipt = VetProduct.objects.active().filter(pk__in=[line["product"] for line in receipt_rows]).exists()
    return page(request, "order", order=order, progress=progress,
                documents=order.vetdocument_set.all(), can_add_receipt=can_add_receipt)


@require_http_methods(["GET", "POST"])
@access_required(write=True)
def document_new(request, kind, order_id=None):
    if kind not in {"receipt", "consume", "writeoff"}:
        raise Http404
    if request.method == "POST":
        require_document_editor(request.user, kind)
    order = get_object_or_404(VetOrder, pk=order_id) if kind == "receipt" else None
    order_rows = services.order_progress(order)["rows"] if order else []
    products = VetProduct.objects.active()
    if order:
        products = products.filter(pk__in=[row["product"] for row in order_rows])
    products = list(products)
    initial = [{"product": row["product"], "amount": services.number(row["missing"]),
                "packages": services.number(row["missing_packages"]), "package_size": row.get("package_size", ""),
                "package_size_exact": row.get("package_size_exact", "")}
               for row in order_rows if not row["covered"]]
    if request.method == "POST":
        try:
            document = services.create_document(request.user, kind, request.POST.get("date"), request.POST.get("number"),
                posted_lines(request, products), request.POST.get("note"), request.POST.get("token"),
                order_id=order_id, upload=request.FILES.get("file"), reason=request.POST.get("reason"))
            return redirect("vet_inventory:document", pk=document.pk)
        except (ValidationError, IntegrityError) as exc:
            error(request, exc)
    return page(request, "document_form", kind=kind, order=order, form=request.POST,
                can_edit_document=can_edit_document(request.user, kind),
                **(physical_editor(request, products) if kind != "receipt" else {}),
                reasons=services.WRITEOFF_REASONS, show_available=kind == "writeoff",
                date=request.POST.get("date", timezone.localdate().isoformat()),
                token=request.POST.get("token") or uuid.uuid4(), rows=editor_rows(request, products, initial, kind == "writeoff"))


@require_http_methods(["GET", "POST"])
@access_required()
def document_detail(request, pk):
    document = get_object_or_404(VetDocument.objects.select_related("order", "created_by", "posted_by", "reversal_of"), pk=pk)
    version = document.versions.first()
    products = VetProduct.objects.active()
    if document.order_id:
        products = products.filter(pk__in=services.order_product_ids(document.order))
    products = list(products)
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "reverse":
            require_inventory(request.user)
        else:
            require_document_editor(request.user, document.kind)
        try:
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
                return redirect("vet_inventory:document", pk=reversal.pk)
            else:
                raise ValidationError("Неизвестное действие.")
            return redirect("vet_inventory:document", pk=pk)
        except (ValidationError, IntegrityError) as exc:
            error(request, exc)
    lines = document_lines(document, version)
    original_lines = version.payload["lines"]
    return page(request, "document", document=document, version=version,
                document_lines=lines, original_lines=original_lines if lines != original_lines else None,
                can_edit_document=can_edit_document(request.user, document.kind),
                can_reverse_units=not VetProduct.objects.filter(pk__in=[row["product"] for row in lines],
                                                               retired_at__isnull=False).exists(),
                **(physical_editor(request, products, version.payload["lines"])
                   if document.kind in {"consume", "writeoff"} else {}),
                reasons=services.WRITEOFF_REASONS, show_available=document.kind == "writeoff",
                form=request.POST, editing=request.POST.get("action") == "edit",
                rows=editor_rows(request, products, version.payload["lines"], document.kind == "writeoff"))


@require_GET
@access_required()
def writeoffs(request):
    from django.core.paginator import Paginator
    documents = VetDocument.objects.filter(kind="writeoff").select_related("created_by")
    entries = Paginator(documents, 30).get_page(request.GET.get("page"))
    return page(request, "writeoffs", documents=entries)


@require_GET
@access_required()
def writeoff_print(request, pk):
    version = get_object_or_404(VetVersion.objects.select_related("document", "created_by"), pk=pk, document__kind="writeoff")
    lines = document_lines(version.document, version)
    raw_lines = version.payload["lines"]
    original = request.GET.get("original") == "1"
    return render(request, "vet_inventory/writeoff_print.html", {
        "version": version, "document": version.document, "lines": raw_lines if original else lines,
        "original": original, "has_projection": lines != raw_lines,
    })


@require_GET
@access_required()
def version_download(request, pk):
    version = get_object_or_404(VetVersion, pk=pk)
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
def products(request):
    if request.method == "POST":
        try:
            services.create_product(request.user, request.POST.get("name"), request.POST.get("category"),
                                    request.POST.get("unit"), automatic_name=True, **posted_product_details(request))
            messages.success(request, "Препарат добавлен. Свяжите его с обработкой в разделе норм расхода.")
            request._inventory_logged = True
            return redirect("inventory_catalog:vet-products")
        except (ValidationError, IntegrityError) as exc:
            error(request, exc)
    groups = {}
    for product in VetProduct.objects.active().order_by("pk"):
        name = services.common_product_name(product)
        group = groups.setdefault((name.casefold(), product.category), {"name": name, "products": []})
        group["products"].append(product)
    number = 1
    for group in groups.values():
        for product in group["products"]:
            product.catalog_number = number
            number += 1
    query = request.GET.get("q", "").strip()[:200]
    terms = search_terms(query)
    catalog_groups = list(groups.values())
    if terms:
        filtered = []
        for group in catalog_groups:
            variants = group["products"] if matches_search(terms, group["name"]) else [
                product for product in group["products"] if matches_search(terms, product.name)]
            if variants:
                filtered.append({**group, "products": variants})
        catalog_groups = filtered
    pagination = paginate_settings(request, catalog_groups)
    product_groups = list(pagination["page_obj"])
    return page(request, "products", product_groups=product_groups,
                products=[product for group in product_groups for product in group["products"]],
                pagination_unit="групп", form=request.POST, query=query, **pagination,
                **product_form_options())


@require_http_methods(["GET", "POST"])
@access_required()
def product_edit(request, pk):
    product = get_object_or_404(VetProduct, pk=pk)
    if product.retired_at and request.method == "GET":
        replacement = VetVersion.objects.filter(document__kind="unit_change", payload__previous_product=pk
            ).values_list("payload__product", flat=True).first()
        if replacement:
            return redirect("inventory_catalog:vet-product-edit", pk=replacement)
        raise Http404
    if request.method == "POST":
        try:
            saved = services.update_product(request.user, pk, request.POST.get("revision"), request.POST.get("name"),
                request.POST.get("category"), request.POST.get("unit"),
                automatic_name=True, unit_factor=request.POST.get("unit_factor"),
                **posted_product_details(request, product))
            request._inventory_logged = True
            if product.unit != saved.unit or product.pk != saved.pk:
                return redirect("inventory_catalog:vet-product-edit", pk=saved.pk)
            messages.success(request, "Номенклатура изменена")
            return redirect("inventory_catalog:vet-products")
        except (ValidationError, IntegrityError) as exc:
            error(request, exc)
    values = request.POST if request.method == "POST" else {
        "name": product.base_name or product.name, "category": product.category, "unit": product.unit,
        "revision": product.revision,
        "package_size": services.number(product.package_size) if product.package_size else "",
        "concentration": services.number(product.concentration) if product.concentration else "",
    }
    restrictions = services.product_restrictions(product)
    restrictions["size_locked"] = False
    _, content_unit, content_multiplier = services.physical_measure(product)
    content_label = dict(services.CATALOG_UNITS)[content_unit] if content_unit in {"g", "ml"} else ""
    return page(request, "product_edit", product=product, form=values,
                content_label=content_label, content_multiplier=services.number(content_multiplier),
                **restrictions, **product_form_options(product))


@require_http_methods(["GET", "POST"])
@access_required()
def norm_edit(request, pk):
    care = get_object_or_404(VeterinaryCare, pk=pk)
    if rules.is_shearing(care):
        messages.info(request, treatments.SHEARING_NO_EXPENSE)
        return redirect(reverse("veterinary:veterinary_cares") + "?tab=norms")
    products = list(VetProduct.objects.active())
    groups = services.product_groups(products)
    existing = {str(rule.product_id): rule for rule in VetNorm.objects.filter(care=care).select_related("product")}
    references = {variant["id"]: group["id"] for group in groups for variant in group["variants"]}
    group_id = request.POST.get("norm_group", "") if request.method == "POST" else request.GET.get(
        "group", references.get(next(iter(existing), ""), ""))
    group = next((group for group in groups if group["id"] == group_id), None)
    posted, conditions = [], []
    if request.method == "POST":
        try:
            keys = ("product", "revision", "unit", "mode", "rate", "weight_step")
            columns = [request.POST.getlist("norm_" + key) for key in keys]
            if len({len(column) for column in columns}) != 1 or len(columns[0]) > 200:
                raise ValidationError("Проверьте строки норм препаратов.")
            posted = [dict(zip(keys, values)) for values in zip(*columns)]
            keys = ("product", "age_from", "age_to", "weight_from", "weight_to", "rate")
            columns = [request.POST.getlist("condition_" + key) for key in keys]
            if len({len(column) for column in columns}) != 1 or len(columns[0]) > 200:
                raise ValidationError("Проверьте заполнение всех колонок условий.")
            conditions = [dict(zip(keys, values)) for values in zip(*columns) if any(str(v).strip() for v in values)]
            rules.save_product_rules(request.user, pk, group_id, posted, conditions)
            messages.success(request, "Нормы препаратов сохранены. Ранее учтённый расход не изменён.")
            request._inventory_logged = True
            return redirect(reverse("veterinary:veterinary_cares") + "?tab=norms")
        except (ValidationError, IntegrityError) as exc:
            error(request, exc)
    posted = {str(row["product"]): row for row in posted}
    by_id = {str(product.pk): product for product in products}
    rows = []
    for variant in group["variants"] if group else []:
        product = by_id[variant["id"]]
        rule = existing.get(variant["id"])
        direct = rules.direct_rule(rule)
        values = posted.get(variant["id"], {})
        unit = (rule.dose_unit or product.unit) if direct else product.unit
        rows.append({"product": product, "revision": values.get("revision", rule.revision if rule else 0),
            "mode": values.get("mode", rule.mode if direct else "head"),
            "modes": rules.product_rule_modes(unit, rule),
            "rate": values.get("rate", services.number(rule.rate) if direct and rule.rate is not None else ""),
            "weight_step": values.get("weight_step", services.number(rule.weight_step) if direct and rule.weight_step else ""),
            "unit": unit,
            "unit_label": dict(rules.DOSE_UNITS)[unit],
            "legacy": bool(rule and not direct)})
        variant["norm_unit"] = rows[-1]["unit_label"]
        if request.method == "GET" and direct:
            entries = rule.conditions or ([{"weight_from": b["from"], "weight_to": b["to"], "rate": b["amount"]}
                for b in rule.bands] if rule.mode == "bands" else [])
            conditions.extend({**condition, "product": variant["id"]} for condition in entries)
    return page(request, "norm_edit", care=care, products=products, norm_groups=groups, selected_group=group,
        norm_rows=rows, condition_rows=conditions or [{}])

@require_GET
@access_required()
def norms(request):
    query = request.GET.get("q", "").strip()[:200]
    queryset = VeterinaryCare.objects.order_by("care_type", "care_name", "pk")
    terms = search_terms(query)
    if terms:
        linked_names = {}
        for care_id, name, base_name in VetNorm.objects.filter(product__retired_at__isnull=True).values_list(
                "care_id", "product__name", "product__base_name").iterator():
            linked_names.setdefault(care_id, []).extend((name, base_name))
        queryset = [care for care in queryset if matches_search(
            terms, care.care_type, care.care_name, care.medication, care.purpose, *linked_names.get(care.pk, ()))]
    pagination = paginate_settings(request, queryset)
    cares = list(pagination["page_obj"].object_list)
    mapping = {}
    for rule in VetNorm.objects.filter(care_id__in=[c.pk for c in cares]).select_related("product").order_by("product_id"):
        mapping.setdefault(rule.care_id, []).append({"rule": rule, "details": rules.rule_data(rule), "direct": rules.direct_rule(rule)})
    return page(request, "norms", entries=[{"care": c, "rule": mapping[c.pk][0]["rule"] if c.pk in mapping else None,
        "product_rules": mapping.get(c.pk, []),
        "requires_stock": not rules.is_shearing(c)} for c in cares], query=query, search_tab="norms", **pagination)


@require_GET
@access_required()
def treatment_list(request):
    entries = VetTreatment.objects.select_related("product", "document")
    query = request.GET.get("q", "").strip()
    state = request.GET.get("state", "")
    tag = request.GET.get("tag", "")
    if state in dict(VetTreatment._meta.get_field("state").choices):
        entries = entries.filter(state=state)
    if tag.isdigit():
        entries = entries.filter(snapshot__tag_id=int(tag))
    if query:
        entries = entries.filter(Q(snapshot__tag__icontains=query) | Q(snapshot__care__icontains=query)
                                 | Q(product__name__icontains=query) | Q(calculation__group_expenses__0__name__icontains=query))
    pagination = paginate_settings(request, entries)
    conversions = load_conversions()
    for entry in pagination["page_obj"]:
        entry.projected_expense = treatments.projected_expense(entry, conversions)
    return page(request, "treatments", entries=pagination["page_obj"], query=query, state=state, tag=tag, **pagination)


@require_http_methods(["GET", "POST"])
@access_required()
def treatment_detail(request, pk):
    entry = get_object_or_404(VetTreatment.objects.select_related("product", "document"), pk=pk)
    if request.method == "POST":
        try:
            action = request.POST.get("action")
            if action == "exclude":
                treatments.exclude(request.user, pk, request.POST.get("revision"), request.POST.get("reason"))
            elif action in {"adjust", "recalculate"}:
                treatments.adjust(request.user, pk, request.POST.get("revision"), request.POST.get("product"),
                    request.POST.get("quantity"), request.POST.get("reason"), recalculate=action == "recalculate",
                    weight=request.POST.get("weight"), direct=True)
            else:
                raise ValidationError("Неизвестное действие.")
            return redirect("vet_inventory:treatment", pk=pk)
        except (ValidationError, IntegrityError) as exc:
            error(request, exc)
    values = request.POST if request.method == "POST" else {"product": str(entry.product_id or ""),
        "quantity": services.number(entry.quantity) if entry.quantity is not None else "", "revision": entry.revision,
        "weight": entry.calculation.get("weight", "")}
    documents = VetDocument.objects.filter(versions__payload__treatment_id=pk).distinct().order_by("-pk")
    products = list(VetProduct.objects.active())
    current_product = entry.product if entry.product_id and not entry.product.retired_at else None
    initial = [{"product": current_product.pk if current_product else None,
                "amount": services.number(entry.quantity) if current_product and entry.quantity is not None else ""}]
    source = Veterinary.objects.filter(pk=entry.source_id).only("veterinary_care_id").first()
    weight_requirements = {str(rule.product_id): bool(rules.requires_weight(rule)) for rule in
        VetNorm.objects.filter(care_id=source.veterinary_care_id, auto_variant=False, dose_basis="product")} if source else {}
    entry.projected_expense = treatments.projected_expense(entry, load_conversions())
    return page(request, "treatment", entry=entry, form=values, products=products, documents=documents,
        **physical_editor(request, products, initial, single=True, weight_requirements=weight_requirements),
        requires_stock=treatments.requires_stock(entry),
        weight_required_issue=rules.WEIGHT_REQUIRED_MESSAGE,
        source_exists=source is not None)


@require_GET
@access_required()
def treatment_estimate(request, pk):
    entry = get_object_or_404(VetTreatment, pk=pk)
    source = Veterinary.objects.select_related("tag", "veterinary_care").filter(pk=entry.source_id).first()
    if source is None or entry.state == "deleted":
        return JsonResponse({"error": "Исходная обработка недоступна для расчёта."}, status=400)
    if not request.GET.get("product"):
        return JsonResponse({"error": "Выберите конкретный препарат."}, status=400)
    try:
        product, quantity, calculation = rules.estimate_product(source, request.GET.get("product"), request.GET.get("weight"))
    except ValidationError as exc:
        return JsonResponse({"error": "; ".join(exc.messages),
            "requires_weight": any(error.code == "weight_required" for error in exc.error_list)}, status=400)
    return JsonResponse({"quantity": services.number(quantity), "unit": product.get_unit_display(),
        "mode": calculation["mode_label"], "requires_weight": calculation["requires_weight"]})
