"""Read-only norm intervals for a month. Rates change on the day after an edit."""
from calendar import monthrange
from datetime import timedelta

from .seasonal import groups_for, season_on

from .models import FeedProduct, FeedSettings
from .norm_history import norms_by_date


def historical_norms(month):
    end = month.replace(day=monthrange(month.year, month.month)[1])
    timeline, _ = norms_by_date(month, end)
    days = sorted(timeline)
    groups = groups_for(season_on(month, FeedSettings.objects.get(pk=1).seasonal_from))
    products = [product for product in FeedProduct.objects.filter(plan_product__isnull=True)
                if any(rates.get((product.pk, group)) for rates in timeline.values() for group in groups)]
    rows = []
    for group, label in groups.items():
        cells = []
        for product in products:
            key = product.pk, group
            start = month
            value = timeline[start].get(key)
            intervals = []
            for day in days[1:]:
                following = timeline[day].get(key)
                if following != value:
                    intervals.append({"start": start, "end": day - timedelta(days=1), "value": value})
                    start, value = day, following
            intervals.append({"start": start, "end": end, "value": value})
            cells.append({"name": product.name, "unit": product.get_unit_display(), "intervals": intervals})
        rows.append({"label": label, "cells": cells})
    return {"products": products, "rows": rows}
