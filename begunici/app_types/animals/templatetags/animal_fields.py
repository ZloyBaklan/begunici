from django import template

from ..models import AnimalBreed


register = template.Library()


@register.inclusion_tag("includes/animal_breed_field.html")
def animal_breed_field(value=AnimalBreed.DORPER):
    return {"choices": AnimalBreed.choices, "value": value}
