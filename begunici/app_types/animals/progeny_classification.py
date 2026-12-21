from datetime import timedelta

from dateutil.relativedelta import relativedelta

from .age_utils import as_local_date


PROGENY_TYPES = frozenset({"Ram", "Ewe"})
PROGENY_MAX_AGE = relativedelta(months=6)


def progeny_end_date(animal_type, animal):
    birth_date = as_local_date(animal.birth_date)
    if animal_type not in PROGENY_TYPES or birth_date is None:
        return None

    age_limit = birth_date + PROGENY_MAX_AGE
    weaning_date = as_local_date(animal.date_otbivka)
    return min(age_limit, weaning_date) if weaning_date else age_limit


def is_unweaned_progeny(animal_type, animal, as_of_date):
    end_date = progeny_end_date(animal_type, animal)
    return end_date is not None and as_local_date(animal.birth_date) <= as_of_date < end_date


def progeny_birth_cutoff(as_of_date):
    cutoff = as_of_date - PROGENY_MAX_AGE
    day = timedelta(days=1)
    # Several birthdays can reach six months on the same short month's last day.
    while (cutoff + day) + PROGENY_MAX_AGE <= as_of_date:
        cutoff += day
    return cutoff
