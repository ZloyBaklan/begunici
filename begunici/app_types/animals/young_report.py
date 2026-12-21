"""Batch the same lookups used in the on-screen young stock cards."""
from collections import Counter, defaultdict

from django.db import connection
from django.db.models import Count
from django.db.models.functions import Upper

from .models import Ewe, Lambing, Maker, Ram, Sheep
from begunici.app_types.veterinary.vet_models import Tag, WeightRecord


def _mother_tags(numbers, split_terms):
    # The card chooses the first sheep by pk, then the first ewe. Preserve
    # substring matching and all four spelling variants, including literal %.
    pairs = [(value, variant) for value in numbers for term in split_terms(value)
             for variant in {term, term.lower(), term.upper(), term.title()}]
    matches = {}
    if not pairs:
        return matches
    names, variants = zip(*pairs)
    quote = connection.ops.quote_name
    with connection.cursor() as cursor:
        for model in (Sheep, Ewe):
            cursor.execute(f"""
                SELECT DISTINCT ON (w.name) w.name, t.tag_number
                FROM unnest(%s::text[], %s::text[]) AS w(name, variant)
                JOIN {quote(Tag._meta.db_table)} t ON strpos(t.tag_number, w.variant) > 0
                JOIN {quote(model._meta.db_table)} m ON m.tag_id = t.id
                ORDER BY w.name, m.id
            """, [list(names), list(variants)])
            for name, tag in cursor:
                matches.setdefault(name, tag)
    return matches


def _birth_totals(keys):
    # Use the database's own UPPER, matching Django's PostgreSQL iexact
    # semantics even when the cluster uses the C locale.
    with connection.cursor() as cursor:
        cursor.execute("SELECT value, upper(value) FROM unnest(%s::text[]) v(value)",
                       [list({mother for _, mother in keys})])
        upper = dict(cursor.fetchall())
    days = {day for day, _ in keys}
    wanted = {(day, upper[mother]) for day, mother in keys}
    counts = Counter()
    for model in (Ram, Maker, Ewe, Sheep):
        children = (model.objects.filter(birth_date__in=days).order_by()
                    .annotate(mom=Upper("mother")).filter(mom__in=upper.values())
                    .values("birth_date", "mom").annotate(n=Count("pk")))
        for row in children:
            counts[row["birth_date"], row["mom"]] += row["n"]
    lambings = (Lambing.objects.filter(is_active=False, actual_lambing_date__in=days)
                .order_by("-id").values_list("actual_lambing_date", "number_of_lambs",
                                             "dead_lambs_count", Upper("sheep__tag__tag_number"),
                                             Upper("ewe__tag__tag_number"), Upper("mother_tag_text")))
    totals = {}
    for day, live, dead, *mothers in lambings.iterator(chunk_size=500):
        for mother in mothers:
            key = day, mother
            if key in wanted and key not in totals:
                totals[key] = max(live or 0, counts[key]) + (dead or 0)
    # Only a missing lambing allows a per-animal manual value.
    return {(day, mother): totals[day, upper[mother]]
            for day, mother in keys if (day, upper[mother]) in totals}


def report_rows(items, split_terms, birth_weight, weaning, display_date, fallback):
    for start in range(0, len(items), 250):
        animals = [a for _, _, a in items[start:start + 250]]
        keys = {(a.birth_date, a.mother.strip()) for a in animals if (a.mother or "").strip()}
        totals = _birth_totals(keys) if keys else {}
        tags = _mother_tags({mother for _, mother in keys}, split_terms)
        readings = defaultdict(list)
        for record in WeightRecord.objects.filter(tag_id__in=[a.tag_id for a in animals]).iterator():
            readings[record.tag_id].append(record)
        for i, animal in enumerate(animals, start + 1):
            mother = (animal.mother or "").strip()
            birth_type = totals.get((animal.birth_date, mother), animal.tag.imported_litter_size)
            label = tags.get(mother, mother or "-")
            if mother and not split_terms(mother):
                label = fallback(mother)[0]
            animal.tag._export_weights = readings[animal.tag_id]
            try:
                yield [i, animal.tag.tag_number, str(birth_type or "-"),
                       display_date(animal.birth_date), birth_weight(animal), weaning(animal), label]
            finally:
                del animal.tag._export_weights
