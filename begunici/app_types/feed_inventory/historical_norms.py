"""Read-only norm intervals for a month. Rates change on the day after an edit."""
from calendar import monthrange
from datetime import timedelta

from begunici.app_types.animals.feed_plan import FEED_GROUP_LABELS

from .models import FeedProduct
from .norm_history import norms_by_date


def historical_norms(month):
    end = month.replace(day=monthrange(month.year, month.month)[1])
    timeline, _ = norms_by_date(month, end)
    days = sorted(timeline)
    products = [product for product in FeedProduct.objects.filter(plan_product__isnull=True)
                if any(rates.get((product.pk, group)) for rates in timeline.values() for group in FEED_GROUP_LABELS)]
    rows = []
    for group, label in FEED_GROUP_LABELS.items():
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
