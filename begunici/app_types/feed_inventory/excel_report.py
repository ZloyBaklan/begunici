"""Printable feed reports built from the same saved numbers as the dashboard."""
from decimal import Decimal
from io import BytesIO

from django.http import HttpResponse
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.page import PageMargins

from begunici.app_types.animals.feed_plan import MONTH_NAMES

from . import barns
from .historical_norms import historical_norms
from .models import FeedCalendarDay, FeedCalendarMonth

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
DATE_FORMAT = "dd.mm.yyyy"
QUANTITY_FORMAT = "#,##0.000"
SOURCE_LABELS = {"estimated": "Расчёт", "reconciled": "Среднее по сверке", "unknown": "Нет данных"}


def configure_a4(sheet, area, *, repeat=None):
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
    sheet.page_setup.orientation = sheet.ORIENTATION_LANDSCAPE
    sheet.page_setup.scale = None
    sheet.page_setup.id = None
    sheet.page_setup.fitToWidth = 1
    sheet.page_setup.fitToHeight = 0
    sheet.page_margins = PageMargins(left=.28, right=.28, top=.32, bottom=.32, header=.12, footer=.12)
    sheet.print_options.horizontalCentered = True
    sheet.print_options.gridLines = False
    sheet.print_area = area
    if repeat:
        sheet.print_title_rows = repeat


def _make_sheet(workbook, name, title, caption, headers, widths, values, *, numerical=(), dates=(), wide_text=()):
    sheet = workbook.create_sheet(name)
    sheet.sheet_view.showGridLines = False
    sheet.cell(2, 1, title).font = Font(name="Calibri", size=14, bold=True, color="233B50")
    sheet.cell(3, 1, caption).font = Font(name="Calibri", size=10, italic=True, color="455D70")
    end_col = get_column_letter(len(headers))
    for col, (heading, width) in enumerate(zip(headers, widths), 1):
        col_name = get_column_letter(col)
        sheet.column_dimensions[col_name].width = width
        sheet.cell(2, col).border = Border(bottom=Side(style="thin", color="C8D6E4"))
        cell = sheet.cell(4, col, heading)
        cell.font = Font(name="Calibri", size=10, bold=True, color="233B50")
        cell.fill = PatternFill("solid", fgColor="EAF0F7")
        cell.alignment = Alignment(horizontal="center", vertical="center")
    sheet.row_dimensions[4].height = 16
    for row, data in enumerate(values, 5):
        row_height = 14
        for col, value in enumerate(data, 1):
            cell = sheet.cell(row, col, value)
            cell.font = Font(name="Calibri", size=10, color="253341")
            cell.alignment = Alignment(horizontal="right" if col in numerical else "left",
                                       vertical="center", wrap_text=col in wide_text)
            if isinstance(value, str):
                cell.data_type = "s"
            if col in numerical:
                cell.number_format = QUANTITY_FORMAT
            elif col in dates:
                cell.number_format = DATE_FORMAT
            if col in wide_text and isinstance(value, str) and len(value) > widths[col - 1] - 4:
                row_height = max(row_height, 28)
        sheet.row_dimensions[row].height = row_height
    if sheet.max_row > 16:
        sheet.freeze_panes = "A5"
    configure_a4(sheet, f"A2:{end_col}{sheet.max_row}", repeat="2:4")
    return sheet


def _amount(value):
    return None if value is None else Decimal(value)


def add_month_report(workbook, month, *, include_norms=False):
    snapshot = FeedCalendarMonth.objects.filter(pk=month).first()
    caption = f"{MONTH_NAMES[month.month].capitalize()} {month.year}"
    coverage = (f"Данные по {snapshot.through:%d.%m.%Y}. Дней с учтённым расходом: {snapshot.recorded_days}."
                if snapshot else "Нет сохранённых итогов.")
    monthly_rows = ((row["name"], row["unit"], *(_amount(row[key]) for key in ("plan", "actual", "plan_daily", "actual_daily")))
                    for row in (snapshot.rows if snapshot else ()))
    _make_sheet(workbook, "Сводка расхода", f"Расход кормов за месяц: {caption}", coverage,
                ("Корм", "Ед.", "План за месяц", "Факт за месяц", "Средний план / день", "Средний факт / день"),
                (33, 8, 18, 18, 22, 22), monthly_rows, numerical=(3, 4, 5, 6), wide_text=(1,))

    def daily_rows():
        for item in FeedCalendarDay.objects.filter(day__range=(month, barns.month_end(month))).order_by("day"):
            for barn in item.barns:
                for row in barn["rows"]:
                    yield (item.day, barn["number"], row["name"], row["unit"],
                           _amount(row["plan"]), _amount(row["actual"]), _amount(row["shortage"]), SOURCE_LABELS[barn["source"]])

    _make_sheet(workbook, "Расход по дням", f"Расход по овчарням: {caption}", coverage,
                ("Дата", "Овчарня", "Корм", "Ед.", "План", "Факт", "Не хватило", "Источник факта"),
                (14, 11, 30, 8, 13, 13, 13, 22), daily_rows(), numerical=(5, 6, 7), dates=(1,), wide_text=(3,))
    if include_norms:
        rates = historical_norms(month)
        norm_rows = ((period["start"], period["end"], row["label"], cell["name"], cell["unit"], period["value"])
                     for row in rates["rows"] for cell in row["cells"] for period in cell["intervals"])
        _make_sheet(workbook, "Нормы по датам", f"Нормы кормления: {caption}", "Количество корма на одну голову в сутки.",
                    ("Действует с", "Действует по", "Группа животных", "Корм", "Ед.", "Норма"),
                    (15, 15, 42, 30, 8, 13), norm_rows, numerical=(6,), dates=(1, 2), wide_text=(3, 4))


def historical_feed_response(month):
    workbook = Workbook()
    workbook.remove(workbook.active)
    workbook.calculation.calcMode = "autoNoTable"
    workbook.calculation.iterate = True
    workbook.calculation.iterateCount = 100
    workbook.calculation.iterateDelta = .001
    add_month_report(workbook, month, include_norms=True)
    stream = BytesIO()
    workbook.save(stream)
    response = HttpResponse(stream.getvalue(), content_type=XLSX_MIME)
    response["Content-Disposition"] = f'attachment; filename="kormovoy_plan_{month:%Y-%m}.xlsx"'
    return response
