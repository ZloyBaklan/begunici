from hashlib import sha256
from uuid import UUID

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import transaction
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from .adjustments import (
    ADJUSTMENT_KINDS, adjustment_documents, adjustment_source, has_reviewed_movement,
    inventory_chain, inventory_parent, latest_adjustment, opposite_movements, same_adjustment, was_prepared,
)
from .bshp import RULES as BSHP_RULES, build_fields_xml, bundle_xml
from .intake import read_catalog_review
from .consumption import consumption_current, feed_expense_choices, validate_consumption
from .enterprise import build_xml, verify_totals
from .forms import (
    MAX_MATERIALS, HeaderForm, line_formset, material_formset, remaining_rows, row_limit,
    validate_lines, validate_materials,
)
from .models import REF_TYPES, AdjustmentReview, ExportDocument, Reference
from .identities import check_identity, price_identity_current
from .layout import header_layout, reference_choices, table_layout
from .manual_lines import manual_line_choices
from .permissions import require_one_c
from .references import (
    bindings_initial, configured_header_initial, linked_supplier_key, reference_state, references_current,
    manual_transfer_warehouses, source_bindings, validate_references, warehouse_mapping_error,
)
from .registry import OPERATIONS, SECTIONS
from .prices import PriceDayCollision, price_rows_current, reserve_price_days, validate_price_installation
from .retail import validate_retail
from .sources import candidates, source_current, source_key, source_types, take_snapshot
from .workspace import document_page, mapped_sources


MAX_BSHP_DOCUMENTS = 20


def section_for(name, key):
    for slug, title, groups in SECTIONS:
        if slug == name and any(key in keys for _, keys in groups):
            return slug
    return next(slug for slug, _, groups in SECTIONS if any(key in keys for _, keys in groups))


def get_operation(key, *, export=False):
    operation = OPERATIONS.get(key)
    if not operation or export and not operation.xml_type:
        raise Http404
    return operation


@never_cache
@require_safe
def index(request):
    require_one_c(request.user)
    section = next((item for item in SECTIONS if item[0] == request.GET.get("section")), SECTIONS[0])
    keys = [key for _, group in section[2] for key in group]
    key = request.GET.get("tab")
    op = OPERATIONS[key if key in keys else keys[0]]
    query = request.GET.get("q", "").strip()[:150]
    types = source_types(op)
    source_type = request.GET.get("source", "") if len(types) > 1 else ""
    source_type = source_type if source_type in types else ""
    active_types = (source_type,) if source_type else types
    page_number = request.GET.get("page") or request.GET.get("source_page")
    pages, rows = document_page(op.key, types, active_types, query, page_number)
    for row in rows:
        if doc := row["export"]:
            row["current"] = current_export(doc)
    return render(request, "one_c/index.html", {
        "operation": op, "section": section[0], "sections": SECTIONS,
        "operation_groups": [(title, [OPERATIONS[key] for key in group]) for title, group in section[2]],
        "page_obj": pages, "document_rows": rows, "source_type": source_type,
        "source_choices": [(key, {"feed-writeoff": "Корма", "vet-writeoff": "Ветпрепараты",
                                  "feed-receipt": "Корма", "vet-receipt": "Ветпрепараты"}.get(key, key))
                           for key in types] if len(types) > 1 else [],
        "query": query,
    })


@never_cache
@require_safe
def feed_expenses(request):
    require_one_c(request.user)
    return JsonResponse({"results": [
        {"value": str(pk), "label": label} for pk, label in feed_expense_choices(request.GET.get("date"))
    ]})


@never_cache
@require_safe
def catalog_review(request):
    require_one_c(request.user)
    review = read_catalog_review(request.GET.get("group"), request.GET.get("q", ""))
    review["page_obj"] = Paginator(review.pop("rows"), 10).get_page(request.GET.get("page"))
    return render(request, "one_c/catalog_review.html", review)


@require_POST
def create(request, key):
    require_one_c(request.user)
    op = get_operation(key, export=True)
    section = section_for(request.POST.get("section"), key)
    source_type = request.POST.get("source_type")
    fields = {"kind": key, "created_by": request.user}
    if source_type:
        if source_type not in source_types(op):
            raise Http404
        pk = request.POST.get("source_pk", "")
        if not pk.isascii() or not pk.isdecimal() or len(pk) > 18 or int(pk) < 1:
            raise Http404
        obj = get_object_or_404(candidates(source_type), pk=int(pk))
        identity = source_key(source_type, obj)
        if existing := mapped_sources(key, source_type, [obj]).get(identity):
            return redirect_card(existing, section)
        try:
            snapshot = take_snapshot(source_type, obj)
        except ValidationError as error:
            messages.error(request, error.messages[0])
            return redirect(f"{reverse('one_c:index')}?section={section}&tab={key}")
        doc, _ = ExportDocument.objects.get_or_create(
            kind=key, source_key=identity,
            defaults={"created_by": request.user, "source": snapshot},
        )
    elif op.manual:
        doc = ExportDocument.objects.create(**fields)
    else:
        raise Http404
    return redirect_card(doc.pk, section)


def redirect_card(pk, section):
    response = redirect("one_c:document", pk=pk)
    response["Location"] += f"?section={section}"
    return response


def current_export(doc, *, lock=False):
    if hasattr(doc, "replacement") or (doc.prepared_at and (
        not doc.data.get("verified_references") or not references_current(doc) or not consumption_current(doc)
        or not price_identity_current(doc) or not price_rows_current(doc)
    )):
        return False
    if doc.prepared_at and doc.kind == "retail-receipt" and doc.data.get("header", {}).get("in_shift_report") == "true":
        if not doc.retail_report_id or not doc.retail_report.posting_confirmed_at or not current_export(doc.retail_report):
            return False
    if doc.origin_key.startswith("inventory:"):
        return adjustment_issue(doc, lock=lock) == ""
    return source_current(doc, lock=lock)


def adjustment_issue(doc, *, lock=False):
    if has_reviewed_movement(doc):
        return "По этому документу зафиксирована сверка прежнего движения. Его XML оставлен только в архиве."
    parent = inventory_parent(doc, lock=lock)
    if not parent or not parent.prepared_at or not current_export(parent):
        return "Сначала подготовьте актуальную редакцию пересчёта."
    if len(adjustment_documents(parent, doc.kind)) != 1:
        return "В истории есть несколько документов по одному расхождению. Сверьте их с БСХП до повторной выгрузки."
    try:
        source = adjustment_source(parent, doc.kind)
    except ValidationError as error:
        return error.messages[0]
    if not same_adjustment(doc.source, source):
        return "Расхождение изменилось после переиздания пересчёта."
    if opposite_movements(parent, doc.kind, source):
        return "По этим позициям раньше выдан XML противоположного движения. Сначала зафиксируйте сверку в карточке пересчёта."
    return ""


@require_POST
@transaction.atomic
def adjust(request, pk, kind):
    require_one_c(request.user)
    if kind not in ADJUSTMENT_KINDS:
        raise Http404
    counts = get_object_or_404(ExportDocument, pk=pk, kind="counts", prepared_at__isnull=False)
    root_pk = counts.root_id or counts.pk
    ExportDocument.objects.select_for_update().only("pk").get(pk=root_pk)
    counts = inventory_chain(counts).order_by("-pk").defer("xml").first()
    if not counts.prepared_at or counts.pending_edits or not current_export(counts):
        raise Http404
    existing = adjustment_documents(counts, kind)
    if len(existing) > 1:
        messages.error(request, "Найдены несколько прежних выгрузок по одному расхождению. Сверьте их с БСХП; новый XML не создан.")
        return redirect_card(counts.pk, "warehouse")
    try:
        source = adjustment_source(counts, kind)
    except ValidationError as error:
        if existing:
            return redirect_card(latest_adjustment(existing[0]).pk, "warehouse")
        messages.error(request, error.messages[0])
        return redirect_card(counts.pk, "warehouse")
    conflicts = opposite_movements(counts, kind, source)
    if conflicts:
        messages.error(request, "Есть ранее выданный XML противоположного знака. До сверки по указанным позициям новый XML не создан.")
        return redirect_card(counts.pk, "warehouse")
    if existing:
        return redirect_card(latest_adjustment(existing[0]).pk, "warehouse")
    doc, _ = ExportDocument.objects.get_or_create(
        kind=kind, source_key=f"inventory:{root_pk}",
        defaults={"created_by": request.user, "source": source},
    )
    return redirect_card(doc.pk, "warehouse")


@require_POST
@transaction.atomic
def review_adjustment(request, pk, kind):
    require_one_c(request.user)
    if kind not in ADJUSTMENT_KINDS:
        raise Http404
    counts = get_object_or_404(ExportDocument, pk=pk, kind="counts", prepared_at__isnull=False)
    ExportDocument.objects.select_for_update().only("pk").get(pk=counts.root_id or counts.pk)
    if counts.pending_edits or not current_export(counts):
        raise Http404
    try:
        source = adjustment_source(counts, kind)
    except ValidationError:
        raise Http404 from None
    movement = next((
        item for item in opposite_movements(counts, kind, source)
        if str(item["earlier"].pk) == request.POST.get("earlier") and item["item"] == request.POST.get("item_uid")
    ), None)
    if not movement:
        raise Http404
    outcome = request.POST.get("outcome")
    evidence = request.POST.get("evidence", "").strip()
    if outcome not in AdjustmentReview.Outcome.values or not evidence or len(evidence) > 250 or request.POST.get("confirm") != "yes":
        messages.error(request, "Укажите результат сверки и реквизиты проверки или корректировки в БСХП.")
    else:
        AdjustmentReview.objects.create(
            adjustment_id=movement["root"], inventory_revision=counts, item_uid=movement["item"],
            outcome=outcome, evidence=evidence, reviewed_by=request.user,
        )
        messages.success(request, "Сверка записана. Теперь можно повторить подготовку расхождения.")
    return redirect_card(counts.pk, "warehouse")


@require_POST
@transaction.atomic
def revise(request, pk):
    require_one_c(request.user)
    doc = get_object_or_404(ExportDocument.objects.select_for_update(), pk=pk)
    section = section_for(request.POST.get("section"), doc.kind)
    if hasattr(doc, "replacement"):
        return redirect_card(doc.replacement.pk, section)
    if not can_revise_document(doc) or not (revision_is_deliberate(doc) or not current_export(doc, lock=True)) or request.POST.get("confirm") != "yes":
        raise Http404
    snapshot = doc.source
    if doc.origin_key.startswith("inventory:"):
        if has_reviewed_movement(doc):
            messages.error(request, "Архивный документ после сверки прежнего движения автоматически не переиздаётся.")
            return redirect_card(doc.pk, section)
        parent = inventory_parent(doc, lock=True)
        if not parent or not parent.prepared_at or not current_export(parent) or len(adjustment_documents(parent, doc.kind)) != 1:
            messages.error(request, adjustment_issue(doc) or "Не удалось подтвердить исходный пересчёт.")
            return redirect_card(doc.pk, section)
        try:
            snapshot = adjustment_source(parent, doc.kind)
        except ValidationError as error:
            messages.error(request, error.messages[0])
            return redirect_card(doc.pk, section)
        if not same_adjustment(doc.source, snapshot) and was_prepared(doc):
            messages.error(request, "Расхождение уже выгружалось. Сначала сверьте либо скорректируйте прежний документ в БСХП. Второй XML не создан.")
            return redirect_card(doc.pk, section)
    if doc.origin_key and not doc.origin_key.startswith("inventory:"):
        source_type, source_pk, *_ = doc.origin_key.split(":")
        obj = candidates(source_type).filter(pk=source_pk).first()
        if obj is None:
            messages.error(request, "Исходная операция отменена или недоступна. Новую редакцию сформировать нельзя.")
            return redirect_card(doc.pk, section)
        try:
            snapshot = take_snapshot(source_type, obj)
        except ValidationError as error:
            messages.error(request, error.messages[0])
            return redirect_card(doc.pk, section)
    unchanged = snapshot == doc.source or not doc.origin_key or (
        doc.origin_key.startswith("inventory:") and same_adjustment(doc.source, snapshot)
    )
    # Keep manual requisites only when the original rows haven't changed.
    initial_data = {key: doc.form_data[key] for key in ("header", "lines", "materials") if unchanged and key in doc.form_data}
    if doc.kind == "prices" and not unchanged and doc.data.get("header"):
        initial_data["header"] = doc.data["header"]
    replacement = ExportDocument.objects.create(
        kind=doc.kind, source=snapshot, data=initial_data, root=doc.root or doc, previous=doc, created_by=request.user,
    )
    return redirect_card(replacement.pk, section)


def can_revise_document(doc):
    return (not doc.matched_sale and not doc.posting_confirmed_at and not hasattr(doc, "replacement")
            and bool(doc.origin_key or doc.prepared_at))


def revision_is_deliberate(doc):
    return doc.prepared_at and doc.kind in {"counts", "prices"}


@require_POST
@transaction.atomic
def confirm_posting(request, pk):
    require_one_c(request.user)
    doc = get_object_or_404(ExportDocument.objects.select_for_update(), pk=pk, kind="retail-report", prepared_at__isnull=False)
    if doc.pending_edits or not current_export(doc) or doc.posting_confirmed_at:
        raise Http404
    # Earlier clients did not send a revision or a digest. New forms always send both.
    if "revision" in request.POST or "xml_sha256" in request.POST:
        if (request.POST.getlist("revision") != [str(doc.revision)] or not doc.xml
                or request.POST.getlist("xml_sha256") != [sha256(doc.xml).hexdigest()]):
            messages.error(request, "Отчёт изменился. Сверьте актуальный выпуск с проведённым отчётом 1С.")
            return redirect_card(doc.pk, "sales")
    proof = request.POST.get("posting_reference", "").strip()
    if not proof or len(proof) > 160 or request.POST.get("confirm") != "yes":
        messages.error(request, "Укажите номер и дату проведённого отчёта в 1С и подтвердите сверку.")
    else:
        doc.posting_reference = proof
        doc.posting_confirmed_at = timezone.now()
        doc.posting_confirmed_by = request.user
        doc.save(update_fields=("posting_reference", "posting_confirmed_at", "posting_confirmed_by"))
    return redirect_card(doc.pk, "sales")


def to_json(values):
    return {
        key: value if value is None or isinstance(value, (str, bool, int)) else str(value)
        for key, value in values.items() if key != "DELETE"
    }


def unavailable_export(doc, difference_issue):
    if replacement := getattr(doc, "replacement", None):
        return "Есть более новая версия документа.", mapped_replacement(doc, replacement), False
    if difference_issue:
        return difference_issue, None, False
    if doc.origin_key and not doc.origin_key.startswith("inventory:"):
        source_type, pk, *_ = doc.origin_key.split(":")
        if not candidates(source_type).filter(pk=pk).exists():
            return "Исходный документ отменён или больше недоступен. XML не выгружается.", None, False
        if not source_current(doc):
            return "Исходный документ изменился после открытия. Обновите данные из него.", None, True
    return "Данные для экспорта изменились. Прежний XML недоступен.", None, True


def mapped_replacement(doc, replacement):
    latest = ExportDocument.objects.filter(root_id=doc.root_id or doc.pk, replacement__isnull=True).only("pk").first()
    return latest or replacement


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def document(request, pk):
    require_one_c(request.user)
    write = request.method == "POST"
    if write:
        with transaction.atomic():
            return edit(request, get_object_or_404(ExportDocument.objects.select_for_update(), pk=pk), write=True)
    return edit(request, get_object_or_404(ExportDocument.objects.defer("xml"), pk=pk), write=False)


def edit(request, doc, *, write):
    op = get_operation(doc.kind, export=True)
    section = section_for(request.GET.get("section"), doc.kind)
    current_source = current_export(doc, lock=write)
    if doc.matched_sale:
        if write:
            raise Http404
        return render(request, "one_c/matched_sale.html", {
            "document": doc, "match": doc.matched_sale, "current_source": current_source, "section": section,
        })
    difference_issue = adjustment_issue(doc) if not current_source and doc.origin_key.startswith("inventory:") else ""
    unavailable, replacement, can_refresh = unavailable_export(doc, difference_issue) if not current_source else ("", None, False)
    can_edit = not doc.posting_confirmed_at and (current_source or (
        not replacement and not difference_issue
        and (doc.origin_key.startswith("inventory:") or source_current(doc, lock=write))
    ))
    if write and not can_edit:
        messages.error(request, "Документ нельзя изменить. Проверьте его состояние.")
        return redirect_card(doc.pk, section)
    initial = {"number": f"BG-{doc.pk:07d}", "date": timezone.localdate().isoformat()}
    if doc.kind == "sale":
        initial["sale_format"] = "goods"
    initial.update(configured_header_initial(doc))
    bindings = source_bindings(doc)
    manual = manual_line_choices(doc, bindings)
    manual_warehouses = manual_transfer_warehouses(doc, bindings)
    initial.update({key: value for key, value in doc.source.get("header", {}).items() if value})
    initial.update(bindings_initial(doc.source, bindings))
    if binding := bindings.get((linked_supplier_key(doc), "")):
        initial.update(partner_id=str(binding.card.uid), partner_name=binding.card.name)
    initial.update(doc.form_data.get("header", {}))
    issued = doc if doc.prepared_at else doc.root if doc.root_id and doc.root.prepared_at else None
    issued_number = issued.data.get("header", {}).get("number") if issued else None
    if issued_number:
        initial["number"] = issued_number
    action = request.POST.get("action") if write else ""
    download_after_save = action == "export"
    if download_after_save:
        action = "prepare"
    finalize = action in {"prepare", "check"}
    totals = None
    price_origin = None
    posted = request.POST if write else None
    expense_choices = ()
    if doc.kind == "production":
        expense_choices = feed_expense_choices(posted.get("date") if write else initial.get("date"))
    header = HeaderForm(posted, kind=doc.kind, initial=initial, finalize=finalize, expense_choices=expense_choices)
    for role, key in doc.source.get("warehouses", {}).items():
        if (key, "") not in bindings:
            if role in manual_warehouses:
                label = "склад-получатель" if role == "destination" else "склад-отправитель"
                message = f"Выберите {label} из справочника 1С."
            else:
                message = warehouse_mapping_error(doc.source, role)
            header.fields[f"{role}_id"].error_messages["required"] = message
    if issued_number:
        header.fields["number"].disabled = True
    lines = line_formset(doc, posted, finalize=finalize, bindings=bindings)
    materials = material_formset(doc, posted, finalize=finalize) if doc.kind == "production" else None
    if write:
        if request.POST.get("revision") != str(doc.revision):
            messages.error(request, "Документ обновился. Проверьте изменения и повторите ввод.")
            return redirect_card(doc.pk, section)
        valid = [form.is_valid() for form in (header, lines, materials) if form is not None]
        if all(valid):
            expense = allocation = retail_report = None
            try:
                complete = not finalize or validate_lines(doc, header.cleaned_data, lines, bindings, manual)
                outputs = remaining_rows(lines) if complete else []
                if finalize and complete and materials is not None:
                    complete = validate_materials(materials, outputs)
                if finalize and complete:
                    totals = verify_totals(doc.kind, header.cleaned_data, outputs)
                    validate_price_installation(doc, header.cleaned_data, outputs)
                    complete = validate_references(doc, header, (lines,) if materials is None else (lines, materials), bindings, manual)
                    if complete and materials is not None:
                        expense, allocation = validate_consumption(doc, header.cleaned_data, remaining_rows(materials))
                    if complete:
                        retail_report = validate_retail(doc, header.cleaned_data, outputs, current_export=current_export)
                        check_identity(doc, header.cleaned_data)
                        reserve_price_days(doc, header.cleaned_data, outputs)
                if complete:
                    edited = {"header": to_json(header.cleaned_data), "lines": [to_json(row) for row in outputs]}
                    if materials is not None:
                        edited["materials"] = [to_json(row) for row in remaining_rows(materials)]
                    if action != "check":
                        with transaction.atomic():
                            if action == "prepare":
                                check_identity(doc, header.cleaned_data, reserve=True)
                                reserve_price_days(doc, header.cleaned_data, outputs, reserve=True)
                                doc.data = edited
                                doc.data["reference_state"] = reference_state(doc, bindings, manual)
                                if doc.data["reference_state"] is None:
                                    raise ValidationError("Карточки изменились. Проверьте реквизиты ещё раз.")
                                doc.data["verified_references"] = True
                                doc.retail_report = retail_report
                                doc.material_consumption = expense
                                if allocation:
                                    doc.data["material_allocation"] = allocation
                                prepared_at = timezone.now()
                                doc.xml = build_xml(doc, prepared_at)
                                if doc.kind in BSHP_RULES:
                                    doc.bshp_xml = build_fields_xml(doc, prepared_at)
                                doc.prepared_at, doc.prepared_by = prepared_at, request.user
                            elif doc.prepared_at:
                                # Keep the last issued data for price, inventory and retail checks until the next export.
                                doc.data.pop("pending_edits", None)
                                if any(doc.data.get(key) != value for key, value in edited.items()):
                                    doc.data["pending_edits"] = edited
                            else:
                                doc.data = edited
                            doc.revision += 1
                            doc.save()
                        response = redirect_card(doc.pk, section)
                        if download_after_save:
                            response["Location"] += f"&download=1&edition={doc.revision}"
                        elif not finalize:
                            messages.success(request, "Документ сохранён.")
                        return response
            except ValidationError as error:
                doc.refresh_from_db()
                if isinstance(error, PriceDayCollision):
                    price_origin = error.document_id
                header.add_error(None, error)
    if not can_edit:
        for form in (header, *lines.forms, *(materials.forms if materials is not None else ())):
            for field in form.fields.values():
                field.disabled = True
    xml_ready = bool(doc.prepared_at and current_source and not doc.pending_edits and not write)
    can_confirm = doc.kind == "retail-report" and xml_ready and not doc.posting_confirmed_at
    download_now = (xml_ready and request.GET.getlist("download") == ["1"]
                    and request.GET.getlist("edition") == [str(doc.revision)])
    can_adjust = doc.kind == "counts" and xml_ready
    conflicts = []
    if can_adjust:
        for kind in ADJUSTMENT_KINDS:
            try:
                source = adjustment_source(doc, kind)
            except ValidationError:
                continue
            conflicts.extend(opposite_movements(doc, kind, source))
    references = Reference.objects.filter(active=True)
    if not can_edit:
        ids = set()
        for entry in [doc.data.get("header", {}), *doc.data.get("lines", []), *doc.data.get("materials", [])]:
            for key, raw in entry.items():
                if key.endswith("_id") and raw:
                    try:
                        ids.add(UUID(str(raw)))
                    except ValueError:
                        continue
        references = references.filter(uid__in=ids)
    by_kind = {kind: [] for kind, _ in REF_TYPES}
    for ref in references:
        if ref.kind in by_kind:
            by_kind[ref.kind].append(ref)
    menus, ref_labels = reference_choices(by_kind)
    if materials is not None:
        ref_labels.update({
            ("output_item", str(form["item_id"].value())): form["item_name"].value()
            for form in lines.forms if form["item_id"].value() and not form["DELETE"].value()
        })
    return render(request, "one_c/document.html", {
        "document": doc, "operation": op, "section": section,
        "header": header, "lines": lines, "can_edit": can_edit, "current_source": current_source,
        "xml_ready": xml_ready,
        "download_filename": export_filename(doc) if download_now else "",
        "max_rows": row_limit(doc.kind, linked=bool(doc.source)),
        "materials": materials, "max_materials": MAX_MATERIALS,
        "totals": totals, "unavailable": unavailable, "replacement": replacement,
        "can_revise": bool(not can_edit and can_revise_document(doc) and (
            can_refresh or difference_issue and not was_prepared(doc)
        )),
        "can_confirm_posting": can_confirm,
        "posting_sha256": sha256(doc.xml).hexdigest() if can_confirm and doc.xml else "",
        "can_adjust": can_adjust, "adjustment_conflicts": conflicts, "price_origin": price_origin,
        "bshp_pair": doc.kind in BSHP_RULES,
        "reference_menus": menus if can_edit else {},
        "header_layout": header_layout(
            header, ref_labels, linked=bool(doc.origin_key), editable=can_edit,
            manual_warehouses={role: menus.get("warehouse", ()) for role in manual_warehouses},
        ),
        "rows_table": table_layout(lines, ref_labels, doc.kind, manual=manual, sources=doc.source.get("rows", [])),
        "materials_table": table_layout(materials, ref_labels, "production-material") if materials is not None else None,
    })


def edition_matches(request, expected):
    # Old direct download URLs omit edition. A supplied edition must be unambiguous.
    return "edition" not in request.GET or request.GET.getlist("edition") == [str(expected)]


@never_cache
@require_safe
def download(request, pk):
    require_one_c(request.user)
    doc = get_object_or_404(ExportDocument, pk=pk, prepared_at__isnull=False)
    if (doc.matched_sale or doc.pending_edits or not doc.xml or not current_export(doc)
            or not edition_matches(request, doc.revision)):
        raise Http404
    return xml_response(doc.xml, export_filename(doc))


def export_filename(doc):
    if doc.bshp_xml:
        return f"01-begunici-{doc.kind}-{doc.pk}-r{doc.revision}-ed.xml"
    return f"begunici-1c-{doc.kind}-{doc.pk}.xml"


@never_cache
@require_safe
def download_bshp_fields(request, pk):
    require_one_c(request.user)
    doc = get_object_or_404(ExportDocument, pk=pk, kind__in=BSHP_RULES, prepared_at__isnull=False)
    if (doc.pending_edits or not doc.bshp_xml or not doc.xml or not current_export(doc)
            or not edition_matches(request, doc.revision)):
        raise Http404
    return xml_response(doc.bshp_xml, f"02-begunici-{doc.kind}-{doc.pk}-r{doc.revision}-bshp.xml")


@never_cache
@require_safe
def bshp_package(request):
    require_one_c(request.user)
    raw_ids = request.GET.getlist("doc")
    if len(raw_ids) > MAX_BSHP_DOCUMENTS or any(not pk.isascii() or not pk.isdecimal() or len(pk) > 18 for pk in raw_ids):
        raise Http404
    ids = {int(pk) for pk in raw_ids}
    step = request.GET.get("step")
    if step not in (None, "1", "2") or step and not ids:
        raise Http404
    eligible = ExportDocument.objects.filter(kind__in=BSHP_RULES, prepared_at__isnull=False).exclude(
        bshp_xml=b"",
    ).exclude(xml=b"").exclude(data__has_key="pending_edits").select_related("root", "replacement")
    selected = list((eligible if step else eligible.defer("xml", "bshp_xml")).filter(pk__in=ids))
    selected.sort(key=lambda doc: (list(BSHP_RULES).index(doc.kind), doc.pk))
    valid = len(selected) == len(ids) and all(current_export(doc) for doc in selected)
    fingerprint = sha256(",".join(f"{doc.pk}:{doc.revision}" for doc in selected).encode()).hexdigest()[:12]
    if step:
        if not valid or not edition_matches(request, fingerprint):
            raise Http404
        fields = step == "2"
        suffix = "bshp" if fields else "ed"
        return xml_response(bundle_xml(selected, fields=fields), f"0{step}-begunici-package-{fingerprint}-{suffix}.xml")

    query = request.GET.get("q", "").strip()[:40]
    choices = eligible.defer("xml", "bshp_xml").filter(replacement__isnull=True)
    if query:
        choices = choices.filter(data__header__number__icontains=query)
    groups = []
    for kind in BSHP_RULES:
        docs = [doc for doc in choices.filter(kind=kind).order_by("-pk")[:30] if doc.pk not in ids and current_export(doc)]
        if docs:
            groups.append((OPERATIONS[kind].title, docs))
    labels = [(doc, OPERATIONS[doc.kind].title) for doc in selected]
    selection = "&".join([*(f"doc={doc.pk}" for doc in selected), f"edition={fingerprint}"]) if selected else ""
    return render(request, "one_c/bshp_package.html", {
        "groups": groups, "selected": labels, "selection": selection if valid else "", "query": query,
        "invalid_selection": not valid, "max_documents": MAX_BSHP_DOCUMENTS,
    })


@never_cache
@require_safe
def archive_download(request, pk):
    require_one_c(request.user)
    doc = get_object_or_404(ExportDocument, pk=pk, prepared_at__isnull=False)
    if doc.matched_sale or not doc.xml or current_export(doc):
        raise Http404
    return xml_response(doc.xml, f"archive-not-for-import-begunici-1c-{doc.kind}-{doc.pk}.xml")


def xml_response(content, filename):
    response = HttpResponse(bytes(content), content_type="application/xml; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response["X-Content-Type-Options"] = "nosniff"
    return response
