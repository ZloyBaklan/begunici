import json
from pathlib import Path

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, transaction

from begunici.app_types.feed_inventory.models import FeedProduct
from begunici.app_types.inventory.models import Product
from begunici.app_types.one_c.models import HEADER_BINDING_KINDS, Reference, SourceBinding, binding_kind
from begunici.app_types.one_c.sources import UNITS
from begunici.app_types.vet_inventory.models import VetProduct


CATALOGS = {"feed": FeedProduct, "vet": VetProduct, "product": Product}


def local_product(entry):
    family = entry["family"]
    model = CATALOGS[family]
    query = model.objects.active() if family == "vet" else model.objects.all()
    key, unit_field = ("code", "price_unit") if family == "product" else ("name", "unit")
    card = query.filter(**{key: entry["local"], unit_field: entry["unit"]}).first()
    if card is None:
        raise CommandError(f'Нет позиции Begunici в указанной единице: {family}, {entry["local"]}, {entry["unit"]}.')
    return f"{family}:{card.pk}", getattr(card, f"get_{unit_field}_display")()


class Command(BaseCommand):
    help = "Check or load a reviewed 1C reference manifest without overwriting existing records."

    def add_arguments(self, parser):
        parser.add_argument("manifest", type=Path)
        parser.add_argument("--apply", action="store_true", help="Write the reviewed records to this database.")

    def handle(self, *args, **options):
        try:
            manifest = json.loads(options["manifest"].read_text(encoding="utf-8-sig"))
            if manifest.get("version") != 1:
                raise ValueError("Unsupported manifest version.")
            with transaction.atomic():
                self.load_manifest(manifest, apply=options["apply"])
        except (IntegrityError, KeyError, OSError, TypeError, ValidationError, ValueError) as error:
            raise CommandError(str(error)) from error

    def load_manifest(self, manifest, *, apply):
        cards, identities = {}, set()
        new_cards = 0
        for entry in manifest["references"]:
            key = entry["key"]
            card = Reference(**{k: v for k, v in entry.items() if k != "key"}, active=True)
            card.full_clean(validate_unique=False, validate_constraints=False)
            identity = (card.kind, card.uid)
            if key in cards or identity in identities:
                raise CommandError(f"Повтор карточки в манифесте: {key}.")
            identities.add(identity)
            existing = Reference.objects.select_for_update().filter(kind=card.kind, uid=card.uid).first()
            if existing is None:
                if apply:
                    card.save(force_insert=True)
                new_cards += 1
            else:
                fields = ("name", "code", "org_id_1c", "partner_id_1c", "active")
                if any(getattr(existing, field) != getattr(card, field) for field in fields):
                    raise CommandError(f"Карточка {key} отличается от существующей. Изменения не внесены.")
                card = existing
            cards[key] = card

        bindings = set()
        new_bindings = 0
        for entry in manifest["bindings"]:
            card = cards[entry["ref"]]
            if "family" in entry:
                local_key, source_unit = local_product(entry)
                unit = cards[entry["unit_ref"]]
                if unit.kind != "unit" or UNITS.get(source_unit, ("", ""))[0] != unit.code:
                    raise CommandError(f"{local_key}: единицы 1С и Begunici не совпадают.")
            else:
                local_key, source_unit, unit = entry["key"], "", None
                if local_key not in HEADER_BINDING_KINDS and not local_key.startswith(("warehouse:", "supplier:")):
                    raise CommandError(f"{local_key}: неизвестный ключ сопоставления шапки.")
            binding_key = (local_key, source_unit)
            if binding_key in bindings or card.kind != binding_kind(local_key) or (card.kind == "item") != bool(unit):
                raise CommandError(f"{local_key}: повтор или несовместимый тип сопоставления.")
            bindings.add(binding_key)
            existing = SourceBinding.objects.select_for_update().filter(local_key=local_key, source_unit=source_unit).first()
            if existing is not None:
                if existing.card_id != card.pk or existing.unit_id != getattr(unit, "pk", None) or existing.factor != 1:
                    raise CommandError(f"{local_key}: есть другое сопоставление. Изменения не внесены.")
            else:
                if apply:
                    binding = SourceBinding(local_key=local_key, source_unit=source_unit, card=card, unit=unit)
                    binding.full_clean()
                    binding.save(force_insert=True)
                new_bindings += 1
        status = "Записано" if apply else "Будет создано (без записи)"
        self.stdout.write(f"{status}: карточек {new_cards}/{len(cards)}, соответствий {new_bindings}/{len(bindings)}.")
