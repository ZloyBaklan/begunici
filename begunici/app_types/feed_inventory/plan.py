"""Read-only animal bridge and one Decimal calculation for UI, stock and Excel."""
from calendar import monthrange
from copy import copy
from datetime import date
from decimal import Decimal
from io import BytesIO
from xml.etree import ElementTree as ET
from zipfile import ZipFile, ZIP_DEFLATED

from django.db.models import OuterRef, Subquery
from django.http import HttpResponse
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

from begunici.app_types.animals import feed_plan as legacy
from begunici.app_types.veterinary.vet_models import WeightRecord
from .seasonal import ALL_LABELS, SEASONS, classify, groups_for, remaining_days, season_on
from .models import FeedNorm, FeedProduct, FeedSettings
from .norm_history import norms_by_date


def number(value):
    result = format(value, "f")
    return result.rstrip("0").rstrip(".") if "." in result else result


def build_plan(as_of_date=None, place_ids=None, *, headcounts=None, include_unclassified=False):
    as_of_date = as_of_date or timezone.localdate()
    # Read revision before the rows: concurrent edits can only make this form
    # stale, never give older norm values a newer version accepted on save.
    settings = FeedSettings.objects.get(pk=1)
    season = season_on(as_of_date, settings.seasonal_from)
    groups = groups_for(season)
    unclassified_animals = []
    counts = dict.fromkeys(ALL_LABELS, 0)
    if headcounts is None:
        unclassified = 0
        for model in (legacy.Maker, legacy.Sheep, legacy.Ewe, legacy.Ram):
            queryset = legacy.get_active_feed_queryset(model)
            if place_ids is not None:
                queryset = queryset.filter(place_id__in=place_ids)
            if season and model in (legacy.Ewe, legacy.Ram):
                latest = WeightRecord.objects.filter(
                    tag_id=OuterRef("tag_id"), weight_date__lte=as_of_date, weight__gt=0,
                ).order_by("-weight_date", "-pk")
                queryset = queryset.annotate(feed_weight=Subquery(latest.values("weight")[:1]),
                                            weighed=Subquery(latest.values("weight_date")[:1]))
            for animal in queryset:
                if animal.birth_date and animal.birth_date > as_of_date:
                    continue
                if season:
                    weight = getattr(animal, "feed_weight", None)
                    if weight and animal.birth_date and animal.weighed < animal.birth_date:
                        weight = None
                    status = legacy.get_status_name(animal)
                    group = classify(model.__name__, status, weight, season)
                    if group:
                        counts[group] += 1
                        for other in SEASONS:
                            if other != season:
                                counts[classify(model.__name__, status, weight, other)] += 1
                else:
                    group = legacy.classify_feed_plan_animal(animal, as_of_date)
                    if group:
                        counts[group] += 1
                if not group:
                    unclassified += 1
                    if include_unclassified:
                        tag = animal.tag.tag_number
                        try:
                            url = reverse(f"animals:{model._meta.model_name}-detail", kwargs={"tag_number": tag})
                        except NoReverseMatch:
                            url = None
                        unclassified_animals.append({"tag": tag, "url": url, "type": model._meta.verbose_name})
    else:
        supplied, unclassified = headcounts
        counts.update(supplied)
    products = list(FeedProduct.objects.filter(plan_product__isnull=True))
    norms = {(n.product_id, n.group): n.per_head for n in FeedNorm.objects.all()}
    # The daily panel uses the effective rate. The editor and forecasts use the saved rate.
    effective = norms_by_date(as_of_date, as_of_date)[0][as_of_date] if season else norms
    days = monthrange(as_of_date.year, as_of_date.month)[1]
    year_end = date(as_of_date.year, 12, 31)
    year_days = (year_end - as_of_date).days + 1
    durations = remaining_days(as_of_date) if season else {None: year_days}
    sections = [(season, groups)]
    if season and headcounts is None:
        sections += [(other, groups_for(other)) for other in SEASONS if other != season]
    configured = {p.pk: any(norms.get((p.pk, group)) or effective.get((p.pk, group))
                            for _, labels in sections for group in labels)
                  for p in products}
    totals = dict.fromkeys(configured, Decimal(0))
    monthly = totals.copy()
    annual = totals.copy()
    missing = 0
    all_rows = []
    for key, labels in sections:
        for group, label in labels.items():
            cells = []
            for product in products:
                norm = norms.get((product.pk, group))
                forecast = (norm or Decimal(0)) * counts[group]
                daily = (effective.get((product.pk, group)) or Decimal(0)) * counts[group]
                if key == season:
                    totals[product.pk] += daily
                    monthly[product.pk] += forecast * days
                    missing += int(configured[product.pk] and norm is None and counts[group] > 0)
                annual[product.pk] += forecast * durations[key]
                cells.append({"product_id": product.pk, "product_name": product.name,
                              "has_norm": norm is not None and norm > 0, "column_has_norm": configured[product.pk],
                              "norm": "" if norm is None else number(norm),
                              "daily": number(daily), "monthly": number(forecast * days),
                              "yearly": number(forecast * durations[key])})
            all_rows.append({"group": group, "label": label, "count": counts[group], "cells": cells,
                             "season": key or "", "season_label": SEASONS.get(key, ""), "days": durations[key]})
    rows = [row for row in all_rows if row["group"] in groups]
    return {
        "season": season or "", "all_rows": all_rows, "seasons": SEASONS if season else {},
        "date": as_of_date.isoformat(), "date_label": as_of_date.strftime("%d.%m.%Y"),
        "month": legacy.MONTH_NAMES[as_of_date.month],
        "year": as_of_date.year, "days": days, "rows": rows,
        "year_end_label": year_end.strftime("%d.%m.%Y"), "year_days": year_days,
        "heads": sum(counts[g] for g in groups), "unclassified": unclassified, "missing": missing,
        **({"unclassified_animals": sorted(unclassified_animals, key=lambda animal: animal["tag"])}
           if include_unclassified else {}),
        "revision": settings.revision,
        "products": [{"id": p.pk, "name": p.name, "unit": p.get_unit_display(),
                      "has_norm": configured[p.pk],
                      "package": p.package, "daily": number(totals[p.pk]),
                      "monthly": number(monthly[p.pk]),
                      "yearly": number(annual[p.pk])} for p in products],
    }


def generate_workbook(plan=None, period="monthly", *, report_month=None):
    from openpyxl import load_workbook
    from openpyxl.utils import get_column_letter
    from .excel_report import add_month_report, configure_a4

    plan = plan or build_plan()
    if period not in {"monthly", "yearly"}:
        raise ValueError("Unknown feed plan period")
    yearly = period == "yearly"
    days = plan["year_days"] if yearly else plan["days"]
    workbook = load_workbook(legacy.get_template_path())
    sheet = workbook.active
    sheet.title = f"до конца {plan['year']} года" if yearly else f"кормовой план {plan['month']}"
    sheet["B3"] = "до конца года" if yearly else f"на {plan['month']}"
    sheet["E3"] = f"{plan['year']} г."
    entries = [r for r in plan["all_rows"] if r["days"]] if yearly else plan["rows"]
    total = max(18, 10 + len(entries))
    if total > 18:
        sheet.insert_rows(18, total - 18)
        for row in range(18, total):
            sheet.row_dimensions[row].height = sheet.row_dimensions[17].height
            for col in range(1, sheet.max_column + 1):
                sheet.cell(row, col)._style = copy(sheet.cell(17, col)._style)
    for row in range(10 + len(entries), total):
        sheet.row_dimensions[row].hidden = True
        for cell in sheet[row]:
            cell.value = None
    sheet.column_dimensions["A"].width = 45 if yearly else 37
    sheet[f"A{total + 2}"] = (f"Период: {plan['date_label']}–{plan['year_end_label']} включительно, {days} дн."
                    if yearly else f"По текущему поголовью на {plan['date']}. Прогноз на {days} дней.")
    sheet[f"A{total + 3}"] = f"Без категории: {plan['unclassified']}. Незаполненных норм при наличии голов: {plan['missing']}. Пустые нормы в итог не входят."
    if yearly:
        sheet[f"A{total + 4}"] = "Прогноз по текущему поголовью и нормам; будущие изменения состава стада не учитываются."
    cache = {}
    for i, product in enumerate(plan["products"]):
        col = 5 + 2 * i
        left, right = get_column_letter(col), get_column_letter(col + 1)
        # Extend the established two-column layout for user-created feed items.
        if col > 17:
            for row in range(6, total + 1):
                for offset in (0, 1):
                    sheet.cell(row, col + offset)._style = copy(sheet.cell(row, 17 + offset)._style)
            sheet.merge_cells(start_row=6, start_column=col, end_row=7, end_column=col + 1)
            sheet.column_dimensions[left].width = sheet.column_dimensions["Q"].width
            sheet.column_dimensions[right].width = sheet.column_dimensions["R"].width
        if plan["season"] and not product["has_norm"]:
            sheet.column_dimensions[left].hidden = sheet.column_dimensions[right].hidden = True
        sheet.cell(6, col, product["name"])
        sheet.cell(6, col).data_type = "s"  # User-entered names are never Excel formulas.
        sheet.cell(8, col, "на 1 голову / день")
        sheet.cell(8, col + 1, "на поголовье / до конца года" if yearly else "на поголовье / месяц")
        sheet.cell(9, col, product["unit"])
        sheet.cell(9, col + 1, product["unit"])
        sheet.column_dimensions[left].width = max(sheet.column_dimensions[left].width or 0, 11)
        sheet.column_dimensions[right].width = max(sheet.column_dimensions[right].width or 0, 14)
        for row, category in enumerate(entries, 10):
            cell = category["cells"][i]
            sheet[f"{left}{row}"] = Decimal(cell["norm"]) if cell["norm"] else None
            sheet[f"{right}{row}"] = f"=B{row}*{left}{row}*C{row}"
            sheet[f"{left}{row}"].number_format = "#,##0.000"
            sheet[f"{right}{row}"].number_format = "#,##0.000"
            cache[f"{right}{row}"] = cell[period]
        sheet[f"{right}{total}"] = f"=SUM({right}10:{right}{total-1})"
        sheet[f"{right}{total}"].number_format = "#,##0.000"
        cache[f"{right}{total}"] = product[period]
    for row, category in enumerate(entries, 10):
        label = category["label"]
        if yearly and category["season"]:
            label = f"{category['season_label']}: {label}"
        sheet[f"A{row}"] = label
        duration = category["days"] if yearly else days
        sheet[f"B{row}"], sheet[f"C{row}"] = category["count"], duration
        sheet[f"D{row}"] = f"=B{row}*C{row}"
        cache[f"D{row}"] = str(category["count"] * duration)
    sheet[f"B{total}"] = f"=SUM(B10:B{9 + len(plan['rows'])})"
    sheet[f"D{total}"] = f"=SUM(D10:D{total-1})"
    cache[f"B{total}"], cache[f"D{total}"] = str(plan["heads"]), str(plan["heads"] * days)
    workbook.calculation.fullCalcOnLoad = True
    workbook.calculation.forceFullCalc = True
    workbook.calculation.calcMode = "autoNoTable"
    workbook.calculation.iterate = True
    workbook.calculation.iterateCount = 100
    workbook.calculation.iterateDelta = .001
    configure_a4(sheet, f"A3:{get_column_letter(4 + 2 * len(plan['products']))}{total + (4 if yearly else 3)}")
    if report_month is not None:
        add_month_report(workbook, report_month)
    stream = BytesIO()
    workbook.save(stream)
    # openpyxl deliberately does not calculate. Supply values from the same plan
    # while retaining Excel formulas so previews and subsequent edits both work.
    output = BytesIO()
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    with ZipFile(stream) as source, ZipFile(output, "w", ZIP_DEFLATED) as target:
        for item in source.infolist():
            data = source.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                root = ET.fromstring(data)
                for cell in root.iter(ns + "c"):
                    if cell.get("r") in cache and cell.find(ns + "f") is not None:
                        value = cell.find(ns + "v")
                        if value is None:
                            value = ET.SubElement(cell, ns + "v")
                        value.text = cache[cell.get("r")]
                data = ET.tostring(root, encoding="utf-8", xml_declaration=True)
            target.writestr(item, data)
    output.seek(0)
    return output


def feed_plan_response(as_of_date=None, period="monthly"):
    plan = build_plan(as_of_date)
    report_month = date.fromisoformat(plan["date"]).replace(day=1) if period == "monthly" else None
    response = HttpResponse(generate_workbook(plan, period=period, report_month=report_month).getvalue(), content_type=
                            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    suffix = "_do_kontsa_goda" if period == "yearly" else ""
    response["Content-Disposition"] = f'attachment; filename="kormovoy_plan_{plan["date"]}{suffix}.xlsx"'
    return response
