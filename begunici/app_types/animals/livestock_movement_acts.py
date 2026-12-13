import calendar
from bisect import bisect_right
from collections import defaultdict
from copy import copy
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO
from operator import itemgetter
from pathlib import Path
from urllib.parse import quote

from django.conf import settings
from django.db.models import F
from django.http import HttpResponse
from django.utils import timezone

from begunici.app_types.veterinary.vet_models import StatusHistory, WeightRecord

from .excel_act_layout import ensure_merged_cell_width
from .models import ARCHIVE_STATUS_NAMES, ArchiveAct, Ewe, Lambing, Maker, Ram, Sheep


TEMPLATE_FILENAME = "sp-51.xlsx"

DATA_ROWS = {
    "sheep": 19,
    "maker": 20,
    "ram_current": 21,
    "ram_previous": 22,
    "ram_old": 23,
    "ewe_current": 24,
    "ewe_previous": 25,
    "ewe_old": 26,
    "progeny": 27,
}

ARCHIVE_STATUS_COLUMNS = {
    "Реализация в живом весе": "AD",
    "Вынужденная прирезка": "AF",
    "Убой на мясо": "AH",
    "Падеж": "AJ",
}

ARCHIVE_MASS_COLUMNS = {
    "Реализация в живом весе": "AE",
    "Вынужденная прирезка": "AG",
    "Убой на мясо": "AI",
    "Падеж": "AK",
}

ANIMAL_MODELS = (
    ("Maker", Maker),
    ("Ram", Ram),
    ("Ewe", Ewe),
    ("Sheep", Sheep),
)

MONTH_NAMES = {
    1: "январь",
    2: "февраль",
    3: "март",
    4: "апрель",
    5: "май",
    6: "июнь",
    7: "июль",
    8: "август",
    9: "сентябрь",
    10: "октябрь",
    11: "ноябрь",
    12: "декабрь",
}

MONTH_NAMES_GENITIVE = {
    1: "января",
    2: "февраля",
    3: "марта",
    4: "апреля",
    5: "мая",
    6: "июня",
    7: "июля",
    8: "августа",
    9: "сентября",
    10: "октября",
    11: "ноября",
    12: "декабря",
}


def get_template_path():
    return (
        Path(settings.BASE_DIR)
        / "begunici"
        / "app_types"
        / "animals"
        / "excel_templates"
        / TEMPLATE_FILENAME
    )


def month_end_date(year, month):
    return date(year, month, calendar.monthrange(year, month)[1])


def normalize_date(value):
    if not value:
        return None
    if hasattr(value, "date"):
        if timezone.is_aware(value):
            return timezone.localtime(value).date()
        return value.date()
    return value


def get_report_act_date(year, month):
    today = timezone.localdate()
    period_start = date(year, month, 1)
    period_end = month_end_date(year, month)
    if period_start <= today <= period_end:
        return today
    return period_end


def get_all_animals():
    animals = []
    for animal_type, model in ANIMAL_MODELS:
        queryset = model.objects.select_related("tag", "animal_status").all()
        animals.extend((animal_type, animal) for animal in queryset)
    return animals


def build_status_history_map(tag_ids):
    history_map = defaultdict(list)
    histories = (
        StatusHistory.objects.select_related("old_status", "new_status")
        .filter(tag_id__in=tag_ids)
        .order_by("tag_id", "change_date", "id")
    )
    for history in histories:
        history_map[history.tag_id].append(history)
    return history_map


def get_latest_archive_events(tag_ids=None, *, history_map=None, acts_only=False):
    """Select one exit per tag across all dates, preferring acts to status history."""
    if tag_ids is not None:
        tag_ids = set(tag_ids)
        if not tag_ids:
            return []

    acts = ArchiveAct.objects.all()
    if tag_ids is not None:
        acts = acts.filter(tag_id__in=tag_ids)
    acts = acts.order_by("tag_id", "-status_date", "-updated_at", "-id").values(
        "tag_id", "status_name", "status_date",
    )
    latest_events = {}
    tags_with_acts = set()
    for act in acts:
        tag_id = act["tag_id"]
        tags_with_acts.add(tag_id)
        if act["status_date"] and act["status_name"] in ARCHIVE_STATUS_NAMES:
            latest_events.setdefault(tag_id, (tag_id, act["status_name"], act["status_date"]))

    if not acts_only:
        if history_map is None:
            histories = (
                StatusHistory.objects.filter(new_status__status_type__in=ARCHIVE_STATUS_NAMES)
                .exclude(old_status_id=F("new_status_id"))
                .exclude(tag_id__in=tags_with_acts)
                .select_related("new_status")
                .order_by("tag_id", "-change_date", "-id")
            )
            if tag_ids is not None:
                histories = histories.filter(tag_id__in=tag_ids)
        else:
            # build_status_history_map keeps each tag's history in chronological order.
            histories = (history for rows in history_map.values() for history in reversed(rows))

        for history in histories:
            tag_id = history.tag_id
            if tag_id in tags_with_acts or tag_id in latest_events:
                continue
            if tag_ids is not None and tag_id not in tag_ids:
                continue
            status_name = history.new_status.status_type if history.new_status else ""
            history_date = normalize_date(history.change_date)
            if (status_name in ARCHIVE_STATUS_NAMES and history_date
                    and history.old_status_id != history.new_status_id):
                latest_events[tag_id] = (tag_id, status_name, history_date)

    return [latest_events[tag_id] for tag_id in sorted(latest_events)]


def build_archive_dates_map(tag_ids, history_map, *, archive_events=None):
    if archive_events is None:
        archive_events = get_latest_archive_events(tag_ids, history_map=history_map)
    return {tag_id: [archive_date] for tag_id, _status, archive_date in archive_events}


def get_status_name_on_date(animal, history_map, as_of_date):
    tag_id = animal.tag_id
    latest_history = None
    for history in history_map.get(tag_id, []):
        history_date = normalize_date(history.change_date)
        if history_date and history_date <= as_of_date:
            latest_history = history
        elif history_date and history_date > as_of_date:
            break

    if latest_history:
        return latest_history.new_status.status_type if latest_history.new_status else ""

    return animal.animal_status.status_type if animal.animal_status else ""


def is_active_on_date(animal, history_map, archive_dates_map, as_of_date):
    if animal.birth_date and animal.birth_date > as_of_date:
        return False

    tag_id = animal.tag_id
    archive_dates = archive_dates_map.get(tag_id, [])
    if archive_dates and as_of_date < min(archive_dates):
        return True
    current_status_name = animal.animal_status.status_type if animal.animal_status else ""

    if animal.is_archived or current_status_name in ARCHIVE_STATUS_NAMES:
        if not archive_dates:
            return False
        if any(archive_date <= as_of_date for archive_date in archive_dates):
            return False
        return True

    latest_history = None
    for history in history_map.get(tag_id, []):
        history_date = normalize_date(history.change_date)
        if history_date and history_date <= as_of_date:
            latest_history = history
        elif history_date and history_date > as_of_date:
            break

    if latest_history:
        status_name = latest_history.new_status.status_type if latest_history.new_status else ""
        return status_name not in ARCHIVE_STATUS_NAMES

    if archive_dates and min(archive_dates) > as_of_date:
        return True

    if archive_dates and min(archive_dates) <= as_of_date:
        return False

    return current_status_name not in ARCHIVE_STATUS_NAMES


def build_sheep_first_lambing_map():
    first_lambings = {}
    lambings = (
        Lambing.objects.select_related("sheep__tag")
        .filter(sheep_id__isnull=False, actual_lambing_date__isnull=False)
        .exclude(completion_type__in=Lambing.NON_PRODUCTIVE_COMPLETION_TYPES)
        .order_by("sheep_id", "actual_lambing_date", "id")
    )
    for lambing in lambings:
        first_lambings.setdefault(lambing.sheep_id, lambing)
    return first_lambings


def was_sheep_ewe_on_date(animal, as_of_date, sheep_first_lambing_map):
    first_lambing = sheep_first_lambing_map.get(animal.id)
    if not first_lambing or not first_lambing.actual_lambing_date:
        return False

    mother_category = first_lambing.mother_category_at_start
    if not mother_category:
        # Legacy fallback matches existing monthly breeding act logic:
        # the first regular lambing of a mother is treated as a first lambing.
        mother_category = Lambing.MOTHER_CATEGORY_EWE

    return (
        mother_category == Lambing.MOTHER_CATEGORY_EWE
        and as_of_date < first_lambing.actual_lambing_date
    )


def is_unweaned_progeny(animal_type, animal, as_of_date):
    if animal_type not in {"Ram", "Ewe"}:
        return False
    weaning_date = normalize_date(animal.date_otbivka)
    return not weaning_date or as_of_date < weaning_date


def get_year_group(prefix, birth_date, report_year):
    if not birth_date:
        return f"{prefix}_old"
    if birth_date.year == report_year:
        return f"{prefix}_current"
    if birth_date.year == report_year - 1:
        return f"{prefix}_previous"
    return f"{prefix}_old"


def classify_animal_group(animal_type, animal, as_of_date, report_year, sheep_first_lambing_map):
    if is_unweaned_progeny(animal_type, animal, as_of_date):
        return "progeny"

    if animal_type == "Maker":
        return "maker"
    if animal_type == "Ram":
        return get_year_group("ram", animal.birth_date, report_year)
    if animal_type == "Ewe":
        return get_year_group("ewe", animal.birth_date, report_year)
    if animal_type == "Sheep":
        if was_sheep_ewe_on_date(animal, as_of_date, sheep_first_lambing_map):
            return get_year_group("ewe", animal.birth_date, report_year)
        return "sheep"
    return None


def get_archive_events_for_period(archive_events, period_start, period_end):
    # Filter only after selecting the latest event across the complete history.
    return [event for event in archive_events if period_start <= event[2] <= period_end]


def increment(counter, group_key, amount=1):
    if group_key:
        counter[group_key] += amount


def build_weight_history_map(tag_ids, through_date):
    weights = defaultdict(list)
    records = (
        WeightRecord.objects.filter(tag_id__in=tag_ids, weight_date__lte=through_date)
        .order_by("tag_id", "weight_date", "id")
        .values_list("tag_id", "weight_date", "weight")
    )
    for tag_id, weight_date, weight in records.iterator():
        weights[tag_id].append((weight_date, weight))
    return weights


@dataclass
class MovementMass:
    kg: Decimal = Decimal(0)
    measured: int = 0


def build_livestock_movement_group(year, month):
    period_start = date(year, month, 1)
    period_end = month_end_date(year, month)
    act_date = get_report_act_date(year, month)
    effective_period_end = min(period_end, act_date)
    begin_snapshot_date = period_start - timedelta(days=1)

    animals = get_all_animals()
    tag_ids = [animal.tag_id for _, animal in animals if animal.tag_id]
    animal_by_tag_id = {
        animal.tag_id: (animal_type, animal)
        for animal_type, animal in animals
        if animal.tag_id
    }
    history_map = build_status_history_map(tag_ids)
    latest_archive_events = get_latest_archive_events(tag_ids, history_map=history_map)
    archive_dates_map = build_archive_dates_map(
        tag_ids, history_map, archive_events=latest_archive_events,
    )
    sheep_first_lambing_map = build_sheep_first_lambing_map()
    archive_events = get_archive_events_for_period(
        latest_archive_events,
        period_start,
        effective_period_end,
    )
    archived_tag_ids_in_period = {tag_id for tag_id, _, _ in archive_events}
    weight_history = build_weight_history_map(tag_ids, effective_period_end)

    counts = {
        "beginning": defaultdict(int),
        "incoming_groups": defaultdict(int),
        "outgoing_groups": defaultdict(int),
        "archive": defaultdict(lambda: defaultdict(int)),
        "ending": defaultdict(int),
    }
    masses = defaultdict(lambda: defaultdict(MovementMass))

    def record_mass(movement, group_key, animal, event_date):
        if not group_key:
            return
        records = weight_history.get(animal.tag_id, ())
        index = bisect_right(records, event_date, key=itemgetter(0))
        if not index:
            return
        weight_date, weight = records[index - 1]
        if animal.birth_date and weight_date < animal.birth_date:
            return
        total = masses[movement][group_key]
        total.kg += weight
        total.measured += 1

    def record_movement(movement, group_key, animal, event_date):
        increment(counts[movement], group_key)
        record_mass(movement, group_key, animal, event_date)

    for animal_type, animal in animals:
        if not animal.tag_id:
            continue

        active_at_beginning = is_active_on_date(
            animal,
            history_map,
            archive_dates_map,
            begin_snapshot_date,
        )
        active_at_end = is_active_on_date(
            animal,
            history_map,
            archive_dates_map,
            effective_period_end,
        )

        beginning_group = None
        ending_group = None

        if active_at_beginning and (not animal.birth_date or animal.birth_date <= begin_snapshot_date):
            beginning_group = classify_animal_group(
                animal_type,
                animal,
                begin_snapshot_date,
                year,
                sheep_first_lambing_map,
            )
            record_movement("beginning", beginning_group, animal, begin_snapshot_date)

        if active_at_end and (not animal.birth_date or animal.birth_date <= effective_period_end):
            ending_group = classify_animal_group(
                animal_type,
                animal,
                effective_period_end,
                year,
                sheep_first_lambing_map,
            )
            record_movement("ending", ending_group, animal, effective_period_end)

        born_in_period = animal.birth_date and period_start <= animal.birth_date <= effective_period_end
        if born_in_period:
            birth_group = classify_animal_group(
                animal_type, animal, animal.birth_date, year, sheep_first_lambing_map,
            )
            record_movement("incoming_groups", birth_group, animal, animal.birth_date)

        if animal_type in {"Ram", "Ewe"}:
            weaning_date = normalize_date(animal.date_otbivka)
            if (weaning_date and period_start <= weaning_date <= effective_period_end
                    and (not animal.birth_date or animal.birth_date < weaning_date)):
                before_weaning = weaning_date - timedelta(days=1)
                # Include a transfer before a same-day exit, but not after an earlier exit.
                if is_active_on_date(animal, history_map, archive_dates_map, before_weaning):
                    from_group = classify_animal_group(
                        animal_type, animal, before_weaning, year, sheep_first_lambing_map,
                    )
                    to_group = classify_animal_group(
                        animal_type, animal, weaning_date, year, sheep_first_lambing_map,
                    )
                    if from_group != to_group:
                        record_movement("outgoing_groups", from_group, animal, weaning_date)
                        record_movement("incoming_groups", to_group, animal, weaning_date)
            continue

        if born_in_period:
            continue

        if animal.tag_id in archived_tag_ids_in_period:
            continue

        if active_at_beginning and active_at_end and beginning_group and ending_group and beginning_group != ending_group:
            first_lambing_date = sheep_first_lambing_map[animal.id].actual_lambing_date
            record_movement("outgoing_groups", beginning_group, animal, first_lambing_date)
            record_movement("incoming_groups", ending_group, animal, first_lambing_date)

    for tag_id, status_name, archive_date in archive_events:
        animal_info = animal_by_tag_id.get(tag_id)
        if not animal_info:
            continue
        animal_type, animal = animal_info
        archive_group = classify_animal_group(
            animal_type,
            animal,
            archive_date,
            year,
            sheep_first_lambing_map,
        )
        if not status_name:
            status_name = animal.animal_status.status_type if animal.animal_status else ""
        if status_name in ARCHIVE_STATUS_COLUMNS:
            counts["archive"][archive_group][status_name] += 1
            record_mass(status_name, archive_group, animal, archive_date)

    return {
        "year": year,
        "month": month,
        "period_start": period_start,
        "period_end": period_end,
        "effective_period_end": effective_period_end,
        "act_date": act_date,
        "counts": counts,
        "masses": masses,
    }


def set_count_cell(sheet, cell, value, blank_zero=False):
    if blank_zero and not value:
        sheet[cell] = ""
    else:
        sheet[cell] = int(value or 0)


def set_mass_cell(cell, head_count, *totals):
    measured = sum(total.measured for total in totals)
    cell.value = mass = sum(total.kg for total in totals) if measured else None
    if 0 < measured < head_count:
        suffix = f" ({measured} г. из {head_count})"
        digits = "0" if mass == mass.to_integral_value() else "0.00"
        cell.number_format = f'{digits}"{suffix}"'
        alignment = copy(cell.alignment)
        alignment.horizontal = "center"
        alignment.wrap_text = False
        alignment.shrink_to_fit = True
        cell.alignment = alignment
        ensure_merged_cell_width(cell.parent, cell, max(12, (len(str(mass)) + len(suffix)) * 0.68))


def fill_split_date(sheet, day_cell, month_cell, year_cell, value):
    sheet[day_cell] = f"{value.day:02d}"
    sheet[month_cell] = f"{value.month:02d}"
    sheet[year_cell] = str(value.year)[-2:]


def fill_footer_date(sheet, value):
    sheet["G35"] = f"{value.day:02d}"
    sheet["I35"] = MONTH_NAMES_GENITIVE.get(value.month, f"{value.month:02d}")
    sheet["N35"] = str(value.year)[-2:]


def fill_report_title(sheet, number):
    from openpyxl.styles import Alignment

    title_style = copy(sheet["S5"]._style)
    subtitle_style = copy(sheet["Q6"]._style)
    subtitle_text = sheet["Q6"].value.strip()
    sheet.unmerge_cells("S5:U5")
    for row, value, style in ((5, f"ОТЧЕТ № {number}", title_style), (6, subtitle_text, subtitle_style)):
        sheet.merge_cells(f"O{row}:AC{row}")
        cell = sheet[f"O{row}"]
        cell.value = value
        cell._style = style
        cell.alignment = Alignment(horizontal="center", vertical="center")


def fill_livestock_movement_sheet(sheet, group):
    from .act_numbering import report_number
    counts = group["counts"]
    masses = group["masses"]
    number = report_number("sp51", f"{group['year']}-{group['month']}", group["act_date"])
    fill_report_title(sheet, number)
    sheet["G9"] = sheet["G9"].value.rstrip()

    sheet["S7"] = MONTH_NAMES.get(group["month"], str(group["month"]))
    sheet["W7"] = str(group["year"])[-2:]
    fill_split_date(sheet, "AP8", "AR8", "AT8", group["act_date"])
    fill_footer_date(sheet, timezone.localdate())

    for group_key, row in DATA_ROWS.items():
        beginning_count = counts["beginning"].get(group_key, 0)
        incoming_count = counts["incoming_groups"].get(group_key, 0)
        outgoing_count = counts["outgoing_groups"].get(group_key, 0)
        archive_counts = counts["archive"].get(group_key, {})
        archive_total = sum(archive_counts.values())
        ending_count = counts["ending"].get(group_key, 0)

        set_count_cell(sheet, f"C{row}", beginning_count)
        set_count_cell(sheet, f"I{row}", incoming_count, blank_zero=True)
        set_count_cell(sheet, f"V{row}", outgoing_count, blank_zero=True)
        # Keep the original SP-51 layout; the retired sale column stays empty.
        sheet[f"AB{row}"] = ""

        for status_name, column in ARCHIVE_STATUS_COLUMNS.items():
            set_count_cell(
                sheet,
                f"{column}{row}",
                archive_counts.get(status_name, 0),
                blank_zero=True,
            )

        set_count_cell(sheet, f"R{row}", incoming_count, blank_zero=True)
        set_count_cell(sheet, f"AM{row}", outgoing_count + archive_total, blank_zero=True)
        set_count_cell(sheet, f"AQ{row}", ending_count)

        for column in ("L", "N", "P", "Q", "U", "AA", "AC"):
            sheet[f"{column}{row}"] = ""
        set_mass_cell(sheet[f"F{row}"], beginning_count, masses["beginning"][group_key])
        set_mass_cell(sheet[f"AS{row}"], ending_count, masses["ending"][group_key])
        set_mass_cell(sheet[f"J{row}"], incoming_count, masses["incoming_groups"][group_key])
        set_mass_cell(sheet[f"S{row}"], incoming_count, masses["incoming_groups"][group_key])
        outgoing_mass = masses["outgoing_groups"][group_key]
        set_mass_cell(sheet[f"X{row}"], outgoing_count, outgoing_mass)
        for status_name, column in ARCHIVE_MASS_COLUMNS.items():
            set_mass_cell(sheet[f"{column}{row}"], archive_counts.get(status_name, 0), masses[status_name][group_key])
        set_mass_cell(sheet[f"AN{row}"], outgoing_count + archive_total, outgoing_mass,
                      *(masses[status][group_key] for status in ARCHIVE_MASS_COLUMNS))


def generate_livestock_movement_act_workbook(year, month):
    try:
        from openpyxl import load_workbook
    except ImportError as exc:
        raise RuntimeError("Библиотека openpyxl не установлена") from exc

    template_path = get_template_path()
    if not template_path.exists():
        raise FileNotFoundError(f"Шаблон СП-51 не найден: {template_path}")

    group = build_livestock_movement_group(year, month)
    workbook = load_workbook(template_path)
    sheet = workbook.active
    fill_livestock_movement_sheet(sheet, group)
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    sheet.page_setup.fitToWidth = sheet.page_setup.fitToHeight = 1

    if hasattr(workbook, "calculation"):
        workbook.calculation.fullCalcOnLoad = True
        workbook.calculation.forceFullCalc = True

    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    return output, group


def livestock_movement_act_response(year, month):
    output, group = generate_livestock_movement_act_workbook(year, month)
    filename = f"otchet_dvizhenie_skota_sp51_{year}_{month:02d}.xlsx"
    response = HttpResponse(
        output.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(filename)}"
    return response
