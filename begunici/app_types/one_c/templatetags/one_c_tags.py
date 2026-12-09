from django import template

from ..permissions import can_access_one_c


register = template.Library()


@register.simple_tag(takes_context=True)
def one_c_access(context):
    return can_access_one_c(getattr(context.get("request"), "user", None))


@register.filter
def field_value(field):
    value = field.value()
    if getattr(field.field.widget, "input_type", "") == "checkbox":
        return "Да" if value else "Нет"
    if value in (None, ""):
        return "—"
    return next((label for key, label in getattr(field.field, "choices", ()) if str(key) == str(value)), value)


@register.filter
def row_widget(field, error_ids):
    if not error_ids:
        return field
    classes = field.field.widget.attrs.get("class", "")
    return field.as_widget(attrs={"class": f"{classes} is-invalid", "aria-describedby": error_ids,
                                  "aria-invalid": "true"})
