"""Estimate consumption from dated animal and feed movements."""
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.db.models import Sum
from django.utils import timezone

from begunici.app_types.animals import feed_plan, livestock_movement_acts as herd
from begunici.app_types.animals.models import AnimalGroupTransfer
from begunici.app_types.animals.barn_map import is_barn_map_lamb
from begunici.app_types.veterinary.vet_models import PlaceMovement
from . import barns
from .models import BarnFeedDocument, BarnFeedMovement, BarnFeedPeriod, FeedProduct, FeedSettings
from .seasonal import classify, groups_for, season_on
from .plan import number
from .norm_history import norms_by_date
from .packaging import group_map


def dates(start, end):
    return [start + timedelta(days=offset) for offset in range((end - start).days + 1)]


def _daily_population(barn, start, end):
    """Attribute feed to the barn occupied at the start of each accounting day."""
    places = set(barns.places_by_barn()[barn]) if barn is not None else None
    days = dates(start, end)
    if not days:
        return {}, Counter()
    cutoff = FeedSettings.objects.get(pk=1).seasonal_from
    seasons = {day: season_on(day, cutoff) for day in days}
    counts = {day: dict.fromkeys(groups_for(seasons[day]), 0) for day in days}
    today = timezone.localdate()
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

    weights = defaultdict(list)
    kinds = defaultdict(list)
    if seasons[end]:
        records = herd.WeightRecord.objects.filter(
            tag_id__in=tag_ids, weight_date__lte=end, weight__gt=0,
        ).order_by("tag_id", "weight_date", "pk").values_list("tag_id", "weight_date", "weight")
        for tag_id, day, value in records.iterator():
            weights[tag_id].append((day, value))
        models = dict(herd.ANIMAL_MODELS)
        history = AnimalGroupTransfer.objects.filter(
            tag_id__in=tag_ids, from_type__in=models, to_type__in=models,
        ).order_by("transfer_date", "pk").values_list("tag_id", "transfer_date", "from_type", "to_type")
        for tag_id, day, source, target in history:
            kinds[tag_id].append((day, source, target))
        lambings = herd.build_sheep_first_lambing_map()

    for kind, animal in animals:
        readings = weights[animal.tag_id]
        changes = kinds[animal.tag_id]
        if seasons[end] and not changes and kind == "Sheep" and herd.was_sheep_ewe_on_date(animal, start, lambings):
            changes = [(lambings[animal.pk].actual_lambing_date, "Ewe", "Sheep")]
        daily_kind = changes[0][1] if changes else kind
        weight = None
        reading = change = 0
        transfers = movements[animal.tag_id]
        transfer_dates = [herd.normalize_date(event.created_at) for event in transfers]
        statuses = herd.reporting_status_history(animal, histories[animal.tag_id])
        status_dates = [herd.normalize_date(event.change_date) for event in statuses]
        for day in days:
            next_transfer = bisect_left(transfer_dates, day)
            place = transfers[next_transfer].old_place_id if next_transfer < len(transfers) else animal.place_id
            if not herd.is_active_on_date(animal, archive_dates, day):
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
                if (status and status.status_type in herd.ARCHIVE_STATUS_NAMES
                        and herd.is_currently_active(animal)):
                    status = animal.animal_status
            if seasons[day]:
                while reading < len(readings) and readings[reading][0] <= day:
                    weighed, value = readings[reading]
                    if not animal.birth_date or weighed >= animal.birth_date:
                        weight = value
                    reading += 1
                while change < len(changes) and changes[change][0] <= day:
                    daily_kind = changes[change][2]
                    change += 1
                if day == today and herd.is_currently_active(animal):
                    status = animal.animal_status
                group = classify(daily_kind, status.status_type if status else None, weight, seasons[day])
            else:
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


def daily_stock(barn, start, end, roots, mapping):
    """Replay from a measured balance. A shortage is a daily gap, not a debt."""
    first = _first_delivery(barn, end)
    previous = barns.last_reconciliation(barn, start - timedelta(days=1))
    base = previous.date + timedelta(days=1) if previous else first
    replay = min(start, base or start)
    population, types = _daily_population(barn, replay, end)
    timeline = ration_timeline(barn, replay, end)
    stock = defaultdict(Decimal)
    for pk, (amount, _) in barns.barn_balances(barn, before=replay).items():
        stock[mapping[pk]] += amount
    ledger = stock.copy()
    movements = defaultdict(list)
    entries = BarnFeedMovement.objects.filter(document__barn=barn, document__date__range=(replay, end))
    for day, pk, amount, kind, reversal in entries.values_list(
            "document__date", "product_id", "amount", "document__kind", "document__reversal_of__kind"):
        movements[day].append((mapping[pk], amount, reversal or kind))
    resets = set(BarnFeedDocument.objects.filter(
        barn=barn, kind__in=("week", "close"), reversal__isnull=True, date__range=(replay, end),
    ).values_list("date", flat=True))
    days = {}
    for day, (counts, unknown) in population.items():
        for root, amount, kind in movements[day]:
            ledger[root] += amount
            if kind not in ("week", "close"):
                stock[root] += amount
        tracked = first is not None and day >= first
        rows = {}
        for pk in roots:
            demand, missing = _ration(counts, timeline[day], pk)
            opening = max(barns.ZERO, stock[pk]) if tracked else None
            remaining = opening - demand if tracked else None
            if tracked:
                stock[pk] = max(barns.ZERO, remaining)
            if day >= start:
                rows[pk] = {"plan": demand, "missing": missing, "opening": opening, "remaining": remaining,
                            "shortage": max(barns.ZERO, -remaining) if tracked else None,
                            "used": min(opening, demand) if tracked else None}
        if day >= start:
            days[day] = {"rows": rows, "groups": counts, "unclassified": unknown, "tracked": tracked}
        if day in resets:
            # Measured stock already includes the week's/month's consumption.
            stock = ledger.copy()
    return days, types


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
