from django.db import models, transaction
from django.db.models import Max, Prefetch, Q
from django.db.models.signals import post_delete
from django.dispatch import receiver
from django.utils import timezone
from django.contrib.auth.models import User
from django.core.validators import MinValueValidator, MaxValueValidator
from datetime import timedelta
from dateutil.relativedelta import relativedelta
from .age_utils import as_local_date, calculate_age_months, format_age, get_age_delta, animal_age_reference_date
from .dorper import DorperCalculator, animal_dorper_record, recalculate_dorper_values
from .models_user_log import UserActionLog
from begunici.app_types.veterinary.vet_models import (
    Tag,
    Status,
    Veterinary,
    VeterinaryCare,
    Place,
    WeightRecord,
    PlaceMovement,
    StatusHistory,
)

ARCHIVE_STATUS_NAMES = {
    "Падеж",
    "Вынужденная прирезка",
    "Реализация в живом весе",
    "Убой на мясо",
}


class ProgrammerOperation(models.Model):
    class Action(models.TextChoices):
        FORMAT = "format", "Форматирование"
        WRITE = "write", "Запись"

    class Outcome(models.TextChoices):
        PENDING = "pending", "Результат не получен"
        COMPLETED = "completed", "Подтверждена"
        UNCHANGED = "unchanged", "Прежние данные сохранены"
        UNCERTAIN = "uncertain", "Результат не подтверждён"

    action = models.CharField(max_length=8, choices=Action.choices)
    outcome = models.CharField(max_length=10, choices=Outcome.choices, default=Outcome.PENDING)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    operator = models.CharField(max_length=150)
    chip_uid = models.PositiveBigIntegerField()
    code_before = models.CharField(max_length=15, blank=True)
    rshn_before = models.CharField(max_length=11, blank=True)
    code_after = models.CharField(max_length=15, blank=True)
    rshn_after = models.CharField(max_length=11, blank=True)
    words_before = models.JSONField()

    class Meta:
        ordering = ["-created_at", "-pk"]

    @property
    def uid_hex(self):
        return f"{self.chip_uid:08X}"


class ScannerAgent(models.Model):
    id = models.UUIDField(primary_key=True, editable=False)
    owner = models.ForeignKey(User, on_delete=models.CASCADE, related_name="scanner_agents")
    token_digest = models.CharField(max_length=64, unique=True)
    last_seen = models.DateTimeField(null=True)
    scanner_connected = models.BooleanField(default=False)
    programmer_seen = models.DateTimeField(null=True)


class ScannerReadJob(models.Model):
    class State(models.TextChoices):
        WAITING = "waiting"
        READING = "reading"
        DONE = "done"
        FAILED = "failed"

    request_id = models.UUIDField(unique=True, editable=False)
    agent = models.ForeignKey(ScannerAgent, on_delete=models.CASCADE)
    state = models.CharField(max_length=8, choices=State.choices)
    expires_at = models.DateTimeField()
    result = models.JSONField(default=dict)


class ProgrammerBridgeSession(models.Model):
    id = models.UUIDField(primary_key=True, editable=False)
    agent = models.OneToOneField(ScannerAgent, on_delete=models.CASCADE)
    browser = models.CharField(max_length=64)
    device_session = models.CharField(max_length=32, blank=True)
    expires_at = models.DateTimeField()
    write_plan = models.JSONField(default=dict)


class ProgrammerBridgeJob(models.Model):
    id = models.UUIDField(primary_key=True, editable=False)
    batch = models.UUIDField(db_index=True)
    browser = models.CharField(max_length=64)
    agent = models.ForeignKey(ScannerAgent, on_delete=models.CASCADE)
    connection = models.ForeignKey(ProgrammerBridgeSession, on_delete=models.SET_NULL, null=True)
    action = models.CharField(max_length=8)
    state = models.CharField(max_length=8, choices=ScannerReadJob.State.choices)
    expires_at = models.DateTimeField(db_index=True)
    payload = models.JSONField(default=dict)
    result = models.JSONField(default=dict)


class AnimalGroupTransfer(models.Model):
    tag = models.ForeignKey(Tag, on_delete=models.CASCADE, related_name="group_transfers")
    from_type = models.CharField(max_length=16)
    to_type = models.CharField(max_length=16)
    transfer_date = models.DateField(default=timezone.localdate, db_index=True)


class ActNumber(models.Model):
    source_type = models.CharField(max_length=30)
    source_key = models.CharField(max_length=200)
    act_date = models.DateField()
    period = models.CharField(max_length=6)
    sequence = models.PositiveIntegerField()
    legacy_numbers = models.JSONField(default=list, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["source_type", "source_key"], name="act_number_source_unique"),
            models.UniqueConstraint(fields=["source_type", "period", "sequence"], name="act_number_type_month_unique"),
        ]
        ordering = ["act_date", "sequence"]

    @property
    def number(self):
        return f"{self.sequence}_{self.act_date:%m%y}"

    def __str__(self):
        return self.number

ARCHIVE_DEATH_REASONS = (
    "Болезнь нервной системы",
    "Болезнь сердечно-сосудистой системы",
    "Болезнь пищеварительного тракта",
    "Болезнь опорно-двигательного аппарата",
    "Травма",
    "Несчастный случай",
    "Кража",
)

STATUS_INSEMINATED = "Осемененная"
STATUS_LAMBED = "Объягненная"
STATUS_NOT_INSEMINATED = "Неосемененная"
STATUS_UNDEFINED = "Не определено"
STATUS_FATTENING = "Откорм"
STATUS_REPAIR = "Ремонт"
STATUS_IN_GROUP = "В группе"

RAM_GROUP_DAYS = 60
LAMBING_PLAN_DAYS = 145


def planned_lambing_date_from_placement(placement_date):
    placement_date = as_local_date(placement_date)
    return placement_date + timedelta(days=LAMBING_PLAN_DAYS) if placement_date else None


def get_lambing_placement_date(lambing):
    if not lambing:
        return None
    placement = as_local_date(lambing.father_placement_date)
    if placement:
        return placement
    group = lambing.source_group if lambing.source_group_id else None
    if group and group.get_father_placement_date():
        return group.get_father_placement_date()
    # Legacy records without a placement snapshot retain the existing 60-day assumption.
    removal = as_local_date(lambing.start_date)
    return removal - timedelta(days=RAM_GROUP_DAYS) if removal else None

ANIMAL_NOTE_MAX_LENGTH = 300


def append_tag_change_note(existing_note, old_tag_number, new_tag_number):
    """Append tag-change information while keeping the animal note within DB limits."""
    tag_change_line = f"Бирка: {old_tag_number} -> {new_tag_number}"
    existing_note = str(existing_note or "").rstrip()
    updated_note = f"{existing_note}\n{tag_change_line}" if existing_note else tag_change_line
    if len(updated_note) <= ANIMAL_NOTE_MAX_LENGTH:
        return updated_note

    if len(tag_change_line) >= ANIMAL_NOTE_MAX_LENGTH:
        return tag_change_line[-ANIMAL_NOTE_MAX_LENGTH:]

    prefix = "..."
    separator = "\n" if existing_note else ""
    available_existing_length = (
        ANIMAL_NOTE_MAX_LENGTH
        - len(prefix)
        - len(separator)
        - len(tag_change_line)
    )
    if available_existing_length <= 0:
        return tag_change_line[-ANIMAL_NOTE_MAX_LENGTH:]

    return f"{prefix}{existing_note[-available_existing_length:]}{separator}{tag_change_line}"


DORPER_EXPORT_LABEL = "Кровность по улучшающей породе"
DORPER_LABEL = f"{DORPER_EXPORT_LABEL} (Дорпер)"
IMPROVED_BREED_LABEL = "Кровность по улучшаемой породе"


class AnimalBreed(models.TextChoices):
    DORPER = "dorper", "Дорпер"
    DORSET = "dorset", "Дорсет"
    ROMANOV = "romanov", "Романовская"


class AnimalBase(models.Model):
    tag = models.OneToOneField(
        Tag, on_delete=models.CASCADE, verbose_name="Бирка"
    )
    animal_status = models.ForeignKey(
        Status, on_delete=models.SET_NULL, null=True, verbose_name="Статус", db_index=True
    )
    birth_date = models.DateField(verbose_name="Дата рождения", null=True, blank=True, db_index=True)
    note = models.CharField(
        max_length=300, verbose_name="Примечание", null=True, blank=True
    )
    rshn_tag = models.CharField(
        max_length=50, 
        verbose_name="Бирка РСХН", 
        null=True, 
        blank=True,
        unique=True,
        db_index=True,  # Добавляем индекс для быстрого поиска
        help_text="Уникальный номер бирки РСХН (необязательно)"
    )
    date_otbivka = models.DateField(
        verbose_name="Дата отбивки",
        null=True,
        blank=True,
        help_text="Дата отбивки животного (необязательно)"
    )
    breed = models.CharField(max_length=8, choices=AnimalBreed.choices, default=AnimalBreed.DORPER, verbose_name="Порода")
    dorper_percentage = models.DecimalField(
        max_digits=8,
        decimal_places=5,
        verbose_name=DORPER_LABEL,
        null=True,
        blank=True,
        help_text="Процент дорперности (0-100%)"
    )
    improving_breed_percentage = models.DecimalField(
        max_digits=8, decimal_places=5, null=True, blank=True,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
        verbose_name=IMPROVED_BREED_LABEL,
        help_text="Независимое ручное значение от 0 до 100%",
    )
    is_manual_dorper = models.BooleanField(
        default=False,
        verbose_name="Дорперность задана вручную",
        help_text="Указывает, была ли дорперность задана вручную или рассчитана автоматически"
    )
    dorper_uses_default = models.BooleanField(
        default=False,
        editable=False,
        verbose_name="Кровность рассчитана с допущением",
        help_text="В расчёте животного или его предков неизвестная кровность принята за 50%",
    )
    is_reject = models.BooleanField(
        default=False,
        verbose_name="Брак",
        help_text="Отдельная отметка назначения животного, не статус.",
        db_index=True,
    )
    is_for_sale = models.BooleanField(
        default=False,
        verbose_name="К продаже",
        help_text="Отдельная отметка назначения животного, не статус.",
        db_index=True,
    )
    # CLINICAL BRIDGE: назначение независимо от статуса и других назначений.
    is_in_treatment = models.BooleanField(default=False, verbose_name="Лечение", db_index=True)
    needs_retagging = models.BooleanField(
        default=False,
        verbose_name="Необходимо перебиркование",
        help_text="Животное включено в список на перебиркование.",
        db_index=True,
    )
    is_archived = models.BooleanField(default=False, verbose_name="В архиве", db_index=True)
    carcass_weight = models.DecimalField(
        max_digits=6,
        decimal_places=1,
        verbose_name="Вес туши (кг)",
        null=True,
        blank=True,
        help_text="Заполняется при архивировании животного",
    )
    # Поля для родителей (текстовые поля с номерами бирок)
    mother = models.CharField(
        max_length=50,
        null=True,
        blank=True,
        verbose_name="Мать (номер бирки)",
        db_index=True,  # Добавляем индекс для быстрого поиска
        help_text="Номер бирки матери (буквы и цифры без пробелов)"
    )
    father = models.CharField(
        max_length=50,
        null=True,
        blank=True,
        verbose_name="Отец (номер бирки)",
        db_index=True,  # Добавляем индекс для быстрого поиска
        help_text="Номер бирки отца (буквы и цифры без пробелов)"
    )

    weight_records = models.ManyToManyField(
        WeightRecord, verbose_name="История взвешиваний", blank=True
    )

    veterinary_history = models.ManyToManyField(
        Veterinary, verbose_name="История ветобработок", blank=True
    )

    place = models.ForeignKey(
        Place, on_delete=models.SET_NULL, null=True, verbose_name="Место", db_index=True
    )

    class Meta:
        abstract = True
        indexes = [
            # Составные индексы для оптимизации фильтрации
            models.Index(fields=['is_archived', 'animal_status'], name='%(class)s_archived_status_idx'),
            models.Index(fields=['is_archived', 'place'], name='%(class)s_archived_place_idx'),
            models.Index(fields=['is_archived', 'birth_date'], name='%(class)s_archived_birth_idx'),
        ]

    # Автоматическое добавление place_movements через related_name
    @property
    def place_movements(self):
        return self.tag.place_movements.all()

    @property
    def status_history(self):
        return self.tag.status_history.all()

    @property
    def note_history(self):
        return self.tag.note_history.all()

    def get_age_months(self, reference_date=None):
        reference_date = animal_age_reference_date(self, reference_date)
        return calculate_age_months(self.birth_date, reference_date) if reference_date is not None else None

    def refresh_from_db(self, *args, **kwargs):
        self.__dict__.pop("_archive_age_date", None)
        return super().refresh_from_db(*args, **kwargs)

    def get_assignment_display(self, empty="-"):
        labels = []
        if self.is_reject:
            labels.append("Брак")
        if self.is_for_sale:
            labels.append("К продаже")
        if self.is_in_treatment:
            labels.append("Лечение")
        return ", ".join(labels) if labels else empty

    def get_age_display(self, reference_date=None):
        """
        Возвращает возраст в формате 'X мес. (Y сут)'
        """
        reference_date = animal_age_reference_date(self, reference_date)
        return format_age(self.birth_date, reference_date) if reference_date is not None else None

    def get_animal_type(self):
        """
        Возвращает тип животного для каждого наследника.
        Должен быть переопределён в дочерних классах.
        """
        raise NotImplementedError(
            "Метод get_animal_type должен быть переопределён в дочерних классах."
        )

    def get_mother_tag(self):
        """Получить Tag объект матери, если он существует в БД"""
        if not self.mother:
            return None
        try:
            return Tag.objects.get(tag_number=self.mother)
        except Tag.DoesNotExist:
            return None

    def get_father_tag(self):
        """Получить Tag объект отца, если он существует в БД"""
        if not self.father:
            return None
        try:
            return Tag.objects.get(tag_number=self.father)
        except Tag.DoesNotExist:
            return None

    def get_mother_display(self):
        """Получить отображение матери (ссылка или текст)"""
        if not self.mother:
            return None
        
        mother_tag = self.get_mother_tag()
        if mother_tag:
            return {
                'tag_number': self.mother,
                'has_link': True,
                'tag_obj': mother_tag
            }
        else:
            return {
                'tag_number': self.mother,
                'has_link': False,
                'tag_obj': None
            }

    def get_father_display(self):
        """Получить отображение отца (ссылка или текст)"""
        if not self.father:
            return None
        
        father_tag = self.get_father_tag()
        if father_tag:
            # Получаем объект животного-отца для правильного отображения имени
            father_animal = None
            try:
                # Проверяем среди производителей
                father_animal = Maker.objects.get(tag=father_tag)
            except Maker.DoesNotExist:
                try:
                    # Проверяем среди баранов
                    father_animal = Ram.objects.get(tag=father_tag)
                except Ram.DoesNotExist:
                    pass
            
            # Определяем отображаемое имя
            display_name = self.father
            if father_animal and hasattr(father_animal, 'name') and father_animal.name:
                display_name = f"{father_animal.name}({self.father})"
            
            return {
                'tag_number': self.father,
                'display_name': display_name,
                'has_link': True,
                'tag_obj': father_tag
            }
        else:
            return {
                'tag_number': self.father,
                'display_name': self.father,
                'has_link': False,
                'tag_obj': None
            }

    def clean(self):
        """Валидация полей модели"""
        super().clean()
        
        # Валидация номера бирки матери
        if self.mother:
            self.mother = self.mother.strip()
            if ' ' in self.mother:
                from django.core.exceptions import ValidationError
                raise ValidationError({'mother': 'Номер бирки матери не должен содержать пробелы'})
        
        # Валидация номера бирки отца
        if self.father:
            self.father = self.father.strip()
            if ' ' in self.father:
                from django.core.exceptions import ValidationError
                raise ValidationError({'father': 'Номер бирки отца не должен содержать пробелы'})

    def calculate_dorper_percentage(self):
        """Average parents, substituting 50% for unknown ancestry; keep manual values."""
        if self.is_manual_dorper:
            self.dorper_uses_default = False
            return

        alias = self._state.db or "default"
        root = animal_dorper_record(self)
        number = self.tag.tag_number
        parent_cache = {number: root}
        models_by_type = {model.__name__: model for model in (Maker, Ram, Ewe, Sheep)}

        def find_parent(parent_number):
            parent_number = str(parent_number or "").strip()
            if not parent_number:
                return None
            if parent_number in parent_cache:
                return parent_cache[parent_number]
            tags = list(Tag.objects.using(alias).filter(tag_number__iexact=parent_number))
            tag = next((tag for tag in tags if tag.tag_number == parent_number), None)
            if tag is None and len(tags) == 1:
                tag = tags[0]
            parent = None
            if tag is not None and tag.pk == self.tag_id:
                parent = root
            elif tag is not None:
                preferred = models_by_type.get(tag.animal_type)
                candidates = ([preferred] if preferred else []) + [
                    model for model in models_by_type.values() if model != preferred
                ]
                for model in candidates:
                    parent = model.objects.using(alias).filter(tag_id=tag.pk).values(
                        "tag_id", "dorper_percentage", "is_manual_dorper", "mother", "father",
                    ).first()
                    if parent is not None:
                        break
            parent_cache[parent_number] = parent
            return parent

        self.dorper_percentage, self.dorper_uses_default = DorperCalculator(find_parent).resolve(root)

    @transaction.atomic  # CLINICAL BRIDGE: назначение и поступление сохраняются вместе.
    def save(self, *args, **kwargs):
        """
        Переопределяем сохранение, учитывая:
        1. Архивирование животного при изменении статуса.
        2. Обновление `animal_type` у `Tag`.
        3. Создание записей о перемещении (`PlaceMovement`).
        4. Создание записей об изменении статуса (`StatusHistory`).
        """
        self.__dict__.pop("_archive_age_date", None)
        print(f"Сохранение животного {self.tag.tag_number if self.tag else 'без бирки'}")
        is_new = self.pk is None  # Проверяем, создаётся ли новый объект
        old_place = None
        old_status = None
        old_note = None
        old_dorper_state = None
        old_culling_state = None
        
        # Параметр для пропуска создания StatusHistory (используется в сериализаторе)
        skip_status_history = kwargs.pop('skip_status_history', False)
        cascade_dorper = kwargs.pop('cascade_dorper', True)
        archive_date = as_local_date(kwargs.pop('archive_date', None))
        archive_actor = kwargs.pop('archive_actor', None)

        # 🔹 Проверка на архивный статус
        if self.animal_status and self.animal_status.status_type in ARCHIVE_STATUS_NAMES:
            self.is_archived = True
        else:
            self.is_archived = False
        
        # 🔹 Автоматический расчет дорперности (если не задана вручную)
        self.calculate_dorper_percentage()
        if kwargs.get("update_fields"):
            kwargs["update_fields"] = set(kwargs["update_fields"]) | {
                "dorper_percentage", "dorper_uses_default",
            }
            if "animal_status" in kwargs["update_fields"] or "animal_status_id" in kwargs["update_fields"]:
                kwargs["update_fields"].add("is_archived")

        # 🔹 Автоматическое заполнение `animal_type` у `Tag`
        if self.tag:
            self.tag.animal_type = self.get_animal_type()
            self.tag.save()

        # 🔹 Получаем старые значения до сохранения
        if not is_new:
            try:
                old_instance = self.__class__.objects.get(pk=self.pk)
                old_place = old_instance.place
                old_status = old_instance.animal_status
                old_note = old_instance.note
                old_dorper_state = (
                    old_instance.dorper_percentage, old_instance.dorper_uses_default,
                    old_instance.is_manual_dorper,
                )
                old_culling_state = (old_instance.is_reject, old_instance.is_archived)
            except self.__class__.DoesNotExist:
                pass  # old_place и old_status останутся None

        # 🔹 Сохранение объекта
        super().save(*args, **kwargs)

        if self.is_archived and old_culling_state is not None and not old_culling_state[1]:
            from .status_logic import close_active_lambings_on_archive
            close_active_lambings_on_archive(self, archive_date, actor=archive_actor)

        if self.get_animal_type() == 'Sheep' and (
            is_new or old_culling_state != (self.is_reject, self.is_archived)
        ):
            record_dashboard_culling_snapshot(using=self._state.db or 'default')

        # 🔹 Создание записи в `StatusHistory`, если статус изменился (только если не пропускаем)
        if not is_new and self.animal_status and old_status != self.animal_status and not skip_status_history:
            StatusHistory.objects.create(
                tag=self.tag, old_status=old_status, new_status=self.animal_status
            )

        old_note_normalized = (old_note or "").strip()
        new_note_normalized = (self.note or "").strip()
        if not is_new and self.tag and old_note_normalized != new_note_normalized:
            AnimalNoteHistory.objects.create(
                tag=self.tag,
                old_note=old_note or "",
                new_note=self.note or "",
            )

        if (
            cascade_dorper
            and self.tag
            and (is_new or old_dorper_state != (
                self.dorper_percentage, self.dorper_uses_default, self.is_manual_dorper,
            ))
        ):
            recalculate_descendant_dorper_percentages(
                self.tag.tag_number, using=self._state.db or "default",
            )


def recalculate_descendant_dorper_percentages(parent_tag_number, *, using="default"):
    return len(recalculate_dorper_values(
        (Maker, Ram, Ewe, Sheep), using=using, parent_tag_number=parent_tag_number,
    ))


class ArchiveAct(models.Model):
    """Данные для формирования акта архивирования животного."""

    FATNESS_CHOICES = [
        ("1", "1 - кахексия (истощение)"),
        ("2", "2 - ниже средней"),
        ("3", "3 - средняя"),
        ("4", "4 - выше средней"),
        ("5", "5 - высшая (ожирение)"),
    ]

    tag = models.ForeignKey(
        Tag,
        on_delete=models.CASCADE,
        related_name="archive_acts",
        verbose_name="Бирка",
        db_index=True,
    )
    animal_type = models.CharField(max_length=30, verbose_name="Тип животного")
    status_name = models.CharField(max_length=100, verbose_name="Архивный статус", db_index=True)
    status_date = models.DateField(null=True, blank=True, verbose_name="Дата присвоения статуса")
    act_group_key = models.UUIDField(
        null=True,
        blank=True,
        db_index=True,
        verbose_name="Ключ общего акта",
    )
    act_number = models.CharField(max_length=255, blank=True, default="", verbose_name="Номер акта")
    act_date = models.DateField(null=True, blank=True, verbose_name="Дата акта")
    live_weight = models.DecimalField(
        max_digits=7,
        decimal_places=1,
        null=True,
        blank=True,
        verbose_name="Живая масса (кг)",
    )
    fatness = models.CharField(
        max_length=20,
        choices=FATNESS_CHOICES,
        blank=True,
        default="",
        verbose_name="Упитанность",
    )
    diagnosis = models.TextField(blank=True, default="", verbose_name="Диагноз / основание")
    worker_name = models.CharField(
        max_length=255,
        blank=True,
        default="",
        verbose_name="ФИО закрепленного работника",
    )
    download_on_archive = models.BooleanField(default=False, verbose_name="Скачивать при архивировании")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Создано")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Обновлено")

    class Meta:
        verbose_name = "Акт архивирования"
        verbose_name_plural = "Акты архивирования"
        ordering = ["-updated_at", "-id"]
        indexes = [
            models.Index(fields=["tag", "status_name"], name="archive_act_tag_status_idx"),
        ]

    def __str__(self):
        return f"Акт {self.act_number or 'без номера'}: {self.tag.tag_number}"


class AnimalNoteHistory(models.Model):
    tag = models.ForeignKey(
        Tag,
        on_delete=models.CASCADE,
        related_name="note_history",
        verbose_name="Бирка",
        db_index=True,
    )
    old_note = models.TextField(verbose_name="Было", blank=True, default="")
    new_note = models.TextField(verbose_name="Стало", blank=True, default="")
    change_date = models.DateTimeField(
        verbose_name="Дата изменения",
        default=timezone.now,
        db_index=True,
    )

    class Meta:
        ordering = ["-change_date", "-id"]
        verbose_name = "История примечания"
        verbose_name_plural = "История примечаний"

    def __str__(self):
        return f"{self.tag.tag_number}: примечание изменено {self.change_date}"


class SheepBodyConditionRecord(models.Model):
    CONDITION_LABELS = {
        1: "кахексия (истощение)",
        2: "ниже средней",
        3: "средняя",
        4: "выше средней",
        5: "высшая (ожирение)",
    }
    CONDITION_CHOICES = [(index, label) for index, label in CONDITION_LABELS.items()]

    tag = models.ForeignKey(
        Tag,
        on_delete=models.CASCADE,
        related_name="sheep_body_condition_records",
        verbose_name="Бирка",
        db_index=True,
    )
    condition_index = models.PositiveSmallIntegerField(
        choices=CONDITION_CHOICES,
        verbose_name="Индекс упитанности",
        db_index=True,
    )
    measurement_date = models.DateField(
        verbose_name="Дата измерения",
        default=timezone.now,
        db_index=True,
    )
    note = models.TextField(blank=True, default="", verbose_name="Примечание")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Создано")

    class Meta:
        ordering = ["-measurement_date", "-id"]
        verbose_name = "Запись упитанности овцематки"
        verbose_name_plural = "История упитанности овцематок"
        indexes = [
            models.Index(fields=["tag", "-measurement_date"], name="sheep_bcs_tag_date_idx"),
        ]

    @property
    def condition_label(self):
        return self.CONDITION_LABELS.get(self.condition_index, "")

    def __str__(self):
        return f"{self.tag.tag_number}: упитанность {self.condition_index} ({self.measurement_date})"


class TemporaryTag(models.Model):
    tag_number = models.CharField(
        max_length=100,
        unique=True,
        verbose_name="Временная бирка",
        db_index=True,
    )
    created_at = models.DateTimeField(default=timezone.now, verbose_name="Создано")
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        verbose_name="Создал",
    )

    class Meta:
        ordering = ["tag_number"]
        verbose_name = "Временная бирка"
        verbose_name_plural = "Временные бирки"

    def save(self, *args, **kwargs):
        if self.tag_number:
            self.tag_number = self.tag_number.strip()
        super().save(*args, **kwargs)

    def __str__(self):
        return self.tag_number


class DashboardPlanParameter(models.Model):
    key = models.CharField(max_length=100, unique=True, db_index=True, verbose_name="Ключ")
    label = models.CharField(max_length=255, verbose_name="Параметр")
    plan_value = models.DecimalField(max_digits=10, decimal_places=2, verbose_name="План")
    sort_order = models.PositiveIntegerField(default=0, verbose_name="Порядок")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Дата обновления")

    class Meta:
        ordering = ["sort_order", "id"]
        verbose_name = "Плановый параметр"
        verbose_name_plural = "Плановые параметры"

    def __str__(self):
        return f"{self.label}: {self.plan_value}"


class AnimalRejectionHistory(models.Model):
    SOURCE_CHANGE = "change"
    SOURCE_LOG = "log"
    SOURCE_LEGACY = "legacy"
    SOURCE_MANUAL = "manual"
    SOURCE_CHOICES = (
        (SOURCE_CHANGE, "Изменение отметки"),
        (SOURCE_LOG, "Восстановлено из лога"),
        (SOURCE_LEGACY, "Дата изменения неизвестна"),
        (SOURCE_MANUAL, "Дата согласована пользователем"),
    )

    tag = models.ForeignKey(
        Tag, on_delete=models.CASCADE, related_name="rejection_history",
        verbose_name="Бирка",
    )
    animal_type = models.CharField(max_length=10, verbose_name="Тип животного на момент записи")
    old_is_reject = models.BooleanField(null=True, blank=True, verbose_name="Брак: было")
    new_is_reject = models.BooleanField(verbose_name="Брак: стало")
    reason = models.TextField(blank=True, default="", verbose_name="Причина выбраковки")
    change_date = models.DateTimeField(null=True, blank=True, db_index=True, verbose_name="Дата изменения")
    recorded_at = models.DateTimeField(default=timezone.now, verbose_name="Дата записи истории")
    source = models.CharField(max_length=10, choices=SOURCE_CHOICES, default=SOURCE_CHANGE)
    source_log = models.OneToOneField(
        UserActionLog, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="rejection_history_entry", verbose_name="Исходный лог",
    )

    class Meta:
        ordering = ["-id"]
        verbose_name = "История назначения брака"
        verbose_name_plural = "История назначения брака"
        indexes = [models.Index(fields=["tag", "-id"], name="reject_history_tag_id_idx")]
        constraints = [models.CheckConstraint(
            check=(Q(source="legacy", change_date__isnull=True)
                   | (Q(source__in=["change", "log", "manual"]) & Q(change_date__isnull=False))),
            name="reject_history_known_date",
        )]

    def __str__(self):
        return f"{self.tag.tag_number}: брак {'Да' if self.new_is_reject else 'Нет'}"


class DashboardCullingSnapshot(models.Model):
    recorded_at = models.DateTimeField(default=timezone.now, db_index=True)
    active_sheep_count = models.PositiveIntegerField()
    rejected_sheep_count = models.PositiveIntegerField()

    class Meta:
        ordering = ['recorded_at', 'id']


def record_dashboard_culling_snapshot(using='default'):
    with transaction.atomic(using=using):
        # Lock the initial row to serialize concurrent population changes.
        DashboardCullingSnapshot.objects.using(using).select_for_update().order_by('id').first()
        counts = Sheep.objects.using(using).filter(is_archived=False).aggregate(
            active_sheep_count=models.Count('pk'),
            rejected_sheep_count=models.Count('pk', filter=Q(is_reject=True)),
        )
        previous = DashboardCullingSnapshot.objects.using(using).order_by('-recorded_at', '-id').first()
        if previous and all(getattr(previous, key) == value for key, value in counts.items()):
            return previous
        return DashboardCullingSnapshot.objects.using(using).create(recorded_at=timezone.now(), **counts)


class Maker(AnimalBase):
    name = models.CharField(
        max_length=50,
        verbose_name="Имя",
        null=True,
        blank=True,
        unique=True,
        help_text="Уникальное имя производителя (необязательно)"
    )
    plemstatus = models.CharField(max_length=200, verbose_name="Племенной статус")
    working_condition = models.CharField(
        max_length=200, verbose_name="Рабочее состояние"
    )  # Текущий статус работы
    working_condition_date = models.DateField(
        verbose_name="Дата установки статуса", null=True, blank=True
    )  # Дата установки рабочего состояния


    class Meta:
        verbose_name = "Производитель"
        verbose_name_plural = "Производители"
        constraints = [models.CheckConstraint(
            check=Q(improving_breed_percentage__gte=0, improving_breed_percentage__lte=100)
                  | Q(improving_breed_percentage__isnull=True),
            name="maker_improving_breed_pct_valid",
        ), models.CheckConstraint(check=Q(breed__in=AnimalBreed.values), name="maker_breed_valid")]

    def __str__(self):
        if self.name:
            return f"{self.name}({self.tag.tag_number})"
        return f"Производитель: {self.tag.tag_number}"

    def get_display_name(self):
        """Возвращает отображаемое имя: Имя(Бирка) или просто Бирка"""
        if self.name:
            return f"{self.name}({self.tag.tag_number})"
        return self.tag.tag_number

    # Метод для обновления рабочего состояния с датой
    def update_working_condition(self, new_condition):
        """
        Обновление рабочего состояния и установка даты.
        """
        self.working_condition = new_condition
        self.working_condition_date = (
            timezone.localdate()
        )  # Устанавливаем текущую дату
        self.save()

    def get_animal_type(self):
        return "Maker"

    def get_children(self):
        """
        Возвращает всех детей данного производителя (любого типа).
        """
        children = []
        # We need to query the base model to get all children, but since AnimalBase is abstract,
        # we query each concrete subclass.
        for model in [Ram, Ewe, Sheep, Maker]:
            children.extend(list(model.objects.filter(Q(father=self.tag) | Q(mother=self.tag))))

        # Sort children by birth date, for example
        children.sort(key=lambda x: x.birth_date or timezone.localdate(), reverse=True)
        return children


def get_default_lambing_tracking_care():
    for care in VeterinaryCare.objects.available().order_by("pk"):
        medication = (care.medication or "").casefold()
        if "пастанарм" in medication and "повтор" in medication:
            return care
    return None


def format_lambing_tracking_result(name, done):
    return f"{name}: {'Да' if done else 'Нет'}" if name else "-"


def build_lambing_tracking_data(objects):
    """Read actual treatment history once for the whole list, using stable tag IDs."""
    specifications = []
    for obj in objects:
        is_group = isinstance(obj, LambingGroup)
        mothers = obj.get_mothers() if is_group else [obj.get_mother()]
        mothers = [mother for mother in mothers if mother is not None]
        start = (obj.get_father_placement_date() if is_group else obj.tracked_veterinary_from_date)
        if not start and not is_group:
            start = obj.source_group.get_father_placement_date() if obj.source_group_id else obj.start_date
        care = obj.tracked_veterinary_care if obj.tracked_veterinary_care_id else None
        specifications.append((obj, mothers, as_local_date(start), care, is_group))

    tag_ids = {mother.tag_id for _, mothers, _, care, _ in specifications if care for mother in mothers}
    care_ids = {care.pk for _, _, _, care, _ in specifications if care}
    starts = [start for _, _, start, care, _ in specifications if care and start]
    latest_dates = {}
    if tag_ids and care_ids and starts:
        records = (Veterinary.objects.filter(
            tag_id__in=tag_ids, veterinary_care_id__in=care_ids,
            date_of_care__date__gte=min(starts), date_of_care__date__lte=timezone.localdate(),
        ).values("tag_id", "veterinary_care_id").annotate(latest=Max("date_of_care")))
        latest_dates = {(record["tag_id"], record["veterinary_care_id"]): as_local_date(record["latest"])
                        for record in records}

    result = {}
    for obj, mothers, start, care, is_group in specifications:
        name = ((care.medication or care.care_name or care.care_type).strip() if care else "")
        mother_results = {}
        for mother in mothers:
            treated = latest_dates.get((mother.tag_id, care.pk)) if care else None
            mother_results[mother.tag_id] = bool(treated and start and treated >= start)
        total = len(mothers) if is_group else 1
        done_count = sum(mother_results.values())
        done = bool(total and done_count == total) if care else None
        result[id(obj)] = {
            "care_id": care.pk if care else None, "name": name,
            "done": done, "done_count": done_count, "total_count": total,
            "display": format_lambing_tracking_result(name, done),
            "mother_results": mother_results,
            "started": bool(start),
        }
    return result


class LambingGroup(models.Model):
    """Группа матерей, к которым поставлен один баран до снятия из группы."""

    sheep = models.ManyToManyField(
        "Sheep",
        verbose_name="Овцематки",
        blank=True,
        related_name="lambing_groups",
    )
    ewes = models.ManyToManyField(
        "Ewe",
        verbose_name="Ярки",
        blank=True,
        related_name="lambing_groups",
    )
    maker = models.ForeignKey(
        "Maker",
        on_delete=models.CASCADE,
        verbose_name="Баран-Производитель",
        null=True,
        blank=True,
        related_name="lambing_groups_as_father",
    )
    ram = models.ForeignKey(
        "Ram",
        on_delete=models.CASCADE,
        verbose_name="Баранчик",
        null=True,
        blank=True,
        related_name="lambing_groups_as_father",
    )
    placement_date = models.DateField(
        verbose_name="Дата постановки в группу",
        default=timezone.now,
        db_index=True,
    )
    father_placement_date = models.DateField(
        null=True, blank=True, db_index=True, verbose_name="Дата постановки барана",
    )
    place = models.ForeignKey(
        Place, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="reproduction_groups", verbose_name="Овчарня группы",
    )
    removal_date = models.DateField(
        verbose_name="Дата снятия барана",
        null=True,
        blank=True,
        db_index=True,
    )
    tracked_veterinary_care = models.ForeignKey(
        "veterinary.VeterinaryCare", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="tracked_lambing_groups", verbose_name="Отслеживаемая ветобработка",
    )
    note = models.TextField(verbose_name="Примечание", null=True, blank=True)
    is_active = models.BooleanField(
        default=True,
        verbose_name="Активная группа",
        db_index=True,
    )
    created_at = models.DateTimeField(
        default=timezone.now,
        verbose_name="Дата создания",
    )

    class Meta:
        verbose_name = "Группа случки"
        verbose_name_plural = "Группы случек"
        ordering = ["-is_active", "-placement_date", "-id"]

    def __str__(self):
        father_tag = self.get_father_tag() or "без отца"
        return f"Группа {father_tag} от {self.placement_date}"

    def save(self, *args, **kwargs):
        if self._state.adding and self.tracked_veterinary_care_id is None:
            self.tracked_veterinary_care = get_default_lambing_tracking_care()
        if self._state.adding and (self.maker_id or self.ram_id) and self.father_placement_date is None:
            self.father_placement_date = as_local_date(self.placement_date)
        super().save(*args, **kwargs)

    @property
    def is_draft(self):
        return not (self.maker_id or self.ram_id)

    def get_father_placement_date(self):
        return as_local_date(self.father_placement_date or self.placement_date) if not self.is_draft else None

    def get_father(self):
        return self.maker or self.ram

    def get_father_tag(self):
        father = self.get_father()
        if father and father.tag:
            return father.tag.tag_number
        return None

    def get_father_type(self):
        if self.maker:
            return "Производитель"
        if self.ram:
            return "Баран"
        return None

    def get_mothers(self):
        mothers = list(self.sheep.all()) + list(self.ewes.all())
        mothers.sort(key=lambda animal: animal.tag.tag_number if animal.tag else "")
        return mothers


class LambingGroupFatherHistory(models.Model):
    group = models.ForeignKey(LambingGroup, on_delete=models.CASCADE, related_name="father_history")
    father_tag = models.ForeignKey(Tag, on_delete=models.SET_NULL, null=True, related_name="group_father_history")
    tag_number = models.CharField(max_length=100)
    display_name = models.CharField(max_length=250)
    father_type = models.CharField(max_length=10)
    placement_date = models.DateField()
    removal_date = models.DateField(null=True, blank=True)
    destination = models.ForeignKey(Place, on_delete=models.SET_NULL, null=True, blank=True)
    changed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    recorded_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["placement_date", "id"]
        constraints = [models.UniqueConstraint(
            fields=["group"], condition=Q(removal_date__isnull=True),
            name="one_current_group_father_history",
        )]


class Lambing(models.Model):
    MOTHER_CATEGORY_SHEEP = "sheep"
    MOTHER_CATEGORY_EWE = "ewe"
    MOTHER_CATEGORY_CHOICES = [
        (MOTHER_CATEGORY_SHEEP, "Овцематка"),
        (MOTHER_CATEGORY_EWE, "Ярка"),
    ]

    COMPLETION_NORMAL = "normal"
    COMPLETION_EARLY_FAILURE = "early_failure"
    COMPLETION_UNSUCCESSFUL_INSEMINATION = "unsuccessful_insemination"
    COMPLETION_CHOICES = [
        (COMPLETION_NORMAL, "Обычное завершение"),
        (COMPLETION_EARLY_FAILURE, "Досрочно завершен"),
        (COMPLETION_UNSUCCESSFUL_INSEMINATION, "Неудачное осеменение"),
    ]
    NON_PRODUCTIVE_COMPLETION_TYPES = [
        COMPLETION_EARLY_FAILURE,
        COMPLETION_UNSUCCESSFUL_INSEMINATION,
    ]

    # Мать может быть либо овцой, либо яркой
    sheep = models.ForeignKey(
        "Sheep", on_delete=models.CASCADE, verbose_name="Овца (Мать)", 
        null=True, blank=True, related_name="lambings"
    )
    ewe = models.ForeignKey(
        "Ewe", on_delete=models.CASCADE, verbose_name="Ярка (Мать)", 
        null=True, blank=True, related_name="lambings"
    )
    
    # Поля для матери, которой нет в БД (для импорта исторических данных)
    mother_tag_text = models.CharField(
        max_length=50, verbose_name="Бирка матери (текст)", 
        null=True, blank=True, help_text="Используется когда матери нет в БД"
    )
    mother_type_text = models.CharField(
        max_length=20, verbose_name="Тип матери (текст)", 
        null=True, blank=True, help_text="Овца/Ярка для матерей не в БД"
    )
    
    # Отец может быть либо производителем, либо бараном
    maker = models.ForeignKey(
        "Maker", on_delete=models.CASCADE, verbose_name="Производитель (Отец)",
        null=True, blank=True, related_name="lambings_as_father"
    )
    ram = models.ForeignKey(
        "Ram", on_delete=models.CASCADE, verbose_name="Баран (Отец)",
        null=True, blank=True, related_name="lambings_as_father"
    )
    source_group = models.ForeignKey(
        "LambingGroup",
        on_delete=models.SET_NULL,
        verbose_name="Группа случки",
        null=True,
        blank=True,
        related_name="lambings",
    )
    tracked_veterinary_care = models.ForeignKey(
        "veterinary.VeterinaryCare", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="tracked_lambings", verbose_name="Отслеживаемая ветобработка",
    )
    tracked_veterinary_from_date = models.DateField(
        null=True, blank=True, verbose_name="Дата начала отслеживания ветобработки",
    )
    mother_category_at_start = models.CharField(
        max_length=10,
        choices=MOTHER_CATEGORY_CHOICES,
        verbose_name="Категория матери на начало случки",
        null=True,
        blank=True,
        db_index=True,
        help_text=(
            "Фиксируется для новых окотов. Старые пустые записи "
            "считаются по старой логике."
        ),
    )
    
    start_date = models.DateField(verbose_name="Дата начала окота (случки)", default=timezone.now)
    father_placement_date = models.DateField(null=True, blank=True, verbose_name="Дата постановки барана")
    planned_lambing_date = models.DateField(verbose_name="Планируемая дата окота")
    actual_lambing_date = models.DateField(
        verbose_name="Фактическая дата окота", null=True, blank=True
    )
    number_of_lambs = models.IntegerField(
        verbose_name="Количество ягнят", null=True, blank=True
    )
    dead_lambs_count = models.PositiveIntegerField(
        verbose_name="Количество мертвых ягнят",
        default=0,
        help_text="Если не указано, считается 0",
    )
    note = models.TextField(
        verbose_name="Примечание", null=True, blank=True
    )
    completion_type = models.CharField(
        max_length=30,
        choices=COMPLETION_CHOICES,
        default=COMPLETION_NORMAL,
        verbose_name="Тип завершения",
        db_index=True,
    )
    is_active = models.BooleanField(default=True, verbose_name="Активный окот")
    created_at = models.DateTimeField(default=timezone.now, verbose_name="Дата создания")
    


    def __str__(self):
        mother = self.sheep or self.ewe
        father = self.maker or self.ram
        return f"Окот {mother.tag.tag_number} от {father.tag.tag_number}"

    class Meta:
        verbose_name = "Окот"
        verbose_name_plural = "Окоты"

    def get_mother(self):
        """Возвращает мать (овцу или ярку)"""
        return self.sheep or self.ewe
    
    def get_father(self):
        """Возвращает отца (производителя или барана)"""
        return self.maker or self.ram

    def get_mother_type(self):
        """Возвращает тип матери"""
        if self.sheep:
            return "Овца"
        elif self.ewe:
            return "Ярка"
        elif self.mother_type_text:
            return self.mother_type_text
        return None

    def infer_mother_category_at_start(self):
        """Определяет категорию матери для новых исторических записей случки/окота."""
        if self.ewe_id:
            return self.MOTHER_CATEGORY_EWE
        if self.sheep_id:
            return self.MOTHER_CATEGORY_SHEEP

        mother_type_text = (self.mother_type_text or "").strip().lower()
        if mother_type_text:
            if "яр" in mother_type_text:
                return self.MOTHER_CATEGORY_EWE
            if "овц" in mother_type_text or "матк" in mother_type_text:
                return self.MOTHER_CATEGORY_SHEEP

        return None
    
    def get_mother_tag(self):
        """Возвращает бирку матери"""
        if self.sheep:
            return self.sheep.tag.tag_number
        elif self.ewe:
            return self.ewe.tag.tag_number
        elif self.mother_tag_text:
            return self.mother_tag_text
        return None
    
    def get_mother_display_info(self):
        """Возвращает информацию о матери для отображения"""
        if self.sheep or self.ewe:
            mother = self.get_mother()
            return {
                'tag': mother.tag.tag_number,
                'type': self.get_mother_type(),
                'found': True
            }
        elif self.mother_tag_text:
            return {
                'tag': self.mother_tag_text,
                'type': self.mother_type_text or 'Неизвестно',
                'found': False
            }
        return None
    
    def get_father_type(self):
        """Возвращает тип отца"""
        if self.maker:
            return "Производитель"
        elif self.ram:
            return "Баран"
        return None

    def calculate_planned_lambing_date(self):
        self.planned_lambing_date = planned_lambing_date_from_placement(get_lambing_placement_date(self))

    def complete_lambing(self):
        """Завершить окот"""
        target_status_name = (
            STATUS_LAMBED if (self.number_of_lambs or 0) > 0 else STATUS_NOT_INSEMINATED
        )
        target_status = Status.objects.filter(status_type__iexact=target_status_name).first()

        # Если мать - ярка, преобразуем её в овцу
        mother = self.get_mother()
        if mother and self.get_mother_type() == "Ярка":
            # Преобразуем ярку в овцу
            sheep = mother.to_sheep(transfer_date=self.actual_lambing_date)
            # Обновляем связь окота с новой овцой
            self.sheep = sheep
            self.ewe = None
            mother = sheep

        if mother and target_status:
            mother.animal_status = target_status
            mother.save()
        
        self.is_active = False
        self.save()

    def clean(self):
        """Валидация модели"""
        from django.core.exceptions import ValidationError
        
        # Проверяем, что указана мать (либо объект, либо текстовые поля)
        has_mother_object = bool(self.sheep or self.ewe)
        has_mother_text = bool(self.mother_tag_text)
        
        if not (has_mother_object or has_mother_text):
            raise ValidationError("Должна быть указана мать (объект или текстовые данные)")
        
        if has_mother_object and has_mother_text:
            raise ValidationError("Нельзя указывать и объект матери, и текстовые данные одновременно")
            
        if self.sheep and self.ewe:
            raise ValidationError("Нельзя указывать и овцу, и ярку одновременно")
            
        # Проверяем, что указан только один отец
        if not (self.maker or self.ram):
            raise ValidationError("Должен быть указан отец (производитель или баран)")
        if self.maker and self.ram:
            raise ValidationError("Нельзя указывать и производителя, и барана одновременно")
            
        # Проверяем, что у матери нет активного окота
        mother = self.get_mother()
        if mother and self.is_active:
            # Проверяем активные окоты в зависимости от типа матери
            if self.sheep:
                existing_active = Lambing.objects.filter(sheep=self.sheep, is_active=True)
            elif self.ewe:
                existing_active = Lambing.objects.filter(ewe=self.ewe, is_active=True)
            else:
                existing_active = Lambing.objects.none()
                
            existing_active = existing_active.exclude(pk=self.pk)
            if existing_active.exists():
                raise ValidationError(f"У {mother.tag.tag_number} уже есть активный окот")

    @transaction.atomic
    def save(self, *args, **kwargs):
        """
        Переопределение метода save для автоматического изменения статуса матери
        """
        is_new = self.pk is None
        if self.is_active and (mother := self.get_mother()):
            from django.core.exceptions import ValidationError
            father = self.get_father()
            parent_tag_ids = [parent.tag_id for parent in (mother, father) if parent]
            list(Tag.objects.select_for_update().filter(pk__in=parent_tag_ids).order_by("pk"))
            current_mother = type(mother).objects.select_related("animal_status").get(pk=mother.pk)
            if current_mother.is_archived or (
                current_mother.animal_status and current_mother.animal_status.status_type in ARCHIVE_STATUS_NAMES
            ):
                raise ValidationError("Нельзя создать или сохранить активный окот у архивированной матери.")
        if is_new and self.is_active:
            group = self.source_group if self.source_group_id else None
            if self.father_placement_date is None:
                self.father_placement_date = get_lambing_placement_date(self)
            if self.tracked_veterinary_care_id is None:
                self.tracked_veterinary_care = (
                    group.tracked_veterinary_care if group else get_default_lambing_tracking_care()
                )
            if self.tracked_veterinary_from_date is None:
                self.tracked_veterinary_from_date = get_lambing_placement_date(self)
        was_active = False
        dates_changed = False
        date_source = self
        if not is_new:
            previous = Lambing.objects.filter(pk=self.pk).values(
                "is_active", "start_date", "father_placement_date", "source_group_id",
            ).first()
            if previous:
                was_active = previous["is_active"]
                dates = {
                    "start_date": as_local_date(self.start_date),
                    "father_placement_date": as_local_date(self.father_placement_date),
                    "source_group_id": self.source_group_id,
                }
                if kwargs.get("update_fields") is not None:
                    # Partial saves must calculate from dates actually being persisted.
                    saved_fields = set(kwargs["update_fields"])
                    dates = {
                        field: value if field in saved_fields or field.removesuffix("_id") in saved_fields
                        else previous[field]
                        for field, value in dates.items()
                    }
                    date_source = Lambing(**dates)
                dates_changed = any(previous[field] != value for field, value in dates.items())

        skip_parent_status_on_create = getattr(self, "_skip_parent_status_on_create", False)
        skip_father_status_on_complete = getattr(self, "_skip_father_status_on_complete", False)

        if is_new and not self.mother_category_at_start:
            self.mother_category_at_start = self.infer_mother_category_at_start()

        if is_new and self.is_active and not skip_parent_status_on_create:
            try:
                sluchka_status = Status.objects.filter(status_type__iexact=STATUS_INSEMINATED).first()
                in_group_status = Status.objects.filter(status_type__iexact=STATUS_IN_GROUP).first()
                if sluchka_status:
                    mother = self.get_mother()
                    if mother:
                        mother.animal_status = sluchka_status
                        mother.save()

                if in_group_status:
                    father = self.get_father()
                    if father:
                        father.animal_status = in_group_status
                        father.save()
            except Exception as e:
                print(
                    "Ошибка при изменении статусов родителей "
                    f"на '{STATUS_INSEMINATED}'/'{STATUS_IN_GROUP}': {e}"
                )
        
        # Рассчитываем планируемую дату окота если нужно
        if not self.planned_lambing_date or (self.is_active and dates_changed):
            placement_date = get_lambing_placement_date(date_source)
            self.planned_lambing_date = planned_lambing_date_from_placement(placement_date)
            if self.is_active and dates_changed:
                self.tracked_veterinary_from_date = placement_date
            if kwargs.get("update_fields"):
                kwargs["update_fields"] = set(kwargs["update_fields"]) | {"planned_lambing_date"}
                if self.is_active and dates_changed:
                    kwargs["update_fields"].add("tracked_veterinary_from_date")
            
        super(Lambing, self).save(*args, **kwargs)

        just_completed = not is_new and was_active and not self.is_active
        if just_completed and not skip_father_status_on_complete and not self.source_group_id:
            father = self.get_father()
            if father:
                has_other_active_lambings = False
                if self.maker_id:
                    has_other_active_lambings = Lambing.objects.filter(
                        maker_id=self.maker_id,
                        is_active=True,
                    ).exclude(pk=self.pk).exists()
                elif self.ram_id:
                    has_other_active_lambings = Lambing.objects.filter(
                        ram_id=self.ram_id,
                        is_active=True,
                    ).exclude(pk=self.pk).exists()

                if not has_other_active_lambings:
                    try:
                        otkorm_status = Status.objects.filter(status_type__iexact=STATUS_FATTENING).first()
                        if otkorm_status:
                            father.animal_status = otkorm_status
                            father.save()
                    except Exception as e:
                        print(f"Ошибка при установке статуса '{STATUS_FATTENING}' отцу после завершения окота: {e}")


def iter_insemination_events():
    """Share placement-based events between the journal and monthly report."""
    groups = (
        LambingGroup.objects.select_related("maker__tag", "ram__tag")
        .prefetch_related(
            "sheep__tag", "ewes__tag",
            Prefetch("lambings", queryset=Lambing.objects.select_related("sheep__tag", "ewe__tag")
                     .order_by("-start_date", "-id"), to_attr="insemination_lambings"),
        )
        .order_by("-placement_date", "-id")
    )
    for group in groups:
        father = group.get_father()
        if not father:
            continue
        by_mother = {}
        for lambing in group.insemination_lambings:
            if lambing.sheep_id:
                key = ("sheep", lambing.sheep_id)
            elif lambing.ewe_id:
                key = ("ewe", lambing.ewe_id)
            else:
                continue
            by_mother.setdefault(key, []).append(lambing)

        mothers = [(mother, "sheep") for mother in group.sheep.all()]
        mothers.extend((mother, "ewe") for mother in group.ewes.all())
        for mother, mother_type in mothers:
            lambings = by_mother.get((mother_type, mother.pk), [])
            if any(item.completion_type == Lambing.COMPLETION_UNSUCCESSFUL_INSEMINATION for item in lambings):
                continue
            actual_dates = [item.actual_lambing_date for item in lambings
                            if item.completion_type not in Lambing.NON_PRODUCTIVE_COMPLETION_TYPES
                            and item.actual_lambing_date]
            yield {
                "mother": mother, "mother_type": mother_type, "father": father,
                "lambing": lambings[0] if lambings else None, "source_group": group,
                "placement_date": group.get_father_placement_date(),
                "actual_lambing_date": max(actual_dates, default=None), "sort_id": group.pk,
            }

    # Standalone historical records have no group row to count instead.
    standalone = (
        Lambing.objects.filter(source_group__isnull=True)
        .exclude(completion_type=Lambing.COMPLETION_UNSUCCESSFUL_INSEMINATION)
        .select_related("sheep__tag", "ewe__tag", "maker__tag", "ram__tag")
        .order_by("-start_date", "-id")
    )
    for lambing in standalone:
        yield {
            "mother": lambing.get_mother(), "mother_type": "sheep" if lambing.sheep_id else "ewe",
            "father": lambing.get_father(), "lambing": lambing, "source_group": None,
            "placement_date": get_lambing_placement_date(lambing),
            "actual_lambing_date": (lambing.actual_lambing_date
                                    if lambing.completion_type not in Lambing.NON_PRODUCTIVE_COMPLETION_TYPES else None),
            "sort_id": lambing.pk,
        }


def get_lambing_sequence_queryset_for_mother(mother):
    """Возвращает завершенные окоты конкретной матери для проверки последовательности."""
    if not mother:
        return Lambing.objects.none()

    relation_filter = Q()
    model_name = mother.__class__.__name__
    if model_name == "Sheep":
        relation_filter |= Q(sheep_id=mother.id)
    elif model_name == "Ewe":
        relation_filter |= Q(ewe_id=mother.id)
    else:
        return Lambing.objects.none()

    mother_tag = mother.tag.tag_number if getattr(mother, "tag", None) else ""
    if mother_tag:
        relation_filter |= Q(sheep__tag__tag_number__iexact=mother_tag)
        relation_filter |= Q(ewe__tag__tag_number__iexact=mother_tag)
        relation_filter |= Q(mother_tag_text__iexact=mother_tag)

    return Lambing.objects.filter(is_active=False).filter(relation_filter)


def get_previous_lambing_sequence_queryset(lambing):
    """Возвращает завершенные окоты матери, которые идут раньше указанного окота."""
    mother = lambing.get_mother() if lambing else None
    queryset = get_lambing_sequence_queryset_for_mother(mother)
    if not lambing or not lambing.pk:
        return queryset.order_by("-start_date", "-id")

    queryset = queryset.exclude(pk=lambing.pk)
    if lambing.start_date:
        queryset = queryset.filter(
            Q(start_date__lt=lambing.start_date)
            | Q(start_date=lambing.start_date, id__lt=lambing.id)
        )
    return queryset.order_by("-start_date", "-id")


def count_consecutive_unsuccessful_inseminations(lambings_queryset):
    count = 0
    for lambing in lambings_queryset:
        if lambing.completion_type != Lambing.COMPLETION_UNSUCCESSFUL_INSEMINATION:
            break
        count += 1
    return count


def get_previous_unsuccessful_insemination_count(lambing):
    return count_consecutive_unsuccessful_inseminations(
        get_previous_lambing_sequence_queryset(lambing)
    )


def get_next_unsuccessful_insemination_count(lambing):
    return get_previous_unsuccessful_insemination_count(lambing) + 1


def get_current_unsuccessful_insemination_count_for_mother(mother):
    queryset = get_lambing_sequence_queryset_for_mother(mother).order_by("-start_date", "-id")
    return count_consecutive_unsuccessful_inseminations(queryset)


def _unsuccessful_insemination_ordinal(count):
    words = {
        2: "второе",
        3: "третье",
        4: "четвертое",
        5: "пятое",
        6: "шестое",
        7: "седьмое",
        8: "восьмое",
        9: "девятое",
        10: "десятое",
    }
    return words.get(count, f"{count}-е")


def _unsuccessful_insemination_cardinal(count):
    words = {
        2: "два",
        3: "три",
        4: "четыре",
        5: "пять",
        6: "шесть",
        7: "семь",
        8: "восемь",
        9: "девять",
        10: "десять",
    }
    return words.get(count, str(count))


def build_unsuccessful_insemination_modal_warning(count):
    if count < 2:
        return ""
    return (
        f'Внимание! Это уже {_unsuccessful_insemination_ordinal(count)} подряд '
        f'"неудачное" осеменение. Животное подлежит выбраковке!'
    )


def build_unsuccessful_insemination_mother_warning(count):
    if count < 2:
        return ""
    return (
        f'Внимание! У животного {_unsuccessful_insemination_cardinal(count)} подряд '
        f'"неудачных" осеменения. Животное подлежит выбраковке!'
    )


class Ram(AnimalBase):

    class Meta:
        verbose_name = "Баран"
        verbose_name_plural = "Бараны"
        constraints = [models.CheckConstraint(
            check=Q(improving_breed_percentage__gte=0, improving_breed_percentage__lte=100)
                  | Q(improving_breed_percentage__isnull=True),
            name="ram_improving_breed_pct_valid",
        ), models.CheckConstraint(check=Q(breed__in=AnimalBreed.values), name="ram_breed_valid")]

    def get_animal_type(self):
        return "Ram"

    def get_children(self):
        """
        Возвращает всех детей данного барана (любого типа).
        """
        children = []
        # Ищем среди всех типов животных
        for model in [Ram, Ewe, Sheep, Maker]:
            children.extend(list(model.objects.filter(Q(father=self.tag) | Q(mother=self.tag))))

        # Сортируем детей по дате рождения
        children.sort(key=lambda x: x.birth_date or timezone.localdate(), reverse=True)
        return children

    def is_older_than_two_years(self):
        """
        Проверка, что барану 1 год и больше.
        """
        if self.birth_date:
            delta = get_age_delta(self.birth_date)
            return delta is not None and delta.years >= 1

        return False

    def to_maker(self, plemstatus, working_condition):
        """
        Преобразование барана в производителя с переносом всех данных.
        """
        if not self.is_older_than_two_years():
            raise ValueError("Преобразование доступно только для баранов старше 1 года")

        plemstatus = (plemstatus or "").strip()
        working_condition = (working_condition or "").strip()
        if not plemstatus:
            raise ValueError("Не указан племенной статус")
        if not working_condition:
            raise ValueError("Не указано рабочее состояние")

        with transaction.atomic():
            maker = Maker.objects.create(
                tag=self.tag,
                animal_status=self.animal_status,
                birth_date=self.birth_date,
                note=self.note,
                rshn_tag=self.rshn_tag,
                date_otbivka=self.date_otbivka,
                breed=self.breed,
                dorper_percentage=self.dorper_percentage,
                improving_breed_percentage=self.improving_breed_percentage,
                is_manual_dorper=self.is_manual_dorper,
                dorper_uses_default=self.dorper_uses_default,
                is_reject=self.is_reject,
                is_for_sale=self.is_for_sale,
                is_in_treatment=self.is_in_treatment,
                needs_retagging=self.needs_retagging,
                is_archived=self.is_archived,
                carcass_weight=self.carcass_weight,
                mother=self.mother,
                father=self.father,
                place=self.place,
                name=None,
                plemstatus=plemstatus,
                working_condition=working_condition,
                working_condition_date=None,
            )

            # Переносим связи ManyToMany.
            maker.weight_records.set(self.weight_records.all())
            maker.veterinary_history.set(self.veterinary_history.all())

            # Переносим все окоты, где отец был бараном.
            Lambing.objects.filter(ram=self).update(maker=maker, ram=None)
            LambingGroup.objects.filter(ram=self).update(maker=maker, ram=None)
            AnimalGroupTransfer.objects.create(tag=maker.tag, from_type="Ram", to_type="Maker")

            # Удаляем исходного барана.
            self.delete()

        return maker

    def __str__(self):
        return f"Баран {self.tag.tag_number}"


class Ewe(AnimalBase):

    class Meta:
        verbose_name = "Ярка"
        verbose_name_plural = "Ярки"
        constraints = [models.CheckConstraint(
            check=Q(improving_breed_percentage__gte=0, improving_breed_percentage__lte=100)
                  | Q(improving_breed_percentage__isnull=True),
            name="ewe_improving_breed_pct_valid",
        ), models.CheckConstraint(check=Q(breed__in=AnimalBreed.values), name="ewe_breed_valid")]

    def __str__(self):
        return f"Ярка {self.tag.tag_number}"

    def get_animal_type(self):
        return "Ewe"

    def get_children(self):
        """
        Возвращает всех детей данной ярки (любого типа).
        """
        children = []
        # Ищем среди всех типов животных
        for model in [Ram, Ewe, Sheep, Maker]:
            children.extend(list(model.objects.filter(Q(father=self.tag) | Q(mother=self.tag))))

        # Сортируем детей по дате рождения
        children.sort(key=lambda x: x.birth_date or timezone.localdate(), reverse=True)
        return children

    # Метод для преобразования Ярки в Овцу после случки
    def to_sheep(self, *, transfer_date=None):
        with transaction.atomic():
            # Создаем новую овцематку с данными из AnimalBase.
            sheep = Sheep.objects.create(
                tag=self.tag,
                animal_status=self.animal_status,
                birth_date=self.birth_date,
                note=self.note,
                rshn_tag=self.rshn_tag,
                date_otbivka=self.date_otbivka,
                breed=self.breed,
                dorper_percentage=self.dorper_percentage,
                improving_breed_percentage=self.improving_breed_percentage,
                is_manual_dorper=self.is_manual_dorper,
                dorper_uses_default=self.dorper_uses_default,
                is_reject=self.is_reject,
                is_for_sale=self.is_for_sale,
                is_in_treatment=self.is_in_treatment,
                needs_retagging=self.needs_retagging,
                is_archived=self.is_archived,
                carcass_weight=self.carcass_weight,
                mother=self.mother,
                father=self.father,
                place=self.place,
            )

            # Переносим ManyToMany связи.
            sheep.weight_records.set(self.weight_records.all())
            sheep.veterinary_history.set(self.veterinary_history.all())

            sheep.tag.animal_type = "Sheep"
            sheep.tag.save(update_fields=["animal_type"])

            # Переносим все окоты ярки на новую овцематку.
            Lambing.objects.filter(ewe=self).update(sheep=sheep, ewe=None)

            for group in list(self.lambing_groups.all()):
                group.sheep.add(sheep)
                group.ewes.remove(self)

            AnimalGroupTransfer.objects.create(
                tag=sheep.tag, from_type="Ewe", to_type="Sheep",
                transfer_date=transfer_date or timezone.localdate(),
            )

            # Удаляем ярку.
            self.delete()

        return sheep


class Sheep(AnimalBase):
    planned_lambing_date = models.DateField(
        verbose_name="Планируемая дата окота", null=True, blank=True
    )
    lambing_history = models.ManyToManyField(
        "Lambing",
        related_name="sheep_lambings",
        blank=True,
        verbose_name="История окотов",
    )

    class Meta:
        verbose_name = "Овца"
        verbose_name_plural = "Овцы"
        constraints = [models.CheckConstraint(
            check=Q(improving_breed_percentage__gte=0, improving_breed_percentage__lte=100)
                  | Q(improving_breed_percentage__isnull=True),
            name="sheep_improving_breed_pct_valid",
        ), models.CheckConstraint(check=Q(breed__in=AnimalBreed.values), name="sheep_breed_valid")]

    def __str__(self):
        return f"Овца {self.tag.tag_number}"

    def get_animal_type(self):
        return "Sheep"

    def get_children(self):
        """
        Возвращает всех детей данной овцы (любого типа).
        """
        children = []
        # Ищем среди всех типов животных
        for model in [Ram, Ewe, Sheep, Maker]:
            children.extend(list(model.objects.filter(Q(father=self.tag) | Q(mother=self.tag))))

        # Сортируем детей по дате рождения
        children.sort(key=lambda x: x.birth_date or timezone.localdate(), reverse=True)
        return children

    # Метод для добавления нового окота
    def add_lambing(self, maker, actual_lambing_date, lambs_data):
        lambing = Lambing.objects.create(
            ewe=self,
            maker=maker,
            planned_lambing_date=self.planned_lambing_date,
            actual_lambing_date=actual_lambing_date,
            number_of_lambs=len(lambs_data),
        )
        self.lambing_history.add(lambing)  # Добавляем новый окот в историю

        # Добавляем ягнят (баранов и ярок)
        for lamb_data in lambs_data:
            if lamb_data["gender"] == "male":
                Ram.objects.create(
                    tag=lamb_data["tag"],
                    birth_date=lambing.actual_lambing_date,
                    mother=self.tag,
                    father=maker.tag,
                    animal_status=Status.objects.filter(status_type__iexact=STATUS_FATTENING).first(),
                )
            else:
                Ewe.objects.create(
                    tag=lamb_data["tag"],
                    birth_date=lambing.actual_lambing_date,
                    mother=self.tag,
                    father=maker.tag,
                    animal_status=Status.objects.filter(status_type__iexact=STATUS_UNDEFINED).first(),
                )

        self.save()

    # Метод для установки планируемой даты окота
    def calculate_planned_lambing_date(self):
        lambing = self.lambings.filter(is_active=True).order_by("-start_date", "-id").first()
        if lambing:
            placement = get_lambing_placement_date(lambing)
        else:
            group = self.lambing_groups.filter(is_active=True).exclude(
                maker__isnull=True, ram__isnull=True,
            ).order_by("-father_placement_date", "-id").first()
            placement = group.get_father_placement_date() if group else None
        if placement:
            self.planned_lambing_date = planned_lambing_date_from_placement(placement)
            self.save(update_fields=["planned_lambing_date"])

    def is_new_lambing(self):
        """
        Проверяем, если уже есть новый окот.
        """
        return not self.lambing_history.filter(
            actual_lambing_date__isnull=True
        ).exists()  # Проверяем, есть ли незаконченный окот


@receiver(post_delete, sender=Sheep)
def record_culling_after_sheep_delete(sender, using, **kwargs):
    record_dashboard_culling_snapshot(using=using)


class CalendarNote(models.Model):
    """
    Модель для заметок в календаре
    """
    date = models.DateField(verbose_name="Дата заметки")
    text = models.TextField(verbose_name="Текст заметки")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Дата создания")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Дата обновления")

    class Meta:
        verbose_name = "Заметка календаря"
        verbose_name_plural = "Заметки календаря"
        ordering = ['-date']

    def __str__(self):
        return f"Заметка на {self.date}: {self.text[:200]}..."

    def get_formatted_text(self):
        """
        Преобразует текст заметки, заменяя бирки на HTML-ссылки и статусы на цветные элементы
        """
        import re
        
        formatted_text = self.text
        
        # 1. Обрабатываем бирки
        # Паттерн для бирок: строки из букв и цифр, содержащие и то, и другое
        tag_pattern = r'\b([А-Яа-яA-Za-z0-9]{2,})\b'
        
        def replace_tag_link(match):
            tag_text = match.group(1)
            
            # Пропускаем слишком короткие совпадения (менее 2 символов)
            if len(tag_text) < 2:
                return tag_text
            
            # Пропускаем слишком длинные строки (вероятно, обычные слова)
            if len(tag_text) > 10:
                return tag_text
            
            # Проверяем, что строка похожа на бирку:
            # - содержит цифры ИЛИ
            # - короткая (до 5 символов) ИЛИ  
            # - содержит заглавные буквы
            import re
            has_digit = bool(re.search(r'[0-9]', tag_text))
            has_uppercase = bool(re.search(r'[А-ЯA-Z]', tag_text))
            is_short = len(tag_text) <= 5
            
            if not (has_digit or has_uppercase or is_short):
                return tag_text
            
            try:
                from begunici.app_types.veterinary.vet_models import Tag
                from django.urls import reverse
                
                # Проверяем, существует ли такая бирка (точное совпадение)
                tag_obj = Tag.objects.filter(tag_number__iexact=tag_text).first()
                if tag_obj:
                    # Определяем тип животного по animal_type
                    url_map = {
                        'Maker': 'animals:maker-detail',
                        'Ram': 'animals:ram-detail', 
                        'Ewe': 'animals:ewe-detail',
                        'Sheep': 'animals:sheep-detail'
                    }
                    
                    if tag_obj.animal_type in url_map:
                        url = reverse(url_map[tag_obj.animal_type], kwargs={'tag_number': tag_obj.tag_number})
                        
                        # Для производителей проверяем наличие имени
                        display_text = tag_text
                        if tag_obj.animal_type == 'Maker':
                            try:
                                maker = Maker.objects.get(tag=tag_obj)
                                if maker.name:
                                    display_text = f"{maker.name}({tag_text})"
                            except Maker.DoesNotExist:
                                pass
                        
                        return f'<a href="{url}" style="color: #007bff; text-decoration: underline; font-weight: bold;">{display_text}</a>'
                
                # Если бирка не найдена, возвращаем обычный текст
                return tag_text
            except Exception as e:
                print(f"Ошибка обработки бирки {tag_text}: {e}")
                return tag_text
        
        formatted_text = re.sub(tag_pattern, replace_tag_link, formatted_text)
        
        # 2. Обрабатываем статусы
        try:
            from begunici.app_types.veterinary.vet_models import Status
            
            statuses = Status.objects.all()
            for status_obj in statuses:
                # Создаем паттерн для поиска статуса (частичное совпадение, без учета регистра)
                # Используем word boundary для точного поиска слов
                status_pattern = re.compile(r'\b' + re.escape(status_obj.status_type) + r'\b', re.IGNORECASE)
                
                def replace_status(match):
                    status_text = match.group(0)
                    color = status_obj.color if status_obj.color else '#000000'
                    return f'<span style="border: 1px solid {color}; padding: 2px 4px; border-radius: 3px; font-weight: bold; display: inline-block; background-color: rgba({self._hex_to_rgb(color)}, 0.1);">{status_text}</span>'
                
                formatted_text = status_pattern.sub(replace_status, formatted_text)
        except Exception as e:
            print(f"Ошибка обработки статусов: {e}")
        
        return formatted_text


    def _hex_to_rgb(self, hex_color):
        """
        Конвертирует HEX цвет в RGB для прозрачного фона
        """
        try:
            hex_color = hex_color.lstrip('#')
            if len(hex_color) == 6:
                r = int(hex_color[0:2], 16)
                g = int(hex_color[2:4], 16)
                b = int(hex_color[4:6], 16)
                return f"{r}, {g}, {b}"
            return "0, 0, 0"
        except:
            return "0, 0, 0"

def get_birth_type_total_for_animal(animal):
    """
    Возвращает тип рождения животного: сколько всего ягнят было в его окоте.
    Считаем по завершенному окоту матери на дату рождения: живые + мертвые.
    """
    if not animal or not getattr(animal, "birth_date", None) or not getattr(animal, "mother", None):
        return None

    mother_tag = str(animal.mother or "").strip()
    if not mother_tag:
        return None

    lambing = (
        Lambing.objects.filter(is_active=False, actual_lambing_date=animal.birth_date)
        .filter(
            Q(sheep__tag__tag_number__iexact=mother_tag)
            | Q(ewe__tag__tag_number__iexact=mother_tag)
            | Q(mother_tag_text__iexact=mother_tag)
        )
        .order_by("-id")
        .first()
    )
    if not lambing:
        return None

    live_from_lambing = lambing.number_of_lambs or 0
    dead_count = lambing.dead_lambs_count or 0

    # Если в старых данных число живых не заполнено/занижено, не показываем меньше
    # фактически найденных живых детей на эту дату у этой матери.
    live_from_children = 0
    for child_model in (Ram, Maker, Ewe, Sheep):
        live_from_children += child_model.objects.filter(
            birth_date=animal.birth_date,
            mother__iexact=mother_tag,
        ).count()

    total = max(live_from_lambing, live_from_children) + dead_count
    return total if total > 0 else None


def format_birth_type_for_animal(animal):
    birth_type_total = get_birth_type_total_for_animal(animal)
    return str(birth_type_total) if birth_type_total is not None else "-"


class ShiftTransferNote(models.Model):
    """
    Модель заметок для журнала передачи смены.
    Полностью независима от заметок календаря.
    """
    date = models.DateField(verbose_name="Дата")
    text = models.TextField(verbose_name="Текст заметки")
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Дата создания")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Дата обновления")

    class Meta:
        verbose_name = "Заметка передачи смены"
        verbose_name_plural = "Заметки передачи смены"
        ordering = ["-date", "-id"]

    def __str__(self):
        return f"Передача смены {self.date}: {self.text[:120]}..."

    def get_formatted_text(self):
        """
        Преобразует текст заметки, заменяя бирки на HTML-ссылки и статусы на цветные элементы.
        Логика соответствует заметкам календаря.
        """
        import re

        formatted_text = self.text
        tag_pattern = r"\b([А-Яа-яA-Za-z0-9]{2,})\b"

        def replace_tag_link(match):
            tag_text = match.group(1)

            if len(tag_text) < 2:
                return tag_text
            if len(tag_text) > 10:
                return tag_text

            has_digit = bool(re.search(r"[0-9]", tag_text))
            has_uppercase = bool(re.search(r"[А-ЯA-Z]", tag_text))
            is_short = len(tag_text) <= 5
            if not (has_digit or has_uppercase or is_short):
                return tag_text

            try:
                from django.urls import reverse

                tag_obj = Tag.objects.filter(tag_number__iexact=tag_text).first()
                if not tag_obj:
                    return tag_text

                url_map = {
                    "Maker": "animals:maker-detail",
                    "Ram": "animals:ram-detail",
                    "Ewe": "animals:ewe-detail",
                    "Sheep": "animals:sheep-detail",
                }

                if tag_obj.animal_type not in url_map:
                    return tag_text

                url = reverse(url_map[tag_obj.animal_type], kwargs={"tag_number": tag_obj.tag_number})
                display_text = tag_text

                if tag_obj.animal_type == "Maker":
                    maker = Maker.objects.filter(tag=tag_obj).first()
                    if maker and maker.name:
                        display_text = f"{maker.name}({tag_text})"

                return (
                    f'<a href="{url}" style="color: #007bff; text-decoration: underline; '
                    f'font-weight: bold;">{display_text}</a>'
                )
            except Exception:
                return tag_text

        formatted_text = re.sub(tag_pattern, replace_tag_link, formatted_text)

        try:
            statuses = Status.objects.all()
            for status_obj in statuses:
                status_pattern = re.compile(
                    r"\b" + re.escape(status_obj.status_type) + r"\b",
                    re.IGNORECASE,
                )

                def replace_status(match):
                    status_text = match.group(0)
                    color = status_obj.color if status_obj.color else "#000000"
                    return (
                        f'<span style="border: 1px solid {color}; padding: 2px 4px; '
                        f'border-radius: 3px; font-weight: bold; display: inline-block; '
                        f'background-color: rgba({self._hex_to_rgb(color)}, 0.1);">{status_text}</span>'
                    )

                formatted_text = status_pattern.sub(replace_status, formatted_text)
        except Exception:
            pass

        return formatted_text

    def _hex_to_rgb(self, hex_color):
        try:
            hex_color = hex_color.lstrip("#")
            if len(hex_color) == 6:
                r = int(hex_color[0:2], 16)
                g = int(hex_color[2:4], 16)
                b = int(hex_color[4:6], 16)
                return f"{r}, {g}, {b}"
            return "0, 0, 0"
        except Exception:
            return "0, 0, 0"
