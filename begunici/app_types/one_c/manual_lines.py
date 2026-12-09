import json
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from uuid import UUID

from begunici.app_types.feed_inventory.models import FeedProduct

from .models import Reference


FEED_OPERATIONS = {"feed-receipt": "supplier", "feed-consume": "consume",
                   "feed-transfer": "transfer", "feed-writeoff": "writeoff"}


@dataclass(frozen=True)
class ManualLineChoice:
    card: Reference
    unit: Reference
    factor: Decimal
    conversion_reason: str
    amount: Decimal

    @property
    def amount_display(self):
        return format(self.amount, "f")


@lru_cache(maxsize=1)
def config():
    return json.loads(Path(__file__).with_name("catalog_data").joinpath("manual-kk60.json").read_text(encoding="utf-8"))


def manual_line_choices(document, bindings):
    source_type = document.origin_key.partition(":")[0]
    if FEED_OPERATIONS.get(source_type) != document.kind:
        return {}
    settings = config()
    product = FeedProduct.objects.filter(name=settings["local"], unit="kg").values_list("pk", flat=True).first()
    if not product or (f"feed:{product}", "кг") in bindings:
        return {}
    rows = {
        i: row for i, row in enumerate(document.source.get("rows", []))
        if row.get("local_key") == f"feed:{product}" and row.get("source_unit") == "кг" and row.get("quantity")
    }
    if not rows:
        return {}

    identities = {entry["key"]: (entry["kind"], UUID(entry["uid"])) for entry in settings["references"]}
    cards = {(card.kind, card.uid): card for card in Reference.objects.filter(
        active=True, uid__in=[uid for _, uid in identities.values()],
    )}
    result = {}
    for i, row in rows.items():
        options = []
        for choice in settings["choices"]:
            card = cards.get(identities[choice["item"]])
            unit = cards.get(identities[choice["unit"]])
            factor = Decimal(choice["factor"])
            amount = Decimal(row["quantity"]) * factor
            # EnterpriseData 1.20 accepts only three decimal places for a quantity.
            if card and unit and amount == amount.quantize(Decimal("0.001")):
                options.append(ManualLineChoice(card, unit, factor, choice["reason"], amount.normalize()))
        if options:
            result[i] = options
    return result


def selected_manual_choice(choices, row):
    return next((choice for choice in choices if str(choice.card.uid) == str(row.get("item_id"))
                 and str(choice.unit.uid) == str(row.get("unit_id"))), None)
