import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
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

    @property
    def exchange_uid(self):
        return self.root.uid if self.root_id else self.uid

    @property
    def pending_edits(self):
        return "pending_edits" in self.data

    @property
    def form_data(self):
        return self.data.get("pending_edits", self.data)

    @property
    def origin_key(self):
        return self.root.source_key if self.root_id else self.source_key

    @property
    def matched_sale(self):
        return self.data.get("matched_sale") if self.kind == "sale" else None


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
HEADER_BINDING_KINDS = {
    "header:org": "org",
    "header:currency": "currency",
    "header:feed-consume:department": "department",
    "header:feed-consume:expense": "expense",
    "header:surplus:income": "income",
    "header:sp55-carcass:warehouse": "warehouse",
    "header:sp55-carcass:org": "org",
}


def binding_kind(key):
    return HEADER_BINDING_KINDS.get(key) or {"warehouse": "warehouse", "supplier": "partner"}.get(
        key.partition(":")[0], "item",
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

    def clean(self):
        if self.active and self.kind in {"contract", "bank_account", "department", "cash_register"} and not self.org_id_1c:
            raise ValidationError({"org_id_1c": "Укажите проверенного владельца карточки."})
        if self.active and self.kind == "contract" and not self.partner_id_1c:
            raise ValidationError({"partner_id_1c": "Укажите контрагента по договору."})
        if self.active and self.kind == "unit" and not (self.code.isascii() and len(self.code) == 3 and self.code.isdecimal()):
            raise ValidationError({"code": "Укажите трёхзначный код ОКЕИ."})
        if self.active and self.kind == "bank_account" and not (self.code.isascii() and len(self.code) == 20 and self.code.isdecimal()):
            raise ValidationError({"code": "Укажите подтверждённый 20-значный номер счёта."})

    def __str__(self):
        return self.name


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

    def clean(self):
        if self.factor is None or self.factor <= 0 or self.factor != 1 and not self.conversion_reason:
            raise ValidationError({"factor": "Коэффициент должен быть положительным; для пересчёта нужно основание."})
        if self.card_id:
            if self.local_key.startswith("header:") and self.local_key not in HEADER_BINDING_KINDS:
                raise ValidationError({"local_key": "Неизвестный реквизит по умолчанию."})
            expected = binding_kind(self.local_key)
            if self.card.kind != expected:
                raise ValidationError({"card": "Тип карточки не подходит для источника."})
            if expected == "item" and not self.unit_id:
                raise ValidationError({"unit": "Укажите единицу карточки."})
            if expected != "item" and (self.unit_id or self.source_unit or self.factor != 1):
                raise ValidationError({"unit": "У реквизита шапки нет единицы или коэффициента пересчёта."})
