"""Schema only. Preserve the five original tables in Django's migration graph and backups.

The exchange does not use or expose these models. Retiring their tables requires
a separate data retention decision and a release that supports dropping tables.
"""
import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q


class ExportDocument(models.Model):
    kind = models.CharField(max_length=32)
    uid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    operation_key = models.CharField(max_length=64, blank=True)
    root = models.ForeignKey("self", on_delete=models.PROTECT, null=True, blank=True, related_name="corrections")
    previous = models.OneToOneField("self", on_delete=models.PROTECT, null=True, blank=True, related_name="replacement")
    retail_report = models.ForeignKey("self", on_delete=models.PROTECT, null=True, blank=True, related_name="included_receipts")
    material_consumption = models.ForeignKey("feed_inventory.FeedDocument", on_delete=models.PROTECT,
                                             null=True, blank=True, related_name="one_c_allocations")
    source_key = models.CharField(max_length=48, blank=True)
    source = models.JSONField(default=dict, blank=True)
    data = models.JSONField(default=dict, blank=True)
    revision = models.PositiveIntegerField(default=1)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    changed_at = models.DateTimeField(auto_now=True)
    xml = models.BinaryField(default=bytes, blank=True, editable=False)
    bshp_xml = models.BinaryField(default=bytes, blank=True, editable=False)
    prepared_at = models.DateTimeField(null=True, editable=False)
    prepared_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, editable=False, related_name="+",
    )
    posting_reference = models.CharField(max_length=160, blank=True)
    posting_confirmed_at = models.DateTimeField(null=True, editable=False)
    posting_confirmed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, related_name="+")

    class Meta:
        ordering = ["-pk"]
        constraints = [
            models.UniqueConstraint(fields=["kind", "source_key"], condition=~Q(source_key=""),
                                    name="one_c_unique_source"),
            models.UniqueConstraint(fields=["kind", "operation_key"], condition=~Q(operation_key=""),
                                    name="one_c_unique_operation"),
        ]


class OperationIdentity(models.Model):
    kind = models.CharField(max_length=32)
    key = models.CharField(max_length=64)
    operation = models.ForeignKey(ExportDocument, on_delete=models.PROTECT, null=True, related_name="historical_keys")

    class Meta:
        constraints = [models.UniqueConstraint(fields=["kind", "key"], name="one_c_unique_identity")]


class AdjustmentReview(models.Model):
    class Outcome(models.TextChoices):
        NOT_IMPORTED = "not_imported", "Прежний XML не загружен"
        NEUTRALIZED = "neutralized", "Движение прежнего документа по позиции устранено"

    adjustment = models.ForeignKey(ExportDocument, on_delete=models.PROTECT, related_name="adjustment_reviews")
    inventory_revision = models.ForeignKey(ExportDocument, on_delete=models.PROTECT, related_name="+")
    item_uid = models.UUIDField()
    outcome = models.CharField(max_length=16, choices=Outcome.choices)
    evidence = models.CharField(max_length=250)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    reviewed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=["adjustment", "item_uid"], name="one_c_unique_adjustment_review",
        )]


REF_TYPES = (
    ("org", "Организации"), ("warehouse", "Склады"), ("department", "Подразделения"),
    ("partner", "Контрагенты"), ("contract", "Договоры"), ("item", "Номенклатура"),
    ("unit", "Единицы измерения"), ("currency", "Валюты"), ("employee", "Сотрудники"),
    ("group", "Номенклатурные группы"), ("expense", "Статьи затрат"), ("income", "Статьи доходов"),
    ("price_type", "Типы цен"), ("bank_account", "Банковские счета"), ("cash_register", "ККМ"),
)


class Reference(models.Model):
    kind = models.CharField(max_length=20, choices=REF_TYPES)
    uid = models.UUIDField("UUID в 1С")
    name = models.CharField("Наименование", max_length=150)
    code = models.CharField("Код (для счёта: номер, для единицы: ОКЕИ)", max_length=32, blank=True)
    org_id_1c = models.UUIDField("UUID организации-владельца", null=True, blank=True)
    partner_id_1c = models.UUIDField("UUID контрагента по договору", null=True, blank=True)
    active = models.BooleanField("Проверена в рабочей 1С", default=False)

    class Meta:
        ordering = ["kind", "name"]
        verbose_name = "карточка справочника 1С"
        verbose_name_plural = "Карточки справочников 1С"
        constraints = [models.UniqueConstraint(fields=["kind", "uid"], name="one_c_unique_reference")]


class SourceBinding(models.Model):
    local_key = models.CharField("Ключ Begunici", max_length=80)
    source_unit = models.CharField("Единица Begunici", max_length=30, blank=True)
    card = models.ForeignKey(Reference, on_delete=models.PROTECT, related_name="+", verbose_name="Карточка 1С")
    unit = models.ForeignKey(Reference, on_delete=models.PROTECT, null=True, blank=True, related_name="+",
                             verbose_name="Единица 1С", limit_choices_to={"kind": "unit"})
    factor = models.DecimalField("Единиц 1С за единицу Begunici", max_digits=12, decimal_places=6, default=1)
    conversion_reason = models.CharField("Основание пересчёта", max_length=250, blank=True)

    class Meta:
        verbose_name = "соответствие Begunici и 1С"
        verbose_name_plural = "Соответствия Begunici и 1С"
        constraints = [models.UniqueConstraint(fields=["local_key", "source_unit"], name="one_c_unique_binding")]
