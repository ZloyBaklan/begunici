"""Include formula results for readers that do not recalculate XLSX files."""
from io import BytesIO
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile


def save_with_results(book, caches):
    raw, output = BytesIO(), BytesIO()
    book.save(raw)
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    names = {f"xl/worksheets/sheet{i}.xml": entries for i, entries in enumerate(caches, 1)}
    with ZipFile(raw) as source, ZipFile(output, "w", ZIP_DEFLATED) as target:
        for item in source.infolist():
            data = source.read(item)
            if item.filename in names:
                values = names[item.filename]
                root = ET.fromstring(data)
                for cell in root.iter(ns + "c"):
                    if cell.get("r") in values:
                        cell.find(ns + "v").text = str(values[cell.get("r")])
                data = ET.tostring(root, encoding="utf-8", xml_declaration=True)
            target.writestr(item, data)
    return output.getvalue()
