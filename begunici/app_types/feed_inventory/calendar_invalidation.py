"""Mark dated feed and herd changes transactionally; the worker rebuilds the read model."""
from datetime import date, timedelta

from django.db.models import F, Value
from django.db.models.functions import Coalesce, Least
from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver

from begunici.app_types.animals.livestock_movement_acts import normalize_date
from begunici.app_types.animals.models import AnimalGroupTransfer
from begunici.app_types.veterinary.vet_models import PlaceMovement, StatusHistory, WeightRecord

from .models import BarnFeedDocument, FeedAudit, FeedCalendarState


def mark_dirty(day, using="default"):
    states = FeedCalendarState.objects.using(using)
    states.get_or_create(pk=1)
    states.filter(pk=1).update(
        dirty_from=Least(Coalesce("dirty_from", Value(day)), Value(day)),
        revision=F("revision") + 1,
    )


@receiver([post_save, post_delete], sender=BarnFeedDocument)
def barn_document_changed(sender, instance, using, raw=False, **kwargs):
    if raw:
        return
    original = instance.reversal_of if instance.reversal_of_id else instance
    day = original.date
    if original.kind == "week":
        day = date.fromisoformat(original.payload["start"])
    elif original.kind == "close":
        day = day.replace(day=1)
    mark_dirty(day, using)


@receiver([post_save, post_delete], sender=FeedAudit)
def norms_changed(sender, instance, using, raw=False, **kwargs):
    if not raw and instance.action == "Изменены нормы потребления" and instance.data.get("changes"):
        mark_dirty(normalize_date(instance.created_at) + timedelta(days=1), using)


HERD_DATES = {PlaceMovement: "created_at", WeightRecord: "weight_date",
              StatusHistory: "change_date", AnimalGroupTransfer: "transfer_date"}


@receiver(pre_save, sender=AnimalGroupTransfer)
@receiver(pre_save, sender=WeightRecord)
@receiver(pre_save, sender=PlaceMovement)
@receiver(pre_save, sender=StatusHistory)
def remember_herd_date(sender, instance, using, raw=False, **kwargs):
    if not raw and instance.pk:
        field = HERD_DATES[sender]
        instance._feed_old_date = sender.objects.using(using).filter(pk=instance.pk).values_list(field, flat=True).first()


@receiver([post_save, post_delete], sender=AnimalGroupTransfer)
@receiver([post_save, post_delete], sender=WeightRecord)
@receiver([post_save, post_delete], sender=PlaceMovement)
@receiver([post_save, post_delete], sender=StatusHistory)
def herd_changed(sender, instance, using, raw=False, **kwargs):
    if raw:
        return
    new_date = getattr(instance, HERD_DATES[sender])
    dates = [normalize_date(item) for item in (new_date, getattr(instance, "_feed_old_date", None)) if item]
    if dates:
        mark_dirty(min(dates) + timedelta(days=1 if sender is PlaceMovement else 0), using)
