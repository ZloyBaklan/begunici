from django import template
from begunici.app_types.animals.feed_plan import MONTH_NAMES
from decimal import Decimal, InvalidOperation
from begunici.app_types.inventory.permissions import can_manage_inventory
from ..plan import build_plan

register = template.Library()


@register.inclusion_tag("feed_inventory/barns/map_bridge.html", takes_context=True)
def barn_feed_map_bridge(context):
    from ..barns import can_supply, can_view_barns
    from ..models import FeedProduct
    import uuid
    from datetime import timedelta
    from django.utils import timezone
    request = context.get("request")
    if request is None:
        return {"allowed": False}
    user = request.user
    allowed = can_view_barns(user)
    today = timezone.localdate()
    return {"allowed": allowed, "can_supply": can_supply(user), "can_writeoff": can_manage_inventory(user),
            "products": FeedProduct.objects.all() if allowed else [], "barn_numbers": range(1, 5),
            "token": uuid.uuid4(), "csrf_token": context.get("csrf_token"),
            "previous_month": (today.replace(day=1) - timedelta(days=1)).strftime("%Y-%m"),
            "previous_day": (today - timedelta(days=1)).isoformat(),
            "previous_week": (today - timedelta(days=today.weekday() + 1)).isoformat()}


@register.inclusion_tag("feed_inventory/barns/map_actions.html", takes_context=True)
def barn_feed_actions(context):
    from ..barns import can_supply, can_view_barns
    request = context.get("request")
    if request is None:
        return {"allowed": False}
    user = request.user
    return {"allowed": can_view_barns(user), "can_supply": can_supply(user)}


@register.filter
def feed_quantity(value):
    if value is None or value == "":
        return "—"
    try:
        result = Decimal(str(value))
        if not result.is_finite():
            return "—"
        result = format(result.quantize(Decimal("0.001")), "f").rstrip("0").rstrip(".")
        return result.replace(".", ",")
    except (InvalidOperation, ValueError):
        return str(value)


def _feed_actual_status(actual, plan):
    if actual is None:
        return None
    target = Decimal(plan)
    if actual >= target:
        return "met", "План выполнен"
    if actual >= target * Decimal("0.85"):
        return "near", "Ниже плана не более чем на 15%"
    return "below", "Ниже плана более чем на 15%"


@register.inclusion_tag("feed_inventory/plan_totals.html")
def feed_plan_totals(plan, selected_month=None, calendar_day=None):
    from datetime import date
    from ..dashboard_summary import consumption_totals, historical_summary
    from ..feed_calendar import calendar_panel

    today = date.fromisoformat(plan["date"])
    if selected_month:
        products, fact = historical_summary(selected_month)
    else:
        products, fact = plan["products"], consumption_totals(today)
    rows = []
    for product in products:
        daily = fact["daily"].get(product["id"], 0) if fact["has_daily"] else None
        monthly = fact["monthly"].get(product["id"], 0) if fact["has_monthly"] else None
        if product["has_norm"] or daily or monthly:
            rows.append({**product, "daily_actual": daily, "monthly_actual": monthly,
                         "daily_status": _feed_actual_status(daily, product["daily"]),
                         "monthly_status": _feed_actual_status(monthly, product["monthly"])})
    return {"rows": rows, "historical_month": selected_month,
            "period_caption": month_caption(selected_month),
            "calendar": calendar_panel(selected_month or today.replace(day=1), calendar_day, today)}


def month_caption(month):
    return f"{MONTH_NAMES[month.month].capitalize()} {month.year}" if month else ""


@register.inclusion_tag("feed_inventory/plan_card.html", takes_context=True)
def feed_plan_card(context):
    request = context.get("request")
    if request is None:
        return {}
    from datetime import date
    from django.utils import timezone

    today = timezone.localdate()
    current_month = today.replace(day=1)
    raw_month = request.GET.get("feed_plan_month", "")
    try:
        month = date.fromisoformat(f"{raw_month}-01") if raw_month else None
    except ValueError:
        month = None
    if month and not date(2000, 1, 1) <= month < current_month:
        month = None
    try:
        calendar_day = date.fromisoformat(request.GET.get("feed_calendar_day", ""))
    except ValueError:
        calendar_day = None
    if calendar_day and (calendar_day > today or calendar_day.replace(day=1) != (month or current_month)):
        calendar_day = None
    return {"plan": build_plan(today, include_unclassified=True), "can_edit": can_manage_inventory(request.user),
            "historical_month": month, "period_caption": month_caption(month), "feed_current_month": current_month,
            "calendar_day": calendar_day,
            "editing": request.GET.get("edit_feed") == "1" and can_manage_inventory(request.user),
            "request": request,
            "csrf_token": context.get("csrf_token"), "messages": context.get("messages")}
