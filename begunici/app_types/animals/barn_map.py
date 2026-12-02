from dateutil.relativedelta import relativedelta

from .livestock_movement_acts import is_unweaned_progeny


def is_barn_map_lamb(animal_type, animal, as_of_date):
    """The map caps lamb age; livestock reports still use weaning alone."""
    if not is_unweaned_progeny(animal_type, animal, as_of_date):
        return False
    birth_date = animal.birth_date
    return bool(birth_date and birth_date <= as_of_date <= birth_date + relativedelta(months=6))
