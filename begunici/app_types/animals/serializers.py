from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from django.utils import timezone
from django.db import models, transaction
from django.db.models import Q
from django.urls import reverse
from django.core.exceptions import ValidationError as DjangoValidationError
from decimal import Decimal
from datetime import timedelta
from dateutil.relativedelta import relativedelta
from .age_utils import as_local_date, format_age, archive_age_dates, animal_age_reference_date, preload_archive_age_dates
from .utils_permissions import ANIMAL_ARCHIVE_DENIED_MESSAGE, can_archive_animals
from .models import (
    ARCHIVE_DEATH_REASONS,
    ARCHIVE_STATUS_NAMES,
    Maker,
    Ram,
    Ewe,
    Sheep,
    Lambing,
    LambingGroup,
    AnimalBase,
    AnimalBreed,
    DORPER_LABEL,
    IMPROVED_BREED_LABEL,
    AnimalNoteHistory,
    AnimalRejectionHistory,
    SheepBodyConditionRecord,
    CalendarNote,
    ArchiveAct,
    append_tag_change_note,
    build_unsuccessful_insemination_mother_warning,
    format_birth_type_for_animal,
    get_birth_lambing,
    get_current_unsuccessful_insemination_count_for_mother,
    build_lambing_tracking_data,
    get_lambing_placement_date,
)
from begunici.app_types.veterinary.vet_models import (
    Place,
    PlaceMovement,
    Tag,
    Status,
    Veterinary,
    WeightRecord,
    StatusHistory,
)
from begunici.app_types.veterinary.vet_serializers import (
    StatusSerializer,
    PlaceSerializer,
    WeightRecordSerializer,
    VeterinarySerializer,
    SelectableVeterinaryCareField,
    TagSerializer,
    PlaceMovementSerializer,
    StatusHistorySerializer,
)
from .status_logic import (
    build_group_place_warning,
    get_animal_status_validation_error,
    reproduction_status,
    status_at_weaning,
    sync_mothers_after_child_change,
)


def _format_weight_kg(value):
    if value is None:
        return "-"
    try:
        return f"{Decimal(value):.2f} кг"
    except Exception:
        return "-"


def _format_weight_record_with_date(record):
    if not record:
        return "-"
    return f"{record.weight_date.strftime('%d.%m.%Y')}: {_format_weight_kg(record.weight)}"


def _get_weight_record_near_date(tag, target_date, delta_days=5):
    if not tag or not target_date:
        return None

    start_date = target_date - timedelta(days=delta_days)
    end_date = target_date + timedelta(days=delta_days)
    records = WeightRecord.objects.filter(
        tag=tag,
        weight_date__gte=start_date,
        weight_date__lte=end_date,
    ).order_by("weight_date", "id")

    return min(
        records,
        key=lambda record: (abs((record.weight_date - target_date).days), record.weight_date, record.id),
        default=None,
    )


ARCHIVE_FATNESS_LEGACY_TO_INDEX = {
    "н/ср": 2,
    "ср": 3,
    "выс": 5,
}


def _normalize_archive_fatness_index(value):
    if value in (None, ""):
        return None
    normalized = str(value).strip()
    if normalized in ARCHIVE_FATNESS_LEGACY_TO_INDEX:
        return ARCHIVE_FATNESS_LEGACY_TO_INDEX[normalized]
    try:
        index = int(normalized)
    except (TypeError, ValueError):
        return None
    return index if index in SheepBodyConditionRecord.CONDITION_LABELS else None


def _format_archive_fatness_for_log(value):
    index = _normalize_archive_fatness_index(value)
    if not index:
        return value or "Не указано"
    return f"{index} - {SheepBodyConditionRecord.CONDITION_LABELS[index]}"


def _get_animal_detail_url(animal):
    if not animal or not getattr(animal, "tag", None):
        return None

    tag_number = animal.tag.tag_number
    if isinstance(animal, Sheep):
        return reverse("animals:sheep-detail", kwargs={"tag_number": tag_number})
    if isinstance(animal, Ewe):
        return reverse("animals:ewe-detail", kwargs={"tag_number": tag_number})
    if isinstance(animal, Maker):
        return reverse("animals:maker-detail", kwargs={"tag_number": tag_number})
    if isinstance(animal, Ram):
        return reverse("animals:ram-detail", kwargs={"tag_number": tag_number})
    return None


def _get_lambing_placement_date(lambing):
    return get_lambing_placement_date(lambing)


def build_sheep_last_insemination_data(sheep):
    if not sheep:
        return None

    candidates = []
    group = (
        sheep.lambing_groups.select_related("maker__tag", "ram__tag")
        .filter(Q(maker__isnull=False) | Q(ram__isnull=False))
        .order_by("-father_placement_date", "-id")
        .first()
    )
    if group and group.get_father_placement_date():
        candidates.append((group.get_father_placement_date(), group.id, group.get_father()))

    lambing = (
        Lambing.objects.filter(sheep=sheep, source_group__isnull=True)
        .select_related("maker__tag", "ram__tag", "source_group")
        .order_by("-start_date", "-id")
        .first()
    )
    placement_date = _get_lambing_placement_date(lambing)
    if lambing and placement_date:
        candidates.append((placement_date, lambing.id, lambing.get_father()))

    if not candidates:
        return None

    placement_date, _, father = max(candidates, key=lambda item: (item[0], item[1]))
    if not father or not getattr(father, "tag", None):
        return None

    return {
        "date": placement_date.strftime("%Y-%m-%d"),
        "father_tag": father.tag.tag_number,
        "father_url": _get_animal_detail_url(father),
    }


def build_ewe_insemination_data(ewe):
    if not ewe:
        return None

    lambing = (
        Lambing.objects.filter(ewe=ewe)
        .select_related("maker__tag", "ram__tag")
        .order_by("-start_date", "-id")
        .first()
    )
    if not lambing or not lambing.start_date:
        return None

    father = lambing.get_father()
    if not father or not getattr(father, "tag", None):
        return None

    father_display_name = (
        father.get_display_name()
        if hasattr(father, "get_display_name")
        else father.tag.tag_number
    )
    return {
        "date": lambing.start_date.strftime("%Y-%m-%d"),
        "father_tag": father.tag.tag_number,
        "father_display_name": father_display_name,
        "father_url": _get_animal_detail_url(father),
    }


def _get_lambing_children_for_sheep(lambing, sheep):
    if not lambing or not sheep or not sheep.tag or not lambing.actual_lambing_date:
        return []

    mother_tag = sheep.tag.tag_number
    children = []
    for model_class in (Ewe, Sheep, Ram, Maker):
        children.extend(
            list(
                model_class.objects.select_related("tag").filter(
                    birth_date=lambing.actual_lambing_date,
                    mother__iexact=mother_tag,
                )
            )
        )

    children.sort(key=lambda child: child.tag.tag_number if child.tag else "")
    result = []
    for child in children:
        if not child.tag:
            continue
        weight_record = _get_weight_record_near_date(child.tag, child.birth_date)
        result.append(
            {
                "tag_number": child.tag.tag_number,
                "url": _get_animal_detail_url(child),
                "birth_weight": _format_weight_kg(weight_record.weight) if weight_record else "-",
            }
        )
    return result


def build_sheep_last_lambing_summary(sheep):
    if not sheep:
        return None

    lambing = (
        Lambing.objects.filter(
            sheep=sheep,
            is_active=False,
            actual_lambing_date__isnull=False,
        )
        .select_related("source_group")
        .order_by("-actual_lambing_date", "-id")
        .first()
    )
    if not lambing:
        return None

    is_early_failure = lambing.completion_type == Lambing.COMPLETION_EARLY_FAILURE
    return {
        "date": lambing.actual_lambing_date.strftime("%Y-%m-%d"),
        "is_early_failure": is_early_failure,
        "children": [] if is_early_failure else _get_lambing_children_for_sheep(lambing, sheep),
        "dead_lambs_count": lambing.dead_lambs_count or 0,
    }


def format_sheep_last_insemination_text(data):
    if not data:
        return "-"
    father_tag = data.get("father_tag") or "-"
    return f"{data.get('date', '-')}: {father_tag}"


def format_sheep_last_lambing_text(summary):
    if not summary:
        return "-"

    date = summary.get("date") or "-"
    if summary.get("is_early_failure"):
        return f"{date}: Досрочно завершен"

    children = summary.get("children") or []
    children_text = ", ".join(
        f"{child.get('tag_number', '-')} ({child.get('birth_weight') or '-'})"
        for child in children
    ) or "детей: 0"
    return f"{date}: {children_text}; м/р: {summary.get('dead_lambs_count', 0)}"


class DynamicFieldsModelSerializer(serializers.ModelSerializer):
    """
    Сериализатор с динамическими полями. Позволяет включать/исключать поля через запросы.
    """

    def __init__(self, *args, **kwargs):
        fields = kwargs.pop("fields", None)
        super().__init__(*args, **kwargs)

        if fields is not None:
            allowed = set(fields)
            existing = set(self.fields.keys())
            for field_name in existing - allowed:
                self.fields.pop(field_name)


class ArchiveAgeListSerializer(serializers.ListSerializer):
    def to_representation(self, data):
        items = data.all() if isinstance(data, models.Manager) else data
        return super().to_representation(preload_archive_age_dates(items))


class AnimalBaseSerializer(DynamicFieldsModelSerializer):
    animal_status = StatusSerializer(
        read_only=True
    )  # Для чтения используется StatusSerializer
    animal_status_id = serializers.PrimaryKeyRelatedField(
        queryset=Status.objects.all(), write_only=True, source="animal_status"
    )  # Для записи используется PrimaryKeyRelatedField
    tag_number = serializers.CharField(write_only=True, source='tag') # Для записи
    tag = TagSerializer(read_only=True) # Для чтения
    rshn_tag = serializers.CharField(
        required=False,
        allow_null=True,
        allow_blank=True,
        max_length=50,
        validators=[],
    )
    # tag_number = serializers.CharField(source='tag.tag_number', write_only=True)  # Для ввода номера бирки
    weight_records = serializers.SerializerMethodField()
    veterinary_history = serializers.SerializerMethodField()
    place = PlaceSerializer(read_only=True)  # Для чтения полного объекта
    place_id = serializers.PrimaryKeyRelatedField(
        queryset=Place.objects.all(), write_only=True, source="place"
    )  # Для записи идентификатора места
    is_archived = serializers.BooleanField(read_only=True)
    archived_date = (
        serializers.SerializerMethodField()
    )  # Новое поле для даты архивирования
    mother = serializers.CharField(read_only=True)  # Для отображения номера бирки матери
    mother_display = serializers.SerializerMethodField()  # Для отображения с информацией о ссылке
    
    father = serializers.CharField(read_only=True)  # Для отображения номера бирки отца  
    father_display = serializers.SerializerMethodField()  # Для отображения с информацией о ссылке
    children = serializers.SerializerMethodField()
    
    # Поле возраста в новом формате
    age = serializers.SerializerMethodField()
    
    # Поле для даты присвоения статуса
    status_date = serializers.DateField(write_only=True, required=False)
    # Поле для номера акта при архивировании со статусом "Падеж"
    act_number = serializers.CharField(
        write_only=True,
        required=False,
        allow_blank=True,
        max_length=255,
    )
    archive_act_date = serializers.DateField(write_only=True, required=False, allow_null=True)
    archive_act_live_weight = serializers.DecimalField(
        write_only=True,
        required=False,
        allow_null=True,
        max_digits=7,
        decimal_places=1,
        min_value=Decimal("0"),
    )
    archive_act_fatness = serializers.CharField(write_only=True, required=False, allow_blank=True, max_length=20)
    archive_act_diagnosis = serializers.CharField(write_only=True, required=False, allow_blank=True)
    archive_act_worker_name = serializers.CharField(write_only=True, required=False, allow_blank=True, max_length=255)
    archive_act_weight_date = serializers.DateField(write_only=True, required=False, allow_null=True)
    archive_act_death_reason = serializers.ChoiceField(
        choices=ARCHIVE_DEATH_REASONS,
        write_only=True,
        required=False,
        allow_blank=True,
        error_messages={"invalid_choice": "Выберите причину падежа из списка."},
    )
    archive_act_add_weight_record = serializers.BooleanField(write_only=True, required=False, default=False)
    archive_act_download = serializers.BooleanField(write_only=True, required=False, default=False)
    archive_act_group_key = serializers.UUIDField(write_only=True, required=False, allow_null=True)
    archive_act_fatness_changed = serializers.BooleanField(write_only=True, required=False, default=False)
    confirm_group_place_move = serializers.BooleanField(write_only=True, required=False, default=False)
    rejection_reason = serializers.CharField(
        write_only=True, required=False, allow_blank=True, max_length=1000,
    )
    
    # Поле для отображения кровности по основной породе с форматированием
    dorper_display = serializers.SerializerMethodField()
    improving_breed_display = serializers.SerializerMethodField()
    dorper_calculation_note = serializers.SerializerMethodField()
    unsuccessful_insemination_warning = serializers.SerializerMethodField()
    primary_weighing_display = serializers.SerializerMethodField()
    secondary_weighing_display = serializers.SerializerMethodField()
    final_weighing_display = serializers.SerializerMethodField()
    birth_type = serializers.IntegerField(
        write_only=True, required=False, allow_null=True, min_value=1, max_value=32767,
        error_messages={
            "invalid": "Введите целое число ягнят.",
            "min_value": "Число ягнят должно быть не меньше 1.",
            "max_value": "Слишком большое число ягнят.",
        },
    )
    birth_type_display = serializers.SerializerMethodField()
    birth_weight_display = serializers.SerializerMethodField()
    latest_body_condition = serializers.SerializerMethodField()

    class Meta:
        model = AnimalBase
        fields = "__all__"
        list_serializer_class = ArchiveAgeListSerializer
    
    def get_dorper_display(self, obj):
        """Форматирует долю дорпера со звездочкой для ручных значений."""
        if obj.dorper_percentage is None:
            return None
        
        # Форматируем процент (убираем лишние нули)
        percentage = float(obj.dorper_percentage)
        if percentage == int(percentage):
            formatted = f"{int(percentage)}%"
        else:
            formatted = f"{percentage:g}%"
        
        # Добавляем звездочку для ручных значений
        if obj.is_manual_dorper:
            formatted += "*"
            
        return formatted

    def get_dorper_calculation_note(self, obj):
        if obj.is_manual_dorper:
            return "Задано вручную"
        if obj.dorper_uses_default:
            return "Расчёт с допущением: неизвестная кровность родителей или предков принята за 50%"
        return "Рассчитано по родителям"

    @staticmethod
    def _format_improving_breed_percentage(value):
        if value is None:
            return None
        formatted = f"{value:f}"
        if "." in formatted:
            formatted = formatted.rstrip("0").rstrip(".")
        return f"{formatted}%"

    def get_improving_breed_display(self, obj):
        return self._format_improving_breed_percentage(obj.improving_breed_percentage)

    def get_unsuccessful_insemination_warning(self, obj):
        if not isinstance(obj, (Sheep, Ewe)):
            return ""
        count = get_current_unsuccessful_insemination_count_for_mother(obj)
        return build_unsuccessful_insemination_mother_warning(count)

    def get_latest_body_condition(self, obj):
        record = (
            SheepBodyConditionRecord.objects
            .filter(tag=obj.tag)
            .order_by("-measurement_date", "-id")
            .first()
        )
        return SheepBodyConditionRecordSerializer(record).data if record else None

    @staticmethod
    def _format_dorper_log_value(value, is_manual):
        if value is None:
            return "Автоматически"

        value = Decimal(value)
        formatted = f"{value.normalize():f}"
        if "." in formatted:
            formatted = formatted.rstrip("0").rstrip(".")
        if not formatted:
            formatted = "0"

        source = "вручную" if is_manual else "автоматически"
        return f"{formatted}% ({source})"

    @staticmethod
    def _format_log_value(value):
        if value in (None, ""):
            return "Не указано"
        if hasattr(value, "strftime"):
            return value.strftime("%d.%m.%Y")
        return str(value)

    @staticmethod
    def _normalize_rshn_tag(value):
        if value in (None, ""):
            return None
        normalized = str(value).strip()
        return normalized or None

    @staticmethod
    def _normalize_tag_number(value):
        if value in (None, ""):
            return None
        normalized = str(value).strip()
        return normalized or None

    @staticmethod
    def _animal_sources():
        return (
            (Maker, "баран-производитель"),
            (Ram, "баранчик"),
            (Ewe, "ярка"),
            (Sheep, "овцематка"),
        )

    def _validate_global_tag_unique(self, tag_number, current_instance=None):
        tag_number = self._normalize_tag_number(tag_number)
        if not tag_number:
            raise serializers.ValidationError({"tag": "Укажите бирку животного."})

        for model, animal_type_label in self._animal_sources():
            queryset = model.objects.filter(tag__tag_number__iexact=tag_number).select_related("tag")
            if current_instance is not None and isinstance(current_instance, model):
                queryset = queryset.exclude(pk=current_instance.pk)

            conflict = queryset.first()
            if conflict:
                conflict_tag = conflict.tag.tag_number if conflict.tag else tag_number
                archived_suffix = " (архив)" if getattr(conflict, "is_archived", False) else ""
                raise serializers.ValidationError({
                    "tag": (
                        "Бирка с таким номером уже используется: "
                        f"{animal_type_label} {conflict_tag}{archived_suffix}."
                    )
                })

        return tag_number

    def _validate_global_rshn_unique(self, rshn_tag, current_instance=None):
        rshn_tag = self._normalize_rshn_tag(rshn_tag)
        if not rshn_tag:
            return None

        for model, animal_type_label in self._animal_sources():
            queryset = model.objects.filter(rshn_tag__iexact=rshn_tag).select_related("tag")
            if current_instance is not None and isinstance(current_instance, model):
                queryset = queryset.exclude(pk=current_instance.pk)

            conflict = queryset.first()
            if conflict:
                tag_number = conflict.tag.tag_number if conflict.tag else "без бирки"
                archived_suffix = " (архив)" if getattr(conflict, "is_archived", False) else ""
                raise serializers.ValidationError({
                    "rshn_tag": (
                        "Бирка РСХН уже указана у животного: "
                        f"{animal_type_label} {tag_number}{archived_suffix}."
                    )
                })

        return rshn_tag

    def validate(self, attrs):
        # CLINICAL BRIDGE: раннее предупреждение перед снятием назначения/архивацией.
        from begunici.app_types.clinical.bridge import validate_transition
        from begunici.app_types.clinical.permissions import require_admit
        request = self.context.get("request")
        if self.instance is not None:
            validate_transition(self.instance, attrs, request.user if request else None)
        elif attrs.get("is_in_treatment"):
            require_admit(request.user if request else None)
            selected_status = attrs.get("animal_status")
            if attrs.get("is_archived") or (selected_status and selected_status.status_type in ARCHIVE_STATUS_NAMES):
                raise serializers.ValidationError({"is_in_treatment": "Архивное животное нельзя направить на лечение."})
        if attrs.get("is_reject") and not (self.instance and self.instance.is_reject):
            if not attrs.get("rejection_reason", "").strip():
                raise serializers.ValidationError({"rejection_reason": "Укажите причину выбраковки."})
        attrs = super().validate(attrs)
        is_manual = attrs.get("is_manual_dorper", getattr(self.instance, "is_manual_dorper", False))
        percentage = attrs.get("dorper_percentage", getattr(self.instance, "dorper_percentage", None))
        if is_manual and percentage is None and (
            "dorper_percentage" in attrs or "is_manual_dorper" in attrs or self.instance is None
        ):
            raise serializers.ValidationError({
                "dorper_percentage": "Укажите кровность для ручного значения или включите автоматический расчёт.",
            })
        if "tag" in attrs:
            normalized_tag = self._normalize_tag_number(attrs.get("tag"))
            current_tag = (
                self.instance.tag.tag_number
                if self.instance is not None and self.instance.tag
                else None
            )
            if self.instance is None or current_tag != normalized_tag:
                attrs["tag"] = self._validate_global_tag_unique(
                    normalized_tag,
                    current_instance=self.instance,
                )
            else:
                attrs["tag"] = normalized_tag

        if "rshn_tag" in attrs:
            attrs["rshn_tag"] = self._validate_global_rshn_unique(
                attrs.get("rshn_tag"),
                current_instance=self.instance,
            )

        if "animal_status" in attrs:
            selected_status = attrs.get("animal_status")
            request = self.context.get("request")
            if (
                selected_status
                and selected_status.status_type in ARCHIVE_STATUS_NAMES
                and (
                    self.instance is None
                    or not self.instance.is_archived
                    or selected_status.pk != self.instance.animal_status_id
                )
                and request is not None
                and not can_archive_animals(request.user)
            ):
                raise PermissionDenied(ANIMAL_ARCHIVE_DENIED_MESSAGE)
            allow_archive_status = bool(
                self.instance is not None
                and selected_status
                and selected_status.status_type in ARCHIVE_STATUS_NAMES
                and attrs.get("status_date")
            )
            # A ram assigned to a group can retain its automatic status while editing other fields.
            if not self.instance or self.instance.animal_status_id != selected_status.pk:
                status_error = get_animal_status_validation_error(
                    selected_status, self.Meta.model.__name__, allow_archive=allow_archive_status,
                )
                if status_error:
                    raise serializers.ValidationError({"animal_status_id": status_error})

        return attrs

    def validate_birth_date(self, value):
        if value > timezone.localdate():
            raise serializers.ValidationError("Дата рождения не может быть в будущем.")
        return value

    def validate_birth_type(self, value):
        if self.instance is None:
            raise serializers.ValidationError("Тип рождения указывается в карточке животного.")
        return value
    
    def validate_dorper_percentage(self, value):
        """Валидация кровности по основной породе (0-100%)"""
        if value is not None:
            if value < 0 or value > 100:
                raise serializers.ValidationError(f"{DORPER_LABEL} должна быть в диапазоне от 0 до 100%.")
        return value

    def validate_date_otbivka(self, value):
        if value and value > timezone.localdate():
            raise serializers.ValidationError("Дата отбивки не может быть в будущем.")
        return value

    def validate_carcass_weight(self, value):
        if value is not None and value < 0:
            raise serializers.ValidationError("Вес туши не может быть отрицательным.")
        return value

    @staticmethod
    def _store_rejection_reason(instance, reason):
        event = AnimalRejectionHistory.objects.filter(
            tag_id=instance.tag_id, source=AnimalRejectionHistory.SOURCE_CHANGE,
            new_is_reject=True,
        ).order_by("-id").first()
        if event is None:
            raise serializers.ValidationError({
                "rejection_reason": "Не удалось сохранить причину выбраковки. Повторите сохранение.",
            })
        AnimalRejectionHistory.objects.filter(pk=event.pk).update(reason=reason)

    @transaction.atomic
    def create(self, validated_data):
        rejection_reason = validated_data.pop("rejection_reason", "")
        tag_data = validated_data.pop('tag')
        for service_field in (
            "status_date",
            "act_number",
            "archive_act_date",
            "archive_act_live_weight",
            "archive_act_fatness",
            "archive_act_diagnosis",
            "archive_act_worker_name",
            "archive_act_weight_date",
            "archive_act_death_reason",
            "archive_act_add_weight_record",
            "archive_act_download",
            "archive_act_group_key",
            "archive_act_fatness_changed",
            "confirm_group_place_move",
        ):
            validated_data.pop(service_field, None)

        archive_statuses = ARCHIVE_STATUS_NAMES
        selected_status = validated_data.get("animal_status")
        if selected_status and selected_status.status_type == "Брак":
            raise serializers.ValidationError({
                "animal_status_id": "Брак теперь отдельная отметка животного, а не статус."
            })
        if selected_status and selected_status.status_type in archive_statuses:
            raise serializers.ValidationError({
                "animal_status_id": "Нельзя создать животное сразу с архивным статусом. Используйте отдельное действие архивирования."
            })

        # tag_data содержит строку номера бирки из поля tag_number
        tag_number = tag_data if isinstance(tag_data, str) else str(tag_data)
        tag_number = self._validate_global_tag_unique(tag_number)

        tag, created = Tag.objects.get_or_create(tag_number=tag_number)
        animal_type = self.Meta.model.__name__
        tag.animal_type = animal_type
        tag.save()

        validated_data['tag'] = tag
        instance = super().create(validated_data)
        if instance.is_reject:
            self._store_rejection_reason(instance, rejection_reason)
        
        # Создаем подробный лог создания
        from .models_user_log import UserActionLog
        from django.contrib.auth.models import AnonymousUser
        import pytz
        
        # Получаем текущий запрос из контекста (если доступен)
        request = self.context.get('request')
        if request and not isinstance(request.user, AnonymousUser):
            moscow_tz = pytz.timezone('Europe/Moscow')
            
            # Переводим тип животного на русский
            animal_type_translations = {
                'Maker': 'Баран-Производитель',
                'Ram': 'Баранчик',
                'Ewe': 'Ярка',
                'Sheep': 'Овцематка'
            }
            
            english_type = instance.get_animal_type()
            russian_type = animal_type_translations.get(english_type, english_type)
            
            # Формируем детали создания
            details = []
            details.append(f"Создан {tag_number}")
            if instance.birth_date:
                details.append(f"Дата рождения: {instance.birth_date.strftime('%d.%m.%Y')}")
            if instance.place:
                details.append(f"Место: {instance.place.sheepfold}")
            if instance.animal_status:
                # Ограничиваем длину статуса
                status_name = instance.animal_status.status_type
                if len(status_name) > 15:
                    status_name = status_name[:15] + "..."
                details.append(f"Статус: {status_name}")
            if instance.rshn_tag:
                details.append(f"Бирка РСХН: {instance.rshn_tag}")
            if instance.is_reject:
                details.append(f"Причина выбраковки: {rejection_reason}")
            
            details_text = "; ".join(details)
            
            UserActionLog.objects.create(
                user=request.user,
                action_type="Создание животного",
                object_type=russian_type,
                object_id=tag_number,
                description=details_text
            )
        
        return instance

    @transaction.atomic
    def update(self, instance, validated_data):
        # Use the same tag-first lock order as retagging and type conversions.
        instance.tag = Tag.objects.select_for_update().get(pk=instance.tag_id)
        current = type(instance).objects.select_for_update().values(
            "is_reject", "is_for_sale", "is_in_treatment", "mother", "birth_date",
            "is_archived", "animal_status_id", "date_otbivka",
        ).get(pk=instance.pk)
        for field, value in current.items():
            setattr(instance, field, value)
        # CLINICAL BRIDGE: повторная проверка после блокировки записи.
        from begunici.app_types.clinical.bridge import validate_transition
        request = self.context.get("request")
        validate_transition(instance, validated_data, request.user if request else None)
        selected = validated_data.get("animal_status")
        if selected and selected.pk != instance.animal_status_id and selected.status_type not in ARCHIVE_STATUS_NAMES:
            if instance.is_archived:
                raise serializers.ValidationError({"animal_status_id": "Сначала восстановите животное из архива."})
            required = reproduction_status(instance)
            if required and selected.status_type != required:
                raise serializers.ValidationError({
                    "animal_status_id": f"При действующей группе или активном окоте нужен статус «{required}».",
                })
        rejection_reason = validated_data.pop("rejection_reason", "")
        new_rejection = validated_data.get("is_reject", instance.is_reject) and not instance.is_reject
        if new_rejection and not rejection_reason.strip():
            raise serializers.ValidationError({"rejection_reason": "Укажите причину выбраковки."})
        # Сохраняем старые значения для истории
        old_status = instance.animal_status
        old_place = instance.place
        
        # Извлекаем дату статуса если она передана
        status_date = validated_data.pop("status_date", None)
        confirm_group_place_move = bool(validated_data.pop("confirm_group_place_move", False))
        archive_act_field_names = {
            "act_number",
            "archive_act_date",
            "archive_act_live_weight",
            "archive_act_fatness",
            "archive_act_diagnosis",
            "archive_act_worker_name",
            "archive_act_weight_date",
            "archive_act_death_reason",
            "archive_act_add_weight_record",
            "archive_act_download",
            "archive_act_group_key",
            "archive_act_fatness_changed",
        }
        archive_act_fields_submitted = any(
            field_name in getattr(self, "initial_data", {})
            for field_name in archive_act_field_names
        )
        # Извлекаем номер акта (для статуса "Падеж")
        act_number = (validated_data.pop("act_number", "") or "").strip()
        archive_act_date = validated_data.pop("archive_act_date", None)
        archive_act_live_weight = validated_data.pop("archive_act_live_weight", None)
        archive_act_fatness = (validated_data.pop("archive_act_fatness", "") or "").strip()
        archive_act_fatness_index = _normalize_archive_fatness_index(archive_act_fatness)
        archive_act_fatness_changed = bool(validated_data.pop("archive_act_fatness_changed", False))
        if archive_act_fatness and archive_act_fatness_index is None:
            raise serializers.ValidationError({
                "archive_act_fatness": "Укажите упитанность по шкале от 1 до 5."
            })
        archive_act_fatness = str(archive_act_fatness_index) if archive_act_fatness_index else ""
        archive_act_diagnosis = (validated_data.pop("archive_act_diagnosis", "") or "").strip()
        archive_act_worker_name = (validated_data.pop("archive_act_worker_name", "") or "").strip()
        archive_act_weight_date = validated_data.pop("archive_act_weight_date", None)
        archive_act_death_reason = (validated_data.pop("archive_act_death_reason", "") or "").strip()
        archive_act_add_weight_record = bool(validated_data.pop("archive_act_add_weight_record", False))
        archive_act_download = bool(validated_data.pop("archive_act_download", False))
        archive_act_group_key = validated_data.pop("archive_act_group_key", None)

        selected_status = validated_data.get("animal_status")
        selected_status_name = selected_status.status_type if selected_status else ""
        archive_status_names = ARCHIVE_STATUS_NAMES
        if selected_status and selected_status != old_status and selected_status.status_type == "Брак":
            raise serializers.ValidationError({
                "animal_status_id": "Брак теперь отдельная отметка животного, а не статус."
            })
        if (
            selected_status
            and selected_status != old_status
            and selected_status.status_type in archive_status_names
            and not status_date
        ):
            raise serializers.ValidationError({
                "animal_status_id": "Архивный статус можно установить только через отдельное действие архивирования."
            })

        if selected_status and selected_status != old_status:
            from .archive_acts import get_archive_act_template_config

            if get_archive_act_template_config(selected_status_name):
                required_errors = {}
                if not archive_act_date:
                    required_errors["archive_act_date"] = "Укажите дату акта."
                if not archive_act_fatness:
                    required_errors["archive_act_fatness"] = "Укажите упитанность."
                if selected_status_name == "Падеж" and not archive_act_death_reason:
                    required_errors["archive_act_death_reason"] = "Укажите причину падежа."
                if not archive_act_diagnosis:
                    required_errors["archive_act_diagnosis"] = "Укажите диагноз / основание."
                if (archive_act_live_weight is None) != (archive_act_weight_date is None):
                    required_errors["archive_act_live_weight"] = (
                        "Для дополнительной записи о весе укажите и дату, и вес."
                    )

                if required_errors:
                    raise serializers.ValidationError(required_errors)

        archive_weight_serializer = None
        if archive_act_add_weight_record:
            if archive_act_live_weight is None:
                raise serializers.ValidationError({
                    "archive_act_live_weight": "Чтобы добавить запись о весе, укажите живой вес."
                })
            if not archive_act_weight_date:
                raise serializers.ValidationError({
                    "archive_act_weight_date": "Чтобы добавить запись о весе, укажите дату взвешивания."
                })
            archive_weight_serializer = WeightRecordSerializer(
                data={
                    "tag_write": instance.tag.tag_number,
                    "weight": archive_act_live_weight,
                    "weight_date": archive_act_weight_date,
                },
                context=self.context,
            )
            archive_weight_serializer.is_valid(raise_exception=True)

        archive_act_stored_diagnosis = archive_act_diagnosis
        if selected_status_name == "Падеж" and archive_act_death_reason:
            archive_act_stored_diagnosis = f"{archive_act_death_reason}: {archive_act_diagnosis}"

        if selected_status_name in archive_status_names and archive_act_date:
            from .act_numbering import Source, number_for
            source_key = f"group:{archive_act_group_key}" if archive_act_group_key else f"tag:{instance.tag_id}"
            act_number = number_for(Source("archive", source_key, archive_act_date))

        if selected_status and selected_status.status_type == "Падеж" and act_number:
            prefix = f"Номер акта: {act_number}"
            existing_note = validated_data.get("note")
            if existing_note is None:
                existing_note = instance.note or ""

            if existing_note:
                if not str(existing_note).startswith(prefix):
                    validated_data["note"] = f"{prefix}\n{existing_note}"
            else:
                validated_data["note"] = prefix
        
        weaning_changed = validated_data.get("date_otbivka", instance.date_otbivka) != instance.date_otbivka
        if (weaning_changed and validated_data.get("date_otbivka")
                and validated_data.get("animal_status", old_status) == old_status):
            if weaned_status := status_at_weaning(instance):
                validated_data["animal_status"] = weaned_status

        # Создаем список изменений для лога
        changes = []

        if "birth_type" in validated_data:
            # A date correction in the same request can establish a birth link.
            dates = {instance.birth_date, validated_data.get("birth_date", instance.birth_date)}
            if any(get_birth_lambing(instance.mother, day) for day in dates):
                raise serializers.ValidationError({
                    "birth_type": "Тип рождения определяется по окоту матери.",
                })
            new_total = validated_data.pop("birth_type")
            old_total = instance.tag.imported_litter_size
            if new_total != old_total:
                instance.tag.imported_litter_size = new_total
                instance.tag.save(update_fields=["imported_litter_size"])
                changes.append(f"Тип рождения: {old_total or '-'} → {new_total or '-'}")
        
        # Проверяем изменения полей
        if 'animal_status' in validated_data and validated_data['animal_status'] != old_status:
            old_status_name = old_status.status_type if old_status else 'Нет статуса'
            new_status_name = validated_data['animal_status'].status_type
            
            # Проверяем, является ли новый статус архивным
            archive_statuses = ARCHIVE_STATUS_NAMES
            if new_status_name in archive_statuses:
                # Это архивирование
                changes.append(f"{old_status_name} → {new_status_name}")
                # Добавляем дату архивирования если есть
                if status_date:
                    archive_date_str = status_date.strftime('%d.%m.%Y')
                    changes.append(f"Дата архивирования: {archive_date_str}")
            elif old_status and old_status.status_type in archive_statuses:
                # Это восстановление из архива
                changes.append(f"Восстановление из архива: {old_status_name} → {new_status_name}")
            else:
                # Обычное изменение статуса
                changes.append(f"Статус: {old_status_name} → {new_status_name}")
        
        if 'place' in validated_data and validated_data['place'] != old_place:
            old_place_name = old_place.sheepfold if old_place else 'Нет места'
            new_place_name = validated_data['place'].sheepfold
            changes.append(f"Место: {old_place_name} → {new_place_name}")

        if "breed" in validated_data and validated_data["breed"] != instance.breed:
            changes.append(f"Порода: {instance.get_breed_display()} → {AnimalBreed(validated_data['breed']).label}")

        if (
            "dorper_percentage" in validated_data
            or "is_manual_dorper" in validated_data
        ):
            old_dorper = instance.dorper_percentage
            old_is_manual = instance.is_manual_dorper
            new_dorper = validated_data.get("dorper_percentage", old_dorper)
            new_is_manual = validated_data.get("is_manual_dorper", old_is_manual)

            if old_dorper != new_dorper or old_is_manual != new_is_manual:
                changes.append(
                    f"{DORPER_LABEL}: "
                    f"{self._format_dorper_log_value(old_dorper, old_is_manual)} → "
                    f"{self._format_dorper_log_value(new_dorper, new_is_manual)}"
                )
        
        if "improving_breed_percentage" in validated_data:
            old_value = instance.improving_breed_percentage
            new_value = validated_data["improving_breed_percentage"]
            if old_value != new_value:
                old_display = self._format_improving_breed_percentage(old_value) or "Не указано"
                new_display = self._format_improving_breed_percentage(new_value) or "Не указано"
                changes.append(f"{IMPROVED_BREED_LABEL}: {old_display} → {new_display}")

        # Проверяем изменение бирки
        new_tag = validated_data.get("tag", None)
        if new_tag and isinstance(new_tag, str) and instance.tag.tag_number != new_tag:
            changes.append(f"Бирка: {instance.tag.tag_number} → {new_tag}")
        
        # Проверяем другие важные поля
        field_names = {
            'birth_date': 'Дата рождения',
            'date_otbivka': 'Дата отбивки',
            'name': 'Имя',
            'note': 'Примечание',
            'rshn_tag': 'Бирка РСХН',
            'plemstatus': 'Племенной статус',
            'working_condition': 'Рабочее состояние',
            'working_condition_date': 'Дата рабочего состояния',
            'carcass_weight': 'Вес туши (кг)',
            'is_reject': 'Особая отметка: Брак',
            'is_for_sale': 'Особая отметка: К продаже',
            'is_in_treatment': 'Особая отметка: Лечение',
            'needs_retagging': 'Необходимо перебиркование',
        }
        
        for field, display_name in field_names.items():
            if field in validated_data:
                old_value = getattr(instance, field, None)
                new_value = validated_data[field]
                if old_value != new_value:
                    if isinstance(old_value, bool) or isinstance(new_value, bool):
                        old_str = 'Да' if old_value else 'Нет'
                        new_str = 'Да' if new_value else 'Нет'
                    else:
                        old_str = str(old_value) if old_value else 'Не указано'
                        new_str = str(new_value) if new_value else 'Не указано'
                    if len(old_str) > 30:
                        old_str = old_str[:30] + '...'
                    if len(new_str) > 30:
                        new_str = new_str[:30] + '...'
                    changes.append(f"{display_name}: {old_str} → {new_str}")

        if archive_act_fields_submitted:
            initial_data = getattr(self, "initial_data", {})
            archive_act_details = []
            if "act_number" in initial_data:
                archive_act_details.append(f"Номер акта: {act_number or 'Не указано'}")
            if "archive_act_date" in initial_data:
                archive_act_details.append(
                    f"Дата акта: {self._format_log_value(archive_act_date)}"
                )
            if "archive_act_live_weight" in initial_data:
                archive_act_details.append(
                    f"Живой вес в акте: {self._format_log_value(archive_act_live_weight)} кг"
                )
            if "archive_act_weight_date" in initial_data:
                archive_act_details.append(
                    f"Дата дополнительного веса: {self._format_log_value(archive_act_weight_date)}"
                )
            if "archive_act_fatness" in initial_data:
                archive_act_details.append(
                    f"Упитанность: {_format_archive_fatness_for_log(archive_act_fatness)}"
                )
            if "archive_act_death_reason" in initial_data:
                archive_act_details.append(
                    f"Причина падежа: {archive_act_death_reason or 'Не указано'}"
                )
            if "archive_act_diagnosis" in initial_data:
                diagnosis = archive_act_stored_diagnosis or "Не указано"
                if len(diagnosis) > 60:
                    diagnosis = diagnosis[:60] + "..."
                archive_act_details.append(f"Диагноз/основание: {diagnosis}")
            if "archive_act_worker_name" in initial_data:
                archive_act_details.append(
                    f"Закрепленный работник: {archive_act_worker_name or 'Не указано'}"
                )
            if "archive_act_add_weight_record" in initial_data:
                archive_act_details.append(
                    f"Добавить/обновить запись веса: {'да' if archive_act_add_weight_record else 'нет'}"
                )
            if "archive_act_download" in initial_data:
                archive_act_details.append(
                    f"Скачать акт после архивирования: {'да' if archive_act_download else 'нет'}"
                )

            if archive_act_details:
                changes.append("Акт архивации: " + "; ".join(archive_act_details))
        
        if new_rejection:
            changes.append(f"Причина выбраковки: {rejection_reason}")

        # Проверяем изменения родителей
        if 'mother' in validated_data:
            old_mother = instance.mother
            new_mother = validated_data['mother']
            if old_mother != new_mother:
                old_mother_str = old_mother if old_mother else 'Не указана'
                new_mother_str = new_mother if new_mother else 'Не указана'
                changes.append(f"Мать: {old_mother_str} → {new_mother_str}")
        
        if 'father' in validated_data:
            old_father = instance.father
            new_father = validated_data['father']
            if old_father != new_father:
                old_father_str = old_father if old_father else 'Не указан'
                new_father_str = new_father if new_father else 'Не указан'
                changes.append(f"Отец: {old_father_str} → {new_father_str}")
        
        # Обновление бирки (поле tag приходит из source='tag' для tag_number)
        new_tag = validated_data.pop("tag", None)  # Убираем из validated_data
        if new_tag:
            # Если передана строка (номер бирки), обновляем
            if isinstance(new_tag, str) and instance.tag.tag_number != new_tag.strip():
                old_tag_number = instance.tag.tag_number
                new_tag = self._validate_global_tag_unique(new_tag, current_instance=instance)
                validated_data["note"] = append_tag_change_note(
                    validated_data.get("note", instance.note),
                    old_tag_number,
                    new_tag,
                )
                instance.tag.update_tag(new_tag)
        
        # Проверяем, изменится ли статус
        new_status = validated_data.get('animal_status')
        status_will_change = new_status and old_status != new_status
        
        # Проверяем, изменится ли место
        new_place = validated_data.get('place')
        place_will_change = new_place and old_place != new_place
        if place_will_change and not confirm_group_place_move:
            group_place_warning = build_group_place_warning(instance, new_place)
            if group_place_warning:
                raise serializers.ValidationError({
                    "place_id": group_place_warning,
                    "requires_confirmation": True,
                })
        
        # Если статус изменится и передана дата, пропускаем автоматическое создание StatusHistory
        skip_status_history = status_will_change and status_date is not None
        
        # Обновляем поля через super(), передавая параметр skip_status_history
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        
        try:
            instance.save(
                skip_status_history=skip_status_history, archive_date=status_date,
                archive_actor=request.user if request else None,
            )
        except DjangoValidationError as exc:
            raise serializers.ValidationError({"animal_status_id": exc.messages}) from exc
        if new_rejection:
            self._store_rejection_reason(instance, rejection_reason)
        
        # Если изменился статус и передана дата статуса
        if status_will_change and status_date:
            from django.utils import timezone
            
            # НЕ обновляем date_of_status в Status - это поле используется всеми животными!
            # Используем только StatusHistory для хранения даты присвоения статуса конкретному животному
            
            # StatusHistory хранит техническую хронологию действий.
            # Бизнес-дата архивирования хранится отдельно в ArchiveAct.status_date.
            from begunici.app_types.veterinary.vet_models import StatusHistory
            
            StatusHistory.objects.create(
                tag=instance.tag,
                old_status=old_status,
                new_status=instance.animal_status,
                change_date=timezone.now(),
            )

        archive_statuses = ARCHIVE_STATUS_NAMES
        if (
            instance.animal_status
            and instance.animal_status.status_type in archive_statuses
            and (status_will_change or archive_act_fields_submitted)
        ):
            ArchiveAct.objects.update_or_create(
                tag=instance.tag,
                defaults={
                    "animal_type": instance.get_animal_type(),
                    "status_name": instance.animal_status.status_type,
                    "status_date": status_date,
                    "act_group_key": archive_act_group_key,
                    "act_number": act_number,
                    "act_date": archive_act_date,
                    "live_weight": archive_act_live_weight,
                    "fatness": archive_act_fatness,
                    "diagnosis": archive_act_stored_diagnosis,
                    "worker_name": archive_act_worker_name,
                    "download_on_archive": archive_act_download,
                },
            )
            if (
                archive_act_fatness_index
                and status_date
            ):
                latest_body_condition = (
                    SheepBodyConditionRecord.objects
                    .filter(tag=instance.tag)
                    .order_by("-measurement_date", "-id")
                    .first()
                )
                should_create_body_condition = (
                    archive_act_fatness_changed
                    or latest_body_condition is None
                    or latest_body_condition.condition_index != archive_act_fatness_index
                )
                if should_create_body_condition:
                    SheepBodyConditionRecord.objects.create(
                        tag=instance.tag,
                        condition_index=archive_act_fatness_index,
                        measurement_date=status_date,
                        note="Добавлено при архивировании",
                    )
        if weaning_changed or (status_will_change and instance.is_archived):
            sync_mothers_after_child_change(instance)

        if archive_weight_serializer is not None:
            archive_weight_serializer.save()
        
        # Если изменилось место, создаем запись в PlaceMovement
        if place_will_change:
            from begunici.app_types.veterinary.vet_models import PlaceMovement
            
            # Создаем запись о перемещении (дата устанавливается автоматически в методе save)
            movement = PlaceMovement.objects.create(
                tag=instance.tag,
                old_place=old_place,
                new_place=new_place
            )
        
        # Создаем подробный лог изменений
        if changes:
            from .models_user_log import UserActionLog
            from django.contrib.auth.models import AnonymousUser
            import pytz
            
            # Получаем текущий запрос из контекста (если доступен)
            request = self.context.get('request')
            if request and not isinstance(request.user, AnonymousUser):
                moscow_tz = pytz.timezone('Europe/Moscow')
                
                # Переводим тип животного на русский
                animal_type_translations = {
                    'Maker': 'Баран-Производитель',
                    'Ram': 'Баранчик',
                    'Ewe': 'Ярка',
                    'Sheep': 'Овцематка'
                }
                
                english_type = instance.get_animal_type()
                russian_type = animal_type_translations.get(english_type, english_type)
                
                # Определяем тип действия
                action_type = "Редактирование животного"
                new_status = validated_data.get('animal_status')
                if new_status and new_status.status_type in ARCHIVE_STATUS_NAMES:
                    action_type = "Архивирование животного"
                elif old_status and old_status.status_type in ARCHIVE_STATUS_NAMES and new_status:
                    action_type = "Восстановление из архива"
                
                changes_text = "; ".join(changes)
                UserActionLog.objects.create(
                    user=request.user,
                    action_type=action_type,
                    object_type=russian_type,
                    object_id=instance.tag.tag_number,
                    description=f"Изменения: {changes_text}"
                )
        
        return instance

    def get_weight_records(self, obj):
        # Получаем записи веса через тег
        weight_records = WeightRecord.objects.filter(tag=obj.tag).order_by(
            "-weight_date", "-id"
        )
        return WeightRecordSerializer(weight_records, many=True).data

    def get_veterinary_history(self, obj):
        # Получаем записи ветобработок через тег
        vet_history = (
            Veterinary.objects.filter(tag=obj.tag)
            .select_related("veterinary_care")
            .order_by("-date_of_care")
        )
        return VeterinarySerializer(vet_history, many=True).data

    def get_archived_date(self, obj):
        """
        Возвращаем бизнес-дату архивирования из ArchiveAct.
        StatusHistory используется только как fallback для старых данных без акта.
        """
        return animal_age_reference_date(obj) if obj.is_archived else None

    def get_mother_display(self, obj):
        """Получить отображение матери с информацией о ссылке"""
        mother_display = obj.get_mother_display()
        if mother_display and mother_display.get('tag_obj'):
            # Заменяем Tag объект на сериализованные данные
            mother_display['tag_obj'] = TagSerializer(mother_display['tag_obj']).data
        return mother_display

    def get_father_display(self, obj):
        """Получить отображение отца с информацией о ссылке"""
        father_display = obj.get_father_display()
        if father_display and father_display.get('tag_obj'):
            # Заменяем Tag объект на сериализованные данные
            father_display['tag_obj'] = TagSerializer(father_display['tag_obj']).data
        return father_display

    def get_age(self, obj):
        """Возвращает возраст в новом формате 'X мес. (Y сут.)'"""
        return obj.get_age_display()

    def _get_scheduled_weighing_display(self, obj, months_after_birth):
        if not obj.birth_date:
            return "-"

        target_date = obj.birth_date + relativedelta(months=months_after_birth)
        weight_record = _get_weight_record_near_date(obj.tag, target_date, delta_days=15)
        return _format_weight_record_with_date(weight_record)

    def get_primary_weighing_display(self, obj):
        return self._get_scheduled_weighing_display(obj, 3)

    def get_secondary_weighing_display(self, obj):
        return self._get_scheduled_weighing_display(obj, 5)

    def get_final_weighing_display(self, obj):
        return self._get_scheduled_weighing_display(obj, 10)

    def get_birth_type_display(self, obj):
        return format_birth_type_for_animal(obj)

    def get_birth_weight_display(self, obj):
        weight_record = _get_weight_record_near_date(obj.tag, obj.birth_date)
        return _format_weight_kg(weight_record.weight) if weight_record else "-"



class AnimalNoteHistorySerializer(serializers.ModelSerializer):
    class Meta:
        model = AnimalNoteHistory
        fields = ["id", "tag", "old_note", "new_note", "change_date"]


class SheepBodyConditionRecordSerializer(serializers.ModelSerializer):
    condition_index = serializers.IntegerField(min_value=1, max_value=5)
    condition_label = serializers.CharField(read_only=True)

    class Meta:
        model = SheepBodyConditionRecord
        fields = [
            "id",
            "tag",
            "condition_index",
            "condition_label",
            "measurement_date",
            "note",
            "created_at",
        ]
        read_only_fields = ["id", "tag", "condition_label", "created_at"]

    def validate_measurement_date(self, value):
        if value and value > timezone.localdate():
            raise serializers.ValidationError("Дата измерения не может быть в будущем.")
        return value

    def validate_condition_index(self, value):
        if value not in SheepBodyConditionRecord.CONDITION_LABELS:
            raise serializers.ValidationError("Индекс упитанности должен быть от 1 до 5.")
        return value


class MakerSerializer(AnimalBaseSerializer):
    name = serializers.CharField(max_length=50, required=False, allow_null=True, allow_blank=True)
    plemstatus = serializers.CharField(max_length=200)
    working_condition = serializers.CharField(max_length=200)
    working_condition_date = serializers.DateField(
        required=False, allow_null=True
    )  # Добавляем поле даты
    display_name = serializers.SerializerMethodField()

    class Meta(AnimalBaseSerializer.Meta):
        model = Maker
        fields = "__all__"

    def get_children(self, obj):
        children = obj.get_children()
        return UniversalChildSerializer(children, many=True).data
    
    def get_display_name(self, obj):
        """Возвращает отображаемое имя для фронтенда"""
        return obj.get_display_name()

    def get_display_name(self, obj):
        """Возвращает отображаемое имя для фронтенда"""
        return obj.get_display_name()



class UniversalChildSerializer(serializers.Serializer):
    """Универсальный сериализатор для детей любого типа животного"""
    tag_number = serializers.SerializerMethodField()
    animal_type = serializers.SerializerMethodField()
    age = serializers.SerializerMethodField()
    link = serializers.SerializerMethodField()
    is_archived = serializers.BooleanField(read_only=True)
    archive_status = serializers.SerializerMethodField()
    archive_date = serializers.SerializerMethodField()
    first_weight = serializers.SerializerMethodField()

    class Meta:
        list_serializer_class = ArchiveAgeListSerializer

    def get_tag_number(self, obj):
        if not obj.tag:
            return "Нет бирки"
        
        # Для баранов-производителей проверяем наличие имени
        if hasattr(obj, 'name') and obj.name:
            return f"{obj.name}({obj.tag.tag_number})"
        
        return obj.tag.tag_number
    
    def get_animal_type(self, obj):
        if not obj.tag:
            return "Неизвестно"
        
        # Словарь для перевода типов животных на русский язык
        type_translations = {
            'Maker': 'Баран-Производитель',
            'Ram': 'Баранчик',
            'Ewe': 'Ярка', 
            'Sheep': 'Овцематка'
        }
        
        english_type = obj.tag.animal_type
        return type_translations.get(english_type, english_type)

    def get_archive_status(self, obj):
        return obj.animal_status.status_type if obj.animal_status else None

    def get_archive_date(self, obj):
        """Получаем бизнес-дату архивирования из ArchiveAct."""
        return animal_age_reference_date(obj) if obj.is_archived else None

    def get_first_weight(self, obj):
        """Возвращает первый (самый ранний) вес животного"""
        if not obj.tag:
            return None
        
        from begunici.app_types.veterinary.vet_models import WeightRecord
        first_weight = WeightRecord.objects.filter(tag=obj.tag).order_by('weight_date').first()
        
        if first_weight:
            return {
                'weight': float(first_weight.weight),
                'date': first_weight.weight_date
            }
        return None

    def get_link(self, obj):
        if not obj.tag:
            return "#"
        
        animal_type_to_route = {
            "Maker": "maker",
            "Sheep": "sheep",
            "Ewe": "ewe",
            "Ram": "ram",
        }
        return f"/animals/{animal_type_to_route.get(obj.tag.animal_type, 'unknown')}/{obj.tag.tag_number}/info/"

    def get_age(self, obj):
        """Возвращает возраст в новом формате 'X мес. (Y сут.)'"""
        return obj.get_age_display()


class MakerChildSerializer(UniversalChildSerializer):
    pass


class RamChildSerializer(UniversalChildSerializer):
    pass


class EweChildSerializer(UniversalChildSerializer):
    pass


class SheepChildSerializer(UniversalChildSerializer):
    pass


class RamSerializer(AnimalBaseSerializer):
    class Meta(AnimalBaseSerializer.Meta):
        model = Ram
        fields = "__all__"

    def get_children(self, obj):
        children = obj.get_children()
        return UniversalChildSerializer(children, many=True).data


class EweSerializer(AnimalBaseSerializer):
    active_lambings = serializers.SerializerMethodField()
    last_weight_display = serializers.SerializerMethodField()
    weaning_display = serializers.SerializerMethodField()
    insemination = serializers.SerializerMethodField()
    
    class Meta(AnimalBaseSerializer.Meta):
        model = Ewe
        fields = "__all__"

    def get_children(self, obj):
        children = obj.get_children()
        return UniversalChildSerializer(children, many=True).data
    
    def get_active_lambings(self, obj):
        """Получаем активные окоты для ярки"""
        try:
            lambings = Lambing.objects.filter(ewe=obj, is_active=True)
            return LambingSerializer(lambings, many=True).data
        except Exception as e:
            # В случае ошибки возвращаем пустой список
            return []

    def get_last_weight_display(self, obj):
        weight_record = WeightRecord.objects.filter(tag=obj.tag).order_by("-weight_date", "-id").first()
        return _format_weight_record_with_date(weight_record)

    def get_weaning_display(self, obj):
        weight_record = _get_weight_record_near_date(obj.tag, obj.date_otbivka)
        return _format_weight_record_with_date(weight_record)

    def get_insemination(self, obj):
        return build_ewe_insemination_data(obj)


class SheepSerializer(AnimalBaseSerializer):
    lambing_history = serializers.SerializerMethodField()
    active_lambings = serializers.SerializerMethodField()
    last_weight_display = serializers.SerializerMethodField()
    last_insemination = serializers.SerializerMethodField()
    last_lambing_summary = serializers.SerializerMethodField()

    class Meta(AnimalBaseSerializer.Meta):
        model = Sheep
        fields = "__all__"

    def get_lambing_history(self, obj):
        # Получаем все окоты для овцематки
        lambings = Lambing.objects.filter(sheep=obj).order_by('-start_date')
        return LambingSerializer(lambings, many=True).data
    
    def get_active_lambings(self, obj):
        """Получаем активные окоты для овцематки"""
        try:
            lambings = Lambing.objects.filter(sheep=obj, is_active=True)
            return LambingSerializer(lambings, many=True).data
        except Exception as e:
            # В случае ошибки возвращаем пустой список
            return []

    def get_children(self, obj):
        # Используем метод get_children из модели Sheep
        children = obj.get_children()
        return UniversalChildSerializer(children, many=True).data

    def get_last_weight_display(self, obj):
        weight_record = WeightRecord.objects.filter(tag=obj.tag).order_by("-weight_date", "-id").first()
        return _format_weight_record_with_date(weight_record)

    def get_last_insemination(self, obj):
        return build_sheep_last_insemination_data(obj)

    def get_last_lambing_summary(self, obj):
        return build_sheep_last_lambing_summary(obj)


class LambingTrackingListSerializer(serializers.ListSerializer):
    def to_representation(self, data):
        if hasattr(data, "all"):
            data = data.all()
        if isinstance(data, models.QuerySet):
            if self.child.Meta.model == LambingGroup:
                data = data.select_related("tracked_veterinary_care").prefetch_related("sheep__tag", "ewes__tag")
            else:
                data = data.select_related("tracked_veterinary_care", "source_group", "sheep__tag", "ewe__tag")
        objects = list(data)
        self.child._tracking_data = build_lambing_tracking_data(objects)
        return super().to_representation(objects)


class LambingTrackingSerializer(serializers.ModelSerializer):
    tracked_veterinary = serializers.SerializerMethodField()

    def tracking_for(self, obj):
        if not hasattr(self, "_tracking_data"):
            self._tracking_data = {}
        if id(obj) not in self._tracking_data:
            self._tracking_data.update(build_lambing_tracking_data([obj]))
        return self._tracking_data[id(obj)]

    def get_tracked_veterinary(self, obj):
        return {key: value for key, value in self.tracking_for(obj).items() if key != "mother_results"}


class LambingSerializer(LambingTrackingSerializer):
    # Поля для чтения (отображения)
    mother_tag = serializers.SerializerMethodField()
    father_tag = serializers.SerializerMethodField()
    father_display_name = serializers.SerializerMethodField()  # Новое поле
    mother_type = serializers.SerializerMethodField()
    father_type = serializers.SerializerMethodField()
    mother_found = serializers.SerializerMethodField()  # Новое поле
    completion_type_display = serializers.SerializerMethodField()
    
    # Поля для записи
    mother_tag_number = serializers.CharField(write_only=True, required=False)
    father_tag_number = serializers.CharField(write_only=True, required=True)
    tracked_veterinary_care_id = SelectableVeterinaryCareField(
        source="tracked_veterinary_care",
        required=False, allow_null=True,
    )
    
    class Meta:
        model = Lambing
        list_serializer_class = LambingTrackingListSerializer
        fields = [
            'id', 'start_date', 'planned_lambing_date', 'actual_lambing_date',
            'number_of_lambs', 'dead_lambs_count', 'note', 'completion_type',
            'completion_type_display', 'mother_category_at_start', 'is_active', 'created_at',
            'mother_tag', 'father_tag', 'father_display_name', 'mother_type', 'father_type', 'mother_found',
            'mother_tag_number', 'father_tag_number',
            'mother_tag_text', 'mother_type_text', 'source_group', 'father_placement_date',
            'tracked_veterinary_care_id', 'tracked_veterinary_from_date', 'tracked_veterinary',
        ]
        read_only_fields = [
            'id',
            'planned_lambing_date',
            'created_at',
            'source_group',
            'father_placement_date',
            'mother_category_at_start',
            'tracked_veterinary_from_date',
        ]
    
    def get_mother_tag(self, obj):
        try:
            return obj.get_mother_tag()
        except Exception:
            return None
    
    def get_father_tag(self, obj):
        try:
            father = obj.get_father()
            if father and father.tag:
                # Возвращаем только номер бирки для URL
                return father.tag.tag_number
            return None
        except Exception:
            return None
    
    def get_father_display_name(self, obj):
        try:
            father = obj.get_father()
            if father and father.tag:
                # Если отец - баран-производитель с именем, возвращаем Имя(Бирка)
                if hasattr(father, 'name') and father.name:
                    return f"{father.name}({father.tag.tag_number})"
                return father.tag.tag_number
            return None
        except Exception:
            return None
    
    def get_mother_type(self, obj):
        try:
            return obj.get_mother_type()
        except Exception:
            return None
    
    def get_father_type(self, obj):
        try:
            return obj.get_father_type()
        except Exception:
            return None
    
    def get_mother_found(self, obj):
        """Возвращает True если мать найдена в БД, False если только текстовые данные"""
        return bool(obj.sheep or obj.ewe)

    def get_completion_type_display(self, obj):
        try:
            return obj.get_completion_type_display()
        except Exception:
            return None
    
    def validate(self, data):
        mother_tag_number = data.get('mother_tag_number')
        father_tag_number = data.get('father_tag_number')
        
        # Проверяем существование матери
        mother = None
        try:
            sheep = Sheep.objects.get(tag__tag_number=mother_tag_number)
            mother = sheep
            data['sheep'] = sheep
            data['ewe'] = None
        except Sheep.DoesNotExist:
            try:
                ewe = Ewe.objects.get(tag__tag_number=mother_tag_number)
                mother = ewe
                data['ewe'] = ewe
                data['sheep'] = None
            except Ewe.DoesNotExist:
                raise serializers.ValidationError(
                    f"Мать с биркой {mother_tag_number} не найдена среди овцематок и ярок"
                )

        is_active = data.get("is_active", self.instance.is_active if self.instance else True)
        if is_active and (mother.is_archived or (
            mother.animal_status and mother.animal_status.status_type in ARCHIVE_STATUS_NAMES
        )):
            raise serializers.ValidationError({
                "mother_tag_number": "Нельзя создать или сохранить активный окот у архивированной матери.",
            })
        
        # Проверяем существование отца
        father = None
        try:
            maker = Maker.objects.get(tag__tag_number=father_tag_number)
            father = maker
            data['maker'] = maker
            data['ram'] = None
        except Maker.DoesNotExist:
            try:
                ram = Ram.objects.get(tag__tag_number=father_tag_number)
                father = ram
                data['ram'] = ram
                data['maker'] = None
            except Ram.DoesNotExist:
                raise serializers.ValidationError(
                    f"Отец с биркой {father_tag_number} не найден среди баранов-производителей и баранчиков"
                )
        
        # Проверяем, что у матери нет активного окота
        # Временно отключено для отладки
        # if mother:
        #     # Проверяем активные окоты в зависимости от типа матери
        #     if data.get('sheep'):  # Если мать - овцематка
        #         existing_active = Lambing.objects.filter(sheep=data['sheep'], is_active=True)
        #     elif data.get('ewe'):  # Если мать - ярка
        #         existing_active = Lambing.objects.filter(ewe=data['ewe'], is_active=True)
        #     else:
        #         existing_active = Lambing.objects.none()
                
        #     if self.instance:
        #         existing_active = existing_active.exclude(pk=self.instance.pk)
            
        #     if existing_active.exists():
        #         raise serializers.ValidationError(
        #             f"У животного с биркой {mother_tag_number} уже есть активный окот"
        #         )
        
        # Удаляем временные поля
        data.pop('mother_tag_number', None)
        data.pop('father_tag_number', None)
        
        return data

    def create(self, validated_data):
        try:
            return super().create(validated_data)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc

    def update(self, instance, validated_data):
        try:
            return super().update(instance, validated_data)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
    
class LambingGroupSerializer(LambingTrackingSerializer):
    placement_date = serializers.SerializerMethodField()
    father_placement_date = serializers.SerializerMethodField()
    is_draft = serializers.BooleanField(read_only=True)
    father_history = serializers.SerializerMethodField()
    father_tag = serializers.SerializerMethodField()
    father_archived = serializers.SerializerMethodField()
    father_display_name = serializers.SerializerMethodField()
    father_type = serializers.SerializerMethodField()
    mothers = serializers.SerializerMethodField()
    mother_tags = serializers.SerializerMethodField()
    tracked_veterinary_care_id = serializers.IntegerField(read_only=True)

    class Meta:
        model = LambingGroup
        list_serializer_class = LambingTrackingListSerializer
        fields = [
            "id",
            "placement_date",
            "father_placement_date", "is_draft", "place", "father_history",
            "removal_date",
            "note",
            "is_active",
            "created_at",
            "father_tag",
            "father_archived",
            "father_display_name",
            "father_type",
            "mothers",
            "mother_tags",
            "tracked_veterinary_care_id",
            "tracked_veterinary",
        ]
        read_only_fields = fields

    def get_father_placement_date(self, obj):
        value = obj.get_father_placement_date()
        return value.isoformat() if value else None

    def get_placement_date(self, obj):
        return self.get_father_placement_date(obj)

    def get_father_history(self, obj):
        return [{"tag_number": item.tag_number, "display_name": item.display_name,
                 "father_type": item.father_type, "placement_date": item.placement_date.isoformat(),
                 "removal_date": item.removal_date.isoformat() if item.removal_date else None,
                 "destination": str(item.destination) if item.destination_id else None}
                for item in obj.father_history.all()]

    def get_father_tag(self, obj):
        return obj.get_father_tag()

    def get_father_archived(self, obj):
        father = obj.get_father()
        return bool(father and father.is_archived)

    def get_father_display_name(self, obj):
        father = obj.get_father()
        if not father or not father.tag:
            return None
        if hasattr(father, "get_display_name"):
            return father.get_display_name()
        return father.tag.tag_number

    def get_father_type(self, obj):
        return obj.get_father_type()

    def get_mothers(self, obj):
        mothers = []
        for mother in obj.get_mothers():
            if not mother.tag:
                continue

            animal_type = mother.get_animal_type()
            url_map = {
                "Ewe": "animals:ewe-detail",
                "Sheep": "animals:sheep-detail",
            }
            url_name = url_map.get(animal_type)
            mothers.append(
                {
                    "tag_number": mother.tag.tag_number,
                    "animal_type": "Ярка" if animal_type == "Ewe" else "Овцематка",
                    "type_code": "ewe" if animal_type == "Ewe" else "sheep",
                    "tracked_veterinary_done": (
                        self.tracking_for(obj)["mother_results"].get(mother.tag_id, False)
                        if obj.tracked_veterinary_care_id else None
                    ),
                    "url": reverse(url_name, kwargs={"tag_number": mother.tag.tag_number})
                    if url_name
                    else None,
                }
            )
        return mothers

    def get_mother_tags(self, obj):
        return [mother["tag_number"] for mother in self.get_mothers(obj)]


class ArchiveAnimalSerializer(serializers.Serializer):
    """
    Polymorphic serializer for archive animal lists.
    """

    class Meta:
        list_serializer_class = ArchiveAgeListSerializer

    tag_number = serializers.CharField()
    animal_type = serializers.CharField()
    status = serializers.CharField(source="animal_status__status_type", allow_null=True)
    place = serializers.CharField(source="place__sheepfold", allow_null=True)
    birth_date = serializers.DateField()
    age = serializers.SerializerMethodField()

    @staticmethod
    def _format_weight(value):
        if value is None:
            return None
        try:
            decimal_value = Decimal(value)
        except Exception:
            return None
        return f"{decimal_value:.2f}".rstrip("0").rstrip(".")

    @staticmethod
    def _get_last_live_weight(tag_obj):
        if not tag_obj:
            return None

        last_weight = (
            WeightRecord.objects.filter(tag=tag_obj)
            .order_by("-weight_date", "-id")
            .first()
        )
        if not last_weight:
            return None

        return ArchiveAnimalSerializer._format_weight(last_weight.weight)

    @staticmethod
    def _build_mother_url(mother_tag):
        if not mother_tag:
            return None

        if Ewe.objects.filter(tag__tag_number=mother_tag).exists():
            return reverse("animals:ewe-detail", kwargs={"tag_number": mother_tag})
        if Sheep.objects.filter(tag__tag_number=mother_tag).exists():
            return reverse("animals:sheep-detail", kwargs={"tag_number": mother_tag})
        return None

    @staticmethod
    def _can_download_archive_act(status_type):
        from .archive_acts import get_archive_act_template_config

        return bool(get_archive_act_template_config(status_type))

    @staticmethod
    def _get_archive_date_from_act(tag_obj, status_type=None):
        if not tag_obj:
            return None
        return archive_age_dates([tag_obj.pk]).get(tag_obj.pk)

    @staticmethod
    def _format_age_at_date(birth_date, reference_date):
        if not birth_date:
            return None
        birth_date = as_local_date(birth_date)
        reference_date = as_local_date(reference_date)
        if not birth_date or not reference_date:
            return None
        if reference_date < birth_date:
            return "0 мес."
        return format_age(birth_date, reference_date)

    def to_representation(self, instance):
        from begunici.app_types.animals.models import Tag

        if isinstance(instance, dict):
            if instance.get("group_animals") is not None:
                return {
                    "act_number": instance.get("act_number") or "",
                    "tag_number": instance.get("tag_number") or "Нет данных",
                    "animal_type": instance.get("animal_type") or "Unknown",
                    "display_name": instance.get("display_name") or "Нет данных",
                    "group_animals": instance.get("group_animals") or [],
                    "status": instance.get("status") or "Нет данных",
                    "status_color": instance.get("status_color", "#FFFFFF"),
                    "archived_date": instance.get("archived_date"),
                    "can_download_act": bool(instance.get("can_download_act")),
                }

            tag_number = instance.get("tag__tag_number") or instance.get("tag_number")
            animal_type = instance.get("tag__animal_type") or instance.get("animal_type")
            status_type = instance.get("animal_status__status_type") or "Нет данных"

            archived_date = None
            tag_obj = None
            if tag_number:
                try:
                    tag_obj = Tag.objects.get(tag_number=tag_number)
                except Tag.DoesNotExist:
                    tag_obj = None

            if status_type and tag_obj:
                archived_date = self._get_archive_date_from_act(tag_obj, status_type)

            birth_date_value = instance.get("birth_date")
            age_display = self._format_age_at_date(birth_date_value, archived_date)

            mother_tag = (instance.get("mother") or "").strip() or None
            return {
                "tag_number": tag_number or "Нет данных",
                "animal_type": animal_type or "Unknown",
                "display_name": tag_number or "Нет данных",
                "status": status_type,
                "status_color": instance.get("animal_status__color", "#FFFFFF"),
                "archived_date": archived_date,
                "place": instance.get("place__sheepfold") or "Нет данных",
                "birth_date": birth_date_value,
                "age": age_display,
                "is_archived": bool(instance.get("is_archived", False)),
                "last_live_weight": self._get_last_live_weight(tag_obj),
                "carcass_weight": self._format_weight(instance.get("carcass_weight")),
                "mother_tag": mother_tag,
                "mother_url": self._build_mother_url(mother_tag),
                "can_download_act": self._can_download_archive_act(status_type),
            }

        tag_number = instance.tag.tag_number if instance.tag else "Нет данных"
        animal_type = instance.tag.animal_type if instance.tag else "Unknown"

        archived_date = animal_age_reference_date(instance) if instance.is_archived else None

        mother_tag = (instance.mother or "").strip() or None
        age_display = self._format_age_at_date(instance.birth_date, archived_date)

        return {
            "tag_number": tag_number,
            "animal_type": animal_type,
            "display_name": instance.get_display_name() if hasattr(instance, "get_display_name") else tag_number,
            "status": instance.animal_status.status_type if instance.animal_status else "Нет данных",
            "status_color": instance.animal_status.color if instance.animal_status else "#FFFFFF",
            "archived_date": archived_date,
            "place": instance.place.sheepfold if instance.place else "Нет данных",
            "birth_date": instance.birth_date,
            "age": age_display,
            "is_archived": instance.is_archived,
            "last_live_weight": self._get_last_live_weight(instance.tag),
            "carcass_weight": self._format_weight(instance.carcass_weight),
            "mother_tag": mother_tag,
            "mother_url": self._build_mother_url(mother_tag),
            "can_download_act": self._can_download_archive_act(
                instance.animal_status.status_type if instance.animal_status else ""
            ),
        }

    def get_age(self, obj):
        if isinstance(obj, dict):
            return None
        return obj.get_age_display()


class CalendarNoteSerializer(serializers.ModelSerializer):
    """
    Сериализатор для заметок календаря
    """
    formatted_text = serializers.SerializerMethodField()
    segments = serializers.SerializerMethodField()

    def get_segments(self, obj):
        from .note_format import parts
        return parts(obj)

    def validate_text(self, value):
        from .note_format import LIMIT
        if len(value) > LIMIT:
            raise serializers.ValidationError(f"Допустимо не более {LIMIT} символов.")
        return value

    
    class Meta:
        model = CalendarNote
        fields = ['id', 'date', 'text', 'formatted_text', 'segments', 'created_at', 'updated_at']
        read_only_fields = ['created_at', 'updated_at']
    
    def get_formatted_text(self, obj):
        """
        Возвращает текст с преобразованными ссылками на животных
        """
        return obj.get_formatted_text()

    @transaction.atomic
    @transaction.atomic
    def create(self, validated_data):
        # Создаем заметку
        note = CalendarNote.objects.create(**validated_data)
        
        # Создаем подробный лог создания
        from .models_user_log import UserActionLog
        from django.contrib.auth.models import AnonymousUser
        import pytz
        
        # Получаем текущий запрос из контекста (если доступен)
        request = self.context.get('request')
        if request and not isinstance(request.user, AnonymousUser):
            moscow_tz = pytz.timezone('Europe/Moscow')
            
            # Преобразуем дату в московское время
            date_moscow = note.date
            date_str = date_moscow.strftime('%d.%m.%Y')
            
            # Не включаем текст заметки в лог (может быть длинным)
            UserActionLog.objects.create(
                user=request.user,
                action_type="Создание заметки календаря",
                object_type="Заметка календаря",
                object_id=date_str,  # Используем дату как ID
                description=f"Создана заметка на {date_str}"
            )
        
        return note

    @transaction.atomic
    @transaction.atomic
    def update(self, instance, validated_data):
        # Создаем список изменений для лога
        changes = []
        
        # Проверяем изменения полей
        old_date = instance.date
        new_date = validated_data.get("date", instance.date)
        if old_date != new_date:
            old_date_str = old_date.strftime('%d.%m.%Y')
            new_date_str = new_date.strftime('%d.%m.%Y')
            changes.append(f"Дата: {old_date_str} → {new_date_str}")
        
        old_text = instance.text
        new_text = validated_data.get("text", instance.text)
        if old_text != new_text:
            changes.append("Текст заметки изменен")  # Не показываем сам текст
        
        # Обновляем поля
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()
        
        # Создаем подробный лог изменений
        if changes:
            from .models_user_log import UserActionLog
            from django.contrib.auth.models import AnonymousUser
            import pytz
            
            # Получаем текущий запрос из контекста (если доступен)
            request = self.context.get('request')
            if request and not isinstance(request.user, AnonymousUser):
                moscow_tz = pytz.timezone('Europe/Moscow')
                
                changes_text = "; ".join(changes)
                date_str = instance.date.strftime('%d.%m.%Y')
                
                UserActionLog.objects.create(
                    user=request.user,
                    action_type="Редактирование заметки календаря",
                    object_type="Заметка календаря",
                    object_id=date_str,  # Используем дату как ID
                    description=f"Изменения заметки на {date_str}: {changes_text}"
                )
        
        return instance
