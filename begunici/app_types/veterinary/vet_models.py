from django.db import models, transaction
from django.core.validators import MinValueValidator
from django.utils import timezone

"""Статус через админку и вебку имеет дату создания, но в случае выставления статуса в поле(его обновления), нужно чтобы дата обновлялась на текущую"""
# Приложение animals


def get_current_date():
    """Возвращает текущую дату для DateField"""
    return timezone.localdate()


class Tag(models.Model):
    tag_number = models.CharField(max_length=100, unique=True, verbose_name="Бирка", db_index=True)
    animal_type = models.CharField(max_length=100, verbose_name="Тип животного", db_index=True)
    issue_date = models.DateField(auto_now_add=True, verbose_name="Дата выдачи бирки")
    imported_litter_size = models.PositiveSmallIntegerField(null=True, editable=False)
    # previous_tags = models.JSONField(default=list, verbose_name='Предыдущие бирки')  # Поле для хранения истории бирок

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(imported_litter_size__gte=1),
                name="tag_imported_litter_size_positive",
            ),
        ]
        indexes = [
            # Составной индекс для оптимизации поиска по типу животного и номеру бирки
            models.Index(fields=['animal_type', 'tag_number'], name='tag_type_number_idx'),
        ]

    def update_tag(self, new_tag_number):
        """
        Обновление бирки животного и сохранение предыдущей бирки.
        """
        if self.tag_number != new_tag_number:  # Проверяем, меняется ли бирка
            with transaction.atomic():
                old_tag_number = self.tag_number
                # self.previous_tags.append(self.tag_number)  # Добавляем текущую бирку в историю
                self.tag_number = new_tag_number  # Обновляем на новую бирку
                self.save(update_fields=["tag_number"])
                self._update_text_tag_references(old_tag_number, new_tag_number)

    @staticmethod
    def _update_text_tag_references(old_tag_number, new_tag_number):
        """
        Текстовые поля родителей хранят номер бирки, поэтому при переименовании
        бирки их тоже нужно перевести на новое значение.
        """
        from begunici.app_types.animals.models import Ewe, Lambing, Maker, Ram, Sheep

        for model in (Maker, Ram, Ewe, Sheep):
            model.objects.filter(mother__iexact=old_tag_number).update(mother=new_tag_number)
            model.objects.filter(father__iexact=old_tag_number).update(father=new_tag_number)

        Lambing.objects.filter(mother_tag_text__iexact=old_tag_number).update(
            mother_tag_text=new_tag_number
        )

    def __str__(self):
        return self.tag_number


class Status(models.Model):
    status_type = models.CharField(
        max_length=200, unique=True, verbose_name="Название статуса", db_index=True
    )
    color = models.CharField(
        max_length=7, verbose_name="Цвет статуса", default="#FFFFFF"
    )  # Цвет статуса, по умолчанию белый

    class Meta:
        constraints = [
            models.CheckConstraint(
                check=~models.Q(status_type="Продажа на племя"),
                name="status_no_breeding_sale",
            ),
        ]

    def __str__(self):
        return self.status_type


class StatusHistory(models.Model):
    tag = models.ForeignKey(
        Tag,
        on_delete=models.CASCADE,
        verbose_name="Бирка",
        related_name="status_history",
    )
    old_status = models.ForeignKey(
        Status,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="old_status",
        verbose_name="Старый статус",
    )
    new_status = models.ForeignKey(
        Status,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="new_status",
        verbose_name="Новый статус",
    )
    change_date = models.DateTimeField(
        verbose_name="Дата и время изменения", default=timezone.now
    )  # Собственная дата изменения статуса

    def save(self, *args, **kwargs):
        # Убираем логику обновления date_of_status статуса
        # Теперь используем собственное поле change_date
        super(StatusHistory, self).save(*args, **kwargs)

    def __str__(self):
        return f"{self.tag.tag_number}: {self.old_status} -> {self.new_status} ({self.change_date})"


class Place(models.Model):
    sheepfold = models.CharField(max_length=200, unique=True, verbose_name="Овчарня-Отсек", db_index=True)

    def __str__(self):
        return self.sheepfold


class BarnCalculatorProfile(models.Model):
    barn_number = models.PositiveSmallIntegerField(
        unique=True, validators=[MinValueValidator(1)],
        verbose_name="Номер овчарни",
    )
    parameters = models.JSONField(default=dict, verbose_name="Параметры калькулятора")
    manual_composition = models.JSONField(default=dict, verbose_name="Ручная компоновка")
    layout = models.JSONField(default=dict, blank=True)
    saved_result = models.JSONField(default=dict, blank=True)
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Дата изменения")

    class Meta:
        ordering = ["barn_number"]
        verbose_name = "Параметры калькулятора овчарни"
        verbose_name_plural = "Параметры калькулятора овчарен"
        constraints = [
            models.CheckConstraint(
                check=models.Q(barn_number__gte=1),
                name="barn_calculator_number_positive",
            ),
        ]

    def __str__(self):
        return f"Овчарня {self.barn_number}"


class PlaceMovement(models.Model):
    tag = models.ForeignKey(
        Tag,
        on_delete=models.CASCADE,
        verbose_name="Бирка",
        related_name="place_movements",
    )
    old_place = models.ForeignKey(
        Place,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="place_movements_from",
        verbose_name="Предыдущее место",
    )
    new_place = models.ForeignKey(
        Place,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="place_movements_to",
        verbose_name="Новое место",
    )
    created_at = models.DateTimeField(
        verbose_name="Дата и время перемещения",
        default=timezone.now
    )
    separate_act_key = models.UUIDField(null=True, blank=True, db_index=True)

    class Meta:
        # Убираем unique_together, чтобы разрешить повторные перемещения
        ordering = ['-created_at']

    def save(self, *args, **kwargs):
        super(PlaceMovement, self).save(*args, **kwargs)

    @property
    def date_of_transfer(self):
        """
        Дата перевода берется из записи конкретного перемещения.
        """
        return self.created_at

    def __str__(self):
        return f"{self.tag.tag_number}: {self.old_place} -> {self.new_place} ({self.date_of_transfer})"


class WeightRecord(models.Model):
    tag = models.ForeignKey(Tag, on_delete=models.CASCADE, verbose_name="Бирка")
    weight = models.DecimalField(
        max_digits=5, decimal_places=2, verbose_name="Вес (кг)"
    )
    weight_date = models.DateField(
        verbose_name="Дата взвешивания", default=get_current_date
    )

    def __str__(self):
        return f"Вес: {self.weight} кг, Дата: {self.weight_date}"

    @staticmethod
    def get_weight_history(tag):
        """
        Возвращает всю историю веса для конкретного животного (по бирке).
        """
        return WeightRecord.objects.filter(tag=tag).order_by("weight_date")

    @staticmethod
    def get_weight_changes(tag):
        """
        Возвращает приросты/снижения веса для животного.
        """
        history = WeightRecord.get_weight_history(tag)
        weight_changes = []
        previous_weight = None

        for record in history:
            if previous_weight is not None:
                change = record.weight - previous_weight
                weight_changes.append(
                    {
                        "date": record.weight_date,
                        "weight": record.weight,
                        "change": change,
                    }
                )
            previous_weight = record.weight

        return weight_changes


class VeterinaryCareQuerySet(models.QuerySet):
    def available(self):
        return self.filter(is_obsolete=False)


class VeterinaryCare(models.Model):
    TYPE_VACCINATION = "Вакцинация"
    TYPE_ANTIPARASITIC = "Противопаразитарная"
    TYPE_OTHER = "Прочее"

    CLASS_IMMUNIZATION = "Иммунизация"
    CLASS_ANTIHELMINTHIC = "Антигельминтная"
    CLASS_ANTIPROTOZOAL = "Противопротозойная"
    CLASS_DISINSECTION = "Дезинсекция"

    CARE_TYPE_CHOICES = (
        (TYPE_VACCINATION, TYPE_VACCINATION),
        (TYPE_ANTIPARASITIC, TYPE_ANTIPARASITIC),
        (TYPE_OTHER, TYPE_OTHER),
    )
    CARE_CLASS_CHOICES = (
        (CLASS_IMMUNIZATION, CLASS_IMMUNIZATION),
        (CLASS_ANTIHELMINTHIC, CLASS_ANTIHELMINTHIC),
        (CLASS_ANTIPROTOZOAL, CLASS_ANTIPROTOZOAL),
        (CLASS_DISINSECTION, CLASS_DISINSECTION),
    )

    care_type = models.CharField(
        max_length=100,
        verbose_name="Тип ветобработки",
        choices=CARE_TYPE_CHOICES,
        default=TYPE_VACCINATION,
    )
    care_name = models.CharField(
        max_length=200,
        verbose_name="Класс ветобработки",
        default=CLASS_IMMUNIZATION,
    )
    medication = models.CharField(
        max_length=200, verbose_name="Препарат/материал", blank=True, null=True
    )
    purpose = models.CharField(
        max_length=200, verbose_name="Цель обработки", blank=True, null=True
    )
    default_duration_days = models.PositiveIntegerField(
        verbose_name="Срок действия (дней)",
        default=0,
        help_text="0 = бессрочно",
    )
    is_obsolete = models.BooleanField(default=False, verbose_name="Устарела")

    objects = VeterinaryCareQuerySet.as_manager()

    def __str__(self):
        return f"{self.care_type}: {self.care_name}"

    def sync_related_durations(self):
        return self.veterinary_set.exclude(
            duration_days=self.default_duration_days
        ).update(duration_days=self.default_duration_days)

    def save(self, *args, **kwargs):
        sync_related_durations = kwargs.pop("sync_related_durations", True)
        update_fields = kwargs.get("update_fields")
        should_sync_duration = (
            sync_related_durations
            and (
                update_fields is None
                or "default_duration_days" in update_fields
            )
        )
        old_duration = None
        if self.pk and should_sync_duration:
            old_duration = (
                type(self).objects
                .filter(pk=self.pk)
                .values_list("default_duration_days", flat=True)
                .first()
            )

        super().save(*args, **kwargs)

        if (
            should_sync_duration
            and old_duration is not None
            and old_duration != self.default_duration_days
        ):
            self.sync_related_durations()

    @classmethod
    def is_valid_type_class(cls, care_type, care_name):
        if care_type == cls.TYPE_VACCINATION:
            return care_name == cls.CLASS_IMMUNIZATION
        if care_type == cls.TYPE_ANTIPARASITIC:
            return care_name in {
                cls.CLASS_ANTIHELMINTHIC,
                cls.CLASS_ANTIPROTOZOAL,
                cls.CLASS_DISINSECTION,
            }
        if care_type == cls.TYPE_OTHER:
            return bool(care_name and str(care_name).strip())
        return False

    class Meta:
        unique_together = ("care_type", "care_name", "medication", "purpose")

class Veterinary(models.Model):
    tag = models.ForeignKey(Tag, on_delete=models.CASCADE, verbose_name="Бирка")
    # place = models.ForeignKey(Place, on_delete=models.CASCADE, verbose_name='Место')
    # status = models.ForeignKey(Status, on_delete=models.SET_NULL, null=True, verbose_name='Статус')
    veterinary_care = models.ForeignKey(
        VeterinaryCare,
        on_delete=models.SET_NULL,
        null=True,
        verbose_name="Вет-обработка",
    )
    date_of_care = models.DateTimeField(
        verbose_name="Дата и время обработки", default=timezone.now
    )
    duration_days = models.PositiveIntegerField(
        verbose_name="Срок действия (дней)",
        default=0,
        help_text="0 = бессрочно"
    )
    comments = models.TextField(
        verbose_name="Примечания", blank=True, null=True
    )  # Доп. комментарии
    is_hidden = models.BooleanField(
        verbose_name="Скрыто из отслеживания",
        default=False,
        help_text="Скрыть из таблицы текущих ветобработок"
    )

    def __str__(self):
        return f"Ветобработка {self.veterinary_care} для {self.tag.tag_number}"

    def get_care_date(self):
        if not self.date_of_care:
            return None

        if hasattr(self.date_of_care, 'date'):
            if timezone.is_aware(self.date_of_care):
                return timezone.localtime(self.date_of_care).date()
            return self.date_of_care.date()

        return self.date_of_care

    def get_expiry_date(self):
        """Возвращает дату окончания действия ветобработки"""
        if self.duration_days == 0:
            return None  # Бессрочно
        from datetime import timedelta

        care_date = self.get_care_date()
        if not care_date:
            return None

        return care_date + timedelta(days=self.duration_days)

    def get_days_remaining(self):
        """Возвращает количество оставшихся дней действия"""
        if self.duration_days == 0:
            return None  # Бессрочно

        expiry_date = self.get_expiry_date()
        if expiry_date:
            from datetime import date
            from django.utils import timezone

            # Получаем текущую дату в московском времени
            moscow_now = timezone.localtime(timezone.now())
            today = moscow_now.date()

            remaining = (expiry_date - today).days
            return remaining
        return None

    def is_expired(self):
        """Проверяет, истек ли срок действия"""
        remaining = self.get_days_remaining()
        return remaining is not None and remaining < 0

    def is_expiring_today(self):
        """Проверяет, истекает ли срок сегодня"""
        remaining = self.get_days_remaining()
        return remaining is not None and remaining == 0

    class Meta:
        # Убираем ограничение unique_together, чтобы разрешить несколько одинаковых обработок в день
        # unique_together = (
        #     "tag",
        #     "veterinary_care",
        #     "date_of_care",
        # )
        pass
