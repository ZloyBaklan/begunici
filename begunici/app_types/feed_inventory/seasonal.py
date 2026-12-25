"""Ration groups. Historical age-based rates keep their original keys."""
from datetime import date

from begunici.app_types.animals import feed_plan

WINTER = "winter"
SUMMER = "summer"
SEASONS = {WINTER: "Зима", SUMMER: "Лето"}
BANDS = {
    WINTER: ((11, "До 11 кг"), (21, "11–20 кг"), (31, "21–30 кг"), (41, "31–40 кг"), (None, "От 41 кг")),
    SUMMER: ((25, "До 25 кг"), (36, "25–35 кг"), (None, "От 36 кг")),
}
GROUPS = {
    season: {
        f"{season}_makers": "Бараны-производители",
        f"{season}_ewes": "Овцематки",
        **{f"{season}_{limit or 'over'}": f"Ярки и баранчики: {label}" for limit, label in bands},
    } for season, bands in BANDS.items()
}
ALL_LABELS = {**feed_plan.FEED_GROUP_LABELS, **GROUPS[WINTER], **GROUPS[SUMMER]}


def season_on(day, seasonal_from):
    if seasonal_from and day < seasonal_from:
        return None
    return SUMMER if 5 <= day.month <= 9 else WINTER


def groups_for(season):
    return GROUPS[season] if season else feed_plan.FEED_GROUP_LABELS


def remaining_days(day):
    start = date(day.year, 5, 1)
    end = date(day.year, 10, 1)
    summer = max(0, (end - max(day, start)).days)
    return {SUMMER: summer, WINTER: (date(day.year + 1, 1, 1) - day).days - summer}


def classify(kind, status, weight, season):
    if kind == "Maker":
        return f"{season}_makers"
    if kind == "Sheep" or (kind == "Ewe" and status in (feed_plan.STATUS_INSEMINATED, feed_plan.STATUS_LAMBED)):
        return f"{season}_ewes"
    if kind not in ("Ram", "Ewe") or not weight or weight <= 0:
        return None
    # Compare the original decimal weight, never a rounded display value.
    for limit, _ in BANDS[season]:
        if limit is None or weight < limit:
            return f"{season}_{limit or 'over'}"
