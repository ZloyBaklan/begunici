from django import template
from django.contrib.admin.views.main import PAGE_VAR
from django.http import QueryDict

register = template.Library()


def page_slots(current, last, compact):
    numbers = {1, current, last}
    if not compact or last <= 5:
        start = max(1, min(current - 1, last - 2))
        numbers.update(range(start, min(last, start + 2) + 1))
    slots = []
    for number in sorted(numbers):
        if slots and number > slots[-1] + 1:
            slots.append(None)
        slots.append(number)
    return slots


def pager_context(query, page, key, anchor=""):
    query = query.copy()
    query.pop(key, None)
    current, last = page.number, page.paginator.num_pages
    return {
        "page": page,
        "query": query.urlencode(),
        "page_key": key,
        "page_anchor": f"#{anchor}" if anchor else "",
        "wide": page_slots(current, last, False),
        "compact": page_slots(current, last, True),
    }


@register.inclusion_tag("partials/service_pager.html", takes_context=True)
def service_pager(context, page, base_query=None, key="page", anchor=""):
    query = context["request"].GET if base_query is None else QueryDict(base_query)
    return pager_context(query, page, key, anchor)


@register.inclusion_tag("partials/service_pager.html")
def admin_service_pager(cl):
    query = QueryDict(cl.get_query_string().lstrip("?"))
    return pager_context(query, cl.paginator.page(cl.page_num), PAGE_VAR)
