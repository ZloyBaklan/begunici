from copy import deepcopy
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from begunici.app_types.veterinary.vet_models import Tag

from . import bridges
from .catalog import DEFAULT_SP55_OFFAL_CODES
from .documents import add_version, assert_editable, assert_revision
from .models import AnimalCase, AuditEvent, Document, Product, StockLot, StockMovement
from .permissions import require_inventory, require_slaughter
from .pricing import line_price
from .validation import amount, count, rows
from .yield_rules import validate_parts


def _check_permission(user, kind):
    (require_slaughter if kind == "sp55" else require_inventory)(user)


def with_default_offal(document, *, animals=None):
    """Prefill each animal once; blank weights are not measured production."""
    payload = deepcopy(document.payload)
    if document.kind != "sp55":
        return payload
    animals = list(document.animals.all()) if animals is None else animals
    products = {product.code: product for product in Product.objects.filter(
        code__in=DEFAULT_SP55_OFFAL_CODES, category="offal",
    )}
    present = {(str(row["animal_id"]), row["product"]) for row in payload.get("outputs", [])}
    for case in animals:
        details = payload.setdefault("animals", {}).setdefault(str(case.pk), {})
        if details.get("offal_defaults_initialized") is True:
            continue
        for code in DEFAULT_SP55_OFFAL_CODES:
            product = products.get(code)
            if not product or (str(case.pk), code) in present:
                continue
            if code == "testes" and case.snapshot.get("sex") != "male":
                continue
            payload.setdefault("outputs", []).append({
                "animal_id": case.pk, "product": code, "weight": "",
                "quantity": (product.parts_per_animal or 1) if product.counted else 0,
                "rejected": False, "reason": "", "name": product.name,
                "category": product.category, "counted": product.counted,
            })
        details["offal_defaults_initialized"] = True
    return payload


@transaction.atomic
def prepare_receipt(user, tag_ids, *, kind, document_id=None, expected_revision=None):
    _check_permission(user, kind)
    if kind not in {"sp54", "sp55"}:
        raise ValidationError("Неизвестный вид акта.")
    if not isinstance(tag_ids, list) or not tag_ids or len(tag_ids) > 200:
        raise ValidationError("Выберите от 1 до 200 животных.")
    sources = [bridges.source_info(bridges.source_animal(count(tag, "Идентификатор"))) for tag in set(tag_ids)]
    # SP-54 already may be one shared act: approval applies to its full group.
    if kind == "sp54":
        groups = {source["group_key"] for source in sources if source["group_key"]}
        if len(groups) > 1 or (groups and any(not source["group_key"] for source in sources)) or (not groups and len(sources) > 1):
            raise ValidationError("СП-54 оформляется по одному исходному акту или его общей группе.")
        if groups:
            group_key = groups.pop()
            from begunici.app_types.animals.models import ArchiveAct
            tags = ArchiveAct.objects.filter(act_group_key=group_key).values_list("tag_id", flat=True)
            sources = [bridges.source_info(bridges.source_animal(tag)) for tag in tags]
    for source in sources:
        bridges.require_eligible(source)
        if source["kind"] != ("live" if kind == "sp54" else "meat"):
            raise ValidationError("Нельзя смешать реализацию живьём и убой в одном акте.")
    if document_id:
        document = Document.objects.select_for_update().get(pk=document_id)
        assert_revision(document, expected_revision)
        assert_editable(document)
        if document.kind != "sp55" or kind != "sp55":
            raise ValidationError("Дополнять животными можно только СП-55.")
    else:
        # Repeated clicks on the same animal reopen its existing document.
        existing = list(AnimalCase.objects.filter(source_tag_id__in=[source["tag_id"] for source in sources]))
        if existing:
            if len(existing) == len(sources) and len({case.receipt_id for case in existing}) == 1:
                return existing[0].receipt
            raise ValidationError("Часть выбранных животных уже привязана к другому складскому акту.")
        document = Document.objects.create(kind=kind, created_by=user, payload={"animals": {}, "outputs": []})
    for source in sources:
        if AnimalCase.objects.filter(source_tag_id=source["tag_id"]).exists():
            raise ValidationError(f"{source['tag_number']}: уже есть складской акт.")
        case = AnimalCase.objects.create(
            source_tag_id=source["tag_id"], tag_number=source["tag_number"], animal_type=source["animal_type"],
            kind=source["kind"], archive_date=source["archive_date"], source_fingerprint=source["fingerprint"],
            snapshot=source["snapshot"], receipt=document,
        )
        snapshot = source["snapshot"]
        live_weight = snapshot.get("live_weight")
        document.payload["animals"][str(case.pk)] = {
            "weight": live_weight if live_weight is not None else "",
            "carcass_weight": snapshot.get("carcass_weight") or "",
            "fatness": snapshot.get("fatness", ""), "comment": snapshot.get("vet_comment", ""),
        }
        if kind == "sp54":
            document.payload["outputs"].append({
                "animal_id": case.pk, "product": "live", "quantity": 1,
                "weight": live_weight if live_weight is not None else "", "rejected": False, "reason": "",
            })
        elif snapshot.get("carcass_weight"):
            document.payload["outputs"].append({
                "animal_id": case.pk, "product": "carcass", "quantity": 1,
                "weight": str(snapshot["carcass_weight"]), "rejected": False, "reason": "",
            })
    document.payload = with_default_offal(document)
    if kind == "sp55":
        products = {product.code: product for product in Product.objects.all()}
        for row in document.payload["outputs"]:
            product = products[row["product"]]
            row.update(name=product.name, category=product.category, counted=product.counted)
            if not row["rejected"]:
                row.update(line_price(product, row["weight"], row["quantity"]))
    document.state = "ready" if kind == "sp54" else "draft"
    document.number = document.act_number
    original = bridges.original_sp54(bridges.source_animal(sources[0]["tag_id"]), user) if kind == "sp54" else None
    add_version(document, user, content=original, reason="Исходный акт" if kind == "sp54" else "Подготовлен СП-55")
    return document


def normalize_receipt_payload(document, payload, *, complete=False):
    if not isinstance(payload, dict):
        raise ValidationError("Некорректные данные акта.")
    cases = {case.pk: case for case in document.animals.all()}
    products = {product.code: product for product in Product.objects.select_for_update().order_by("pk")}
    result = {"animals": {}, "outputs": []}
    animal_values = payload.get("animals", {})
    if not isinstance(animal_values, dict):
        raise ValidationError("Некорректные данные животных.")
    for case_id, case in cases.items():
        details = animal_values.get(str(case_id), {})
        if not isinstance(details, dict):
            raise ValidationError("Некорректные данные животного.")
        weight = details.get("weight", "")
        fatness, comment = str(details.get("fatness", "")).strip(), str(details.get("comment", "")).strip()
        if document.kind == "sp55" and complete and (not fatness or not comment):
            raise ValidationError(f"{case.tag_number}: заполните упитанность и заключение ветврача.")
        result["animals"][str(case_id)] = {
            "weight": str(amount(weight)) if weight not in (None, "") else "",
            "fatness": fatness[:200], "comment": comment[:3000],
        }
        if document.kind == "sp55":
            result["animals"][str(case_id)]["offal_defaults_initialized"] = True
        carcass = details.get("carcass_weight") or case.snapshot.get("carcass_weight")
        if document.kind == "sp55":
            result["animals"][str(case_id)]["carcass_weight"] = str(amount(carcass, "Масса туши")) if carcass not in (None, "") else ""
            if carcass not in (None, "") and weight not in (None, "") and amount(carcass) > amount(weight):
                raise ValidationError(f"{case.tag_number}: масса туши превышает живую массу.")
        if complete and document.kind == "sp55" and not result["animals"][str(case_id)]["weight"]:
            raise ValidationError(f"{case.tag_number}: не указана живая масса.")
    output_rows = payload.get("outputs", [])
    output_limit = 500 + (len(cases) * len(DEFAULT_SP55_OFFAL_CODES) if document.kind == "sp55" else 0)
    if complete:
        rows(output_rows, maximum=output_limit)
    elif not isinstance(output_rows, list) or len(output_rows) > output_limit:
        raise ValidationError("Некорректные строки выхода продукции.")
    per_animal = {case_id: [] for case_id in cases}
    seen = set()
    for item in output_rows:
        if not isinstance(item, dict):
            raise ValidationError("Некорректная строка выхода.")
        animal_id = count(item.get("animal_id"), "Животное")
        if animal_id not in cases:
            raise ValidationError("Продукция относится к животному из другого акта.")
        product = products.get(item.get("product"))
        if not product or (product.category == "live") != (document.kind == "sp54"):
            raise ValidationError("Неверная номенклатура для этого вида акта.")
        weight_value = item.get("weight")
        empty_offal_weight = document.kind == "sp55" and product.category == "offal" and weight_value in (None, "")
        if complete and empty_offal_weight:
            raise ValidationError(f"{cases[animal_id].tag_number}: «{product.name}» — укажите фактический вес или удалите строку.")
        weight = "" if empty_offal_weight else amount(weight_value)
        quantity = count(item.get("quantity", 0), allow_zero=not product.counted)
        if not product.counted and quantity:
            raise ValidationError("Весовая продукция учитывается в килограммах; количество штук должно быть нулевым.")
        rejected = item.get("rejected") is True
        reason = str(item.get("reason", "")).strip()[:3000]
        if rejected and not reason:
            raise ValidationError("Для забракованной продукции укажите причину.")
        if product.code == "testes" and cases[animal_id].snapshot.get("sex") != "male":
            raise ValidationError("Семенники можно указать только у барана.")
        key = (animal_id, product.code, rejected)
        if key in seen:
            raise ValidationError("Объедините одинаковую номенклатуру одного животного в одну строку.")
        seen.add(key)
        clean = {"animal_id": animal_id, "product": product.code, "weight": str(weight),
                 "quantity": quantity, "rejected": rejected, "reason": reason,
                 "name": product.name, "category": product.category, "counted": product.counted}
        if document.kind == "sp55" and not rejected:
            clean.update(line_price(product, weight, quantity))
        result["outputs"].append(clean)
        per_animal[animal_id].append((product, clean))
    for case_id, outputs in per_animal.items():
        case = cases[case_id]
        if complete and not outputs:
            raise ValidationError(f"{case.tag_number}: укажите выход или брак продукции.")
        if document.kind == "sp54":
            if len(outputs) != 1 or outputs[0][1]["quantity"] != 1 or outputs[0][1]["rejected"]:
                raise ValidationError("Для СП-54 нужна ровно одна голова на каждое животное.")
        else:
            meat = [(product, row) for product, row in outputs if product.category == "meat"]
            validate_parts(outputs, tag=case.tag_number)
            live = result["animals"][str(case_id)]["weight"]
            total_weight = sum((Decimal(row["weight"]) for product, row in outputs if row["weight"] != ""), Decimal(0))
            if live and total_weight > Decimal(live):
                raise ValidationError(f"{case.tag_number}: выход вместе с браком превышает живую массу.")
            carcass = result["animals"][str(case_id)].get("carcass_weight")
            if carcass and sum((Decimal(row["weight"]) for product, row in meat), Decimal(0)) > Decimal(carcass):
                raise ValidationError(f"{case.tag_number}: мясо вместе с браком превышает указанную массу туши.")
    return result


@transaction.atomic
def save_receipt(user, document_id, *, payload, expected_revision, number="", upload=None, reason="", replace_confirmed=False, submit=False):
    document = Document.objects.select_for_update().get(pk=document_id)
    _check_permission(user, document.kind)
    if document.kind not in {"sp54", "sp55"}:
        raise ValidationError("Это не акт поступления.")
    assert_editable(document)
    assert_revision(document, expected_revision)
    document.payload = normalize_receipt_payload(document, payload, complete=submit)
    document.number = document.act_number
    if document.kind == "sp54" and upload is None:
        raise ValidationError("При исправлении данных СП-54 приложите исправленный акт.")
    document.state = "ready" if submit or document.kind == "sp54" else "draft"
    version = add_version(document, user, upload=upload, reason=reason, replace_confirmed=replace_confirmed)
    if submit and document.kind == "sp55":
        AuditEvent.objects.create(document=document, actor=user, action="sp55_submitted",
                                  data={"revision": version.number, "origin": version.origin})
    return document


@transaction.atomic
def confirm_receipt(user, document_id, *, expected_revision):
    require_inventory(user)
    document = Document.objects.select_for_update().get(pk=document_id)
    assert_revision(document, expected_revision)
    if document.kind not in {"sp54", "sp55"}:
        raise ValidationError("Это не акт поступления.")
    if document.state == "confirmed":
        return document
    if document.state != "ready":
        raise ValidationError("Сначала передайте заполненный акт на проверку.")
    normalized = normalize_receipt_payload(document, document.payload, complete=True)
    if document.kind == "sp55" and not document.versions.filter(number=document.revision).exists():
        raise ValidationError("Нет сохранённого файла СП-55. Передайте акт на проверку повторно.")
    cases = {case.pk: case for case in document.animals.all()}
    # Serialize confirmation with restoration, which updates the tag before checking the receipt.
    list(Tag.objects.select_for_update().filter(pk__in=[case.source_tag_id for case in cases.values()]).order_by("pk"))
    for case in cases.values():
        bridges.validate_case_source(case)
    products = {product.code: product for product in Product.objects.all()}
    for row in normalized["outputs"]:
        if row["rejected"]:
            continue
        lot = StockLot.objects.create(animal=cases[row["animal_id"]], product=products[row["product"]])
        StockMovement.objects.create(lot=lot, kind="receipt", weight=row["weight"], quantity=row["quantity"], document=document, created_by=user)
    document.state = "confirmed"
    document.confirmed_by = user
    document.confirmed_at = timezone.now()
    document.save(update_fields=["state", "confirmed_by", "confirmed_at"])
    AuditEvent.objects.create(document=document, actor=user, action="receipt_confirmed", data={"revision": document.revision})
    return document
