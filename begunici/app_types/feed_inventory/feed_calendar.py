"""Use saved history; only an explicit request for today needs a live preview."""
from calendar import Calendar
from datetime import date, timedelta

from begunici.app_types.animals.feed_plan import MONTH_NAMES

from .models import FeedCalendarDay, FeedCalendarMonth, FeedCalendarState, FeedProduct
from .packaging import group_map

MIN_MONTH = date(2000, 1, 1)
DAY = timedelta(days=1)


def day_panel(day, today):
    if day == today:
        from .calendar_snapshots import barn_days

        products = list(FeedProduct.objects.filter(plan_product__isnull=True))
        mapping = group_map()
        blocks = [barn_days(barn, day, day, products, mapping)[day]["block"] for barn in range(1, 5)]
        return {"day": day, "today": today, "blocks": blocks}
    snapshot = FeedCalendarDay.objects.filter(pk=day).first() if day < today else None
    return {"day": day, "today": today, "blocks": snapshot.barns if snapshot else []}


def calendar_panel(month, day, today):
    current_month = today.replace(day=1)
    status = {}
    snapshots = FeedCalendarDay.objects.filter(day__gte=month, day__lt=min(today, (month + timedelta(days=32)).replace(day=1)))
    for stamp, blocks in snapshots.values_list("day", "barns"):
        values = {row.get("status") for block in blocks for row in block["rows"]}
        status[stamp] = "short" if "short" in values else "covered" if "covered" in values else ""
    summary = FeedCalendarMonth.objects.filter(pk=month).first()
    weeks = [
        [(day_item, status.get(day_item)) if day_item.month == month.month else (None, None) for day_item in week]
        for week in Calendar().monthdatescalendar(month.year, month.month)
    ]
    stale = FeedCalendarState.objects.filter(pk=1, dirty_from__lt=min(today, (month + timedelta(days=32)).replace(day=1))).exists()
    return {"weeks": weeks, "day": day, "today": today, "month": month,
            "caption": f"{MONTH_NAMES[month.month].capitalize()} {month.year}",
            "previous": (month - DAY).replace(day=1) if month > MIN_MONTH else None,
            "next": (month + timedelta(days=32)).replace(day=1) if month < current_month else None,
            "detail": day_panel(day, today) if day else None,
            "summary": summary,
            "unassigned": summary and any(row.get("unassigned", "0") != "0" for row in summary.rows),
            "updating": stale}
