"""Printable МХ-20а reports from the two existing stock ledgers."""
from calendar import monthrange
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP
from fractions import Fraction
from textwrap import wrap

from django.core.exceptions import ValidationError
from django.db.models import Case, Count, F, Q, Sum, Value, When
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Border, Font, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.page import PageMargins

from begunici.app_types.inventory.models import Product, StockMovement
from begunici.app_types.vet_inventory import quantities
from begunici.app_types.vet_inventory.models import VetMovement, VetProduct, VetTreatment, VetVersion

from .models import FAMILIES, FARM_NAME, Item
from .xlsx import save_with_results


@dataclass(frozen=True)
class _Line:
    name: str
    unit: str
    opening: Decimal
    received: Decimal
    spent: Decimal
    note: str
    whole: bool = False


def _through(month):
    today = timezone.localdate()
    if month.day != 1 or month > today:
        raise ValidationError("Выберите текущий или прошедший месяц.")
    return min(month.replace(day=monthrange(month.year, month.month)[1]), today)


def _decimal(value):
    quantity = Fraction(value)
    return Decimal(quantity.numerator) / quantity.denominator


def _note(parts):
    labels = []
    for title, value in parts:
        if value:
            number = format(_decimal(abs(value)), ".9f").rstrip("0").rstrip(".")
            labels.append(f"{title} {number.replace('.', ',')}")
    return "\n".join(labels)


def _report_conversions(through):
    """Only apply changes already posted at the end of the report period."""
    conversions, corrections = {}, defaultdict(list)
    versions = VetVersion.objects.filter(
        document__kind="unit_change", document__state="posted", document__date__lte=through,
    ).order_by("document_id").select_related("document").prefetch_related("document__movements")
    for version in versions:
        payload = version.payload
        if "lot_corrections" in payload:
            for lot, change in payload["lot_corrections"].items():
                corrections[lot].append((payload["through_movement"], change))
            continue
        old, new = payload.get("previous_product"), payload.get("product")
        if payload.get("conversion"):
            ratio = payload["conversion"]
            before, after = Fraction(ratio["denominator"]), Fraction(ratio["numerator"])
        else:
            # Old unit changes stored both postings but no separate factor.
            moves = {m.product_id: Fraction(m.exact_amount or m.amount) for m in version.document.movements.all()}
            if not moves:
                continue
            if set(moves) != {old, new}:
                raise ValidationError(f"Проверьте движения смены единицы № {version.document_id}.")
            before, after = -moves[old], moves[new]
        if not old or not new or old == new or before <= 0 or after <= 0:
            raise ValidationError(f"Проверьте коэффициент смены единицы № {version.document_id}.")
        step = (new, after / before)
        if old in conversions and conversions[old] != step:
            raise ValidationError(f"Неоднозначная смена единицы № {version.document_id}.")
        conversions[old] = step
    for pk in conversions:
        seen = set()
        while pk in conversions:
            if pk in seen:
                raise ValidationError("Проверьте цепочку пересчёта единиц ветеринарных препаратов.")
            seen.add(pk)
            pk = conversions[pk][0]
    return conversions, corrections


def _convert(pk, quantity, conversions, stop_at=None):
    while pk in conversions and pk != stop_at:
        pk, factor = conversions[pk]
        quantity *= factor
    return pk, quantity


def _correct_lots(movements, flows, conversions, corrections):
    # One movement can draw from several lots. Reclassify just the corrected
    # allocations on their original dates, never a later expense on the same lot.
    cutoff = max(limit for changes in corrections.values() for limit, _ in changes)
    rows = movements.filter(pk__lte=cutoff).exclude(allocations=[]).values_list(
        "pk", "flow", "product_id", "amount", "exact_amount", "allocations",
    )
    for pk, flow, product, amount, exact, allocations in rows.iterator():
        sign = -1 if Fraction(exact or amount) < 0 else 1
        for allocation in allocations:
            changes = corrections.get(str(allocation["lot"]))
            if not changes:
                continue
            original = quantity = sign * quantities.read(allocation)
            target = product
            for limit, change in changes:
                if pk > limit:
                    continue
                target, quantity = _convert(target, quantity, conversions, stop_at=change["source"])
                if target != change["source"]:
                    raise ValidationError("Проверьте историю исправления партии ветпрепарата.")
                target = change["product"]
                quantity *= Fraction(change["factor"])
            flows[flow][product] -= original
            flows[flow][target] += quantity


def _vet_flows(month, through):
    # Keep both the original and its opposite entry on their respective dates.
    # Unit changes only move a balance between cards. Express the actual flows
    # once in period-end units, including stock that predates a unit change.
    movements = VetMovement.objects.filter(
        document__state__in=("posted", "reversed"), document__date__lte=through,
    ).exclude(document__kind="unit_change").annotate(flow=Case(
        When(document__date__lt=month, then=Value("opening")),
        When(document__kind="reversal", document__reversal_of__kind="receipt", then=Value("undo_receipt")),
        default=F("document__kind"),
    ))
    groups = movements.values("flow", "product_id", "exact_amount").annotate(total=Sum("amount"), count=Count("pk"))
    flows = defaultdict(Counter)
    for row in groups:
        exact = row["exact_amount"]
        flows[row["flow"]][row["product_id"]] += Fraction(exact) * row["count"] if exact else Fraction(row["total"])
    result = defaultdict(Counter)
    conversions, corrections = _report_conversions(through)
    if corrections:
        _correct_lots(movements, flows, conversions, corrections)
    for flow, amounts in flows.items():
        for pk, amount in amounts.items():
            target, quantity = _convert(pk, amount, conversions)
            result[target][flow] += quantity
    return result


def _vet_lines(month, through):
    flows = _vet_flows(month, through)
    if not flows:
        return
    linked = defaultdict(list)
    names = Counter()
    for item in Item.objects.filter(active=True, group=FAMILIES["vet"]).iterator():
        names[item.name.casefold()] += 1
        if item.family == "vet" and item.local_id in flows:
            linked[item.local_id].append(item)
    for product in VetProduct.objects.filter(pk__in=flows).order_by("name", "pk"):
        amounts = flows[product.pk]
        if not any(amounts.values()):
            continue
        name, unit, factor = product.name, product.get_unit_display(), Fraction(1)
        identifier = ""
        if not product.retired_at and len(linked[product.pk]) == 1:
            item = linked[product.pk][0]
            if (item.local_unit == product.unit and item.unit and item.name
                    and (item.local_quantity or 0) > 0 and (item.xml_quantity or 0) > 0):
                name, unit = item.name, item.unit
                factor = Fraction(item.xml_quantity) / Fraction(item.local_quantity)
                if names[name.casefold()] > 1:
                    identifier = f"Код 1С {item.code}" if item.code else f"UUID 1С {item.uid}"
        received = amounts["receipt"] + amounts["undo_receipt"]
        spent = -(amounts["consume"] + amounts["treatment"] + amounts["writeoff"] + amounts["reversal"])
        note = _note([("Списано по акту", amounts["writeoff"] * factor),
                      ("Сторно прихода", amounts["undo_receipt"] * factor),
                      ("Сторно расхода", amounts["reversal"] * factor)])
        if identifier:
            note = (identifier + "\n" + note).rstrip()
        yield _Line(name, unit, _decimal(amounts["opening"] * factor),
                    _decimal(received * factor), _decimal(spent * factor), note)


def build_vet_report(month: date) -> bytes:
    through = _through(month)
    pending = VetTreatment.objects.filter(
        state="pending", snapshot__date__gte=month.isoformat(), snapshot__date__lte=through.isoformat(),
    ).count()
    warning = f"В расход не включены обработки, ожидающие сверки ({pending})." if pending else ""
    return _workbook("Ветпрепараты", "ОТЧЕТ ПО РАСХОДУ ВЕТЕРИНАРНЫХ ПРЕПАРАТОВ", "Ветеринарная служба",
                     month, through, _vet_lines(month, through), warning)


def _meat_lines(month, through):
    # Cuts have no document and the sale and its reversal share the invoice.
    # Use the farm-local ledger timestamp uniformly instead of invoice.date.
    tz = timezone.get_default_timezone()
    start = datetime.combine(month, time.min, tz)
    end = datetime.combine(through + timedelta(days=1), time.min, tz)
    movements = StockMovement.objects.filter(
        Q(document__isnull=True) | Q(document__state__in=("confirmed", "reversed")),
        created_at__lt=end, lot__product__category__in=("meat", "offal"),
    ).order_by().annotate(flow=Case(When(created_at__lt=start, then=Value("opening")), default=F("kind")))
    flows = defaultdict(lambda: defaultdict(Counter))
    for row in movements.values("lot__product_id", "flow").annotate(kg=Sum("weight"), pcs=Sum("quantity")):
        product_flows = flows[row["lot__product_id"]]
        product_flows["кг"][row["flow"]] = row["kg"]
        product_flows["шт."][row["flow"]] = row["pcs"]
    for product in Product.objects.filter(pk__in=flows).order_by("category", "name", "pk"):
        for unit, amounts in flows[product.pk].items():
            if (unit == "шт." and not product.counted) or not any(amounts.values()):
                continue
            # Cut loss is already in cut_out; subtracting it again understates stock.
            received = amounts["receipt"] + amounts["cut_in"]
            spent = -(amounts["sale"] + amounts["cut_out"] + amounts["reversal"])
            note = _note([("СП-55", amounts["receipt"]), ("Из разделки", amounts["cut_in"]),
                          ("В разделку", amounts["cut_out"]), ("Продажа", amounts["sale"]),
                          ("Сторно продажи", amounts["reversal"])])
            yield _Line(product.name, unit, _decimal(amounts["opening"]), _decimal(received),
                        _decimal(spent), note, whole=unit == "шт.")


def build_meat_report(month: date) -> bytes:
    through = _through(month)
    return _workbook("Мясо и субпродукты", "ОТЧЕТ О ДВИЖЕНИИ МЯСА И СУБПРОДУКТОВ",
                     "Склад готовой продукции", month, through, _meat_lines(month, through))


_RULE = Side(style="thin", color="000000")
_BOX = Border(left=_RULE, top=_RULE, right=_RULE, bottom=_RULE)
_UNDERLINE = Border(bottom=_RULE)


def _cell(sheet, region, value=None, *, size=11, bold=False, align="center", border=None, number=None):
    cell = sheet[region.split(":")[0]]
    if isinstance(value, str):
        # Names and units can originate in a user-supplied catalogue.
        cell.value = ILLEGAL_CHARACTERS_RE.sub("", value)
        cell.data_type = "s"
    else:
        cell.value = value
    cell.font = Font(name="Times New Roman", size=size, bold=bold)
    cell.alignment = Alignment(horizontal=align, vertical="center", wrap_text=not number,
                               shrink_to_fit=bool(number))
    if number:
        cell.number_format = number
    if border:
        cell.border = border
    if ":" in region:
        sheet.merge_cells(region)
    return cell


def _heading(sheet, title, department, month, through, warning):
    _cell(sheet, "C2:W2", title, size=14, bold=True)
    _cell(sheet, "AF1:AL3", "Унифицированная форма № МХ-20а\nУтверждена постановлением Госкомстата\n"
                           "России от 09.08.99 № 66", size=9, align="left")
    _cell(sheet, "B7:AF7", FARM_NAME, bold=True, align="left", border=_UNDERLINE)
    _cell(sheet, "B8:AI8", department, bold=True, align="left", border=_UNDERLINE)
    _cell(sheet, "B9:W9", "(структурное подразделение)", size=9)
    _cell(sheet, "AJ5:AL5", "Код", size=10, border=_BOX)
    for index, label in enumerate(("Форма по ОКУД", "по ОКПО", "", "Вид деятельности по ОКДП",
                                   "Склад", "Камера", "Секция", "Вид операции"), 6):
        if label:
            _cell(sheet, f"{'AG' if index == 7 else 'AE'}{index}:AI{index}", label, size=9, align="right")
        _cell(sheet, f"AJ{index}:AL{index}", "0335021" if index == 6 else None, border=_BOX)
    _cell(sheet, "H13:N13", "ОТЧЕТ", size=12, bold=True)
    for region, value in (("O11:R12", "Номер документа"), ("S11:X12", "Дата составления"),
                          ("Z11:AD11", "Отчетный период"), ("Z12:AB12", "с"), ("AC12:AD12", "по"),
                          ("O13:R13", None), ("S13:X13", through), ("Z13:AB13", month), ("AC13:AD13", through)):
        _cell(sheet, region, value, size=10, border=_BOX, number="dd.mm.yyyy" if isinstance(value, date) else None)
    _cell(sheet, "A14:AL14", "О ДВИЖЕНИИ ТОВАРНО-МАТЕРИАЛЬНЫХ ЦЕННОСТЕЙ", bold=True)
    if warning:
        _cell(sheet, "A15:AL15", warning, bold=True)
    end_title = "На конец месяца" if through.day == monthrange(month.year, month.month)[1] else f"На {through:%d.%m.%Y}"
    for region, value in (("A16:B18", "№ по п/п"), ("C16:N17", "Товарно-материальные ценности"),
                          ("O16:T17", "На начало месяца"), ("U16:Z17", "Поступило"),
                          ("AA16:AD17", "Израсходовано"), ("AE16:AF17", end_title),
                          ("AG16:AJ17", None), ("AK16:AL18", "Примечание")):
        _cell(sheet, region, value, bold=True, border=_BOX)
    for index, (first, last) in enumerate(_COLUMNS, 1):
        if 2 <= index <= 13:
            label = {2: "НАИМЕНОВАНИЕ", 3: "Ед. изм."}.get(index)
            if 4 <= index <= 11:
                label = "количество" if index % 2 == 0 else "сумма,\nруб. коп."
            _cell(sheet, _span(first, last, 18), label, size=9, bold=True, border=_BOX)
        # The sample numbers the item name and unit as one column.
        index_label = None if index == 3 else index - int(index > 3)
        _cell(sheet, _span(first, last, 19), index_label, size=9, border=_BOX)


_COLUMNS = (("A", "B"), ("C", "H"), ("I", "N"), ("O", "P"), ("Q", "T"), ("U", "W"), ("X", "Z"),
            ("AA", "AC"), ("AD", "AD"), ("AE", "AE"), ("AF", "AF"), ("AG", "AH"), ("AI", "AJ"), ("AK", "AL"))


def _span(first, last, row):
    return f"{first}{row}:{last}{row}" if first != last else f"{first}{row}"


def _write_line(sheet, row, line):
    notes = sum(max(1, len(wrap(part, 24))) for part in line.note.splitlines())
    sheet.row_dimensions[row].height = max(25, 16 * len(wrap(line.name, 32)), 16 * len(wrap(line.unit, 8)), 13 * notes)
    values = {"A": row - 19, "C": line.name, "I": line.unit, "O": line.opening,
              "U": line.received, "AA": line.spent, "AK": line.note}
    for first, last in _COLUMNS:
        fmt = None
        if first in ("O", "U", "AA", "AE"):
            fmt = "#,##0" if line.whole else "#,##0.000######"
        cell = _cell(sheet, _span(first, last, row), values.get(first), border=_BOX, number=fmt,
                     align="left" if first in ("C", "AK") else "center",
                     size=9 if first == "AK" else 11, bold=first in ("A", "C", "AE"))
        if first == "AE":
            cell.value = f"=ROUND(O{row}+U{row}-AA{row},9)"


def _signatures(sheet, row):
    _cell(sheet, f"A{row}:AL{row}", "Приложение  ___________________________  документов на _______ листах",
          align="left")
    for offset, label in ((1, "Материально ответственное лицо"), (3, ""), (5, "Отчет проверил и принял")):
        i = row + offset
        _cell(sheet, f"A{i}:E{i}", label, align="left", size=10)
        sheet.row_dimensions[i].height = 30
        for start, end, field in (("F", "S", "должность"), ("U", "AA", "подпись"), ("AC", "AK", "расшифровка подписи")):
            _cell(sheet, _span(start, end, i), border=_UNDERLINE)
            _cell(sheet, _span(start, end, i + 1), f"({field})", size=9)
    _cell(sheet, f"A{row+7}:W{row+7}", "«_____» ______________________ 20____ года", align="left")


def _workbook(name, title, department, month, through, lines, warning=""):
    book = Workbook()
    sheet = book.active
    sheet.title = name
    sheet.sheet_view.showGridLines = False
    sheet.sheet_view.zoomScale = 85
    widths = (3, 3, 14, 6, 5, 6, 5, 5, 5, 5, 1, 1, 1, 1, 2, 13, 2, 2, 2, 3, 5, 4, 6, 2, 2, 6,
              5, 5, 6, 9, 15, 9, 3, 3, 3, 3, 13, 11)
    for index, width in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    sheet.column_dimensions.group("K", "N", hidden=True)
    for index, height in enumerate((13, 41, 13, 5, 16, 16, 19, 19, 15, 15, 18, 18, 22, 24, 19, 16, 16, 30, 16), 1):
        sheet.row_dimensions[index].height = height
    _heading(sheet, title, department, month, through, warning)
    row, balances = 20, {}
    for line in lines:
        _write_line(sheet, row, line)
        # Match the Excel formula: round only the balance. Rounding each flow
        # first would leave a spurious remainder for 1/3 + 1/3 - 2/3.
        balances[f"AE{row}"] = (line.opening + line.received - line.spent).quantize(
            Decimal("0.000000001"), rounding=ROUND_HALF_UP,
        )
        row += 1
    if row == 20:
        _cell(sheet, "A20:AL20", "За выбранный период нет данных о движении и остатках", border=_BOX)
        sheet.row_dimensions[20].height = 30
        row += 1
    _signatures(sheet, row)
    sheet.print_title_rows = "16:19"
    sheet.print_area = f"A1:AL{row + 7}"
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    sheet.page_setup.orientation = sheet.ORIENTATION_PORTRAIT
    sheet.page_setup.paperSize = sheet.PAPERSIZE_A3
    sheet.page_setup.fitToWidth = 1
    sheet.page_setup.fitToHeight = 0
    sheet.page_margins = PageMargins(left=.28, right=.28, top=.35, bottom=.4, header=.15, footer=.2)
    sheet.print_options.horizontalCentered = True
    sheet.oddFooter.right.text = "Стр. &P из &N"
    return save_with_results(book, [balances])
