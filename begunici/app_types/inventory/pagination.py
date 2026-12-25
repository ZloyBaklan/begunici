from django.core.paginator import Paginator


def inventory_page(request, rows, key="page"):
    return Paginator(rows, 10).get_page(request.GET.get(key))
