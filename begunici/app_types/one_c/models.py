from datetime import timedelta
import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone

from . import archived_tables  # noqa: F401 — keep the historical table definitions registered

FARM_NAME = 'ООО «Ферма „Бегуницы“»'
FAMILIES = {"feed": "Корма", "vet": "Ветпрепараты"}


class SyncState(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=1)
    since = models.DateField(null=True)
    catalog_date = models.DateTimeField(null=True)


class Item(models.Model):
    """One external card, at most one receiving destination. Several cards can share a destination."""
    uid = models.UUIDField(primary_key=True)
    name = models.CharField(max_length=350)
    code = models.CharField(max_length=64, blank=True)
    group = models.CharField(max_length=250, blank=True)
    unit = models.CharField(max_length=60, blank=True)
    unit_code = models.CharField(max_length=32, blank=True)
    unit_uid = models.UUIDField(null=True)
    active = models.BooleanField(default=True)
    family = models.CharField(max_length=8, choices=[*FAMILIES.items(), ("skip", "Не учитывать")], blank=True)
    local_id = models.PositiveBigIntegerField(null=True)
    local_unit = models.CharField(max_length=12, blank=True)
    xml_quantity = models.DecimalField(max_digits=16, decimal_places=6, default=1)
    local_quantity = models.DecimalField(max_digits=16, decimal_places=6, default=1)
    changed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, related_name="+")
    revision = models.PositiveIntegerField(default=1)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(xml_quantity__gt=0, local_quantity__gt=0),
                                   name="one_c_positive_ratio"),
        ]


def preview_expiry():
    return timezone.now() + timedelta(minutes=30)


class ImportBatch(models.Model):
    id = models.UUIDField(default=uuid.uuid4, primary_key=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    kind = models.CharField(max_length=12)
    filename = models.CharField(max_length=240)
    created = models.DateTimeField(auto_now_add=True)
    expires = models.DateTimeField(default=preview_expiry)
    applied = models.DateTimeField(null=True)
    since = models.DateField(null=True)
    # Temporary parsed input, no XML blobs. Removed at confirmation or the next cleanup.
    payload = models.JSONField(default=list)
    digest = models.CharField(max_length=64)
    summary = models.JSONField(default=dict)


class Receipt(models.Model):
    batch = models.ForeignKey(ImportBatch, on_delete=models.PROTECT, related_name="receipts")
    organization = models.UUIDField()
    uid = models.UUIDField()
    fingerprint = models.CharField(max_length=64)
    day = models.DateField()
    number = models.CharField(max_length=100)
    supplier = models.CharField(max_length=250)
    incoming = models.CharField(max_length=100, blank=True)
    incoming_day = models.DateField(null=True)
    lines = models.JSONField()
    feed = models.OneToOneField("feed_inventory.FeedDocument", on_delete=models.PROTECT, null=True, related_name="+")
    vet = models.OneToOneField("vet_inventory.VetDocument", on_delete=models.PROTECT, null=True, related_name="+")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["organization", "uid"], name="one_c_single_receipt"),
        ]
        ordering = ["-day", "-pk"]
