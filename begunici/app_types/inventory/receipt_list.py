from begunici.app_types.one_c.models import Receipt
from .pagination import inventory_page


def receipt_page(request, documents, family):
    history = (documents.filter(kind="receipt", state__in=("posted", "reversed"))
               .select_related("order").defer("order__lines").order_by("-date", "-pk"))
    page = inventory_page(request, history)
    # A mixed import links to a different warehouse document for each family.
    imports = Receipt.objects.defer("lines").in_bulk(
        [doc.pk for doc in page], field_name=f"{family}_id",
    )
    for doc in page:
        doc.imported_receipt = imports.get(doc.pk)
    return page
