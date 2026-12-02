"""Replay dated norm edits from the feed audit, without modifying saved documents."""
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from .models import FeedAudit, FeedNorm


def norms_by_date(start, end):
    """The new ration starts the day after an edit; unedited rates carry forward."""
    rates = {(norm.product_id, norm.group): norm.per_head
             for norm in FeedNorm.objects.filter(product__plan_product__isnull=True)}
    edits = list(FeedAudit.objects.filter(
        action="Изменены нормы потребления", created_at__date__gte=start.replace(day=1),
    ).order_by("-created_at", "-pk").values_list("created_at", "data"))
    keys = {(item["product"], item["group"]) for _, data in edits for item in data.get("changes", [])}
    result = {}
    index = 0
    day = end
    while day >= start:
        while index < len(edits) and timezone.localtime(edits[index][0]).date() >= day:
            for delta in edits[index][1].get("changes", []):
                key = delta["product"], delta["group"]
                rates[key] = Decimal(delta["before"]) if delta["before"] is not None else None
            index += 1
        result[day] = dict(rates)
        day -= timedelta(days=1)
    return result, keys
