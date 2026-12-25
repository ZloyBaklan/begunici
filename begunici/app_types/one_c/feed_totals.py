"""Historical head-days by SP-20 group and actual, farm-wide stock movements."""
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal

from django.db.models import Q, Sum

from begunici.app_types.animals import feed_plan, livestock_movement_acts as herd
from begunici.app_types.animals.models import AnimalGroupTransfer
from begunici.app_types.feed_inventory.models import BarnFeedMovement, FeedMovement, FeedProduct, FeedSettings
from begunici.app_types.feed_inventory.barn_forecast import daily_headcounts
from begunici.app_types.feed_inventory.seasonal import ALL_LABELS, groups_for, season_on
from begunici.app_types.feed_inventory.norm_history import norms_by_date

GROUPS = {
    "sheep": ("матки", "Овцематки"),
    "maker": ("бараны", "Бараны-производители"),
    "ewe": ("ярки", "Ярки"),
    "ram": ("откорм", "Баранчики на откорм"),
    "progeny": ("молодняк", "Молодняк к отбивке"),
}
ZERO = Decimal(0)
ANIMAL_TYPES = dict(herd.ANIMAL_MODELS)


def _group_transfers(tag_ids):
    history = defaultdict(list)
    rows = AnimalGroupTransfer.objects.filter(
        tag_id__in=tag_ids, from_type__in=ANIMAL_TYPES, to_type__in=ANIMAL_TYPES,
    ).order_by("transfer_date", "pk").values_list("tag_id", "transfer_date", "from_type", "to_type")
    for tag_id, day, source, target in rows:
        history[tag_id].append((day, source, target))
    return history


def report_groups(month):
    season = season_on(month, FeedSettings.objects.get(pk=1).seasonal_from)
    if not season:
        return GROUPS.copy()
    return {key: (label.replace(':', ''), label) for key, label in groups_for(season).items()}


def _population(days):
    season = season_on(days[0], FeedSettings.objects.get(pk=1).seasonal_from)
    if season:
        groups = groups_for(season)
        daily = daily_headcounts(None, days[0], days[-1])
        result = {key: {day: Counter({key: counts[key]}) if counts[key] else Counter()
                        for day, (counts, _) in daily.items()} for key in groups}
        if any(unknown for _, unknown in daily.values()):
            result["unknown"] = {day: Counter({None: unknown}) if unknown else Counter()
                                 for day, (_, unknown) in daily.items()}
        return result

    # The five livestock groups differ from the eight ration categories. Keep
    # both dimensions until each day's allowance has been calculated.
    result = {key: {day: Counter() for day in days} for key in GROUPS}
    animals = herd.get_all_animals()
    tag_ids = {animal.tag_id for _, animal in animals}
    histories = herd.build_status_history_map(tag_ids)
    exits = herd.build_archive_dates_map(tag_ids, histories)
    lambings = herd.build_sheep_first_lambing_map()
    transfers = _group_transfers(tag_ids)
    for kind, animal in animals:
        # A transfer replaces the animal record. Replay its previous types even
        # when the first transfer is later than the month being printed.
        history = transfers.get(animal.tag_id)
        if not history and kind == "Sheep" and herd.was_sheep_ewe_on_date(animal, days[0], lambings):
            history = [(lambings[animal.pk].actual_lambing_date, "Ewe", "Sheep")]
        daily_kind = history[0][1] if history else kind
        by_day = {max(days[0], day): target for day, _, target in history or ()}
        profiles = {kind: animal}
        events = herd.reporting_status_history(animal, histories[animal.tag_id])
        status = events[0].old_status if events else animal.animal_status
        if status and status.status_type in herd.ARCHIVE_STATUS_NAMES and herd.is_currently_active(animal):
            status = animal.animal_status
        # Histories are ordered by date, then pk. The final change on the
        # first day includes the status carried forward from prior months.
        changes = {max(days[0], herd.normalize_date(event.change_date)): event.new_status for event in events}
        for day in days:
            daily_kind = by_day.get(day, daily_kind)
            status = changes.get(day, status)
            if not herd.is_active_on_date(animal, exits, day):
                continue
            # The ration classifier uses the model class and birth date. Keep
            # the temporary historical profiles in memory only.
            if daily_kind not in profiles:
                profiles[daily_kind] = ANIMAL_TYPES[daily_kind](birth_date=animal.birth_date)
            group = herd.classify_animal_group(daily_kind, animal, day, day.year, {}).split("_")[0]
            category = feed_plan.classify_feed_plan_animal(
                profiles[daily_kind], day, status_name=status.status_type if status else None,
            )
            result[group][day][category] += 1
    return result


@dataclass
class Ration:
    daily: dict = field(default_factory=dict)
    rates: set = field(default_factory=set)
    incomplete: set = field(default_factory=set)
    detail: dict = field(default_factory=dict)

    @property
    def total(self):
        return sum((q for q in self.daily.values() if q is not None), ZERO)


def rations(days, products):
    counts = _population(days)
    timeline, _ = norms_by_date(days[0], days[-1])
    usage = {}
    for key, population in counts.items():
        usage[key] = {}
        for product in products:
            ration = usage[key][product.pk] = Ration()
            for day, categories in population.items():
                qty = None if categories else ZERO
                ration.detail[day] = []
                for category, heads in categories.items():
                    rate = timeline[day].get((product.pk, category))
                    label = ALL_LABELS.get(category, "Без кормовой группы")
                    ration.detail[day].append((label, heads, rate))
                    if rate is None:
                        ration.incomplete.add(day)
                    else:
                        ration.rates.add(rate)
                        qty = (qty or ZERO) + rate * heads
                ration.daily[day] = qty
    return counts, usage


@dataclass
class FarmStock:
    opening: dict = field(default_factory=lambda: defaultdict(Decimal))
    receipts: dict = field(default_factory=dict)
    used: dict = field(default_factory=lambda: defaultdict(Decimal))
    written_off: dict = field(default_factory=lambda: defaultdict(Decimal))

    def incoming(self, pk):
        return sum((lines.get(pk, ZERO) for lines in self.receipts.values()), ZERO)

    def closing(self, pk):
        return self.opening[pk] + self.incoming(pk) - self.used[pk] - self.written_off[pk]


def stock(start, end):
    """Use ledger dates for reversals. Neither side of a barn transfer leaves the farm."""
    result = FarmStock()
    roots = {pk: parent or pk for pk, parent in FeedProduct.objects.values_list("pk", "plan_product_id")}
    for model, internal in ((FeedMovement, ("transfer", "barn_return")), (BarnFeedMovement, ("delivery", "return"))):
        movements = model.objects.filter(document__date__lte=end).exclude(
            Q(document__kind__in=internal) | Q(document__reversal_of__kind__in=internal)
        )
        if model is FeedMovement:
            movements = movements.filter(document__state__in=("posted", "reversed"))
        for row in movements.filter(document__date__lt=start).values("product_id").annotate(total=Sum("amount")):
            result.opening[roots[row["product_id"]]] += row["total"]

        current = movements.filter(document__date__gte=start)
        for row in current.values("product_id", "document__kind", "document__reversal_of__kind").annotate(total=Sum("amount")):
            kind = row["document__reversal_of__kind"] or row["document__kind"]
            if kind != "receipt":
                bucket = result.written_off if kind == "writeoff" else result.used
                bucket[roots[row["product_id"]]] -= row["total"]
        if model is not FeedMovement:
            continue

        # A receipt cancelled in this period has zero net effect. A correction
        # of an earlier period appears separately, with the original number.
        cancelled = current.filter(
            document__reversal_of__kind="receipt", document__reversal_of__date__gte=start,
        ).values("document__reversal_of_id")
        deliveries = current.filter(
            Q(document__kind="receipt") |
            Q(document__reversal_of__kind="receipt", document__reversal_of__date__lt=start)
        ).exclude(document_id__in=cancelled).select_related(
            "document__order", "document__reversal_of__order"
        ).order_by("document__date", "document_id")
        for movement in deliveries:
            doc = movement.document
            source = doc.reversal_of or doc
            supplier = source.order.supplier if source.order_id else ""
            number = ("Сторно " if doc.reversal_of_id else "") + source.number
            key = (doc.pk, doc.date, number, supplier)
            lines = result.receipts.setdefault(key, defaultdict(Decimal))
            lines[roots[movement.product_id]] += movement.amount
    return result
