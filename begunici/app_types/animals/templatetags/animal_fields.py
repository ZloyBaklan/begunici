from django import template

from ..models import AnimalBreed
from ..status_catalog import STATUS_GROUPS, grouped_statuses, status_label


register = template.Library()
register.filter("status_label", status_label)
register.filter("grouped_statuses", grouped_statuses)


@register.simple_tag
def animal_status_groups():
    return STATUS_GROUPS


@register.inclusion_tag("includes/animal_breed_field.html")
def animal_breed_field(value=AnimalBreed.DORPER):
    return {"choices": AnimalBreed.choices, "value": value}
