from copy import copy
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from io import BytesIO
from pathlib import Path
from urllib.parse import quote

from django.conf import settings
from django.core.paginator import Paginator
from django.http import HttpResponse
from django.utils import timezone
from openpyxl.styles import Alignment, Border, Side
from openpyxl.utils.cell import column_index_from_string

from begunici.app_types.veterinary.vet_models import PlaceMovement, StatusHistory, WeightRecord

from .excel_act_layout import center_numbered_heading, ensure_merged_cell_width, fit_code_captions, set_print_layout
from .models import AnimalGroupTransfer, Ewe, Maker, Ram, Sheep


ANIMAL_TYPE_MODELS = {
    "Maker": Maker,
    "Ram": Ram,
    "Ewe": Ewe,
    "Sheep": Sheep,
}

ANIMAL_TYPE_LABELS = {
    "Maker": "Баран-Производитель",
    "Ram": "Баранчик",
    "Ewe": "Ярка",
    "Sheep": "Овцематка",
}

TEMPLATE_FILENAME = "Akt_na_perevod_zhivotnykh.xlsx"
EXCLUDED_TRANSFER_PLACE_NAMES = {"Овчарня 4 Отсек 17"}
DATA_START_ROW = 19
DATA_TEMPLATE_END_ROW = 19
DATA_TEMPLATE_ROWS = DATA_TEMPLATE_END_ROW - DATA_START_ROW + 1
TOTAL_ROW_BASE = 20
FOOTER_DATE_BASE_ROW = 27
RESPONSIBLE_PERSON_BY_USERNAME = {
    "main": "Гришин А.Е.",
    "vet": "Муксулов К. К.",
}


def normalize_transfer_datetime(value):
    if not value:
        return timezone.now()
    if timezone.is_aware(value):
        return timezone.localtime(value)
    return value


def get_responsible_person_for_user(user):
    if not user or not getattr(user, "is_authenticated", False):
        return ""
    return RESPONSIBLE_PERSON_BY_USERNAME.get(getattr(user, "username", ""), "")


def format_date(value):
    if not value:
        return ""
    if hasattr(value, "date"):
        value = value.date()
    return value.strftime("%d.%m.%Y")


def format_weight(value):
    if value is None or value == "":
        return ""
    try:
        number = Decimal(str(value)).quantize(Decimal("0.01"))
    except InvalidOperation:
        return value
    return number


def get_template_path():
    return (
        Path(settings.BASE_DIR)
        / "begunici"
        / "app_types"
        / "animals"
        / "excel_templates"
        / TEMPLATE_FILENAME
    )


def get_place_name(place):
    return place.sheepfold if place else ""


def is_excluded_transfer_place(place):
    return bool(place and place.sheepfold in EXCLUDED_TRANSFER_PLACE_NAMES)


def get_current_animal(tag):
    if not tag:
        return None

    preferred_model = ANIMAL_TYPE_MODELS.get(tag.animal_type)
    if preferred_model:
        try:
            return preferred_model.objects.select_related("tag", "animal_status").get(tag=tag)
        except preferred_model.DoesNotExist:
            pass

    for model in (Maker, Ram, Ewe, Sheep):
        try:
            return model.objects.select_related("tag", "animal_status").get(tag=tag)
        except model.DoesNotExist:
            continue
    return None


def get_status_at_transfer(tag, current_status, transfer_date):
    history = (
        StatusHistory.objects.select_related("new_status")
        .filter(tag=tag, change_date__date__lte=transfer_date)
        .order_by("-change_date", "-id")
        .first()
    )
    if history and history.new_status:
        return history.new_status
    return current_status


def get_weight_for_transfer(tag, transfer_date):
    if not tag or not transfer_date:
        return "", None

    exact_record = (
        WeightRecord.objects.filter(tag=tag, weight_date=transfer_date)
        .order_by("-id")
        .first()
    )
    if exact_record:
        return format_weight(exact_record.weight), exact_record.weight

    previous_record = (
        WeightRecord.objects.filter(tag=tag, weight_date__lt=transfer_date)
        .order_by("-weight_date", "-id")
        .first()
    )
    if previous_record:
        return f"{previous_record.weight:.2f} ({format_date(previous_record.weight_date)})", previous_record.weight

    return "", None


def get_animal_status_label(movement, transfer_date):
    animal = get_current_animal(movement.tag)
    current_status = animal.animal_status if animal else None
    status_obj = get_status_at_transfer(movement.tag, current_status, transfer_date)
    return status_obj.status_type if status_obj else "статус не указан"


def get_animal_description(movement, transfer_date):
    animal = get_current_animal(movement.tag)
    animal_type = getattr(movement, "to_type", None) or (
        animal.get_animal_type() if animal else movement.tag.animal_type
    )
    animal_type_label = ANIMAL_TYPE_LABELS.get(animal_type, animal_type or "")

    if animal_type == "Sheep":
        feature_label = "Брак" if animal and animal.is_reject else "Племенная"
        return f"{animal_type_label} ({feature_label})"

    return animal_type_label


def build_transfer_act_groups(numbered=True):
    movements = (
        PlaceMovement.objects.select_related("tag", "old_place", "new_place")
        .order_by("created_at", "id")
    )

    groups_by_key = {}
    for movement in movements:
        separate_key = movement.separate_act_key
        if not separate_key and (
            is_excluded_transfer_place(movement.old_place) or is_excluded_transfer_place(movement.new_place)
        ):
            continue

        day = normalize_transfer_datetime(movement.created_at).date()
        week_start = day - timedelta(days=day.weekday())
        week_end = week_start + timedelta(days=6)
        key = f"separate-{separate_key}" if separate_key else f"week-{week_start.isoformat()}"
        group = groups_by_key.setdefault(key, {
            "act_id": key,
            "act_number": key,
            "kind": "separate" if separate_key else "weekly",
            "transfer_date": day if separate_key else week_end,
            "period_start": week_start if not separate_key else None,
            "period_end": week_end if not separate_key else None,
            "movement_dates": set(),
            "movements": [],
        })
        group["movement_dates"].add(day)
        group["movements"].append(movement)
    for group in groups_by_key.values():
        old_places = {get_place_name(movement.old_place) for movement in group["movements"]}
        new_places = {get_place_name(movement.new_place) for movement in group["movements"]}
        group["multiple_origins"] = len(old_places) > 1
        group["multiple_destinations"] = len(new_places) > 1
        group["old_place"] = next(iter(old_places)) if not group["multiple_origins"] else ""
        group["new_place"] = next(iter(new_places)) if not group["multiple_destinations"] else ""
        group["show_routes"] = group["kind"] == "weekly" or len(old_places) > 1 or len(new_places) > 1

    for transfer in AnimalGroupTransfer.objects.select_related("tag").order_by("pk"):
        key = f"group-{transfer.pk}"
        groups_by_key[key] = {
            "act_id": key,
            "act_number": key,
            "kind": "group",
            "transfer_date": transfer.transfer_date,
            "movement_dates": {transfer.transfer_date},
            "old_place": ANIMAL_TYPE_LABELS[transfer.from_type],
            "new_place": ANIMAL_TYPE_LABELS[transfer.to_type],
            "movements": [transfer],
        }

    groups = list(groups_by_key.values())
    if numbered:
        from .act_numbering import number_groups
        number_groups("transfer", groups)
    return groups


def serialize_transfer_act_group(group):
    return {
        "act_number": group.get("display_number", group["act_number"]),
        "act_id": group["act_id"],
        "kind": group["kind"],
        "transfer_date": group["transfer_date"].isoformat(),
        "period_start": group["period_start"].isoformat() if group.get("period_start") else None,
        "period_end": group["period_end"].isoformat() if group.get("period_end") else None,
        "old_place": "Несколько мест" if group.get("multiple_origins") else group["old_place"],
        "new_place": "Несколько мест" if group.get("multiple_destinations") else group["new_place"],
        "animal_count": len({movement.tag_id for movement in group["movements"]}),
        "movement_count": len(group["movements"]),
    }


def parse_filter_date(value):
    value = (value or "").strip()
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        return None


def parse_filter_int(value, min_value=None, max_value=None):
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    if min_value is not None and parsed < min_value:
        return None
    if max_value is not None and parsed > max_value:
        return None
    return parsed


def filter_transfer_act_groups(groups, transfer_date=None, month=None, year=None):
    transfer_date = parse_filter_date(transfer_date)
    month = parse_filter_int(month, 1, 12)
    year = parse_filter_int(year, 1900, 3000)

    return [
        group for group in groups
        if any(
            (not transfer_date or day == transfer_date)
            and (not month or day.month == month)
            and (not year or day.year == year)
            for day in group["movement_dates"]
        )
    ]


def get_transfer_acts_page(page_number=1, page_size=10, transfer_date=None, month=None, year=None):
    from .act_numbering import act_sort_key

    all_groups = build_transfer_act_groups()
    years = sorted({day.year for group in all_groups for day in group["movement_dates"]}, reverse=True)
    groups = sorted(
        filter_transfer_act_groups(all_groups, transfer_date=transfer_date, month=month, year=year),
        key=lambda item: act_sort_key(item.get("display_number"), item["transfer_date"]),
        reverse=True,
    )
    paginator = Paginator(groups, page_size)
    page = paginator.get_page(page_number)

    return {
        "count": paginator.count,
        "next": page.next_page_number() if page.has_next() else None,
        "previous": page.previous_page_number() if page.has_previous() else None,
        "results": [serialize_transfer_act_group(group) for group in page.object_list],
        "years": years,
    }


def get_transfer_act_group(act_id):
    return next((group for group in build_transfer_act_groups() if group["act_id"] == act_id), None)


def range_to_coordinates(cell_range):
    return (
        cell_range.min_row,
        cell_range.min_col,
        cell_range.max_row,
        cell_range.max_col,
    )


def merge_by_coordinates(sheet, min_row, min_col, max_row, max_col):
    sheet.merge_cells(
        start_row=min_row,
        start_column=min_col,
        end_row=max_row,
        end_column=max_col,
    )


def adjust_merged_cells_for_insert(sheet, row_idx, amount):
    ranges = [range_to_coordinates(cell_range) for cell_range in sheet.merged_cells.ranges]
    for cell_range in list(sheet.merged_cells.ranges):
        sheet.unmerge_cells(str(cell_range))

    sheet.insert_rows(row_idx, amount)

    for min_row, min_col, max_row, max_col in ranges:
        if min_row >= row_idx:
            min_row += amount
            max_row += amount
        elif max_row >= row_idx:
            max_row += amount
        merge_by_coordinates(sheet, min_row, min_col, max_row, max_col)


def adjust_merged_cells_for_delete(sheet, row_idx, amount):
    delete_end = row_idx + amount - 1
    ranges = [range_to_coordinates(cell_range) for cell_range in sheet.merged_cells.ranges]
    for cell_range in list(sheet.merged_cells.ranges):
        sheet.unmerge_cells(str(cell_range))

    sheet.delete_rows(row_idx, amount)

    for min_row, min_col, max_row, max_col in ranges:
        if max_row < row_idx:
            merge_by_coordinates(sheet, min_row, min_col, max_row, max_col)
            continue
        if min_row > delete_end:
            merge_by_coordinates(sheet, min_row - amount, min_col, max_row - amount, max_col)
            continue
        if min_row < row_idx and max_row > delete_end:
            merge_by_coordinates(sheet, min_row, min_col, max_row - amount, max_col)


def copy_row_style(sheet, source_row, target_row):
    sheet.row_dimensions[target_row].height = sheet.row_dimensions[source_row].height
    for col_idx in range(1, sheet.max_column + 1):
        source = sheet.cell(source_row, col_idx)
        target = sheet.cell(target_row, col_idx)
        if source.has_style:
            target._style = copy(source._style)
        target.number_format = source.number_format
        target.protection = copy(source.protection)
        target.alignment = copy(source.alignment)


def update_print_area(sheet, last_row):
    set_print_layout(sheet, f"A1:X{last_row}", header_rows="17:18", single_page=last_row <= 36)


def prepare_data_rows(sheet, row_count):
    row_count = max(row_count, 1)
    if row_count > DATA_TEMPLATE_ROWS:
        extra_rows = row_count - DATA_TEMPLATE_ROWS
        insert_at = DATA_TEMPLATE_END_ROW + 1
        data_merges = [
            (area.min_col, area.max_col)
            for area in sheet.merged_cells.ranges
            if area.min_row == area.max_row == DATA_TEMPLATE_END_ROW
        ]
        adjust_merged_cells_for_insert(sheet, insert_at, extra_rows)
        for row in range(insert_at, insert_at + extra_rows):
            copy_row_style(sheet, DATA_TEMPLATE_END_ROW, row)
            for min_col, max_col in data_merges:
                merge_by_coordinates(sheet, row, min_col, row, max_col)
    elif row_count < DATA_TEMPLATE_ROWS:
        delete_at = DATA_START_ROW + row_count
        adjust_merged_cells_for_delete(sheet, delete_at, DATA_TEMPLATE_ROWS - row_count)


def apply_transfer_data_row_style(sheet, row):
    from openpyxl.styles import Font

    sheet.row_dimensions[row].height = 25.05
    for col_idx in range(1, 13):
        cell = sheet.cell(row, col_idx)
        cell.font = Font(name="Times New Roman", size=7.5)
        cell.alignment = Alignment(
            horizontal="center" if col_idx in (1, 7, 8, 9, 10, 11, 12) else "left",
            vertical="center",
            wrap_text=True,
        )


ROUTE_COLUMNS = (("M", "N", "Дата"), ("O", "S", "Из"), ("T", "X", "В"))
BASE_GRID_COLUMNS = (("A", "A"), ("B", "F"), ("G", "H"), ("I", "J"), ("K", "L"))
GRID_LINE = Side(style="thin", color="000000")


def frame_table_cell(sheet, first, last, row, end_row):
    start, end = column_index_from_string(first), column_index_from_string(last)
    for r in range(row, end_row + 1):
        for col in range(start, end + 1):
            anchor = (r, col) == (row, start)
            sheet.cell(r, col).border = Border(
                left=GRID_LINE if col == start else None,
                right=GRID_LINE if anchor or col == end else None,
                top=GRID_LINE if r == row else None,
                bottom=GRID_LINE if anchor or r == end_row else None,
            )


def write_route_cell(sheet, first, last, row, end_row, source, value, *, centered=False):
    cell = sheet[f"{first}{row}"]
    cell._style = copy(source._style)
    cell.alignment = Alignment(
        horizontal="center" if centered else "left", vertical="center",
        indent=0 if centered else 1, wrap_text=True,
    )
    cell.value = value
    sheet.merge_cells(f"{first}{row}:{last}{end_row}")
    frame_table_cell(sheet, first, last, row, end_row)
    return cell


def fill_route_cells(sheet, row, values, *, header=False):
    source = sheet["B17" if header else f"B{row}"]
    for (first, last, _), value in zip(ROUTE_COLUMNS, values):
        cell = write_route_cell(sheet, first, last, row, row + int(header), source, value,
                                centered=header or first == "M")
        if first == "M" and not header:
            cell.number_format = "dd.mm.yyyy"


def fill_transfer_act_sheet(sheet, group, user=None):
    movements = group["movements"]
    prepare_data_rows(sheet, len(movements))
    footer_date = group.get("period_end") or timezone.localdate()
    row_count = max(len(movements), 1)
    total_row = TOTAL_ROW_BASE + row_count - DATA_TEMPLATE_ROWS
    footer_date_row = FOOTER_DATE_BASE_ROW + row_count - DATA_TEMPLATE_ROWS
    latest_move_weights = {}

    if not group.get("display_number"):
        from .act_numbering import number_groups
        number_groups("transfer", [group])
    center_numbered_heading(sheet, "F4:R4", "F5:R5", "J4", "G5", group["display_number"])
    fit_code_captions(sheet, ("R7", "P7:S7"), ("R8", "P8:S8"), ("R9", "Q9:S9"))
    sheet["T8"] = f"{group['transfer_date'].day:02d}"
    sheet["U8"] = f"{group['transfer_date'].month:02d}"
    sheet["V8"] = str(group["transfer_date"].year)[-2:]
    sheet["D13"] = get_responsible_person_for_user(user)
    for label, field, area, place in (
        ("G15", "H15", "H15:L15", group["old_place"]),
        ("M15", "N15", "N15:Q15", group["new_place"]),
    ):
        sheet[field] = place or None
        if not place:
            sheet[label] = None
            for cell in sheet[area][0]:
                border = copy(cell.border)
                border.bottom = Side()
                cell.border = border
    if not group["old_place"] and not group["new_place"]:
        sheet.row_dimensions[15].height = 7
    if group.get("show_routes"):
        fill_route_cells(sheet, 17, [caption for _, _, caption in ROUTE_COLUMNS], header=True)
    for first, last in BASE_GRID_COLUMNS:
        frame_table_cell(sheet, first, last, 17, 18)
    for address in ("H15", "N15"):
        cell = sheet[address]
        font = copy(cell.font)
        font.sz = 12
        cell.font = font
        alignment = copy(cell.alignment)
        alignment.shrink_to_fit = True
        cell.alignment = alignment
    sheet[f"D{footer_date_row}"] = f"{footer_date.day:02d}"
    sheet[f"F{footer_date_row}"] = f"{footer_date.month:02d}"
    sheet[f"L{footer_date_row}"] = str(footer_date.year)[-2:]
    update_print_area(sheet, footer_date_row)

    for index, movement in enumerate(movements):
        row = DATA_START_ROW + index
        transfer_date = (
            normalize_transfer_datetime(movement.created_at).date()
            if group.get("kind") == "weekly" else group["transfer_date"]
        )
        sheet[f"A{row}"] = movement.tag.tag_number if movement.tag else ""
        sheet[f"B{row}"] = get_animal_description(movement, transfer_date)
        sheet[f"G{row}"] = get_animal_status_label(movement, transfer_date)
        sheet[f"I{row}"] = 1
        weight_display, weight_value = get_weight_for_transfer(movement.tag, transfer_date)
        sheet.merge_cells(f"K{row}:L{row}")
        weight_cell = sheet[f"K{row}"]
        weight_cell.value = weight_display.replace(" (", "\n(", 1) if isinstance(weight_display, str) else weight_display
        weight_cell.number_format = "0.00"
        previous_move = latest_move_weights.get(movement.tag_id)
        if previous_move is None or transfer_date >= previous_move[0]:
            latest_move_weights[movement.tag_id] = (transfer_date, weight_value)
        apply_transfer_data_row_style(sheet, row)
        for first, last in BASE_GRID_COLUMNS:
            frame_table_cell(sheet, first, last, row, row)
        if group.get("show_routes"):
            fill_route_cells(sheet, row, (
                transfer_date, get_place_name(movement.old_place), get_place_name(movement.new_place),
            ))

    weights = [weight for _, weight in latest_move_weights.values() if weight is not None]
    sheet[f"I{total_row}"] = len(latest_move_weights)
    sheet.merge_cells(f"K{total_row}:L{total_row}")
    ensure_merged_cell_width(sheet, sheet[f"K{total_row}"], 10)
    sheet[f"K{total_row}"] = format_weight(sum(weights)) if weights else ""
    sheet[f"K{total_row}"].number_format = "0.00"
    for first, last in BASE_GRID_COLUMNS[1:]:
        frame_table_cell(sheet, first, last, total_row, total_row)


def generate_transfer_act_workbook(act_number, user=None):
    try:
        from openpyxl import load_workbook
    except ImportError as exc:
        raise RuntimeError("Библиотека openpyxl не установлена") from exc

    group = get_transfer_act_group(act_number)
    if not group:
        return None, None

    template_path = get_template_path()
    if not template_path.exists():
        raise FileNotFoundError(f"Шаблон акта перевода не найден: {template_path}")

    workbook = load_workbook(template_path)
    sheet = workbook.active
    fill_transfer_act_sheet(sheet, group, user=user)

    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    return output, group


def transfer_act_response(act_number, user=None):
    output, group = generate_transfer_act_workbook(act_number, user=user)
    if output is None:
        return None

    filename = (
        f"akt_perevoda_{group.get('display_number', group['act_number'])}_{group['transfer_date'].strftime('%Y-%m-%d')}.xlsx"
    )
    response = HttpResponse(
        output.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(filename)}"
    return response
