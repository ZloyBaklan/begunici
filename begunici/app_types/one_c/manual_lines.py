import json
import os
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import UUID

from django.conf import settings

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


def config():
    """Load only the selected installation's mappings; never fall back from an explicit path."""
    legacy = Path(__file__).with_name("catalog_data") / "manual-kk60.json"
    configured = getattr(settings, "ONE_C_MANUAL_LINES_FILE", os.environ.get("ONE_C_MANUAL_LINES_FILE", legacy))
    if not configured:
        return {}
    try:
        file = Path(configured)
        if not file.is_file():
            return {}
        with file.open("rb") as stream:
            raw = stream.read(256 * 1024 + 1)
        if len(raw) > 256 * 1024:
            return {}
        data = json.loads(raw.decode("utf-8-sig"))
        if data.get("version") != 1 or not isinstance(data["local"], str) or not data["local"].strip():
            return {}
        if not isinstance(data["references"], list) or not isinstance(data["choices"], list):
            return {}
        refs = {r["key"]: (r["kind"], UUID(r["uid"])) for r in data["references"]}
        if len(refs) != len(data["references"]) or len(data["choices"]) > 100:
            return {}
        for choice in data["choices"]:
            factor = Decimal(choice["factor"])
            if (refs[choice["item"]][0] != "item" or refs[choice["unit"]][0] != "unit"
                    or not factor.is_finite() or not 0 < factor < 1_000_000 or factor.as_tuple().exponent < -6
                    or not isinstance(choice["reason"], str) or not choice["reason"].strip()):
                return {}
        return data
    except (OSError, ValueError, InvalidOperation, KeyError, TypeError, AttributeError, RecursionError):
        return {}


def manual_line_choices(document, bindings):
    source_type = document.origin_key.partition(":")[0]
    if FEED_OPERATIONS.get(source_type) != document.kind:
        return {}
    mapping = config()
    if not mapping:
        return {}
    product = FeedProduct.objects.filter(name=mapping["local"], unit="kg").values_list("pk", flat=True).first()
    if not product or (f"feed:{product}", "кг") in bindings:
        return {}
    rows = {
        i: row for i, row in enumerate(document.source.get("rows", []))
        if row.get("local_key") == f"feed:{product}" and row.get("source_unit") == "кг" and row.get("quantity")
    }
    if not rows:
        return {}

    identities = {entry["key"]: (entry["kind"], UUID(entry["uid"])) for entry in mapping["references"]}
    cards = {(card.kind, card.uid): card for card in Reference.objects.filter(
        active=True, uid__in=[uid for _, uid in identities.values()],
    )}
    result = {}
    for i, row in rows.items():
        options = []
        for choice in mapping["choices"]:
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
