"""Calendar-week feed figures for the barn map."""
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.utils import timezone

from . import barn_forecast, barns
from .packaging import group_map
from .plan import number


ANIMAL_TYPE_LABELS = {
    "Maker": ("Бараны-производители", "Бар.-пр."),
    "Ram": ("Баранчики", "Бар."),
    "Ewe": ("Ярки", "Яр."),
    "Sheep": ("Овцематки", "Овц."),
    "Lamb": ("Ягнята до отбивки", "Ягн."),
}


def _week_figures(barn, monday, sunday, today, mapping, capture_plan):
    as_of = min(sunday, today)
    result = barns.summary(barn, as_of, capture_plan=capture_plan and as_of == today, include_day=as_of < today)
    animal_types, planned, elapsed = barn_forecast.weekly_rations(
        barn, monday, sunday, today, [row["id"] for row in result["rows"]],
    )
    used, remaining = defaultdict(Decimal), defaultdict(Decimal)
    confirmed_days = set()
    for week in barns.active_weeks(barn).filter(date__range=(monday, as_of)):
        start = date.fromisoformat(week.payload["start"])
        confirmed_days.update(barn_forecast.dates(max(monday, start), week.date))
        for line in week.payload["lines"]:
            used[mapping[line["product"]]] += Decimal(line["amount"])
    confirmed = barns.last_reconciliation(barn, as_of)
    if confirmed:
        for line in confirmed.payload["lines"]:
            remaining[mapping[line["product"]]] += Decimal(line["closing"])
    for row in result["rows"]:
        pk = row["id"]
        row.update(weekly_norm=number(planned[pk]), weekly_estimated_use=number(elapsed[pk]),
                   weekly_actual_use=number(used[pk]) if confirmed_days else None,
                   actual_balance=number(remaining[pk]) if pk in remaining else None)
    composition = [{"name": name, "short_name": short_name, "count": animal_types[kind]}
                   for kind, (name, short_name) in ANIMAL_TYPE_LABELS.items() if animal_types[kind]]
    return {**result, "heads": sum(animal_types.values()), "animal_types": composition,
            "confirmed_days": len(confirmed_days),
            "actual_balance_date": confirmed.date.isoformat() if confirmed else None}


def map_summary(week, *, capture_plan):
    today = timezone.localdate()
    try:
        selected = date.fromisoformat(week) if week else today
    except ValueError:
        raise ValidationError("Выберите дату в календарной неделе.")
    if selected > barns.calendar_week(today)[1]:
        raise ValidationError("Эта неделя ещё не началась.")
    monday, sunday = barns.calendar_week(selected)
    next_monday = sunday + timedelta(days=1)
    mapping = group_map()
    return {
        "week": {"start": monday.isoformat(), "end": sunday.isoformat(),
                 "previous": (monday - timedelta(days=7)).isoformat() if monday.toordinal() > 7 else None,
                 "next": next_monday.isoformat() if next_monday <= today else None},
        "barns": [_week_figures(barn, monday, sunday, today, mapping, capture_plan) for barn in range(1, 5)],
    }
