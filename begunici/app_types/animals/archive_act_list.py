from collections import defaultdict
from datetime import date, datetime

from begunici.app_types.veterinary.vet_models import StatusHistory

from .act_numbering import Source, act_sort_key, archive_source, number_for
from .age_utils import archive_age_dates, as_local_date
from .archive_acts import ANIMAL_TYPE_MODELS, get_archive_act_template_config, normalize_date
from .models import ArchiveAct


def _parse_bound(value):
    if value:
        try:
            return datetime.strptime(value, "%Y-%m-%d").date()
        except ValueError:
            pass
    return None


class ArchiveActList:
    def __init__(self, animals, *, date_from=None, date_to=None, exit_dates=None):
        tag_ids = {animal.tag_id for animal in animals}
        self.acts = {
            act.tag_id: act
            for act in ArchiveAct.objects.filter(tag_id__in=tag_ids)
            .order_by("tag_id", "-updated_at", "-id")
            .distinct("tag_id")
        }
        fallback_tags = tag_ids - {
            tag_id for tag_id, act in self.acts.items() if act.status_date
        }
        self.history = {
            (tag_id, status_id): changed_at
            for tag_id, status_id, changed_at in StatusHistory.objects.filter(tag_id__in=fallback_tags)
            .order_by("tag_id", "new_status_id", "-change_date", "-id")
            .distinct("tag_id", "new_status_id")
            .values_list("tag_id", "new_status_id", "change_date")
        }
        start, end = _parse_bound(date_from), _parse_bound(date_to)
        dated_animals = [
            (self._sort_date(animal) if exit_dates is None else exit_dates[animal.tag_id], animal)
            for animal in animals
        ]
        self.animals = [
            animal
            for archived_on, animal in sorted(dated_animals, key=lambda pair: pair[0], reverse=True)
            if (start is None or archived_on >= start) and (end is None or archived_on <= end)
        ]

    def _history_date(self, animal):
        return self.history.get((animal.tag_id, animal.animal_status_id))

    def _sort_date(self, animal):
        act = self.acts.get(animal.tag_id)
        if act and act.status_date:
            return act.status_date
        changed_at = self._history_date(animal)
        # Date filtering has always used the stored date, not the local date of the act.
        return changed_at.date() if changed_at else animal.birth_date or date.min

    def _groups(self):
        group_keys = {
            act.act_group_key
            for animal in self.animals
            if (act := self.acts.get(animal.tag_id)) and act.act_group_key
        }
        group_acts = list(ArchiveAct.objects.filter(act_group_key__in=group_keys).order_by("id"))
        tag_ids_by_model, group_dates = defaultdict(set), {}
        for act in group_acts:
            model = ANIMAL_TYPE_MODELS.get(act.animal_type)
            if model:
                tag_ids_by_model[model].add(act.tag_id)
            value = act.act_date or act.status_date
            if value:
                group_dates[act.act_group_key] = min(group_dates.get(act.act_group_key, value), value)

        # Search selects the act, but its members need not match the search.
        members = {
            (model, animal.tag_id): animal
            for model, tag_ids in tag_ids_by_model.items()
            for animal in model.objects.filter(tag_id__in=tag_ids, is_archived=True)
            .select_related("tag", "animal_status")
        }
        groups = defaultdict(list)
        for act in group_acts:
            animal = members.get((ANIMAL_TYPE_MODELS.get(act.animal_type), act.tag_id))
            if animal:
                groups[act.act_group_key].append(animal)
        return groups, group_dates

    def act_rows(self):
        groups, group_dates = self._groups()
        entries = {}
        for animal in self.animals:
            tag = animal.tag
            if not tag:
                continue
            act = self.acts.get(animal.tag_id)
            group_key = act.act_group_key if act else None
            key = group_key or (animal.get_animal_type(), tag.tag_number)
            if key not in entries:
                entries[key] = (act, groups.get(group_key) or [animal])

        archived_dates = archive_age_dates({animals[0].tag_id for _, animals in entries.values()})
        rows = []
        for act, animals in entries.values():
            first = animals[0]
            status = first.animal_status
            archived_date = archived_dates.get(first.tag_id)
            if act:
                source = archive_source(act, group_dates)
            else:
                fallback_date = normalize_date(self._history_date(first)) if status else None
                source = Source("archive", f"tag:{first.tag_id}", fallback_date)
            tag_items = [
                {
                    "animal_type": animal.get_animal_type(),
                    "tag_number": animal.tag.tag_number,
                    "display_name": (
                        animal.get_display_name()
                        if hasattr(animal, "get_display_name")
                        else animal.tag.tag_number
                    ),
                }
                for animal in animals
            ]
            rows.append(
                {
                    # Preserve the registry's lookup order and request-local cache.
                    "act_number": number_for(source),
                    "act_date": source.date if act else as_local_date(archived_date),
                    "tag_number": first.tag.tag_number,
                    "animal_type": first.get_animal_type(),
                    "display_name": ", ".join(item["display_name"] for item in tag_items),
                    "group_animals": tag_items,
                    "status": status.status_type if status else "Нет данных",
                    "status_color": status.color if status else "#FFFFFF",
                    "archived_date": archived_date,
                    "can_download_act": bool(get_archive_act_template_config(status.status_type if status else "")),
                }
            )
        return sorted(
            rows,
            key=lambda row: act_sort_key(row["act_number"], row["act_date"]),
            reverse=True,
        )
