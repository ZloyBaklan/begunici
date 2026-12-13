from copy import copy

from openpyxl.styles import Alignment
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.cell_range import CellRange
from openpyxl.worksheet.pagebreak import Break, RowBreak


def write_text_block(sheet, address, text, style_address, *, alignment=None):
    area = CellRange(address)
    style = copy(sheet[style_address]._style)
    for existing in list(sheet.merged_cells.ranges):
        if existing.issubset(area):
            sheet.unmerge_cells(str(existing))
    sheet.merge_cells(address)
    cell = sheet.cell(area.min_row, area.min_col)
    cell._style = style
    cell.value = text
    cell.alignment = alignment or Alignment(horizontal="center", vertical="center", shrink_to_fit=True)
    return cell


def center_numbered_heading(sheet, number_range, subtitle_range, label_cell, subtitle_cell, number):
    label = " ".join(sheet[label_cell].value.split())
    subtitle = sheet[subtitle_cell].value.strip()
    write_text_block(sheet, number_range, f"{label} {number}", label_cell)
    write_text_block(sheet, subtitle_range, subtitle, subtitle_cell)


def fit_code_captions(sheet, *captions):
    changed = False
    for source, address in captions:
        value = sheet[source].value
        if not isinstance(value, str) or not value.strip():
            continue
        area = CellRange(address)
        if any(other.coordinate != source and other.value is not None for row in sheet[address] for other in row):
            continue
        if any(not existing.isdisjoint(area) and not existing.issubset(area) for existing in sheet.merged_cells.ranges):
            continue
        write_text_block(sheet, address, value.strip(), source, alignment=Alignment(
            horizontal="right", vertical="center", shrink_to_fit=True,
        ))
        changed = True
    return changed


def set_print_layout(sheet, area, *, header_rows=None, single_page=False, keep_scale=False):
    sheet.print_area = area
    if not keep_scale:
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
        sheet.page_setup.fitToWidth = 1
        sheet.page_setup.fitToHeight = 1 if single_page else 0
        sheet.page_setup.scale = None
    if header_rows:
        sheet.print_title_rows = header_rows
    sheet.print_options.gridLines = False
    sheet.print_options.headings = False


def paginate_with_footer(sheet, *, first_data_row, last_data_row, last_row, title_rows, scale):
    """Keep the final records and the signatures on the same printed A4 page."""
    sheet.sheet_properties.pageSetUpPr.fitToPage = False
    sheet.row_breaks = RowBreak()
    page_height = 595.28 if sheet.page_setup.orientation == "landscape" else 841.89
    margins = 72 * (sheet.page_margins.top + sheet.page_margins.bottom)
    available = page_height - margins - 5
    default = sheet.sheet_format.defaultRowHeight or 15

    def height(start, end):
        points = 0
        for row in range(start, end + 1):
            dim = sheet.row_dimensions.get(row)
            if dim is None or not dim.hidden:
                points += (dim.height if dim else None) or default
        return points

    used = height(1, first_data_row - 1)
    repeated = height(*title_rows)
    minimum_last_page = repeated + height(last_data_row, last_row)
    if minimum_last_page:
        scale = max(10, min(scale, int(available * 100 / minimum_last_page)))
    sheet.page_setup.scale = scale
    capacity = available * 100 / scale
    tail_start = max(first_data_row, last_data_row - 2)
    while tail_start < last_data_row and repeated + height(tail_start, last_row) > capacity:
        tail_start += 1
    for row in range(first_data_row, tail_start + 1):
        end = last_row if row == tail_start else row
        block = height(row, end)
        if used + block > capacity:
            sheet.row_breaks.append(Break(id=row - 1))
            used = repeated
        used += block


def ensure_merged_cell_width(sheet, cell, desired_width):
    """Widen a printable cell without changing adjacent grouped column dimensions."""
    merged = next((area for area in sheet.merged_cells.ranges if cell.coordinate in area), None)
    start = merged.min_col if merged else cell.column
    end = merged.max_col if merged else cell.column
    dimensions = list(sheet.column_dimensions.values())

    def find_dimension(col):
        return next((d for d in dimensions if d.min <= col <= d.max), None)

    dims = [find_dimension(col) for col in range(start, end + 1)]
    default_width = sheet.sheet_format.defaultColWidth or 8.43
    width = sum(d.width if d else default_width for d in dims)
    if width >= desired_width:
        return

    dim = dims[-1]
    extra = desired_width - width
    if dim is None:
        dim = sheet.column_dimensions[get_column_letter(end)]
        dim.min = dim.max = end
        dim.width = default_width + extra
        return
    del sheet.column_dimensions[dim.index]
    for first, last in ((dim.min, end - 1), (end, end), (end + 1, dim.max)):
        if first > last:
            continue
        part = copy(dim)
        part.index = get_column_letter(first)
        part.min, part.max = first, last
        if first == last == end:
            part.width += extra
        sheet.column_dimensions[part.index] = part
