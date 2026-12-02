"""Estimate consumption from dated animal and feed movements."""
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.db.models import Sum

from begunici.app_types.animals import feed_plan, livestock_movement_acts as herd
from begunici.app_types.animals.barn_map import is_barn_map_lamb
from begunici.app_types.veterinary.vet_models import PlaceMovement
from . import barns
from .models import BarnFeedDocument, BarnFeedMovement, BarnFeedPeriod, FeedProduct
from .plan import number
from .norm_history import norms_by_date
from .packaging import group_map


def dates(start, end):
    return [start + timedelta(days=offset) for offset in range((end - start).days + 1)]


def _daily_population(barn, start, end):
    """Attribute feed to the barn occupied at the start of each accounting day."""
    places = set(barns.places_by_barn()[barn]) if barn is not None else None
    days = dates(start, end)
    counts = {day: dict.fromkeys(feed_plan.FEED_GROUP_LABELS, 0) for day in days}
    unclassified = dict.fromkeys(days, 0)
    animal_types = Counter()
    if places is not None and not places:
        return {day: (counts[day], 0) for day in days}, animal_types

    animals = [(kind, animal) for kind, animal in herd.get_all_animals()
               if not animal.birth_date or animal.birth_date <= end]
    movements = defaultdict(list)
    if places is not None:
        for event in PlaceMovement.objects.filter(created_at__date__gte=start).order_by("created_at", "pk"):
            movements[event.tag_id].append(event)
        animals = [(kind, animal) for kind, animal in animals if animal.place_id in places or any(
            event.old_place_id in places or event.new_place_id in places for event in movements[animal.tag_id])]
    tag_ids = {animal.tag_id for _, animal in animals}
    histories = herd.build_status_history_map(tag_ids)
    archive_dates = herd.build_archive_dates_map(tag_ids, histories)

    for kind, animal in animals:
        transfers = movements[animal.tag_id]
        transfer_dates = [herd.normalize_date(event.created_at) for event in transfers]
        statuses = histories[animal.tag_id]
        status_dates = [herd.normalize_date(event.change_date) for event in statuses]
        for day in days:
            next_transfer = bisect_left(transfer_dates, day)
            place = transfers[next_transfer].old_place_id if next_transfer < len(transfers) else animal.place_id
            if not herd.is_active_on_date(animal, histories, archive_dates, day):
                continue
            next_after_day = bisect_right(transfer_dates, day)
            end_place = transfers[next_after_day].old_place_id if next_after_day < len(transfers) else animal.place_id
            if day == end and (places is None or end_place in places):
                display_type = "Lamb" if is_barn_map_lamb(kind, animal, day) else kind
                animal_types[display_type] += 1
            if places is not None and place not in places:
                continue
            status_index = bisect_right(status_dates, day)
            if status_index:
                status = statuses[status_index - 1].new_status
            else:
                status = statuses[0].old_status if statuses else animal.animal_status
            group = feed_plan.classify_feed_plan_animal(animal, day, status_name=status.status_type if status else None)
            if group:
                counts[day][group] += 1
            else:
                unclassified[day] += 1
    return {day: (counts[day], unclassified[day]) for day in days}, animal_types


def daily_headcounts(barn, start, end):
    counts, _ = _daily_population(barn, start, end)
    return counts


def _plan_norms(plan):
    return {(cell["product_id"], row["group"]): Decimal(cell["norm"]) if cell["norm"] != "" else None
            for row in plan["rows"] for cell in row["cells"]}


def _ration(counts, norms, root):
    per_group = [(headcount, norms.get((root, group))) for group, headcount in counts.items() if headcount]
    demand = sum((headcount * (norm or barns.ZERO) for headcount, norm in per_group), barns.ZERO)
    return demand, any(norm is None for _, norm in per_group)


def _monthly_snapshots(barn, start, end):
    periods = BarnFeedPeriod.objects.filter(barn=barn, month__range=(start.replace(day=1), end.replace(day=1)))
    return {month: _plan_norms(snapshot) for month, snapshot in periods.values_list("month", "plan")
            if snapshot.get("rows")}


def ration_timeline(barn, start, end, plan=None):
    if plan and plan.get("rows"):
        snapshots = {start.replace(day=1): _plan_norms(plan)}
    elif barn is not None:
        snapshots = _monthly_snapshots(barn, start, end)
    else:
        snapshots = {}
    dated, changed = norms_by_date(start, end)
    for day, rates in dated.items():
        snapshot = snapshots.get(day.replace(day=1), {})
        rates.update({key: value for key, value in snapshot.items() if key not in changed})
    return dated


def weekly_rations(barn, monday, sunday, today, product_ids):
    as_of = min(sunday, today)
    counts_by_date, animal_types = _daily_population(barn, monday, as_of)
    current_counts, unknown = counts_by_date[as_of]
    timeline = ration_timeline(barn, monday, sunday)
    planned, elapsed, daily = defaultdict(Decimal), defaultdict(Decimal), {}
    for day in dates(monday, sunday):
        counts, _ = counts_by_date.get(day, (current_counts, unknown))
        if day > as_of and day == as_of + timedelta(days=1):
            # Today's transfers count in the receiving barn from tomorrow.
            current_counts, unknown = daily_headcounts(barn, day, day)[day]
            counts = current_counts
        norms = timeline[day]
        for pk in product_ids:
            demand, _ = _ration(counts, norms, pk)
            planned[pk] += demand
            if day <= today:
                elapsed[pk] += demand
            if day == as_of:
                daily[pk] = demand
    return animal_types, planned, elapsed, daily


def consumption_estimate(barn, start, end, rows, plan=None, *, last_consumption_day=None, used_by_day=None):
    headcounts = daily_headcounts(barn, start, end)
    last_consumption_day = last_consumption_day or end
    timeline = ration_timeline(barn, start, last_consumption_day, plan)

    # Keep stock in separate catalogue items. Variants share their feed type's ration.
    groups = defaultdict(list)
    product_groups = group_map()
    for row in rows:
        pk = row["product"].pk
        groups[product_groups[pk]].append(pk)
    balances = {pk: quantity for pk, (quantity, _) in barns.barn_balances(barn, before=start).items()}
    movements = defaultdict(list)
    for movement in BarnFeedMovement.objects.filter(document__barn=barn, document__date__range=(start, end)).values(
            "document__date", "product_id").annotate(quantity=Sum("amount")):
        movements[movement["document__date"]].append((movement["product_id"], movement["quantity"]))
    confirmed_days = set()
    for week in barns.active_weeks(barn).filter(date__range=(start, end)):
        confirmed_days.update(dates(date.fromisoformat(week.payload["start"]), week.date))

    missing_norms = False
    for day, (counts, _) in headcounts.items():
        for pk, quantity in movements[day]:
            balances[pk] = balances.get(pk, barns.ZERO) + quantity
        if day > last_consumption_day or day in confirmed_days:
            continue
        norms = timeline[day]
        for root, variants in groups.items():
            demand, missing = _ration(counts, norms, root)
            missing_norms |= missing
            available = {pk: max(barns.ZERO, balances.get(pk, barns.ZERO)) for pk in variants}
            total = sum(available.values(), barns.ZERO)
            if total and demand:
                consumed = min(total, demand)
                if used_by_day is not None:
                    used_by_day.setdefault(day, {})[root] = consumed
                fraction = consumed / total
                for pk, quantity in available.items():
                    if quantity:
                        balances[pk] -= quantity * fraction

    for row in rows:
        remaining = max(barns.ZERO, balances.get(row["product"].pk, barns.ZERO)).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        row["estimated_remaining"] = min(remaining, row["available"])
        row["estimated_use"] = row["available"] - row["estimated_remaining"]
    end_counts, end_unclassified = headcounts[end]
    return {"heads": sum(end_counts.values()) + end_unclassified,
            "animal_days": sum(sum(counts.values()) + unknown for counts, unknown in headcounts.values()),
            "unclassified_days": sum(unknown for _, unknown in headcounts.values()),
            "missing_norms": missing_norms}


def _first_delivery(barn, through):
    return (BarnFeedDocument.objects.filter(barn=barn, kind="delivery", reversal__isnull=True, date__lte=through)
            .order_by("date").values_list("date", flat=True).first())


def live_balance_estimate(barn, today, stock, *, include_day=False, used_by_day=None):
    """Use the latest confirmed balance and add forecasts for completed days."""
    confirmed = barns.last_reconciliation(barn, today)
    start = confirmed.date + timedelta(days=1) if confirmed else _first_delivery(barn, today) or today
    last_day = today if include_day else today - timedelta(days=1)
    quantities = {pk: quantity for pk, (quantity, _) in stock.items()}
    if start > last_day or not any(quantities.values()):
        return start, quantities

    products = FeedProduct.objects.in_bulk(quantities)
    rows = [{"product": products[pk], "available": quantity} for pk, quantity in quantities.items()]
    consumption_estimate(barn, start, today, rows, last_consumption_day=last_day, used_by_day=used_by_day)
    return start, {row["product"].pk: row["estimated_remaining"] for row in rows}


def monthly_ration_plan(barn, start, end, plan):
    """Sum the month's allowance by animal-days, independently of feed availability."""
    first_delivery = _first_delivery(barn, end)
    if first_delivery is None or not plan.get("rows"):
        return None
    start = max(start, first_delivery)
    headcounts = daily_headcounts(barn, start, end)
    timeline = ration_timeline(barn, start, end, plan)
    unclassified = any(unknown for _, unknown in headcounts.values())
    rows = []
    # Use the current catalogue for feeds added after the month's plan was saved.
    for product in FeedProduct.objects.filter(plan_product__isnull=True):
        rations = [_ration(counts, timeline[day], product.pk) for day, (counts, _) in headcounts.items()]
        quantity = sum((amount for amount, _ in rations), barns.ZERO)
        missing = any(missing for _, missing in rations)
        rows.append({"product": product.pk, "name": product.name, "unit": product.get_unit_display(),
                     "amount": number(quantity), "incomplete": unclassified or missing})
    return {"from": start.isoformat(), "rows": rows}
