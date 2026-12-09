from decimal import Decimal
from uuid import UUID

from begunici.app_types.inventory.models import Product

from .models import Reference, SourceBinding
from .identities import supplier_key
from .manual_lines import manual_line_choices, selected_manual_choice

REF_ALIASES = {
    "destination": "warehouse", "acquirer": "partner", "acquirer_contract": "contract",
    "result": "item", "result_unit": "unit", "output_item": "item",
}
CARCASS_WAREHOUSE = "header:sp55-carcass:warehouse"
CARCASS_ORG = "header:sp55-carcass:org"


def source_bindings(document):
    source = document.source
    keys = {row.get("local_key") for row in source.get("rows", [])} - {None, ""}
    keys.update(source.get("warehouses", {}).values())
    if key := linked_supplier_key(document):
        keys.add(key)
    return {
        (binding.local_key, binding.source_unit): binding
        for binding in SourceBinding.objects.filter(local_key__in=keys, card__active=True).select_related("card", "unit")
        if binding.unit is None or binding.unit.active
    }


def linked_supplier_key(document):
    if document.kind != "supplier" or not document.origin_key:
        return ""
    source = document.source
    return source.get("supplier_key") or supplier_key(source.get("header", {}).get("partner_name", ""))


def line_binding(row, bindings, unit_code=""):
    unit = row.get("source_unit") or {"166": "кг", "796": "шт."}.get(unit_code, "")
    return bindings.get((row.get("local_key"), unit))


def bindings_initial(source, bindings):
    initial = {}
    for role, key in source.get("warehouses", {}).items():
        if binding := bindings.get((key, "")):
            initial[f"{role}_id"] = str(binding.card.uid)
            initial[f"{role}_name"] = binding.card.name
    return initial


def warehouse_mapping_error(source, role):
    name = source.get("header", {}).get(f"{role}_name")
    return f"Для «{name}» не подтверждён склад 1С." if name else "Не подтверждён склад 1С для исходного документа."


def manual_transfer_warehouses(document, bindings):
    if document.kind != "transfer" or document.origin_key.partition(":")[0] != "feed-transfer":
        return set()
    return {
        role for role, key in document.source.get("warehouses", {}).items()
        if role in {"warehouse", "destination"} and (key, "") not in bindings
    }


def configured_header_initial(document):
    if document.prepared_at:
        return {}
    source_type = document.origin_key.partition(":")[0]
    fields = {"org": "header:org", "currency": "header:currency"}
    if source_type in {"feed-consume", "feed-receipt", "feed-writeoff"}:
        fields["warehouse"] = "warehouse:central"
    if source_type == "feed-consume":
        fields.update(department="header:feed-consume:department", expense="header:feed-consume:expense")
    if document.kind == "surplus":
        fields["income"] = "header:surplus:income"
    sp55_output = source_type == "sp55" and document.kind == "production"
    keys = set(fields.values())
    if sp55_output:
        keys.update((CARCASS_WAREHOUSE, CARCASS_ORG))
    cards = {
        row.local_key: row.card for row in SourceBinding.objects.filter(
            local_key__in=keys, source_unit="", card__active=True,
        ).select_related("card")
    }
    initial = {}
    if org := cards.get(fields["org"]):
        initial.update(org_id=str(org.uid), org_name=org.name)
    source_header = {key: value for key, value in document.source.get("header", {}).items() if value}
    header = initial | source_header | document.data.get("header", {})
    if sp55_output and CARCASS_WAREHOUSE in cards and (scope := cards.get(CARCASS_ORG)):
        if str(scope.uid) == str(header.get("org_id")) and only_carcass_rows(document.source.get("rows", [])):
            fields["warehouse"] = CARCASS_WAREHOUSE
    for role, key in fields.items():
        if role == "org" or not (card := cards.get(key)):
            continue
        if card.org_id_1c and str(card.org_id_1c) != str(header.get("org_id")):
            continue
        initial.update({f"{role}_id": str(card.uid), f"{role}_name": card.name})
    return initial


def only_carcass_rows(rows):
    identities = {(row.get("local_key"), row.get("source_unit")) for row in rows}
    if len(identities) != 1:
        return False
    carcass_pk = Product.objects.filter(code="carcass").values_list("pk", flat=True).first()
    return bool(carcass_pk and identities == {(f"product:{carcass_pk}", "кг")})


def row_binding_initial(row, binding, kind):
    if not binding or not binding.unit:
        return {}
    data = {"item_id": str(binding.card.uid), "item_name": binding.card.name, "item_code": binding.card.code}
    if kind != "prices":
        data.update(unit_id=str(binding.unit.uid), unit_code=binding.unit.code, unit_name=binding.unit.name)
    if row["quantity"] and binding.factor != 1:
        data["quantity"] = Decimal(row["quantity"]) * binding.factor
        if kind == "sale" and row.get("price"):
            data.update(price_quantity=row["quantity"], price_basis=row["source_unit"])
    return data


def validate_references(document, header, formsets, bindings, manual=None):
    forms = [header, *(f for formset in formsets for f in formset if f.cleaned_data and not f.cleaned_data.get("DELETE"))]
    ids = {value for form in forms for key, value in form.cleaned_data.items() if key.endswith("_id") and value}
    refs = {(r.kind, r.uid): r for r in Reference.objects.filter(uid__in=ids, active=True)}
    org_id = header.cleaned_data.get("org_id")
    partner_id = header.cleaned_data.get("partner_id")
    acquirer_id = header.cleaned_data.get("acquirer_id")
    sources = document.source.get("rows", [])
    manual_warehouses = manual_transfer_warehouses(document, bindings)
    for form in forms:
        data = form.cleaned_data.copy()
        for key, uid in data.items():
            if not key.endswith("_id") or not uid:
                continue
            role = key[:-3]
            kind = REF_ALIASES.get(role, role)
            ref = refs.get((kind, uid))
            if not ref:
                form.add_error(key, "Карточка не подтверждена в справочнике 1С.")
                continue
            name_key = f"{role}_name"
            supplied_code = data.get(f"{role}_code")
            if name_key in data and data[name_key] != ref.name:
                form.add_error(name_key, f"Наименование карточки 1С: {ref.name}.")
            if role == "bank_account" and data.get("bank_account_number") != ref.code:
                form.add_error("bank_account_number", "Номер счёта не совпадает с подтверждённой банковской карточкой.")
            if (kind == "unit" or supplied_code) and supplied_code != ref.code:
                form.add_error(f"{role}_code", f"Код подтверждённой карточки 1С: {ref.code}.")
            if ref.org_id_1c and ref.org_id_1c != org_id:
                form.add_error(key, "Карточка относится к другой организации.")
            if kind == "contract" and (
                ref.org_id_1c != org_id or ref.partner_id_1c != (acquirer_id if role == "acquirer_contract" else partner_id)
            ):
                form.add_error(key, "Владелец договора и контрагент должны совпадать с документом.")
        if form is header:
            if document.kind == "supplier" and document.origin_key:
                key = linked_supplier_key(document)
                binding = bindings.get((key, ""))
                source_header = document.source["header"]
                if not binding or binding.card.kind != "partner" or binding.card.uid != partner_id:
                    suffix = f" ({key})" if key else ""
                    form.add_error("partner_id", f"Выберите подтверждённое соответствие исходного поставщика{suffix}.")
                for field in ("date", "incoming_date", "incoming_number"):
                    if str(data.get(field, "")) != (source_header.get(field) or ""):
                        form.add_error(field, "Реквизит должен совпадать с подтверждённым поступлением. Сначала исправьте источник.")
            if document.source.get("inventory"):
                original = document.source["header"]
                for key in ("org_id", "warehouse_id", "basis"):
                    if str(data.get(key, "")) != original.get(key, ""):
                        form.add_error(key, "Реквизит должен совпадать с подготовленной инвентаризацией.")
                inventory = document.source["inventory"]
                if data.get("date") and (
                    str(data["date"]), str(data.get("time") or "00:00:00")
                ) < (inventory["date"], inventory.get("time") or "00:00:00"):
                    form.add_error("date", "Дата и время операции не могут быть раньше пересчёта.")
            for role, local_key in document.source.get("warehouses", {}).items():
                if role in manual_warehouses and data.get(f"{role}_id"):
                    continue
                binding = bindings.get((local_key, ""))
                if not binding or binding.card.uid != data.get(f"{role}_id"):
                    form.add_error(f"{role}_id", warehouse_mapping_error(document.source, role))
        elif sources and "origin" in form.fields:
            origin = data.get("origin")
            if origin is None:
                form.add_error("origin", "Выберите исходную строку.")
                continue
            source = sources[origin]
            if document.source.get("inventory"):
                for key in ("item_id", "unit_id", "account", "stock_type"):
                    if str(data.get(key)) != str(source["initial"][key]):
                        form.add_error(key, "Реквизит должен совпадать с подготовленной инвентаризацией.")
                if data.get("price") != Decimal(source["price"]):
                    form.add_error("price", "Цена должна совпадать с подготовленной инвентаризацией.")
                continue
            binding = line_binding(source, bindings, data.get("unit_code"))
            if not binding:
                binding = selected_manual_choice((manual or {}).get(origin, ()), data)
            if not binding or not binding.unit:
                form.add_error("item_id", f"Для «{source['name']}» не настроено соответствие с номенклатурой и единицей 1С.")
                continue
            if binding.card.uid != data.get("item_id"):
                form.add_error("item_id", "Эта карточка не соответствует исходной позиции.")
            if "unit_id" in form.fields and binding.unit.uid != data.get("unit_id"):
                form.add_error("unit_id", "Эта единица не соответствует исходной позиции.")
            original_code = source["unit_code"] if source["source_unit"] else data.get("unit_code")
            if (binding.unit.code != original_code or binding.factor != 1) and not binding.conversion_reason:
                form.add_error("origin", "Нет основания для замены или пересчёта единицы.")
            if document.kind == "prices" and (binding.unit.code != source["unit_code"] or binding.factor != 1):
                form.add_error("origin", "Установка цены из каталога требует той же единицы цены.")
    return not any(form.errors for form in forms)


def reference_state(document, bindings=None, manual=None):
    """Snapshot the approved cards and mappings without changing the saved XML."""
    data = document.data
    header = data.get("header", {})
    records = [header, *data.get("lines", []), *data.get("materials", [])]
    required = {}
    try:
        for entry in records:
            for key, uid in entry.items():
                if key.endswith("_id") and uid:
                    role = key[:-3]
                    required.setdefault((REF_ALIASES.get(role, role), UUID(str(uid))), []).append((role, entry))
    except ValueError:
        return None
    cards = {(ref.kind, ref.uid): ref for ref in Reference.objects.filter(
        uid__in=[uid for _, uid in required], active=True,
    )}
    entries = []
    for (kind, uid), uses in sorted(required.items()):
        ref = cards.get((kind, uid))
        if not ref:
            return None
        for role, entry in uses:
            if entry.get(f"{role}_name", ref.name) != ref.name:
                return None
            code = entry.get("bank_account_number") if role == "bank_account" else entry.get(f"{role}_code")
            if (kind in {"unit", "bank_account"} or code) and code != ref.code:
                return None
            if ref.org_id_1c and str(ref.org_id_1c) != str(header.get("org_id")):
                return None
            if kind == "contract" and str(ref.partner_id_1c) != str(header.get(
                "acquirer_id" if role == "acquirer_contract" else "partner_id"
            )):
                return None
        entries.append([kind, str(uid), ref.name, ref.code, str(ref.org_id_1c), str(ref.partner_id_1c)])
    if bindings is None:
        bindings = source_bindings(document)
    if document.kind == "supplier" and document.origin_key:
        binding = bindings.get((linked_supplier_key(document), ""))
        if not binding or str(binding.card.uid) != str(header.get("partner_id")):
            return None
    mapped = [
        [key, unit, str(binding.card.uid), str(binding.unit.uid) if binding.unit else "", str(binding.factor), binding.conversion_reason]
        for (key, unit), binding in sorted(bindings.items())
    ]
    manual = manual_line_choices(document, bindings) if manual is None else manual
    result = {"cards": entries, "mappings": mapped}
    if manual:
        selected = []
        for row in data.get("lines", []):
            if options := manual.get(row.get("origin")):
                choice = selected_manual_choice(options, row)
                if choice is None:
                    return None
                selected.append([row["origin"], str(choice.card.uid), str(choice.unit.uid), str(choice.factor)])
        if selected:
            result["manual_lines"] = selected
    return result


def references_current(document):
    if "reference_state" not in document.data:
        return False
    state = reference_state(document)
    return state is not None and document.data["reference_state"] == state
