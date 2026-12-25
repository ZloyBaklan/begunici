"""Print-ready monthly journal. Generated entirely in memory from Begunici records."""
from collections import defaultdict
from datetime import date
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter as col

from begunici.app_types.animals.feed_plan import MONTH_NAMES
from begunici.app_types.feed_inventory import barn_forecast, barns
from begunici.app_types.feed_inventory.excel_report import configure_a4
from begunici.app_types.feed_inventory.models import FeedProduct

from .feed_totals import GROUPS, ZERO, rations, report_groups, stock
from .models import FAMILIES, FARM_NAME, Item
from .xlsx import save_with_results


QUANTITY = "#,##0.000"
DATE = "dd.mm.yyyy"
LINE = Side(style="thin", color="444444")
FRAME = Border(left=LINE, right=LINE, top=LINE, bottom=LINE)
FILLS = {"head": "E8EEF1", "total": "E7EFE6", "missing": "FFF0D0"}


class Sheet:
    def __init__(self, book, name, widths, cache):
        self.ws = book.create_sheet(name)
        self.ws.sheet_view.showGridLines = False
        self.ws.sheet_view.zoomScale = 85
        self.last = len(widths)
        self.cache = {}
        cache.append(self.cache)
        for i, width in enumerate(widths, 1):
            self.ws.column_dimensions[col(i)].width = width

    def put(self, row, column, value=None, *, end=None, style="", fmt=None, align=None,
            size=10, height=None, formula=None):
        cell = self.ws.cell(row, column)
        if formula is not None:
            cell.value = "=" + formula
            self.cache[cell.coordinate] = value
        elif value is not None:
            if isinstance(value, str):
                cell.value = ILLEGAL_CHARACTERS_RE.sub("", value)
                cell.data_type = "s"  # Never execute supplier names or document numbers.
            else:
                cell.value = value
        cell.font = Font(name="Times New Roman", size=size, bold=style in {"head", "total", "title"})
        cell.alignment = Alignment(horizontal=align or ("right" if fmt == QUANTITY else "center"),
                                   vertical="center", wrap_text=not fmt, shrink_to_fit=bool(fmt))
        if style in FILLS:
            cell.fill = PatternFill("solid", fgColor=FILLS[style])
        if style in FILLS or style == "box":
            cell.border = FRAME
        if fmt:
            cell.number_format = fmt
        if end and end > column:
            self.ws.merge_cells(start_row=row, end_row=row, start_column=column, end_column=end)
        if height:
            self.ws.row_dimensions[row].height = height
        return cell

    def line(self, row, text, **kwargs):
        self.put(row, 1, text, end=self.last, **kwargs)

    def finish(self, freeze, repeat, single=False):
        self.ws.freeze_panes = freeze
        configure_a4(self.ws, f"A1:{col(self.last)}{self.ws.max_row}", repeat=repeat)
        if single:
            self.ws.page_setup.fitToHeight = 1
        self.ws.oddFooter.right.text = "&P / &N"


def _group_sheet(s, days, label, products, population, usage):
    put = s.put
    end = days[-1]
    last = s.last
    codes = max(3, last - 2)
    put(1, 1, "ВЕДОМОСТЬ № ______", end=codes-1, style="title", size=14, height=21)
    put(1, codes, "Форма № СП-20", end=last, align="right")
    put(2, codes, "ОКУД 0325053", end=last, align="right")
    put(4, 1, "учёта расхода кормов", end=codes-1, style="title", size=13, height=18)
    put(5, 1, f"за {MONTH_NAMES[end.month]} {end.year} года", end=codes-1, style="title", size=12, height=18)
    put(5, codes, "По дату включительно", end=last, style="head")
    put(6, codes, end, end=last, fmt=DATE, style="box")
    s.line(7, f"Организация    {FARM_NAME}", align="left")
    s.line(8, "Отделение (участок)   _________________________", align="left")
    s.line(9, "Ферма (цех)   ________________________________", align="left")
    s.line(10, "Бригада   ___________________________________", align="left")
    s.line(11, "Код синтетического и аналитического учёта (дебет)    _______________", align="right")
    s.line(12, label + "     •     Расход по нормам и поголовью каждого дня", style="title", size=12, height=19)
    put(13, 1, "Норма на голову в сутки", end=2, style="box", height=30)
    put(14, 1, "Единица измерения", end=2, style="box")
    put(15, 1, "Дата", style="head")
    put(15, 2, "Поголовье", style="head")
    put(15, 3, "Наименование кормов", end=last-1, style="head")
    put(16, 1, "Число", style="box", height=_height(products))
    put(16, 2, "гол.", style="box")
    put(17, 1, "Данные за день", end=2, style="head")
    put(17, 3, "Расход по нормам", end=last-1, style="head")
    for row in range(13, 18):
        put(row, last, "Подпись\nработника" if row == 16 else None, style="box")
    total = 18 + len(days)
    head_days = sum(sum(population[day].values()) for day in days)
    for row, day in enumerate(days, 18):
        put(row, 1, day, fmt=DATE, style="box")
        put(row, 2, sum(population[day].values()), style="box")
        put(row, last, style="box")
    put(total, 1, "Кормо-дни", style="total")
    put(total, 2, "Итого", style="total")
    put(total+1, 1, head_days, formula=f"SUM(B18:B{total-1})", style="box")
    put(total+1, 2, "Цена, руб.", style="box")
    put(total+2, 1, "Среднее поголовье", end=2, style="box")
    put(total+2, 3, Decimal(head_days) / len(days), formula=f"A{total+1}/COUNT(A18:A{total-1})",
        style="box", fmt="0.00")
    put(total+3, 1, "Сумма, руб. коп.", end=2, style="box")
    put(total+4, 1, "Счёт по кредиту", end=2, style="box")
    for i, product in enumerate(products, 3):
        ration = usage[product.pk]
        uniform = len(ration.rates) == 1 and not ration.incomplete
        if ration.incomplete:
            norm = "Частично" if ration.rates else "Нет нормы"
        elif uniform:
            norm = next(iter(ration.rates))
        else:
            norm = "Разные" if ration.rates else None
        put(13, i, norm, style="missing" if ration.incomplete else "box", fmt=QUANTITY if uniform else None)
        put(14, i, product.get_unit_display(), style="box")
        put(16, i, product.name, style="box")
        letter = col(i)
        for row, day in enumerate(days, 18):
            formula = f"$B{row}*{letter}$13" if uniform else None
            cell = put(row, i, ration.daily[day], formula=formula, fmt=QUANTITY,
                       style="missing" if day in ration.incomplete else "box")
            if not uniform and ration.detail[day]:
                details = []
                for category, heads, rate in ration.detail[day]:
                    norm = ("нет нормы" if rate is None else
                            "× " + format(rate, "f").replace(".", ",") + " " + product.get_unit_display())
                    details.append(f"{category} · {heads} гол. {norm}")
                cell.comment = Comment("\n".join(details), "Сервис", width=340, height=42 * len(details))
        put(total, i, ration.total, formula=f"SUM({letter}18:{letter}{total-1})", fmt=QUANTITY,
            style="missing" if ration.incomplete else "total")
        for r in (total+1, total+3, total+4):
            put(r, i, style="box")
    s.line(total+5, "Если нормы различаются, в примечаниях к ячейкам показан расчёт по кормовым группам.",
           align="left", height=25)
    if any(r.incomplete for r in usage.values()):
        s.line(total+6, "Выделенные ячейки неполны. В итог вошли только заданные нормы.", style="missing", height=24)
    s.line(total+7, "Зоотехник    ________________________             Технолог    ________________________", height=23)
    s.line(total+9, "Ведомость проверил    ________________________________________________________", height=21)
    s.finish("C18", "12:17", single=True)
    if len(products) <= 9:
        s.ws.page_setup.orientation = s.ws.ORIENTATION_PORTRAIT


def _height(products):
    # Excel limits row heights to 409 points.
    return min(400, max(45, max((len(p.name) // 12 + 1) * 13 for p in products)))


def _summary(s, days, products, usage, ledger, received_row, groups):
    put = s.put
    put(1, 1, FARM_NAME, end=s.last, align="left", style="title", size=12, height=18)
    s.line(4, "ОТЧЕТ", style="title", size=16, height=23)
    s.line(5, "по расходу кормов", style="title", size=13, height=20)
    s.line(6, f"с {days[0]:%d.%m.%Y} по {days[-1]:%d.%m.%Y}", size=12, height=18)
    split = 3 + len(products)
    put(10, 1, "Группа животных", end=2, style="head", height=29)
    put(10, 3, "Поступило в хозяйство", end=split-1, style="head")
    put(10, split, "Расход по нормам", end=s.last, style="head")
    put(11, 1, "Единица измерения", end=2, style="box")
    put(12, 1, "Наименование корма", end=2, style="box", height=_height(products))
    for row, (_, label) in enumerate(groups.values(), 13):
        put(row, 1, label, end=2, style="box", align="left", height=23)
    total = 13 + len(groups)
    put(total, 1, "Итого по хозяйству", end=2, style="total", align="left", height=23)
    for j, p in enumerate(products):
        incomplete = any(usage[k][p.pk].incomplete for k in groups)
        for i in (3+j, split+j):
            put(11, i, p.get_unit_display(), style="box")
            put(12, i, p.name, style="box")
        for row, (key, (name, _)) in enumerate(groups.items(), 13):
            put(row, 3+j, style="box")
            ration = usage[key][p.pk]
            put(row, split+j, ration.total, formula=f"'{name}'!{col(3+j)}{18+len(days)}",
                fmt=QUANTITY, style="missing" if ration.incomplete else "box")
        put(total, 3+j, ledger.incoming(p.pk), formula=f"'Отчет о движ. ТМЦ'!{col(7+2*j)}{received_row}",
            fmt=QUANTITY, style="total")
        letter = col(split+j)
        put(total, split+j, sum((usage[k][p.pk].total for k in groups), ZERO),
            formula=f"SUM({letter}13:{letter}{total-1})", fmt=QUANTITY, style="missing" if incomplete else "total")
    s.line(total+2, "Приход показан по хозяйству. Поставки в овчарни и возвраты на склад исключены.", align="left", height=25)
    s.line(total+3, "Расход рассчитан по нормам и поголовью. Остатки по документам приведены на последнем листе.",
           align="left", height=28)
    if any(r.incomplete for group in usage.values() for r in group.values()):
        s.line(total+4, "Часть норм отсутствует. Выделенные итоги учитывают только заданные нормы кормления.",
               style="missing", height=25)
    s.line(total+7, "Отчёт составил    ________________________    ________________________", align="left", height=23)
    s.finish("C13", "10:12", single=True)


def _movements(s, days, products, usage, ledger, received_row, groups):
    put = s.put
    last = s.last
    s.line(1, "Форма № МХ-20а     •     ОКУД 0335021", align="right")
    s.line(5, FARM_NAME, align="left", style="title", size=12, height=20)
    s.line(9, "Отчётный период", style="title")
    s.line(10, f"с {days[0]:%d.%m.%Y} по {days[-1]:%d.%m.%Y}", size=12, height=20)
    s.line(13, "ОТЧЕТ О ДВИЖЕНИИ ТОВАРНО-МАТЕРИАЛЬНЫХ ЦЕННОСТЕЙ", style="title", size=14, height=25)
    put(15, 1, "№", style="head", height=_height(products))
    put(15, 2, "Документ", end=3, style="head")
    put(15, 4, "Товарно-материальные ценности", end=6, style="head")
    put(15, last, "Примечание", style="head")
    put(16, 1, "Единица измерения", end=6, style="box")
    put(17, 1, "п/п", style="head", height=30)
    put(17, 2, "Номер", style="head")
    put(17, 3, "Дата", style="head")
    put(17, 4, "Поставщик или получатель", end=6, style="head")
    for i in range(1, last+1):
        put(18, i, i, style="box")
    spent_row = received_row + 2 + len(groups)
    titles = {
        19: "Остаток на начало периода",
        received_row: "Итого приход",
        spent_row: "Итого расход по нормам",
        spent_row+1: "Расход по документам",
        spent_row+2: "Списания по актам",
        spent_row+3: "Остаток по расчёту",
        spent_row+4: "Остаток на конец по документам",
    }
    for row, title in titles.items():
        put(row, 1, title, end=6, style="total" if row in (19, received_row, spent_row, spent_row+4) else "box",
            align="left", height=20)
    s.line(20, "Приход", style="head", align="left")
    for row, ((_, day, number, supplier), lines) in enumerate(ledger.receipts.items(), 21):
        height = max(24, 13 * (1 + max(len(number)//14, len(supplier)//39)))
        put(row, 1, row-20, style="box", height=height)
        put(row, 2, number, style="box")
        put(row, 3, day, fmt=DATE, style="box")
        put(row, 4, supplier, end=6, style="box", align="left")
        for j, p in enumerate(products):
            put(row, 7+2*j, lines.get(p.pk), fmt=QUANTITY, style="box")
            put(row, 8+2*j, style="box")
        put(row, last, style="box")
    if not ledger.receipts:
        s.line(21, "За период нет действующих поступлений.", align="left")
    s.line(received_row+1, "Расход по нормам", style="head", align="left")
    for row, (_, label) in enumerate(groups.values(), received_row+2):
        put(row, 1, label, end=6, style="box", align="left")
    for j, p in enumerate(products):
        i = 7+2*j
        letter = col(i)
        incomplete = any(usage[k][p.pk].incomplete for k in groups)
        put(15, i, p.name, end=i+1, style="head")
        put(16, i, p.get_unit_display(), end=i+1, style="box")
        put(17, i, "Количество", style="head")
        put(17, i+1, "Сумма, руб. коп.", style="head")
        put(19, i, ledger.opening[p.pk], style="total", fmt=QUANTITY)
        put(received_row, i, ledger.incoming(p.pk), style="total", fmt=QUANTITY,
            formula=f"SUM({letter}21:{letter}{received_row-1})" if ledger.receipts else None)
        for row, (key, (name, _)) in enumerate(groups.items(), received_row+2):
            ration = usage[key][p.pk]
            put(row, i, ration.total, formula=f"'{name}'!{col(3+j)}{18+len(days)}", fmt=QUANTITY,
                style="missing" if ration.incomplete else "box")
            put(row, i+1, style="box")
        estimated = sum((usage[k][p.pk].total for k in groups), ZERO)
        put(spent_row, i, estimated, formula=f"SUM({letter}{received_row+2}:{letter}{spent_row-1})",
            fmt=QUANTITY, style="missing" if incomplete else "total")
        put(spent_row+1, i, ledger.used[p.pk], style="box", fmt=QUANTITY)
        put(spent_row+2, i, ledger.written_off[p.pk], style="box", fmt=QUANTITY)
        estimate_style = "missing" if incomplete else "box"
        for offset, usage_row, qty in ((3, spent_row, ledger.closing(p.pk) + ledger.used[p.pk] - estimated),
                                       (4, spent_row+1, ledger.closing(p.pk))):
            put(spent_row+offset, i, qty, style=estimate_style if offset == 3 else "total", fmt=QUANTITY,
                formula=f"{letter}19+{letter}{received_row}-{letter}{usage_row}-{letter}{spent_row+2}")
        for row in titles:
            put(row, i+1, style="box")
    s.line(spent_row+6, "Остатки охватывают склад и овчарни. В расчёте расход по нормам заменяет расход по документам. "
           "Списания по актам учтены в обоих остатках.", align="left", height=30)
    if any(r.incomplete for group in usage.values() for r in group.values()):
        s.line(spent_row+7, "Выделенные значения рассчитаны по неполным нормам. Расчётный остаток может быть завышен.",
               style="missing", height=22)
    s.line(spent_row+9, "Материально ответственное лицо    _____________________________", align="left", height=23)
    s.line(spent_row+11, "Отчёт проверил и принял    __________________________________", align="left", height=23)
    s.finish("G19", "15:18")


def _feed_columns():
    # A ration is set per basic feed, never per pack. Only use the name of
    # a 1C card if the whole column is that card in the same quantity units.
    products = list(FeedProduct.objects.filter(plan_product__isnull=True).order_by("pk"))
    parents = set(FeedProduct.objects.filter(plan_product__isnull=False).values_list("plan_product_id", flat=True))
    links = defaultdict(list)
    for item in Item.objects.filter(active=True, family="feed", group=FAMILIES["feed"]):
        links[item.local_id].append(item)
    for product in products:
        if product.pk not in parents and len(links[product.pk]) == 1:
            card = links[product.pk][0]
            if (card.local_unit == product.unit and card.xml_quantity == card.local_quantity
                    and card.unit.strip(".") == product.get_unit_display().strip(".") and card.name):
                product.name = card.name
    return products


def build_feed_report(month: date) -> bytes:
    today = timezone.localdate()
    if month.day != 1 or month > today:
        raise ValidationError("Выберите текущий или прошедший месяц.")
    days = barn_forecast.dates(month, min(barns.month_end(month), today))
    products = _feed_columns()
    if not products:
        raise ValidationError("В справочнике кормов нет позиций.")
    counts, usage = rations(days, products)
    groups = report_groups(month)
    if "unknown" in counts:
        groups["unknown"] = ("Без взвешивания", "Без взвешивания")
    ledger = stock(month, days[-1])
    if groups.keys() != GROUPS.keys():
        # Do not report untracked pasture as missing. Never hide a real stock movement.
        included = [p for p in products if any(usage[k][p.pk].rates for k in groups)
                    or ledger.opening[p.pk] or ledger.used[p.pk] or ledger.written_off[p.pk]
                    or any(line.get(p.pk) for line in ledger.receipts.values())]
        if included:
            products = included

    book = Workbook()
    book.remove(book.active)
    caches = []
    count = len(products)
    received_row = 21 + max(1, len(ledger.receipts))
    summary = Sheet(book, "Отчет по кормам", [17, 16] + [14] * (2*count), caches)
    _summary(summary, days, products, usage, ledger, received_row, groups)
    for key, (name, label) in groups.items():
        s = Sheet(book, name, [15, 15] + [14] * count + [16], caches)
        _group_sheet(s, days, label, products, counts[key], usage[key])
    movement = Sheet(book, "Отчет о движ. ТМЦ", [6, 18, 14, 21, 14, 10] + [15, 12] * count + [19], caches)
    _movements(movement, days, products, usage, ledger, received_row, groups)
    return save_with_results(book, caches)
