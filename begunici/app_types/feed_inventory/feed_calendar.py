"""Read saved feed calendar figures. No ledger replay is performed by a web request."""
from calendar import Calendar
from datetime import date, timedelta

from begunici.app_types.animals.feed_plan import MONTH_NAMES

from .models import FeedCalendarDay, FeedCalendarMonth, FeedCalendarState

MIN_MONTH = date(2000, 1, 1)
DAY = timedelta(days=1)


def day_panel(day, today):
    snapshot = FeedCalendarDay.objects.filter(pk=day).first() if day < today else None
    return {"day": day, "today": today, "blocks": snapshot.barns if snapshot else []}


def calendar_panel(month, day, today):
    current_month = today.replace(day=1)
    weeks = [
        [day_item if day_item.month == month.month else None for day_item in week]
        for week in Calendar().monthdatescalendar(month.year, month.month)
    ]
    stale = FeedCalendarState.objects.filter(pk=1, dirty_from__lt=min(today, (month + timedelta(days=32)).replace(day=1))).exists()
    return {"weeks": weeks, "day": day, "today": today, "month": month,
            "caption": f"{MONTH_NAMES[month.month].capitalize()} {month.year}",
            "previous": (month - DAY).replace(day=1) if month > MIN_MONTH else None,
            "next": (month + timedelta(days=32)).replace(day=1) if month < current_month else None,
            "detail": day_panel(day, today) if day else None,
            "summary": FeedCalendarMonth.objects.filter(pk=month).first(),
            "updating": stale}
