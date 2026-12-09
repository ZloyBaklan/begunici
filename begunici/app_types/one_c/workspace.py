from django.core.paginator import Paginator
from django.db.models import CharField, Exists, OuterRef, Q, Value
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, Coalesce, Concat, NullIf, TruncDate
from django.utils.dateparse import parse_date

from .models import ExportDocument
from .sources import candidates, display, source_key


def mapped_sources(kind, source_type, objects):
    keys = [source_key(source_type, obj) for obj in objects]
    legacy = {f"prices:{obj.pk}": (source_key(source_type, obj), obj.revision) for obj in objects} if source_type == "prices" else {}
    mapping = dict(ExportDocument.objects.filter(kind=kind, source_key__in=keys).values_list("source_key", "pk"))
    for row in ExportDocument.objects.filter(kind=kind, source_key__in=legacy).values("source_key", "pk", "source"):
        key, rev = legacy[row["source_key"]]
        if row["source"].get("revision") == rev:
            mapping.setdefault(key, row["pk"])
    replacements = ExportDocument.objects.filter(root_id__in=mapping.values()).order_by("pk").values_list("root_id", "pk")
    latest = dict(replacements)
    return {key: latest.get(pk, pk) for key, pk in mapping.items()}


def source_projection(source_type, query):
    rows = candidates(source_type, query).order_by()
    date = (Value("") if source_type == "prices" else
            Cast(TruncDate("created_at") if source_type == "order" else "date", CharField()))
    key = Concat(Value(f"{source_type}:"), Cast("pk", CharField()))
    if source_type == "prices":
        rows = rows.annotate(legacy_key=key, revision_text=Cast("revision", CharField()))
        key = Concat("legacy_key", Value(":"), "revision_text")
    return rows.annotate(index_date=date, index_source=Value(source_type), index_key=key)


def document_page(kind, types, active_types, query, page_number):
    docs = ExportDocument.objects.filter(kind=kind, replacement__isnull=True).order_by().annotate(
        origin=Coalesce("root__source_key", "source_key"),
        index_date=Coalesce(NullIf(KeyTextTransform("date", "data__header"), Value("")),
                            NullIf(KeyTextTransform("date", "source__header"), Value("")),
                            Cast(TruncDate("created_at"), CharField()), output_field=CharField()),
        index_source=Value(""),
    )
    if query:
        search = (Q(data__header__number__icontains=query) | Q(source__label__icontains=query)
                  | Q(data__header__partner_name__icontains=query))
        lookup_id = query.upper().removeprefix("BG-")
        if lookup_id.isascii() and lookup_id.isdecimal() and len(lookup_id) < 19:
            search |= Q(pk=int(lookup_id))
        docs = docs.filter(search)
    for source_type in set(types) - set(active_types):
        docs = docs.exclude(origin__startswith=f"{source_type}:")

    sources = {source_type: source_projection(source_type, query) for source_type in active_types}
    for source_type, rows in sources.items():
        # A visible source stands for the whole chain, including its current export.
        docs = docs.filter(~Exists(rows.filter(index_key=OuterRef("origin"))))
        if source_type == "prices":
            docs = docs.annotate(origin_revision=Coalesce(KeyTextTransform("revision", "root__source"),
                                                         KeyTextTransform("revision", "source")))
            docs = docs.filter(~Exists(rows.filter(legacy_key=OuterRef("origin"), revision_text=OuterRef("origin_revision"))))

    columns = ("pk", "index_date", "index_source")
    page_rows = docs.values_list(*columns)
    if sources:
        page_rows = page_rows.union(*(rows.values_list(*columns) for rows in sources.values()), all=True)
    page = Paginator(page_rows.order_by("-index_date", "index_source", "-pk"), 10).get_page(page_number)
    entries = list(page)

    source_objects, source_exports = {}, {}
    for source_type in sources:
        ids = [pk for pk, _, source in entries if source == source_type]
        if ids:
            source_objects[source_type] = candidates(source_type).in_bulk(ids)
            source_exports[source_type] = mapped_sources(kind, source_type, source_objects[source_type].values())
    export_ids = {pk for pk, _, source in entries if not source}
    for mapping in source_exports.values():
        export_ids.update(mapping.values())
    exports = ExportDocument.objects.filter(pk__in=export_ids).select_related("root").defer(
        "xml", "bshp_xml", "root__xml", "root__bshp_xml",
    ).in_bulk()

    result = []
    for pk, date, source in entries:
        if source:
            obj = source_objects.get(source, {}).get(pk)
            if obj is None:
                continue
            label, display_date, _ = display(source, obj)
            doc = exports.get(source_exports[source].get(source_key(source, obj)))
            result.append({"id": pk, "source_type": source, "label": label, "date": display_date, "export": doc})
        elif doc := exports.get(pk):
            number = doc.data.get("header", {}).get("number") or doc.source.get("header", {}).get("number")
            result.append({"label": number or f"BG-{doc.pk:07d}", "date": parse_date(date), "export": doc})
    return page, result
