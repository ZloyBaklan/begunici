from django import template

from ..permissions import can_access_one_c

register = template.Library()


@register.simple_tag(takes_context=True)
def one_c_access(context):
    return can_access_one_c(getattr(context.get("request"), "user", None))
