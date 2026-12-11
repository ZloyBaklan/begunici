from rest_framework import viewsets, status
from rest_framework.response import Response
from rest_framework.decorators import action, api_view, permission_classes
from rest_framework.permissions import AllowAny
from rest_framework.exceptions import PermissionDenied, ValidationError as DRFValidationError
from django.shortcuts import render, redirect
from django.views.generic import TemplateView
from django.http import Http404, HttpResponse, JsonResponse
from django.urls import reverse
from django.db import transaction
from django.db.models import F, Max, Min, Q
from django.db.models.functions import Coalesce
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.paginator import Paginator
from django.utils.html import escape
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from collections import defaultdict
from functools import wraps
from dateutil.relativedelta import relativedelta
from datetime import datetime
from rest_framework import filters
from django_filters.rest_framework import DjangoFilterBackend

from .models import (
    ARCHIVE_STATUS_NAMES,
    DORPER_EXPORT_LABEL,
    STATUS_FATTENING,
    STATUS_IN_GROUP,
    STATUS_INSEMINATED,
    STATUS_LAMBED,
    STATUS_NOT_INSEMINATED,
    STATUS_REPAIR,
    STATUS_UNDEFINED,
    Maker,
    Ram,
    Ewe,
    Sheep,
    Lambing,
    LambingGroup,
    LambingGroupFatherHistory,
    AnimalBase,
    AnimalNoteHistory,
    SheepBodyConditionRecord,
    TemporaryTag,
    DashboardPlanParameter,
    DashboardCullingSnapshot,
    record_dashboard_culling_snapshot,
    ArchiveAct,
    CalendarNote,
    ShiftTransferNote,
    append_tag_change_note,
    build_unsuccessful_insemination_modal_warning,
    format_birth_type_for_animal,
    get_next_unsuccessful_insemination_count,
    get_previous_unsuccessful_insemination_count,
    get_default_lambing_tracking_care,
    build_lambing_tracking_data,
    format_lambing_tracking_result,
    RAM_GROUP_DAYS,
    get_lambing_placement_date,
    iter_insemination_events,
    planned_lambing_date_from_placement,
)
from .serializers import (
    MakerSerializer,
    MakerChildSerializer,
    RamSerializer,
    RamChildSerializer,
    EweSerializer,
    EweChildSerializer,
    SheepSerializer,
    SheepChildSerializer,
    LambingSerializer,
    LambingGroupSerializer,
    ArchiveAnimalSerializer,
    UniversalChildSerializer,
    AnimalNoteHistorySerializer,
    SheepBodyConditionRecordSerializer,
    CalendarNoteSerializer,
    build_sheep_last_insemination_data,
    build_sheep_last_lambing_summary,
)
from .status_logic import (
    build_group_place_warning,
    get_animal_status_validation_error,
    get_allowed_active_status_names_for_animal_type,
    get_default_child_status,
    get_group_statuses,
    get_group_place,
    get_required_status,
    get_status_by_name,
    set_animal_status,
    set_mothers_not_inseminated_after_child_update,
    close_active_lambings_on_archive,
)
from .backup_utils import backup_manager
from .animal_certificates import find_animal_certificate
from .archive_acts import (
    archive_act_response,
    build_archive_act_preview_item,
    find_animal as find_archive_act_animal,
    get_archive_act_template_config,
)
from .transfer_acts import get_transfer_acts_page, manual_transfer_act_response, transfer_act_response
from .monthly_breeding_acts import monthly_breeding_act_response
from .age_utils import (
    age_months_for_export, filter_queryset_by_age, format_age, get_age_delta,
    animal_age_reference_date, preload_archive_age_dates,
)
from .utils_permissions import (
    ANIMAL_ARCHIVE_DENIED_MESSAGE, can_archive_animals, can_edit_dashboard_plans,
)
from .weight_acts import get_weight_acts_page, weight_act_response
from .progeny_acts import get_progeny_acts_page, progeny_act_response
from .rejection_acts import get_rejection_acts_page, rejection_act_response
from .livestock_movement_acts import (
    get_archive_events_for_period,
    get_latest_archive_events,
    livestock_movement_act_response,
)
from rest_framework.viewsets import GenericViewSet
from rest_framework.mixins import ListModelMixin
from rest_framework.filters import SearchFilter, OrderingFilter
from rest_framework.pagination import PageNumberPagination
from django.http import JsonResponse
from django.db.models import Count, Q, F, OuterRef, Subquery
from datetime import datetime, timedelta, date
from django.utils import timezone
from pathlib import Path

TRUTHY_FILTER_VALUES = {"1", "true", "yes", "on"}
EWE_RAM_CONVERSION_ALLOWED_USERS = {"admin", "main"}


def _atomic_animal_action(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        with transaction.atomic():
            response = view(*args, **kwargs)
            # Validation errors returned as responses must also undo partial writes.
            if response.status_code >= 400:
                transaction.set_rollback(True)
            return response

    return wrapped


def _is_truthy_filter_value(value):
    return str(value or "").strip().lower() in TRUTHY_FILTER_VALUES


def _unique_log_values(values):
    result = []
    seen = set()
    for value in values:
        text = str(value or "").strip()
        if not text:
            continue
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(text)
    return result


def _short_log_values(values, limit=8):
    values = _unique_log_values(values)
    if len(values) <= limit:
        return ", ".join(values)
    return f"{', '.join(values[:limit])}, ... (+{len(values) - limit})"


def _remove_animal_from_archive_act(animal):
    """Удаляет восстановленное животное из акта архивирования."""
    if not getattr(animal, "tag", None):
        return

    archive_act = animal.tag.archive_acts.order_by("-updated_at", "-id").first()
    if not archive_act:
        return

    group_key = archive_act.act_group_key
    archive_act.delete()

    if group_key:
        remaining_acts = ArchiveAct.objects.filter(act_group_key=group_key).order_by("id")
        if remaining_acts.count() == 1:
            remaining_acts.update(act_group_key=None)


def _filter_queryset_with_rshn_tag(queryset):
    return queryset.exclude(rshn_tag__isnull=True).exclude(rshn_tag__exact="")


def _filter_queryset_by_latest_weight(queryset, weight_min_raw=None, weight_max_raw=None):
    weight_min = _parse_decimal_filter(weight_min_raw)
    weight_max = _parse_decimal_filter(weight_max_raw)
    if weight_min is None and weight_max is None:
        return queryset

    latest_weight_subquery = (
        WeightRecord.objects.filter(tag_id=OuterRef("tag_id"))
        .order_by("-weight_date", "-id")
        .values("weight")[:1]
    )
    queryset = queryset.annotate(_latest_weight=Subquery(latest_weight_subquery))

    if weight_min is not None:
        queryset = queryset.filter(_latest_weight__gte=weight_min)
    if weight_max is not None:
        queryset = queryset.filter(_latest_weight__lte=weight_max)

    return queryset


def _can_convert_ewe_ram(user):
    return bool(
        user
        and getattr(user, "is_authenticated", False)
        and getattr(user, "username", "") in EWE_RAM_CONVERSION_ALLOWED_USERS
    )


def _require_ewe_ram_conversion_access(request):
    if not _can_convert_ewe_ram(getattr(request, "user", None)):
        return Response(
            {"error": "Преобразование ярка ↔ баранчик доступно только пользователям admin и main."},
            status=status.HTTP_403_FORBIDDEN,
        )
    return None


def _get_conversion_status_options(target_animal_type):
    allowed_status_names = get_allowed_active_status_names_for_animal_type(target_animal_type) or set()
    statuses = Status.objects.filter(status_type__in=allowed_status_names).order_by("status_type")
    return [
        {
            "id": status_obj.id,
            "status_type": status_obj.status_type,
            "color": status_obj.color,
        }
        for status_obj in statuses
    ]


def _get_default_conversion_status_id(target_animal_type, options):
    preferred_status = STATUS_FATTENING if target_animal_type == "Ram" else STATUS_UNDEFINED
    for option in options:
        if option["status_type"] == preferred_status:
            return option["id"]
    return options[0]["id"] if options else None


def _get_conversion_status_or_response(status_id, target_animal_type):
    if not status_id:
        return None, Response(
            {"error": "Выберите статус, который будет установлен после преобразования."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        status_obj = Status.objects.get(id=status_id)
    except (Status.DoesNotExist, ValueError, TypeError):
        return None, Response(
            {"error": "Выбранный статус не найден."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    status_error = get_animal_status_validation_error(status_obj, target_animal_type)
    if status_error:
        return None, Response({"error": status_error}, status=status.HTTP_400_BAD_REQUEST)

    return status_obj, None


def _ewe_to_ram_conflicts(ewe):
    lambings_count = Lambing.objects.filter(ewe=ewe).count()
    groups_count = LambingGroup.objects.filter(ewes=ewe).distinct().count()
    return {
        "lambings_count": lambings_count,
        "groups_count": groups_count,
        "has_conflicts": lambings_count > 0 or groups_count > 0,
    }


def _ram_to_ewe_conflicts(ram):
    lambings_count = Lambing.objects.filter(ram=ram).count()
    groups_count = LambingGroup.objects.filter(ram=ram).count()
    return {
        "lambings_count": lambings_count,
        "groups_count": groups_count,
        "has_conflicts": lambings_count > 0 or groups_count > 0,
    }


def _format_conversion_conflict_warning(conflicts):
    if not conflicts.get("has_conflicts"):
        return ""
    return "Животное участвует в окоте, запись об окоте будет УДАЛЕНА"


def _delete_ewe_to_ram_conflicts(ewe):
    lambings_qs = Lambing.objects.filter(ewe=ewe)
    lambings_count = lambings_qs.count()
    lambings_qs.delete()

    groups = list(LambingGroup.objects.filter(ewes=ewe).distinct())
    removed_group_memberships = len(groups)
    deleted_empty_groups = 0
    for group in groups:
        group.ewes.remove(ewe)
        if group.sheep.count() == 0 and group.ewes.count() == 0:
            group.delete()
            deleted_empty_groups += 1

    return {
        "deleted_lambings_count": lambings_count,
        "removed_group_memberships_count": removed_group_memberships,
        "deleted_empty_groups_count": deleted_empty_groups,
    }


def _delete_ram_to_ewe_conflicts(ram):
    lambings_qs = Lambing.objects.filter(ram=ram)
    lambings_count = lambings_qs.count()
    lambings_qs.delete()

    groups_qs = LambingGroup.objects.filter(ram=ram)
    groups_count = groups_qs.count()
    groups_qs.delete()

    return {
        "deleted_lambings_count": lambings_count,
        "deleted_groups_count": groups_count,
    }


def _build_base_animal_kwargs(source_animal, status_obj):
    return {
        "tag": source_animal.tag,
        "animal_status": status_obj,
        "birth_date": source_animal.birth_date,
        "note": source_animal.note,
        "rshn_tag": source_animal.rshn_tag,
        "date_otbivka": source_animal.date_otbivka,
        "breed": source_animal.breed,
        "dorper_percentage": source_animal.dorper_percentage,
        "improving_breed_percentage": source_animal.improving_breed_percentage,
        "is_manual_dorper": source_animal.is_manual_dorper,
        "dorper_uses_default": source_animal.dorper_uses_default,
        "is_reject": source_animal.is_reject,
        "is_for_sale": source_animal.is_for_sale,
        "is_in_treatment": source_animal.is_in_treatment,
        "needs_retagging": source_animal.needs_retagging,
        "is_archived": source_animal.is_archived,
        "carcass_weight": source_animal.carcass_weight,
        "mother": source_animal.mother,
        "father": source_animal.father,
        "place": source_animal.place,
    }


def _convert_between_ewe_and_ram(source_animal, target_model, target_animal_type, status_obj, delete_conflicts_func):
    with transaction.atomic():
        if target_model.objects.filter(tag=source_animal.tag).exists():
            raise DRFValidationError(
                {"error": f"Животное с этой биркой уже существует в целевом типе {target_model._meta.verbose_name}."}
            )

        old_status = source_animal.animal_status
        deleted_info = delete_conflicts_func(source_animal)

        target_animal = target_model.objects.create(
            **_build_base_animal_kwargs(source_animal, status_obj)
        )
        target_animal.weight_records.set(source_animal.weight_records.all())
        target_animal.veterinary_history.set(source_animal.veterinary_history.all())

        tag = source_animal.tag
        tag.animal_type = target_animal_type
        tag.save(update_fields=["animal_type"])

        if old_status != status_obj:
            StatusHistory.objects.create(tag=tag, old_status=old_status, new_status=status_obj)

        source_animal.delete()

    return target_animal, deleted_info


def _conversion_preview_response(source_animal, source_type, target_type):
    if source_type == "ewe" and target_type == "ram":
        conflicts = _ewe_to_ram_conflicts(source_animal)
        target_animal_type = "Ram"
        target_label = "баранчика"
        action_url_part = "to_ram"
    else:
        conflicts = _ram_to_ewe_conflicts(source_animal)
        target_animal_type = "Ewe"
        target_label = "ярку"
        action_url_part = "to_ewe"

    status_options = _get_conversion_status_options(target_animal_type)
    return Response(
        {
            "target_type": target_type,
            "target_label": target_label,
            "action_url_part": action_url_part,
            "status_options": status_options,
            "default_status_id": _get_default_conversion_status_id(target_animal_type, status_options),
            "conflicts": conflicts,
            "warning": _format_conversion_conflict_warning(conflicts),
        },
        status=status.HTTP_200_OK,
    )


def _log_ewe_ram_conversion(request, tag_number, source_label, target_label, status_obj, deleted_info):
    if not getattr(request, "user", None) or not request.user.is_authenticated:
        return

    from .models_user_log import UserActionLog

    deleted_parts = []
    if deleted_info.get("deleted_lambings_count"):
        deleted_parts.append(f"удалено окотов: {deleted_info['deleted_lambings_count']}")
    if deleted_info.get("deleted_groups_count"):
        deleted_parts.append(f"удалено групп: {deleted_info['deleted_groups_count']}")
    if deleted_info.get("removed_group_memberships_count"):
        deleted_parts.append(f"убрано участий в группах: {deleted_info['removed_group_memberships_count']}")
    if deleted_info.get("deleted_empty_groups_count"):
        deleted_parts.append(f"удалено пустых групп: {deleted_info['deleted_empty_groups_count']}")

    details = f"Преобразование {source_label} в {target_label}; новый статус: {status_obj.status_type}"
    if deleted_parts:
        details += "; " + "; ".join(deleted_parts)

    UserActionLog.objects.create(
        user=request.user,
        action_type=f"Преобразование {source_label} в {target_label}",
        object_type="Животное",
        object_id=tag_number,
        description=details,
    )


def _log_conversion(request, tag_number, source_label, target_label, description):
    if not getattr(request, "user", None) or not request.user.is_authenticated:
        return

    from .models_user_log import UserActionLog

    UserActionLog.objects.create(
        user=request.user,
        action_type=f"Преобразование {source_label} в {target_label}",
        object_type="Животное",
        object_id=tag_number,
        description=description,
    )


def _normalize_exception_response_data(exc):
    if isinstance(exc, DRFValidationError):
        return exc.detail

    if isinstance(exc, DjangoValidationError):
        if hasattr(exc, "message_dict"):
            return exc.message_dict
        if hasattr(exc, "messages"):
            return {"error": "; ".join(exc.messages)}

    detail = getattr(exc, "detail", None)
    if detail is not None:
        return detail

    return {"error": str(exc)}


from begunici.app_types.veterinary.vet_models import (
    WeightRecord,
    Veterinary,
    VeterinaryCare,
    Place,
    PlaceMovement,
    Tag,
    StatusHistory,
    Status,
)

from begunici.app_types.veterinary.vet_serializers import (
    WeightRecordSerializer,
    VeterinarySerializer,
    PlaceMovementSerializer,
    StatusHistorySerializer,
)


NON_AUTO_ACT_TEMPLATE_PURPOSES = {
    "4-C": "путевой лист грузового автомобиля",
    "4-С": "путевой лист грузового автомобиля",
    "406-АПК": "акт на выбраковку животных из основного стада",
    "413-АПК": "расчет начисления оплаты труда работникам животноводства",
    "414-АПК": "наряд на сдельную работу",
    "СП-3": "реестр документов на выбытие продуктов",
    "СП-17": "акт приема грубых и сочных кормов",
    "СП-18": "акт на оприходование пастбищных кормов",
    "СП-19": "акт на оприходование пастбищных кормов, учтенных по укосному методу",
    "СП-20": "ведомость учёта расхода кормов",
    "СП-24": "акт настрига и приема шерсти",
    "СП-25": "дневник поступления и отправки шерсти",
    "СП-32": "товарно-транспортная накладная (животные)",
    "СП-35": "товарно-транспортная накладная (шерсть)",
    "СП-38": "отчёт о продаже сельскохозяйственной продукции",
    "СП-39": "акт на оприходование приплода животных",
    "СП-43": "ведомость взвешивания животных",
    "СП-47": "акт на перевод животных",
    "СП-48": "учётный лист движения животных и расхода кормов",
    "СП-51": "отчёт о движении скота и птицы на ферме",
    "СП-54": "акт на выбытие животных и птицы",
    "СП-55": "учётный лист убоя и падежа животных",
    "СП-56": "производственный отчёт о переработке птицы и выходе продукции",
}

NON_AUTO_ACT_TEMPLATE_EXTENSIONS = {
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xlsm": "application/vnd.ms-excel.sheet.macroEnabled.12",
}


def get_non_auto_act_templates_dir():
    return Path(__file__).resolve().parent / "excel_templates" / "non_auto"


def list_non_auto_act_template_paths():
    templates_dir = get_non_auto_act_templates_dir()
    if not templates_dir.exists():
        return []

    return sorted(
        (
            path
            for path in templates_dir.iterdir()
            if path.is_file()
            and path.suffix.lower() in NON_AUTO_ACT_TEMPLATE_EXTENSIONS
        ),
        key=lambda path: path.stem.lower(),
    )


class PaginationSetting(PageNumberPagination):
    page_size = 10  # Устанавливаем 10 записей на странице
    page_size_query_param = "page_size"  # Возможность менять размер страницы
    max_page_size = 100  # Максимальный размер страницы


class AnimalBaseViewSet(viewsets.ModelViewSet):
    permission_classes = [AllowAny]
    filter_backends = [DjangoFilterBackend, filters.SearchFilter]
    pagination_class = PaginationSetting  # Добавляем пагинацию

    def get_analytics_children(self):
        children = self.get_object().get_children()
        if self.request.query_params.get("hide_archived") == "1":
            return [child for child in children if not child.is_archived]
        return children

    def list(self, request, *args, **kwargs):
        if request.query_params.get("selection") == "1":
            queryset = self.filter_queryset(self.get_queryset())
            return Response({"results": list(queryset.values_list("tag__tag_number", flat=True))})
        return super().list(request, *args, **kwargs)

    def handle_exception(self, exc):
        if isinstance(exc, PermissionDenied):
            return Response({'error': str(exc)}, status=status.HTTP_403_FORBIDDEN)
        return Response(_normalize_exception_response_data(exc), status=status.HTTP_400_BAD_REQUEST)

    def destroy(self, request, *args, **kwargs):
        """Переопределяем метод удаления для логирования"""
        instance = self.get_object()
        
        # Создаем лог удаления
        from .models_user_log import UserActionLog
        from django.contrib.auth.models import AnonymousUser
        import pytz
        
        if not isinstance(request.user, AnonymousUser):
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
            
            UserActionLog.objects.create(
                user=request.user,
                action_type="Удаление животного",
                object_type=russian_type,
                object_id=instance.tag.tag_number,
                description=f"Удалено животное: {instance.tag.tag_number}"
            )
        
        # Выполняем стандартное удаление
        return super().destroy(request, *args, **kwargs)

    def apply_extended_list_filters(self, queryset):
        """
        Общие расширенные фильтры для списков животных:
        - диапазон даты рождения
        - бирка отца/матери (без учета регистра)
        """
        birth_date_from = self.request.query_params.get('birth_date_from', '').strip()
        birth_date_to = self.request.query_params.get('birth_date_to', '').strip()
        date_otbivka_from = self.request.query_params.get('date_otbivka_from', '').strip()
        date_otbivka_to = self.request.query_params.get('date_otbivka_to', '').strip()
        father_tag = self.request.query_params.get('father_tag', '').strip()
        mother_tag = self.request.query_params.get('mother_tag', '').strip()
        age_min_raw = self.request.query_params.get('age_min', '').strip()
        age_max_raw = self.request.query_params.get('age_max', '').strip()
        weight_min_raw = self.request.query_params.get('weight_min', '').strip()
        weight_max_raw = self.request.query_params.get('weight_max', '').strip()
        has_rshn_tag = self.request.query_params.get('has_rshn_tag', '').strip()
        is_reject = self.request.query_params.get('is_reject', '').strip()
        is_for_sale = self.request.query_params.get('is_for_sale', '').strip()

        age_min = None
        if age_min_raw:
            try:
                age_min = Decimal(age_min_raw.replace(',', '.'))
            except Exception:
                age_min = None

        age_max = None
        if age_max_raw:
            try:
                age_max = Decimal(age_max_raw.replace(',', '.'))
            except Exception:
                age_max = None

        if birth_date_from:
            try:
                from_date = datetime.strptime(birth_date_from, '%Y-%m-%d').date()
                queryset = queryset.filter(birth_date__gte=from_date)
            except ValueError:
                pass

        if birth_date_to:
            try:
                to_date = datetime.strptime(birth_date_to, '%Y-%m-%d').date()
                queryset = queryset.filter(birth_date__lte=to_date)
            except ValueError:
                pass

        if date_otbivka_from:
            try:
                from_date = datetime.strptime(date_otbivka_from, '%Y-%m-%d').date()
                queryset = queryset.filter(date_otbivka__gte=from_date)
            except ValueError:
                pass

        if date_otbivka_to:
            try:
                to_date = datetime.strptime(date_otbivka_to, '%Y-%m-%d').date()
                queryset = queryset.filter(date_otbivka__lte=to_date)
            except ValueError:
                pass

        queryset = filter_queryset_by_age(queryset, age_min, age_max)

        if father_tag:
            queryset = queryset.filter(_build_case_variants_filter("father", father_tag))

        if mother_tag:
            queryset = queryset.filter(_build_case_variants_filter("mother", mother_tag))

        if _is_truthy_filter_value(has_rshn_tag):
            queryset = _filter_queryset_with_rshn_tag(queryset)

        if _is_truthy_filter_value(is_reject):
            queryset = queryset.filter(is_reject=True)
        if _is_truthy_filter_value(is_for_sale):
            queryset = queryset.filter(is_for_sale=True)

        queryset = _filter_queryset_by_latest_weight(queryset, weight_min_raw, weight_max_raw)

        return queryset

    @action(detail=True, methods=["get"], url_path="note_history")
    def note_history(self, request, pk=None):
        animal = self.get_object()
        note_history = AnimalNoteHistory.objects.filter(tag=animal.tag).order_by("-change_date", "-id")

        page = self.paginate_queryset(note_history)
        if page is not None:
            serializer = AnimalNoteHistorySerializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = AnimalNoteHistorySerializer(note_history, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"], url_path="body_condition")
    def add_body_condition(self, request, pk=None):
        animal = self.get_object()
        serializer = SheepBodyConditionRecordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        record = serializer.save(tag=animal.tag)

        from .models_user_log import UserActionLog
        from django.contrib.auth.models import AnonymousUser

        if not isinstance(request.user, AnonymousUser):
            type_labels = {
                "Maker": "Баран-Производитель",
                "Ram": "Баранчик",
                "Ewe": "Ярка",
                "Sheep": "Овцематка",
            }
            animal_type = type_labels.get(animal.get_animal_type(), animal.get_animal_type())
            date_str = record.measurement_date.strftime("%d.%m.%Y")
            UserActionLog.objects.create(
                user=request.user,
                action_type="Добавление упитанности",
                object_type="Упитанность",
                object_id=animal.tag.tag_number,
                description=(
                    f"Добавлена упитанность: индекс {record.condition_index} "
                    f"({record.condition_label}); Дата: {date_str}; "
                    f"Животное: {animal_type} {animal.tag.tag_number}"
                ),
            )

        return Response(
            SheepBodyConditionRecordSerializer(record).data,
            status=status.HTTP_201_CREATED,
        )

    @action(detail=True, methods=["get"], url_path="body_condition_history")
    def body_condition_history(self, request, pk=None):
        animal = self.get_object()
        records = (
            SheepBodyConditionRecord.objects
            .filter(tag=animal.tag)
            .order_by("-measurement_date", "-id")
        )

        page = self.paginate_queryset(records)
        if page is not None:
            serializer = SheepBodyConditionRecordSerializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = SheepBodyConditionRecordSerializer(records, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)


class MakerViewSet(AnimalBaseViewSet):
    queryset = Maker.objects.filter(is_archived=False).select_related(
        'tag', 'animal_status', 'place'
    ).order_by("-id")  # Оптимизируем запросы и новые записи первыми
    serializer_class = MakerSerializer
    filter_backends = [DjangoFilterBackend]  # Убираем SearchFilter, используем только кастомный поиск
    filterset_fields = {
        'animal_status': ['exact'],
        'place': ['exact'],
        'is_archived': ['exact'],
    }
    pagination_class = PaginationSetting  # Возвращаем пагинацию по 10 записей

    def get_queryset(self):
        """Оптимизированный queryset с поддержкой case-insensitive поиска для кириллицы"""
        queryset = super().get_queryset()
        
        # Получаем параметры поиска
        search = self.request.query_params.get('search', '').strip()
        
        if search:
            search_filter = (
                _build_case_variants_filter("tag__tag_number", search)
                | _build_case_variants_filter("animal_status__status_type", search)
                | _build_icontains_multi_filter("rshn_tag", search)
                | _build_case_variants_filter("place__sheepfold", search)
                | Q(name__icontains=search)
            )
            
            queryset = queryset.filter(search_filter)
        
        return self.apply_extended_list_filters(queryset)

    def get_object(self):
        tag_number = self.kwargs["pk"]
        """
        Переопределяем метод, чтобы искать объект по `tag_number`, а не по `pk`.
        """
        return Maker.objects.get(tag__tag_number=tag_number)

    @action(detail=True, methods=["post"], url_path="update_working_condition")
    def update_working_condition(self, request, pk=None):
        """
        Обновление рабочего состояния барана-производителя с установкой даты.
        """
        try:
            maker = self.get_object()
            new_condition = request.data.get("working_condition")
            if not new_condition:
                return Response(
                    {"error": "Не указано новое рабочее состояние."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # Вызываем метод модели для обновления состояния
            maker.update_working_condition(new_condition)

            # Сериализуем и возвращаем обновлённый объект
            serializer = self.get_serializer(maker)
            return Response(serializer.data, status=status.HTTP_200_OK)
        except Exception as e:
            return self.handle_exception(e)

    @action(detail=True, methods=["post"], url_path="add_weight")
    def add_weight(self, request, pk=None):
        maker = self.get_object()
        weight_data = {
            "tag_number": maker.tag,
            "weight": request.data.get("weight"),
            "weight_date": request.data.get("date"),
        }
        serializer = WeightRecordSerializer(data=weight_data)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["get"], url_path="weight_history")
    def weight_history(self, request, pk=None):
        maker = self.get_object()
        history = WeightRecord.objects.filter(
            tag__tag_number=maker.tag.tag_number
        ).order_by("-weight_date")
        serializer = WeightRecordSerializer(history, many=True)
        return Response(serializer.data)

    @action(detail=True, methods=["get"], url_path="vet_history")
    def vet_history(self, request, pk=None):
        """
        Получаем историю ветобработок для животного.
        """

        maker = self.get_object()
        vet_history = (
            Veterinary.objects.filter(tag__tag_number=maker.tag.tag_number)
            .select_related("veterinary_care")
            .order_by("-date_of_care")
        )
        # Применяем пагинацию
        page = self.paginate_queryset(vet_history)
        if page is not None:
            serializer = VeterinarySerializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        # Если пагинация не настроена, возвращаем все записи (лучше избегать этого)
        serializer = VeterinarySerializer(vet_history, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["get"], url_path="current_vet_treatments")
    def current_vet_treatments(self, request, pk=None):
        """
        Получаем текущие ветобработки для отслеживания (не бессрочные и не скрытые).
        """
        maker = self.get_object()
        current_treatments = (
            Veterinary.objects.filter(
                tag__tag_number=maker.tag.tag_number,
                duration_days__gt=0,  # Не бессрочные
                is_hidden=False  # Не скрытые
            )
            .select_related("veterinary_care")
            .order_by("-date_of_care")
        )
        
        serializer = VeterinarySerializer(current_treatments, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"], url_path="hide_vet_treatment")
    def hide_vet_treatment(self, request, pk=None):
        """
        Скрыть ветобработку из отслеживания.
        """
        try:
            treatment_id = request.data.get('treatment_id')
            if not treatment_id:
                return Response(
                    {"error": "Не указан ID ветобработки"}, 
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            maker = self.get_object()
            treatment = Veterinary.objects.get(
                id=treatment_id,
                tag__tag_number=maker.tag.tag_number
            )
            
            treatment.is_hidden = True
            treatment.save()
            
            return Response(
                {"success": "Ветобработка скрыта из отслеживания"}, 
                status=status.HTTP_200_OK
            )
        except Veterinary.DoesNotExist:
            return Response(
                {"error": "Ветобработка не найдена"}, 
                status=status.HTTP_404_NOT_FOUND
            )
        except Exception as e:
            return Response(
                {"error": str(e)}, 
                status=status.HTTP_400_BAD_REQUEST
            )

    @action(detail=True, methods=["get"], url_path="place_history")
    def place_history(self, request, pk=None):
        """
        Возвращает историю перемещений для конкретного животного с поддержкой пагинации.
        """
        maker = self.get_object()  # Получаем объект Maker по tag_number
        place_movements = PlaceMovement.objects.filter(
            tag__tag_number=maker.tag.tag_number
        ).order_by("-created_at")

        # Применяем пагинацию
        page = self.paginate_queryset(place_movements)
        if page is not None:
            serializer = PlaceMovementSerializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        # Если пагинация не настроена, возвращаем все записи (лучше избегать этого)
        serializer = PlaceMovementSerializer(place_movements, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["get"], url_path="status_history")
    def status_history(self, request, pk=None):
        """
        Возвращает историю статусов для конкретного животного с поддержкой пагинации.
        """
        maker = self.get_object()  # Получаем объект Maker
        status_history = StatusHistory.objects.filter(
            tag__tag_number=maker.tag.tag_number
        ).order_by("-change_date", "-id")

        # Применяем пагинацию
        page = self.paginate_queryset(status_history)
        if page is not None:
            serializer = StatusHistorySerializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        # Если пагинация не настроена, возвращаем все записи (не рекомендуется)
        serializer = StatusHistorySerializer(status_history, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    # Дети
    @action(detail=True, methods=["get"], url_path="children")
    def children(self, request, pk=None):
        children = self.get_analytics_children()
        # Применяем пагинацию
        page = self.paginate_queryset(children)
        if page is not None:
            serializer = MakerChildSerializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        # Если пагинация не настроена, возвращаем все записи (не рекомендуется)
        serializer = MakerChildSerializer(children, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"], url_path="add_place_movement")
    def add_place_movement(self, request, pk=None):
        maker = self.get_object()
        movement_data = {
            "tag_number": maker.tag.tag_number,
            "old_place": request.data.get("old_place"),
            "new_place": request.data.get("new_place"),
            "date_of_transfer": request.data.get("new_place__date_of_transfer"),
        }
        serializer = PlaceMovementSerializer(data=movement_data)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["get"], url_path="api")
    def retrieve_api(self, request, pk=None):
        maker = self.get_object()
        serializer = self.get_serializer(maker)
        return Response(serializer.data)

    @action(detail=True, methods=["get"], url_path="family_tree")
    def family_tree(self, request, pk=None):
        """
        Получаем родителей и детей для животного.
        """
        maker = self.get_object()
        father = maker.father
        mother = maker.mother
        children = maker.get_children()  # Используем исправленный метод

        data = {
            "father": MakerSerializer(father).data if father else None,
            "mother": MakerSerializer(mother).data if mother else None,
            "children": MakerSerializer(children, many=True).data,
        }
        return Response(data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["patch"], url_path="update_parents")
    def update_parents(self, request, pk=None):
        maker = self.get_object()
        
        # Сохраняем старые значения для лога
        old_mother = maker.mother
        old_father = maker.father

        mother_tag_number = request.data.get("mother_tag_number")
        father_tag_number = request.data.get("father_tag_number")
        
        # Список изменений для лога
        changes = []

        # Обработка мамы
        if "mother_tag_number" in request.data:
            # Очищаем от пробелов
            mother_tag_number = mother_tag_number.strip() if mother_tag_number else ""
            
            # Валидация: не должно быть пробелов внутри номера
            if mother_tag_number and ' ' in mother_tag_number:
                return Response(
                    {"error": "Номер бирки матери не должен содержать пробелы"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            
            if maker.mother != mother_tag_number:
                old_mother_str = old_mother if old_mother else 'Не указана'
                new_mother_str = mother_tag_number if mother_tag_number else 'Не указана'
                changes.append(f"Мать: {old_mother_str} → {new_mother_str}")
            
            maker.mother = mother_tag_number if mother_tag_number else None

        # Обработка папы
        if "father_tag_number" in request.data:
            # Очищаем от пробелов
            father_tag_number = father_tag_number.strip() if father_tag_number else ""
            
            # Валидация: не должно быть пробелов внутри номера
            if father_tag_number and ' ' in father_tag_number:
                return Response(
                    {"error": "Номер бирки отца не должен содержать пробелы"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            
            if maker.father != father_tag_number:
                old_father_str = old_father if old_father else 'Не указан'
                new_father_str = father_tag_number if father_tag_number else 'Не указан'
                changes.append(f"Отец: {old_father_str} → {new_father_str}")
            
            maker.father = father_tag_number if father_tag_number else None

        maker.save()
        
        # Создаем лог изменений
        if changes:
            from .models_user_log import UserActionLog
            from django.contrib.auth.models import AnonymousUser
            import pytz
            
            if not isinstance(request.user, AnonymousUser):
                moscow_tz = pytz.timezone('Europe/Moscow')
                
                changes_text = "; ".join(changes)
                UserActionLog.objects.create(
                    user=request.user,
                    action_type="Обновление родителей",
                    object_type="Баран-Производитель",
                    object_id=maker.tag.tag_number,
                    description=f"Изменения родителей: {changes_text}"
                )

        return Response(
            {"success": "Parents updated successfully"}, status=status.HTTP_200_OK
        )

    @action(detail=True, methods=["post"], url_path="restore")
    def restore(self, request, pk=None):
        """Восстановление барана-производителя из архива"""
        maker = self.get_object()
        
        # Сохраняем старый статус для лога
        old_status = maker.animal_status
        
        # Получаем ID статуса из запроса
        status_id = request.data.get('status_id')
        
        try:
            if status_id:
                # Используем выбранный статус
                selected_status = Status.objects.get(id=status_id)
                status_error = get_animal_status_validation_error(selected_status, "Maker")
                if status_error:
                    return Response(
                        {"error": status_error},
                        status=status.HTTP_400_BAD_REQUEST
                    )
                maker.animal_status = selected_status
            else:
                # Находим безопасный рабочий статус по новой логике
                active_status = _get_status_by_name(STATUS_REPAIR)
                if not active_status:
                    active_status = _get_first_allowed_restore_status("Maker")
                
                if active_status:
                    maker.animal_status = active_status
            
            maker.is_archived = False
            maker.save()
            _remove_animal_from_archive_act(maker)
            
            # Создаем лог восстановления
            from .models_user_log import UserActionLog
            from django.contrib.auth.models import AnonymousUser
            import pytz
            
            if not isinstance(request.user, AnonymousUser):
                moscow_tz = pytz.timezone('Europe/Moscow')
                
                old_status_name = old_status.status_type if old_status else 'Неизвестно'
                new_status_name = maker.animal_status.status_type if maker.animal_status else 'Неизвестно'
                
                UserActionLog.objects.create(
                    user=request.user,
                    action_type="Восстановление из архива",
                    object_type="Баран-Производитель",
                    object_id=maker.tag.tag_number,
                    description=f"Восстановлен из архива: {old_status_name} → {new_status_name}"
                )
            
            return Response({"success": "Maker restored from archive"}, status=status.HTTP_200_OK)
        except Status.DoesNotExist:
            return Response(
                {"error": "Выбранный статус не найден"}, 
                status=status.HTTP_400_BAD_REQUEST
            )
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)


class RamViewSet(AnimalBaseViewSet):
    queryset = Ram.objects.filter(is_archived=False).select_related(
        'tag', 'animal_status', 'place'
    ).order_by("-id")  # Оптимизируем запросы и новые записи первыми
    serializer_class = RamSerializer
    filter_backends = [DjangoFilterBackend]  # Убираем SearchFilter, используем только кастомный поиск
    filterset_fields = {
        'animal_status': ['exact'],
        'place': ['exact'],
        'is_archived': ['exact'],
    }
    pagination_class = PaginationSetting  # Возвращаем пагинацию по 10 записей

    def get_queryset(self):
        """Оптимизированный queryset с поддержкой case-insensitive поиска для кириллицы"""
        queryset = super().get_queryset()
        
        # Получаем параметры поиска
        search = self.request.query_params.get('search', '').strip()
        
        if search:
            search_filter = (
                _build_case_variants_filter("tag__tag_number", search)
                | _build_case_variants_filter("animal_status__status_type", search)
                | _build_icontains_multi_filter("rshn_tag", search)
                | _build_case_variants_filter("place__sheepfold", search)
            )
            
            queryset = queryset.filter(search_filter)
        
        return self.apply_extended_list_filters(queryset)

    def get_object(self):
        tag_number = self.kwargs["pk"]
        """
        Переопределяем метод, чтобы искать объект по `tag_number`, а не по `pk`.
        """
        return Ram.objects.get(tag__tag_number=tag_number)

    @action(detail=True, methods=["post"], url_path="to_maker")
    def to_maker(self, request, pk=None):
        try:
            ram = self.get_object()
            plemstatus = request.data.get("plemstatus", "")
            working_condition = request.data.get("working_condition", "")

            if not ram.is_older_than_two_years():
                return Response(
                    {"error": "Преобразование доступно только для баранчиков старше 2 лет"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            if not str(plemstatus).strip():
                return Response(
                    {"error": "Укажите племенной статус"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if not str(working_condition).strip():
                return Response(
                    {"error": "Укажите рабочее состояние"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            tag_number = ram.tag.tag_number
            maker = ram.to_maker(plemstatus=plemstatus, working_condition=working_condition)
            _log_conversion(
                request,
                tag_number,
                "баранчика",
                "барана-производителя",
                (
                    "Баранчик преобразован в барана-производителя; "
                    f"племенной статус: {plemstatus}; рабочее состояние: {working_condition}"
                ),
            )
            return Response(
                {
                    "status": "Баранчик преобразован в барана-производителя",
                    "new_maker": MakerSerializer(maker).data,
                }
            )
        except Exception as e:
            return self.handle_exception(e)

    @action(detail=True, methods=["get"], url_path="to_ewe_preview")
    def to_ewe_preview(self, request, pk=None):
        access_response = _require_ewe_ram_conversion_access(request)
        if access_response is not None:
            return access_response
        return _conversion_preview_response(self.get_object(), source_type="ram", target_type="ewe")

    @action(detail=True, methods=["post"], url_path="to_ewe")
    def to_ewe(self, request, pk=None):
        access_response = _require_ewe_ram_conversion_access(request)
        if access_response is not None:
            return access_response

        ram = self.get_object()
        status_obj, error_response = _get_conversion_status_or_response(
            request.data.get("status_id"),
            "Ewe",
        )
        if error_response:
            return error_response

        conflicts = _ram_to_ewe_conflicts(ram)
        if conflicts["has_conflicts"] and not _is_truthy_filter_value(request.data.get("confirm_delete_conflicts")):
            return Response(
                {
                    "error": _format_conversion_conflict_warning(conflicts),
                    "conflicts": conflicts,
                    "requires_conflict_confirmation": True,
                },
                status=status.HTTP_409_CONFLICT,
            )

        tag_number = ram.tag.tag_number
        ewe, deleted_info = _convert_between_ewe_and_ram(
            ram,
            Ewe,
            "Ewe",
            status_obj,
            _delete_ram_to_ewe_conflicts,
        )
        _log_ewe_ram_conversion(request, tag_number, "баранчика", "ярку", status_obj, deleted_info)

        return Response(
            {
                "status": "Баранчик преобразован в ярку",
                "new_ewe": EweSerializer(ewe).data,
                "redirect_url": f"/animals/ewe/{tag_number}/info/",
                "deleted": deleted_info,
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=["get"], url_path="family_tree")
    def family_tree(self, request, pk=None):
        ram = self.get_object()
        data = {
            "animal": RamSerializer(ram).data,
            "mother": RamSerializer(ram.mother.ram_set.first()).data if ram.mother and hasattr(ram.mother, 'ram_set') and ram.mother.ram_set.exists() else None,
            "father": MakerSerializer(ram.father.maker_set.first()).data if ram.father and hasattr(ram.father, 'maker_set') and ram.father.maker_set.exists() else None,
        }
        return Response(data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["patch"], url_path="update_parents")
    def update_parents(self, request, pk=None):
        ram = self.get_object()
        
        # Сохраняем старые значения для лога
        old_mother = ram.mother
        old_father = ram.father

        mother_tag_number = request.data.get("mother_tag_number")
        father_tag_number = request.data.get("father_tag_number")
        
        # Список изменений для лога
        changes = []

        # Обработка мамы
        if "mother_tag_number" in request.data:
            mother_tag_number = mother_tag_number.strip() if mother_tag_number else ""
            
            if mother_tag_number and ' ' in mother_tag_number:
                return Response(
                    {"error": "Номер бирки матери не должен содержать пробелы"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            
            if ram.mother != mother_tag_number:
                old_mother_str = old_mother if old_mother else 'Не указана'
                new_mother_str = mother_tag_number if mother_tag_number else 'Не указана'
                changes.append(f"Мать: {old_mother_str} → {new_mother_str}")
            
            ram.mother = mother_tag_number if mother_tag_number else None

        # Обработка папы
        if "father_tag_number" in request.data:
            father_tag_number = father_tag_number.strip() if father_tag_number else ""
            
            if father_tag_number and ' ' in father_tag_number:
                return Response(
                    {"error": "Номер бирки отца не должен содержать пробелы"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            
            if ram.father != father_tag_number:
                old_father_str = old_father if old_father else 'Не указан'
                new_father_str = father_tag_number if father_tag_number else 'Не указан'
                changes.append(f"Отец: {old_father_str} → {new_father_str}")
            
            ram.father = father_tag_number if father_tag_number else None

        ram.save()
        
        # Создаем лог изменений
        if changes:
            from .models_user_log import UserActionLog
            from django.contrib.auth.models import AnonymousUser
            import pytz
            
            if not isinstance(request.user, AnonymousUser):
                moscow_tz = pytz.timezone('Europe/Moscow')
                
                changes_text = "; ".join(changes)
                UserActionLog.objects.create(
                    user=request.user,
                    action_type="Обновление родителей",
                    object_type="Баранчик",
                    object_id=ram.tag.tag_number,
                    description=f"Изменения родителей: {changes_text}"
                )

        return Response(
            {"success": "Parents updated successfully"}, status=status.HTTP_200_OK
        )

    @action(detail=True, methods=["get"], url_path="children")
    def children(self, request, pk=None):
        children = self.get_analytics_children()
        # Применяем пагинацию
        page = self.paginate_queryset(children)
        if page is not None:
            serializer = RamChildSerializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        return Response(RamChildSerializer(children, many=True).data)

    @action(detail=True, methods=["get"], url_path="status_history")
    def status_history(self, request, pk=None):
        ram = self.get_object()
        status_history = StatusHistory.objects.filter(tag=ram.tag).order_by("-change_date", "-id")
        # Применяем пагинацию
        page = self.paginate_queryset(status_history)
        if page is not None:
            serializer = StatusHistorySerializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        return Response(StatusHistorySerializer(status_history, many=True).data)

    @action(detail=True, methods=["get"], url_path="place_history")
    def place_history(self, request, pk=None):
        ram = self.get_object()
        place_movements = PlaceMovement.objects.filter(tag=ram.tag).order_by("-created_at")
        # Применяем пагинацию
        page = self.paginate_queryset(place_movements)
        if page is not None:
            serializer = PlaceMovementSerializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        return Response(PlaceMovementSerializer(place_movements, many=True).data)

    @action(detail=True, methods=["get"], url_path="weight_history")
    def weight_history(self, request, pk=None):
        ram = self.get_object()
        history = WeightRecord.objects.filter(
            tag__tag_number=ram.tag.tag_number
        ).order_by("-weight_date")
        serializer = WeightRecordSerializer(history, many=True)
        return Response(serializer.data)

    @action(detail=True, methods=["get"], url_path="vet_history")
    def vet_history(self, request, pk=None):
        ram = self.get_object()
        vet_history = (
            Veterinary.objects.filter(tag__tag_number=ram.tag.tag_number)
            .select_related("veterinary_care")
            .order_by("-date_of_care")
        )
        # Применяем пагинацию
        page = self.paginate_queryset(vet_history)
        if page is not None:
            serializer = VeterinarySerializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = VeterinarySerializer(vet_history, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["get"], url_path="current_vet_treatments")
    def current_vet_treatments(self, request, pk=None):
        """
        Получаем текущие ветобработки для отслеживания (не бессрочные и не скрытые).
        """
        ram = self.get_object()
        current_treatments = (
            Veterinary.objects.filter(
                tag__tag_number=ram.tag.tag_number,
                duration_days__gt=0,  # Не бессрочные
                is_hidden=False  # Не скрытые
            )
            .select_related("veterinary_care")
            .order_by("-date_of_care")
        )
        
        serializer = VeterinarySerializer(current_treatments, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"], url_path="hide_vet_treatment")
    def hide_vet_treatment(self, request, pk=None):
        """
        Скрыть ветобработку из отслеживания.
        """
        try:
            treatment_id = request.data.get('treatment_id')
            if not treatment_id:
                return Response(
                    {"error": "Не указан ID ветобработки"}, 
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            ram = self.get_object()
            treatment = Veterinary.objects.get(
                id=treatment_id,
                tag__tag_number=ram.tag.tag_number
            )
            
            treatment.is_hidden = True
            treatment.save()
            
            return Response(
                {"success": "Ветобработка скрыта из отслеживания"}, 
                status=status.HTTP_200_OK
            )
        except Veterinary.DoesNotExist:
            return Response(
                {"error": "Ветобработка не найдена"}, 
                status=status.HTTP_404_NOT_FOUND
            )
        except Exception as e:
            return Response(
                {"error": str(e)}, 
                status=status.HTTP_400_BAD_REQUEST
            )

    @action(detail=True, methods=["post"], url_path="restore")
    def restore(self, request, pk=None):
        """Восстановление баранчика из архива"""
        ram = self.get_object()
        
        # Сохраняем старый статус для лога
        old_status = ram.animal_status
        
        # Получаем ID статуса из запроса
        status_id = request.data.get('status_id')
        
        try:
            if status_id:
                # Используем выбранный статус
                selected_status = Status.objects.get(id=status_id)
                status_error = get_animal_status_validation_error(selected_status, "Ram")
                if status_error:
                    return Response(
                        {"error": status_error},
                        status=status.HTTP_400_BAD_REQUEST
                    )
                ram.animal_status = selected_status
            else:
                # Находим безопасный рабочий статус по новой логике
                active_status = _get_status_by_name(STATUS_FATTENING)
                if not active_status:
                    active_status = _get_first_allowed_restore_status("Ram")
                
                if active_status:
                    ram.animal_status = active_status
            
            ram.is_archived = False
            ram.save()
            _remove_animal_from_archive_act(ram)
            
            # Создаем лог восстановления
            from .models_user_log import UserActionLog
            from django.contrib.auth.models import AnonymousUser
            import pytz
            
            if not isinstance(request.user, AnonymousUser):
                moscow_tz = pytz.timezone('Europe/Moscow')
                
                old_status_name = old_status.status_type if old_status else 'Неизвестно'
                new_status_name = ram.animal_status.status_type if ram.animal_status else 'Неизвестно'
                
                UserActionLog.objects.create(
                    user=request.user,
                    action_type="Восстановление из архива",
                    object_type="Баранчик",
                    object_id=ram.tag.tag_number,
                    description=f"Восстановлен из архива: {old_status_name} → {new_status_name}"
                )
            
            return Response({"success": "Ram restored from archive"}, status=status.HTTP_200_OK)
        except Status.DoesNotExist:
            return Response(
                {"error": "Выбранный статус не найден"}, 
                status=status.HTTP_400_BAD_REQUEST
            )
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=["get"], url_path="api")
    def retrieve_api(self, request, pk=None):
        ram = self.get_object()
        serializer = self.get_serializer(ram)
        return Response(serializer.data)


class EweViewSet(AnimalBaseViewSet):
    queryset = Ewe.objects.filter(is_archived=False).select_related(
        'tag', 'animal_status', 'place'
    ).order_by("-id")  # Оптимизируем запросы и новые записи первыми
    serializer_class = EweSerializer
    filter_backends = [DjangoFilterBackend]  # Убираем SearchFilter, используем только кастомный поиск
    filterset_fields = {
        'animal_status': ['exact'],
        'place': ['exact'],
        'is_archived': ['exact'],
    }
    pagination_class = PaginationSetting  # Возвращаем пагинацию по 10 записей

    def get_queryset(self):
        """Оптимизированный queryset с поддержкой case-insensitive поиска для кириллицы"""
        queryset = super().get_queryset()
        
        # Получаем параметры поиска
        search = self.request.query_params.get('search', '').strip()
        
        if search:
            search_filter = (
                _build_case_variants_filter("tag__tag_number", search)
                | _build_case_variants_filter("animal_status__status_type", search)
                | _build_icontains_multi_filter("rshn_tag", search)
                | _build_case_variants_filter("place__sheepfold", search)
            )
            
            queryset = queryset.filter(search_filter)
        
        return self.apply_extended_list_filters(queryset)

    def get_object(self):
        tag_number = self.kwargs["pk"]
        """
        Переопределяем метод, чтобы искать объект по `tag_number`, а не по `pk`.
        """
        return Ewe.objects.get(tag__tag_number=tag_number)

    @action(detail=True, methods=["post"], url_path="to_sheep")
    def to_sheep(self, request, pk=None):
        try:
            ewe = self.get_object()
            tag_number = ewe.tag.tag_number
            sheep = ewe.to_sheep()
            _log_conversion(
                request,
                tag_number,
                "ярки",
                "овцематку",
                "Ярка преобразована в овцематку",
            )
            return Response(
                {
                    "status": "Ярка преобразована в овцематку",
                    "new_sheep": SheepSerializer(sheep).data,
                }
            )
        except Exception as e:
            return self.handle_exception(e)

    @action(detail=True, methods=["get"], url_path="to_ram_preview")
    def to_ram_preview(self, request, pk=None):
        access_response = _require_ewe_ram_conversion_access(request)
        if access_response is not None:
            return access_response
        return _conversion_preview_response(self.get_object(), source_type="ewe", target_type="ram")

    @action(detail=True, methods=["post"], url_path="to_ram")
    def to_ram(self, request, pk=None):
        access_response = _require_ewe_ram_conversion_access(request)
        if access_response is not None:
            return access_response

        ewe = self.get_object()
        status_obj, error_response = _get_conversion_status_or_response(
            request.data.get("status_id"),
            "Ram",
        )
        if error_response:
            return error_response

        conflicts = _ewe_to_ram_conflicts(ewe)
        if conflicts["has_conflicts"] and not _is_truthy_filter_value(request.data.get("confirm_delete_conflicts")):
            return Response(
                {
                    "error": _format_conversion_conflict_warning(conflicts),
                    "conflicts": conflicts,
                    "requires_conflict_confirmation": True,
                },
                status=status.HTTP_409_CONFLICT,
            )

        tag_number = ewe.tag.tag_number
        ram, deleted_info = _convert_between_ewe_and_ram(
            ewe,
            Ram,
            "Ram",
            status_obj,
            _delete_ewe_to_ram_conflicts,
        )
        _log_ewe_ram_conversion(request, tag_number, "ярки", "баранчика", status_obj, deleted_info)

        return Response(
            {
                "status": "Ярка преобразована в баранчика",
                "new_ram": RamSerializer(ram).data,
                "redirect_url": f"/animals/ram/{tag_number}/info/",
                "deleted": deleted_info,
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=["get"], url_path="family_tree")
    def family_tree(self, request, pk=None):
        ewe = self.get_object()
        data = {
            "animal": EweSerializer(ewe).data,
            "mother": SheepSerializer(ewe.mother.sheep_set.first()).data if ewe.mother and hasattr(ewe.mother, 'sheep_set') and ewe.mother.sheep_set.exists() else None,
            "father": MakerSerializer(ewe.father.maker_set.first()).data if ewe.father and hasattr(ewe.father, 'maker_set') and ewe.father.maker_set.exists() else None,
        }
        return Response(data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["patch"], url_path="update_parents")
    def update_parents(self, request, pk=None):
        ewe = self.get_object()
        
        # Сохраняем старые значения для лога
        old_mother = ewe.mother
        old_father = ewe.father

        mother_tag_number = request.data.get("mother_tag_number")
        father_tag_number = request.data.get("father_tag_number")
        
        # Список изменений для лога
        changes = []

        # Обработка мамы
        if "mother_tag_number" in request.data:
            mother_tag_number = mother_tag_number.strip() if mother_tag_number else ""
            
            if mother_tag_number and ' ' in mother_tag_number:
                return Response(
                    {"error": "Номер бирки матери не должен содержать пробелы"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            
            if ewe.mother != mother_tag_number:
                old_mother_str = old_mother if old_mother else 'Не указана'
                new_mother_str = mother_tag_number if mother_tag_number else 'Не указана'
                changes.append(f"Мать: {old_mother_str} → {new_mother_str}")
            
            ewe.mother = mother_tag_number if mother_tag_number else None

        # Обработка папы
        if "father_tag_number" in request.data:
            father_tag_number = father_tag_number.strip() if father_tag_number else ""
            
            if father_tag_number and ' ' in father_tag_number:
                return Response(
                    {"error": "Номер бирки отца не должен содержать пробелы"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            
            if ewe.father != father_tag_number:
                old_father_str = old_father if old_father else 'Не указан'
                new_father_str = father_tag_number if father_tag_number else 'Не указан'
                changes.append(f"Отец: {old_father_str} → {new_father_str}")
            
            ewe.father = father_tag_number if father_tag_number else None

        ewe.save()
        
        # Создаем лог изменений
        if changes:
            from .models_user_log import UserActionLog
            from django.contrib.auth.models import AnonymousUser
            import pytz
            
            if not isinstance(request.user, AnonymousUser):
                moscow_tz = pytz.timezone('Europe/Moscow')
                
                changes_text = "; ".join(changes)
                UserActionLog.objects.create(
                    user=request.user,
                    action_type="Обновление родителей",
                    object_type="Ярка",
                    object_id=ewe.tag.tag_number,
                    description=f"Изменения родителей: {changes_text}"
                )

        return Response(
            {"success": "Parents updated successfully"}, status=status.HTTP_200_OK
        )

    @action(detail=True, methods=["get"], url_path="children")
    def children(self, request, pk=None):
        children = self.get_analytics_children()
        # Применяем пагинацию
        page = self.paginate_queryset(children)
        if page is not None:
            serializer = EweChildSerializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        return Response(EweChildSerializer(children, many=True).data)

    @action(detail=True, methods=["get"], url_path="status_history")
    def status_history(self, request, pk=None):
        ewe = self.get_object()
        status_history = StatusHistory.objects.filter(tag=ewe.tag).order_by("-change_date", "-id")
        # Применяем пагинацию
        page = self.paginate_queryset(status_history)
        if page is not None:
            serializer = StatusHistorySerializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        return Response(StatusHistorySerializer(status_history, many=True).data)

    @action(detail=True, methods=["get"], url_path="place_history")
    def place_history(self, request, pk=None):
        ewe = self.get_object()
        place_movements = PlaceMovement.objects.filter(tag=ewe.tag).order_by("-created_at")
        # Применяем пагинацию
        page = self.paginate_queryset(place_movements)
        if page is not None:
            serializer = PlaceMovementSerializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        return Response(PlaceMovementSerializer(place_movements, many=True).data)

    @action(detail=True, methods=["get"], url_path="weight_history")
    def weight_history(self, request, pk=None):
        ewe = self.get_object()
        history = WeightRecord.objects.filter(
            tag__tag_number=ewe.tag.tag_number
        ).order_by("-weight_date")
        serializer = WeightRecordSerializer(history, many=True)
        return Response(serializer.data)

    @action(detail=True, methods=["get"], url_path="vet_history")
    def vet_history(self, request, pk=None):
        ewe = self.get_object()
        vet_history = (
            Veterinary.objects.filter(tag__tag_number=ewe.tag.tag_number)
            .select_related("veterinary_care")
            .order_by("-date_of_care")
        )
        # Применяем пагинацию
        page = self.paginate_queryset(vet_history)
        if page is not None:
            serializer = VeterinarySerializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = VeterinarySerializer(vet_history, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["get"], url_path="current_vet_treatments")
    def current_vet_treatments(self, request, pk=None):
        """
        Получаем текущие ветобработки для отслеживания (не бессрочные и не скрытые).
        """
        ewe = self.get_object()
        current_treatments = (
            Veterinary.objects.filter(
                tag__tag_number=ewe.tag.tag_number,
                duration_days__gt=0,  # Не бессрочные
                is_hidden=False  # Не скрытые
            )
            .select_related("veterinary_care")
            .order_by("-date_of_care")
        )
        
        serializer = VeterinarySerializer(current_treatments, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"], url_path="hide_vet_treatment")
    def hide_vet_treatment(self, request, pk=None):
        """
        Скрыть ветобработку из отслеживания.
        """
        try:
            treatment_id = request.data.get('treatment_id')
            if not treatment_id:
                return Response(
                    {"error": "Не указан ID ветобработки"}, 
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            ewe = self.get_object()
            treatment = Veterinary.objects.get(
                id=treatment_id,
                tag__tag_number=ewe.tag.tag_number
            )
            
            treatment.is_hidden = True
            treatment.save()
            
            return Response(
                {"success": "Ветобработка скрыта из отслеживания"}, 
                status=status.HTTP_200_OK
            )
        except Veterinary.DoesNotExist:
            return Response(
                {"error": "Ветобработка не найдена"}, 
                status=status.HTTP_404_NOT_FOUND
            )
        except Exception as e:
            return Response(
                {"error": str(e)}, 
                status=status.HTTP_400_BAD_REQUEST
            )

    @action(detail=True, methods=["post"], url_path="restore")
    def restore(self, request, pk=None):
        """Восстановление ярки из архива"""
        ewe = self.get_object()
        
        # Сохраняем старый статус для лога
        old_status = ewe.animal_status
        
        # Получаем ID статуса из запроса
        status_id = request.data.get('status_id')
        
        try:
            if status_id:
                # Используем выбранный статус
                selected_status = Status.objects.get(id=status_id)
                status_error = get_animal_status_validation_error(selected_status, "Ewe")
                if status_error:
                    return Response(
                        {"error": status_error},
                        status=status.HTTP_400_BAD_REQUEST
                    )
                ewe.animal_status = selected_status
            else:
                # Находим безопасный рабочий статус по новой логике
                active_status = _get_status_by_name(STATUS_UNDEFINED)
                if not active_status:
                    active_status = _get_first_allowed_restore_status("Ewe")
                
                if active_status:
                    ewe.animal_status = active_status
            
            ewe.is_archived = False
            ewe.save()
            _remove_animal_from_archive_act(ewe)
            
            # Создаем лог восстановления
            from .models_user_log import UserActionLog
            from django.contrib.auth.models import AnonymousUser
            import pytz
            
            if not isinstance(request.user, AnonymousUser):
                moscow_tz = pytz.timezone('Europe/Moscow')
                
                old_status_name = old_status.status_type if old_status else 'Неизвестно'
                new_status_name = ewe.animal_status.status_type if ewe.animal_status else 'Неизвестно'
                
                UserActionLog.objects.create(
                    user=request.user,
                    action_type="Восстановление из архива",
                    object_type="Ярка",
                    object_id=ewe.tag.tag_number,
                    description=f"Восстановлен из архива: {old_status_name} → {new_status_name}"
                )
            
            return Response({"success": "Ewe restored from archive"}, status=status.HTTP_200_OK)
        except Status.DoesNotExist:
            return Response(
                {"error": "Выбранный статус не найден"}, 
                status=status.HTTP_400_BAD_REQUEST
            )
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=["get"], url_path="api")
    def retrieve_api(self, request, pk=None):
        ewe = self.get_object()
        serializer = self.get_serializer(ewe)
        return Response(serializer.data)


class SheepViewSet(AnimalBaseViewSet):
    queryset = Sheep.objects.filter(is_archived=False).select_related(
        'tag', 'animal_status', 'place'
    ).order_by("-id")  # Оптимизируем запросы и новые записи первыми
    serializer_class = SheepSerializer
    filter_backends = [DjangoFilterBackend]  # Убираем SearchFilter, используем только кастомный поиск
    filterset_fields = {
        'animal_status': ['exact'],
        'place': ['exact'],
        'is_archived': ['exact'],
    }
    pagination_class = PaginationSetting  # Возвращаем пагинацию по 10 записей

    def get_queryset(self):
        """Оптимизированный queryset с поддержкой case-insensitive поиска для кириллицы"""
        queryset = super().get_queryset()
        
        # Получаем параметры поиска
        search = self.request.query_params.get('search', '').strip()
        
        if search:
            search_filter = (
                _build_case_variants_filter("tag__tag_number", search)
                | _build_case_variants_filter("animal_status__status_type", search)
                | _build_icontains_multi_filter("rshn_tag", search)
                | _build_case_variants_filter("place__sheepfold", search)
            )
            
            queryset = queryset.filter(search_filter)
        
        return self.apply_extended_list_filters(queryset)

    def get_object(self):
        tag_number = self.kwargs["pk"]
        """
        Переопределяем метод, чтобы искать объект по `tag_number`, а не по `pk`.
        """
        return Sheep.objects.get(tag__tag_number=tag_number)

    @action(detail=True, methods=["post"], url_path="add_lambing")
    def add_lambing(self, request, pk=None):
        sheep = self.get_object()
        maker = Maker.objects.get(tag__tag_number=request.data.get("maker_id"))
        lambing = sheep.add_lambing(
            maker=maker,
            actual_lambing_date=request.data.get("actual_lambing_date"),
            lambs_data=request.data.get("lambs_data"),
        )
        return Response(LambingSerializer(lambing).data)

    @action(detail=True, methods=["get"], url_path="family_tree")
    def family_tree(self, request, pk=None):
        sheep = self.get_object()
        data = {
            "animal": SheepSerializer(sheep).data,
            "mother": SheepSerializer(sheep.mother.sheep_set.first()).data if sheep.mother and hasattr(sheep.mother, 'sheep_set') and sheep.mother.sheep_set.exists() else None,
            "father": MakerSerializer(sheep.father.maker_set.first()).data if sheep.father and hasattr(sheep.father, 'maker_set') and sheep.father.maker_set.exists() else None,
        }
        return Response(data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["patch"], url_path="update_parents")
    def update_parents(self, request, pk=None):
        sheep = self.get_object()
        
        # Сохраняем старые значения для лога
        old_mother = sheep.mother
        old_father = sheep.father

        mother_tag_number = request.data.get("mother_tag_number")
        father_tag_number = request.data.get("father_tag_number")
        
        # Список изменений для лога
        changes = []

        # Обработка мамы
        if "mother_tag_number" in request.data:
            mother_tag_number = mother_tag_number.strip() if mother_tag_number else ""
            
            if mother_tag_number and ' ' in mother_tag_number:
                return Response(
                    {"error": "Номер бирки матери не должен содержать пробелы"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            
            if sheep.mother != mother_tag_number:
                old_mother_str = old_mother if old_mother else 'Не указана'
                new_mother_str = mother_tag_number if mother_tag_number else 'Не указана'
                changes.append(f"Мать: {old_mother_str} → {new_mother_str}")
            
            sheep.mother = mother_tag_number if mother_tag_number else None

        # Обработка папы
        if "father_tag_number" in request.data:
            father_tag_number = father_tag_number.strip() if father_tag_number else ""
            
            if father_tag_number and ' ' in father_tag_number:
                return Response(
                    {"error": "Номер бирки отца не должен содержать пробелы"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            
            if sheep.father != father_tag_number:
                old_father_str = old_father if old_father else 'Не указан'
                new_father_str = father_tag_number if father_tag_number else 'Не указан'
                changes.append(f"Отец: {old_father_str} → {new_father_str}")
            
            sheep.father = father_tag_number if father_tag_number else None

        sheep.save()
        
        # Создаем лог изменений
        if changes:
            from .models_user_log import UserActionLog
            from django.contrib.auth.models import AnonymousUser
            import pytz
            
            if not isinstance(request.user, AnonymousUser):
                moscow_tz = pytz.timezone('Europe/Moscow')
                
                changes_text = "; ".join(changes)
                UserActionLog.objects.create(
                    user=request.user,
                    action_type="Обновление родителей",
                    object_type="Овцематка",
                    object_id=sheep.tag.tag_number,
                    description=f"Изменения родителей: {changes_text}"
                )

        return Response(
            {"success": "Parents updated successfully"}, status=status.HTTP_200_OK
        )

    @action(detail=True, methods=["get"], url_path="children")
    def children(self, request, pk=None):
        children = self.get_analytics_children()
        # Применяем пагинацию
        page = self.paginate_queryset(children)
        if page is not None:
            serializer = SheepChildSerializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        return Response(SheepChildSerializer(children, many=True).data)

    @action(detail=True, methods=["get"], url_path="status_history")
    def status_history(self, request, pk=None):
        sheep = self.get_object()
        status_history = StatusHistory.objects.filter(tag=sheep.tag).order_by("-change_date", "-id")
        # Применяем пагинацию
        page = self.paginate_queryset(status_history)
        if page is not None:
            serializer = StatusHistorySerializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        return Response(StatusHistorySerializer(status_history, many=True).data)

    @action(detail=True, methods=["get"], url_path="place_history")
    def place_history(self, request, pk=None):
        sheep = self.get_object()
        place_movements = PlaceMovement.objects.filter(tag=sheep.tag).order_by("-created_at")
        # Применяем пагинацию
        page = self.paginate_queryset(place_movements)
        if page is not None:
            serializer = PlaceMovementSerializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        return Response(PlaceMovementSerializer(place_movements, many=True).data)

    @action(detail=True, methods=["get"], url_path="weight_history")
    def weight_history(self, request, pk=None):
        sheep = self.get_object()
        history = WeightRecord.objects.filter(
            tag__tag_number=sheep.tag.tag_number
        ).order_by("-weight_date")
        serializer = WeightRecordSerializer(history, many=True)
        return Response(serializer.data)

    @action(detail=True, methods=["get"], url_path="vet_history")
    def vet_history(self, request, pk=None):
        sheep = self.get_object()
        vet_history = (
            Veterinary.objects.filter(tag__tag_number=sheep.tag.tag_number)
            .select_related("veterinary_care")
            .order_by("-date_of_care")
        )
        # Применяем пагинацию
        page = self.paginate_queryset(vet_history)
        if page is not None:
            serializer = VeterinarySerializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = VeterinarySerializer(vet_history, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["get"], url_path="current_vet_treatments")
    def current_vet_treatments(self, request, pk=None):
        """
        Получаем текущие ветобработки для отслеживания (не бессрочные и не скрытые).
        """
        sheep = self.get_object()
        current_treatments = (
            Veterinary.objects.filter(
                tag__tag_number=sheep.tag.tag_number,
                duration_days__gt=0,  # Не бессрочные
                is_hidden=False  # Не скрытые
            )
            .select_related("veterinary_care")
            .order_by("-date_of_care")
        )
        
        serializer = VeterinarySerializer(current_treatments, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"], url_path="hide_vet_treatment")
    def hide_vet_treatment(self, request, pk=None):
        """
        Скрыть ветобработку из отслеживания.
        """
        try:
            treatment_id = request.data.get('treatment_id')
            if not treatment_id:
                return Response(
                    {"error": "Не указан ID ветобработки"}, 
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            sheep = self.get_object()
            treatment = Veterinary.objects.get(
                id=treatment_id,
                tag__tag_number=sheep.tag.tag_number
            )
            
            treatment.is_hidden = True
            treatment.save()
            
            return Response(
                {"success": "Ветобработка скрыта из отслеживания"}, 
                status=status.HTTP_200_OK
            )
        except Veterinary.DoesNotExist:
            return Response(
                {"error": "Ветобработка не найдена"}, 
                status=status.HTTP_404_NOT_FOUND
            )
        except Exception as e:
            return Response(
                {"error": str(e)}, 
                status=status.HTTP_400_BAD_REQUEST
            )

    @action(detail=True, methods=["post"], url_path="restore")
    def restore(self, request, pk=None):
        """Восстановление овцематки из архива"""
        sheep = self.get_object()
        
        # Сохраняем старый статус для лога
        old_status = sheep.animal_status
        
        # Получаем ID статуса из запроса
        status_id = request.data.get('status_id')
        
        try:
            if status_id:
                # Используем выбранный статус
                selected_status = Status.objects.get(id=status_id)
                status_error = get_animal_status_validation_error(selected_status, "Sheep")
                if status_error:
                    return Response(
                        {"error": status_error},
                        status=status.HTTP_400_BAD_REQUEST
                    )
                sheep.animal_status = selected_status
            else:
                # Находим безопасный рабочий статус по новой логике
                active_status = _get_status_by_name(STATUS_NOT_INSEMINATED)
                if not active_status:
                    active_status = _get_first_allowed_restore_status("Sheep")
                
                if active_status:
                    sheep.animal_status = active_status
            
            sheep.is_archived = False
            sheep.save()
            _remove_animal_from_archive_act(sheep)
            
            # Создаем лог восстановления
            from .models_user_log import UserActionLog
            from django.contrib.auth.models import AnonymousUser
            import pytz
            
            if not isinstance(request.user, AnonymousUser):
                moscow_tz = pytz.timezone('Europe/Moscow')
                
                old_status_name = old_status.status_type if old_status else 'Неизвестно'
                new_status_name = sheep.animal_status.status_type if sheep.animal_status else 'Неизвестно'
                
                UserActionLog.objects.create(
                    user=request.user,
                    action_type="Восстановление из архива",
                    object_type="Овцематка",
                    object_id=sheep.tag.tag_number,
                    description=f"Восстановлен из архива: {old_status_name} → {new_status_name}"
                )
            
            return Response({"success": "Sheep restored from archive"}, status=status.HTTP_200_OK)
        except Status.DoesNotExist:
            return Response(
                {"error": "Выбранный статус не найден"}, 
                status=status.HTTP_400_BAD_REQUEST
            )
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=["get"], url_path="api")
    def retrieve_api(self, request, pk=None):
        sheep = self.get_object()
        serializer = self.get_serializer(sheep)
        return Response(serializer.data)


def _get_status_by_name(status_name):
    return get_status_by_name(status_name)


def _get_required_status(status_name):
    return get_required_status(status_name)


def _get_first_allowed_restore_status(animal_type):
    allowed_status_names = get_allowed_active_status_names_for_animal_type(animal_type) or set()
    if not allowed_status_names:
        return None
    return (
        Status.objects.filter(status_type__in=allowed_status_names)
        .exclude(status_type__in=ARCHIVE_STATUS_NAMES)
        .exclude(status_type__iexact="Брак")
        .order_by("status_type")
        .first()
    )


def _set_animal_status(animal, status_obj):
    return set_animal_status(animal, status_obj)


def _parse_iso_date(value, field_label):
    if not value:
        raise ValueError(f"Необходимо указать {field_label}")
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError(f"Неверный формат поля «{field_label}». Используйте YYYY-MM-DD") from exc


def _find_mother_by_tag(tag_number):
    try:
        return Sheep.objects.get(tag__tag_number=tag_number), "sheep"
    except Sheep.DoesNotExist:
        try:
            return Ewe.objects.get(tag__tag_number=tag_number), "ewe"
        except Ewe.DoesNotExist:
            return None, None


def _find_father_by_tag(tag_number):
    try:
        return Maker.objects.get(tag__tag_number=tag_number), "maker"
    except Maker.DoesNotExist:
        try:
            return Ram.objects.get(tag__tag_number=tag_number), "ram"
        except Ram.DoesNotExist:
            return None, None


def _active_group_father_filter(father, father_type):
    if father_type == "maker":
        return Q(maker=father)
    return Q(ram=father)


def _active_group_mother_filter(mother, mother_type):
    if mother_type == "sheep":
        return Q(sheep=mother)
    return Q(ewes=mother)


def _active_lambing_mother_filter(mother, mother_type):
    if mother_type == "sheep":
        return Q(sheep=mother)
    return Q(ewe=mother)


def _active_group_at_place(place, exclude_group_id=None):
    if not place:
        return None

    queryset = (
        LambingGroup.objects.filter(is_active=True)
        .select_related("maker__tag", "maker__place", "ram__tag", "ram__place")
        .filter(Q(maker__place=place) | Q(ram__place=place)
                | Q(maker__isnull=True, ram__isnull=True, place=place))
    )
    if exclude_group_id:
        queryset = queryset.exclude(pk=exclude_group_id)
    return queryset.first()


def _format_group_place_conflict(group, place):
    father_tag = group.get_father_tag() or "-"
    return (
        f"В выбранной овчарне уже есть активная группа "
        f"№{group.id} с отцом {father_tag}: {place.sheepfold}"
    )


def _move_animal_to_place_with_history(animal, target_place):
    if not animal or not target_place or animal.place_id == target_place.id:
        return False

    old_place = animal.place
    animal.place = target_place
    animal.save(update_fields=["place"])
    if animal.tag:
        PlaceMovement.objects.create(
            tag=animal.tag,
            old_place=old_place,
            new_place=target_place,
        )
    return True


def _move_group_animals_to_place(father, mothers, target_place):
    moved_count = 0
    animals = [father] + [mother for mother, _ in mothers]
    for animal in animals:
        if _move_animal_to_place_with_history(animal, target_place):
            moved_count += 1
    return moved_count


def _get_group_statuses():
    return get_group_statuses()


def _filter_groups_by_placement_date(queryset, date_from=None, date_to=None):
    if not (date_from or date_to):
        return queryset
    queryset = queryset.filter(Q(maker__isnull=False) | Q(ram__isnull=False)).annotate(
        _placement=Coalesce('father_placement_date', 'placement_date'),
    )
    if date_from:
        queryset = queryset.filter(_placement__gte=date_from)
    if date_to:
        queryset = queryset.filter(_placement__lte=date_to)
    return queryset


def _lock_reproduction_animal(animal):
    return type(animal).objects.select_for_update(of=("self",)).select_related(
        "tag", "place", "animal_status",
    ).get(pk=animal.pk)


def _record_group_father(group, user=None):
    father = group.get_father()
    if not father:
        return None
    current = group.father_history.filter(removal_date__isnull=True).first()
    if current:
        return current
    return group.father_history.create(
        father_tag=father.tag, tag_number=father.tag.tag_number,
        display_name=father.get_display_name() if isinstance(father, Maker) else father.tag.tag_number,
        father_type="maker" if isinstance(father, Maker) else "ram",
        placement_date=group.get_father_placement_date(),
        changed_by=user if user is not None and user.is_authenticated else None,
    )


class LambingGroupViewSet(viewsets.ModelViewSet):
    queryset = (
        LambingGroup.objects.all()
        .select_related("maker__tag", "ram__tag", "place", "tracked_veterinary_care")
        .prefetch_related("sheep__tag", "ewes__tag", "father_history__destination")
        .order_by("-is_active", "-placement_date", "-id")
    )
    serializer_class = LambingGroupSerializer
    permission_classes = [AllowAny]
    pagination_class = PaginationSetting

    def get_object(self):
        obj = super().get_object()
        if self.request.method in {"POST", "PUT", "PATCH", "DELETE"} and transaction.get_connection().in_atomic_block:
            return super().get_queryset().select_for_update(of=("self",)).get(pk=obj.pk)
        return obj

    def get_queryset(self):
        queryset = super().get_queryset()
        is_active = self.request.query_params.get("is_active")
        placement_date_from = self.request.query_params.get("placement_date_from")
        placement_date_to = self.request.query_params.get("placement_date_to")
        mother_tag = self.request.query_params.get("mother_tag", "").strip()
        father_tag = self.request.query_params.get("father_tag", "").strip()

        if is_active is not None:
            if is_active.lower() == "true":
                queryset = queryset.filter(is_active=True)
            elif is_active.lower() == "false":
                queryset = queryset.filter(is_active=False)

        queryset = _filter_groups_by_placement_date(
            queryset, _parse_filter_date(placement_date_from), _parse_filter_date(placement_date_to),
        )

        if mother_tag:
            queryset = queryset.filter(
                _build_case_variants_filter("sheep__tag__tag_number", mother_tag)
                | _build_case_variants_filter("ewes__tag__tag_number", mother_tag)
                | _build_icontains_multi_filter("sheep__rshn_tag", mother_tag)
                | _build_icontains_multi_filter("ewes__rshn_tag", mother_tag)
            )

        if father_tag:
            queryset = queryset.filter(
                _build_case_variants_filter("maker__tag__tag_number", father_tag)
                | _build_case_variants_filter("ram__tag__tag_number", father_tag)
                | _build_icontains_multi_filter("maker__rshn_tag", father_tag)
                | _build_icontains_multi_filter("ram__rshn_tag", father_tag)
            )

        return queryset.distinct()

    @_atomic_animal_action
    def create(self, request, *args, **kwargs):
        try:
            father_tag_number = (request.data.get("father_tag_number") or "").strip()
            # Drafts need no breeding date; this placeholder is not exposed or used for timers.
            placement_date = _parse_iso_date(
                request.data.get("placement_date") or request.data.get("start_date"),
                "дату постановки барана",
            ) if father_tag_number else timezone.localdate()
            mother_tag_numbers = request.data.get("mother_tag_numbers") or []
            note = (request.data.get("note") or "").strip()
            tracked_care = None
            if "tracked_veterinary_care_id" in request.data:
                try:
                    tracked_care = VeterinaryCare.objects.available().get(pk=request.data["tracked_veterinary_care_id"])
                except (TypeError, ValueError, VeterinaryCare.DoesNotExist):
                    return Response({"error": "Выберите действующую ветобработку для отслеживания"},
                                    status=status.HTTP_400_BAD_REQUEST)
            place_id = request.data.get("place_id") or request.data.get("target_place_id")
            target_place = None

            if place_id:
                try:
                    target_place = Place.objects.get(pk=place_id)
                except (TypeError, ValueError, Place.DoesNotExist):
                    return Response(
                        {"error": "Выбранная овчарня/отсек не найдены"},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

            if not isinstance(mother_tag_numbers, list):
                return Response(
                    {"error": "Список матерей должен быть массивом"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            mother_tag_numbers = [
                str(tag).strip()
                for tag in mother_tag_numbers
                if str(tag).strip()
            ]
            if not mother_tag_numbers:
                return Response(
                    {"error": "Необходимо выбрать хотя бы одну мать"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            father, father_type = _find_father_by_tag(father_tag_number) if father_tag_number else (None, None)
            if father_tag_number and not father:
                return Response(
                    {"error": f"Отец с биркой {father_tag_number} не найден"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            statuses, missing_statuses = _get_group_statuses()
            if missing_statuses:
                return Response(
                    {"error": "Не найдены статусы: " + ", ".join(missing_statuses)},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            if father:
                father = _lock_reproduction_animal(father)
                if father.is_archived:
                    return Response({"error": "Архивного производителя нельзя поставить в группу"}, status=400)
            if father and LambingGroup.objects.filter(is_active=True).filter(
                _active_group_father_filter(father, father_type)
            ).exists():
                return Response(
                    {"error": f"Баран {father_tag_number} уже находится в группе"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            group_place = target_place or (father.place if father else None)
            if group_place:
                group_place = Place.objects.select_for_update().get(pk=group_place.pk)
            place_conflict = _active_group_at_place(group_place)
            if place_conflict:
                return Response(
                    {"error": _format_group_place_conflict(place_conflict, group_place)},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            mothers = []
            errors = []
            seen_mothers = set()
            for mother_tag_number in sorted(mother_tag_numbers):
                normalized_tag = mother_tag_number.lower()
                if normalized_tag in seen_mothers:
                    continue
                seen_mothers.add(normalized_tag)

                mother, mother_type = _find_mother_by_tag(mother_tag_number)
                if not mother:
                    errors.append(f"Мать с биркой {mother_tag_number} не найдена")
                    continue

                mother = _lock_reproduction_animal(mother)
                if mother.is_archived:
                    errors.append(f"Мать {mother_tag_number} находится в архиве")
                    continue

                if LambingGroup.objects.filter(is_active=True).filter(
                    _active_group_mother_filter(mother, mother_type)
                ).exists():
                    errors.append(f"Мать {mother_tag_number} уже находится в группе")
                    continue

                if Lambing.objects.filter(is_active=True).filter(
                    _active_lambing_mother_filter(mother, mother_type)
                ).exists():
                    errors.append(f"У матери {mother_tag_number} уже есть активная случка")
                    continue

                mothers.append((mother, mother_type))

            if errors:
                return Response(
                    {"error": "\n".join(errors), "errors": errors},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            with transaction.atomic():
                if not father and not group_place:
                    mother_places = {mother.place_id for mother, _ in mothers}
                    if len(mother_places) == 1 and None not in mother_places:
                        group_place = Place.objects.select_for_update().get(pk=mother_places.pop())
                        conflict = _active_group_at_place(group_place)
                        if conflict:
                            return Response({"error": _format_group_place_conflict(conflict, group_place)}, status=400)
                group_data = {
                    "placement_date": placement_date,
                    "note": note,
                    "tracked_veterinary_care": tracked_care,
                    "place": group_place,
                    "father_placement_date": placement_date if father else None,
                }
                if father_type == "maker":
                    group_data["maker"] = father
                elif father_type == "ram":
                    group_data["ram"] = father

                group = LambingGroup.objects.create(**group_data)
                group.sheep.set([mother for mother, mother_type in mothers if mother_type == "sheep"])
                group.ewes.set([mother for mother, mother_type in mothers if mother_type == "ewe"])

                for mother, _ in mothers:
                    _set_animal_status(mother, statuses["mother_in_group"] if father else get_required_status(STATUS_NOT_INSEMINATED))
                _set_animal_status(father, statuses["father_in_group"])
                _record_group_father(group, request.user)

                moved_count = 0
                if target_place:
                    moved_count = _move_group_animals_to_place(father, mothers, target_place)

            try:
                from .models_user_log import UserActionLog
                from django.contrib.auth.models import AnonymousUser

                if not isinstance(request.user, AnonymousUser):
                    mother_tags = [
                        mother.tag.tag_number
                        for mother, _ in mothers
                        if mother.tag
                    ]
                    movement_text = (
                        f"; перемещено в {target_place.sheepfold}: {moved_count}"
                        if target_place
                        else ""
                    )
                    UserActionLog.objects.create(
                        user=request.user,
                        action_type="Постановка в группу",
                        object_type="Группа случки",
                        object_id=str(group.id),
                        description=(
                            f"Поставлена группа: отец {father_tag_number or 'Без производителя (черновик)'}; "
                            f"матери: {', '.join(mother_tags)}; "
                            f"дата постановки: {placement_date.strftime('%d.%m.%Y') if father else 'не задана (черновик)'}"
                            f"{movement_text}"
                        ),
                    )
            except Exception as log_error:
                print(f"Ошибка логирования постановки в группу: {log_error}")

            return Response(
                {
                    "success": "Группа создана",
                    "created_count": 1,
                    "mothers_count": len(mothers),
                    "moved_count": moved_count,
                    "group": self.get_serializer(group).data,
                },
                status=status.HTTP_201_CREATED,
            )
        except ValueError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    def _get_mother_tag_numbers_from_request(self, request):
        mother_tag_numbers = request.data.get("mother_tag_numbers") or []
        if not isinstance(mother_tag_numbers, list):
            return None, Response(
                {"error": "Список матерей должен быть массивом"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        cleaned_tags = []
        seen_tags = set()
        for tag_number in mother_tag_numbers:
            cleaned_tag = str(tag_number).strip()
            normalized_tag = cleaned_tag.lower()
            if not cleaned_tag or normalized_tag in seen_tags:
                continue
            seen_tags.add(normalized_tag)
            cleaned_tags.append(cleaned_tag)

        if not cleaned_tags:
            return None, Response(
                {"error": "Необходимо выбрать хотя бы одну мать"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return cleaned_tags, None

    def _resolve_mothers_for_group_edit(self, mother_tag_numbers):
        mothers = []
        errors = []
        for mother_tag_number in sorted(mother_tag_numbers):
            mother, mother_type = _find_mother_by_tag(mother_tag_number)
            if not mother:
                errors.append(f"Мать с биркой {mother_tag_number} не найдена")
                continue
            mothers.append((_lock_reproduction_animal(mother), mother_type))
        return mothers, errors

    def _group_contains_mother(self, group, mother, mother_type):
        if mother_type == "sheep":
            return group.sheep.filter(pk=mother.pk).exists()
        return group.ewes.filter(pk=mother.pk).exists()

    def _log_group_mothers_change(self, request, action_type, group, mother_tags, extra_description=""):
        try:
            from .models_user_log import UserActionLog
            from django.contrib.auth.models import AnonymousUser

            if isinstance(request.user, AnonymousUser):
                return

            description = (
                f"{action_type}: отец {group.get_father_tag() or '-'}; "
                f"матери: {', '.join(mother_tags)}; "
                f"дата постановки: {group.get_father_placement_date() or 'не задана (черновик)'}"
            )
            if extra_description:
                description = f"{description}; {extra_description}"

            UserActionLog.objects.create(
                user=request.user,
                action_type=action_type,
                object_type="Группа случки",
                object_id=str(group.id),
                description=description,
            )
        except Exception as log_error:
            print(f"Ошибка логирования изменения состава группы: {log_error}")

    @action(detail=True, methods=["post"], url_path="add-mothers")
    @_atomic_animal_action
    def add_mothers(self, request, pk=None):
        try:
            group = self.get_object()
            if not group.is_active:
                return Response(
                    {"error": "Нельзя добавлять матерей в уже снятую группу"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            mother_tag_numbers, error_response = self._get_mother_tag_numbers_from_request(request)
            if error_response:
                return error_response

            statuses, missing_statuses = _get_group_statuses()
            if missing_statuses:
                return Response(
                    {"error": "Не найдены статусы: " + ", ".join(missing_statuses)},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            mothers, errors = self._resolve_mothers_for_group_edit(mother_tag_numbers)
            for mother, mother_type in mothers:
                mother_tag = mother.tag.tag_number if mother.tag else "-"
                if mother.is_archived:
                    errors.append(f"Мать {mother_tag} находится в архиве")
                    continue
                if self._group_contains_mother(group, mother, mother_type):
                    errors.append(f"Мать {mother_tag} уже находится в этой группе")
                    continue

                if LambingGroup.objects.filter(is_active=True).exclude(pk=group.pk).filter(
                    _active_group_mother_filter(mother, mother_type)
                ).exists():
                    errors.append(f"Мать {mother_tag} уже находится в другой активной группе")
                    continue

                if Lambing.objects.filter(is_active=True).filter(
                    _active_lambing_mother_filter(mother, mother_type)
                ).exists():
                    errors.append(f"У матери {mother_tag} уже есть активная случка")
                    continue

            if errors:
                return Response(
                    {"error": "\n".join(errors), "errors": errors},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            with transaction.atomic():
                for mother, mother_type in mothers:
                    if mother_type == "sheep":
                        group.sheep.add(mother)
                    else:
                        group.ewes.add(mother)
                    _set_animal_status(mother, get_required_status(STATUS_NOT_INSEMINATED) if group.is_draft else statuses["mother_in_group"])

            mother_tags = [mother.tag.tag_number for mother, _ in mothers if mother.tag]
            self._log_group_mothers_change(
                request,
                "Добавление матерей в группу",
                group,
                mother_tags,
                "дата постановки для добавленных матерей совпадает с датой группы",
            )

            return Response(
                {
                    "success": "Матери добавлены в группу",
                    "added_count": len(mothers),
                    "group": self.get_serializer(group).data,
                },
                status=status.HTTP_200_OK,
            )
        except Exception as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=["post"], url_path="remove-mothers")
    @_atomic_animal_action
    def remove_mothers(self, request, pk=None):
        try:
            group = self.get_object()
            if not group.is_active:
                return Response(
                    {"error": "Нельзя убирать матерей из уже снятой группы"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            mother_tag_numbers, error_response = self._get_mother_tag_numbers_from_request(request)
            if error_response:
                return error_response

            mothers, errors = self._resolve_mothers_for_group_edit(mother_tag_numbers)
            for mother, mother_type in mothers:
                mother_tag = mother.tag.tag_number if mother.tag else "-"
                if not self._group_contains_mother(group, mother, mother_type):
                    errors.append(f"Мать {mother_tag} не находится в этой группе")

            if errors:
                return Response(
                    {"error": "\n".join(errors), "errors": errors},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            current_mothers_count = group.sheep.count() + group.ewes.count()
            if current_mothers_count - len(mothers) < 1:
                return Response(
                    {"error": "В группе должна остаться хотя бы одна мать"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            with transaction.atomic():
                for mother, mother_type in mothers:
                    if mother_type == "sheep":
                        group.sheep.remove(mother)
                    else:
                        group.ewes.remove(mother)

            mother_tags = [mother.tag.tag_number for mother, _ in mothers if mother.tag]
            self._log_group_mothers_change(
                request,
                "Удаление матерей из группы",
                group,
                mother_tags,
                "записи случек не создавались",
            )

            return Response(
                {
                    "success": "Матери убраны из группы",
                    "removed_count": len(mothers),
                    "group": self.get_serializer(group).data,
                },
                status=status.HTTP_200_OK,
            )
        except Exception as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=["post"], url_path="set-father")
    @_atomic_animal_action
    def set_father(self, request, pk=None):
        try:
            group = self.get_object()
            if not group.is_active or group.removal_date or group.lambings.exists():
                return Response({"error": "Производителя можно менять только в действующей группе до снятия"}, status=400)
            old_father = group.get_father()
            old_tag = group.get_father_tag()
            old_date = group.get_father_placement_date()
            if "expected_father_tag" in request.data and (request.data["expected_father_tag"] or None) != old_tag:
                return Response({"error": "Производитель уже изменён. Обновите список групп"}, status=409)
            if "expected_placement_date" in request.data and (request.data["expected_placement_date"] or None) != (old_date.isoformat() if old_date else None):
                return Response({"error": "Дата постановки уже изменена. Обновите список групп"}, status=409)
            placed = _parse_iso_date(request.data.get("father_placement_date"), "дату постановки барана")
            if old_date and placed < old_date:
                return Response({"error": "Новая дата не может быть раньше предыдущей постановки барана"}, status=400)
            if placed > timezone.localdate():
                return Response({"error": "Дата постановки барана не может быть в будущем"}, status=400)
            father, father_type = _find_father_by_tag(str(request.data.get("father_tag_number") or "").strip())
            if not father:
                return Response({"error": "Выберите существующего производителя/баранчика"}, status=400)
            for animal in sorted([a for a in (old_father, father) if a], key=lambda a: (type(a).__name__, a.pk)):
                _lock_reproduction_animal(animal)
            father = _lock_reproduction_animal(father)
            if father.is_archived:
                return Response({"error": "Архивного производителя нельзя поставить в группу"}, status=400)
            if LambingGroup.objects.filter(is_active=True).exclude(pk=group.pk).filter(_active_group_father_filter(father, father_type)).exists():
                return Response({"error": "Производитель уже находится в другой группе"}, status=400)
            replacing = bool(old_father and old_father.tag_id != father.tag_id)
            destination = None
            if replacing:
                try:
                    destination = Place.objects.get(pk=request.data.get("old_father_place_id"))
                except (Place.DoesNotExist, TypeError, ValueError):
                    return Response({"error": "Укажите, куда перевести текущего производителя"}, status=400)
            group_place = group.place or get_group_place(group)
            if not group_place:
                places = {a.place_id for a in group.get_mothers()}
                if len(places) == 1 and None not in places:
                    group_place = Place.objects.get(pk=places.pop())
            group_place = group_place or father.place
            if group_place:
                group_place = Place.objects.select_for_update().get(pk=group_place.pk)
            conflict = _active_group_at_place(group_place, exclude_group_id=group.pk)
            if conflict:
                return Response({"error": _format_group_place_conflict(conflict, group_place)}, status=400)
            if replacing and group_place and destination.pk == group_place.pk:
                return Response({"error": "Прежнего производителя нужно перевести в другой отсек"}, status=400)
            mothers = [_lock_reproduction_animal(a) for a in group.get_mothers()]
            if not mothers or any(a.is_archived for a in mothers):
                return Response({"error": "В группе должны быть активные матери. Уберите архивных животных из состава"}, status=400)
            statuses, missing = _get_group_statuses()
            if missing:
                return Response({"error": "Не найдены статусы: " + ", ".join(missing)}, status=400)
            if old_tag == father.tag.tag_number and old_date == placed:
                return Response({"success": "Производитель и дата не изменились", "group": self.get_serializer(group).data})
            if old_father:
                stint = _record_group_father(group, request.user)
                stint.removal_date, stint.destination = placed, destination
                stint.save(update_fields=["removal_date", "destination"])
            if replacing:
                _set_animal_status(old_father, statuses["father_after_removal"])
                _move_animal_to_place_with_history(old_father, destination)
            group.maker = father if father_type == "maker" else None
            group.ram = father if father_type == "ram" else None
            group.placement_date = group.father_placement_date = placed
            group.place = group_place
            group.save(update_fields=["maker", "ram", "placement_date", "father_placement_date", "place"])
            _set_animal_status(father, statuses["father_in_group"])
            _move_animal_to_place_with_history(father, group_place)
            for mother in mothers:
                _set_animal_status(mother, statuses["mother_in_group"])
            _record_group_father(group, request.user)
            group._prefetched_objects_cache = {}
            self._log_group_mothers_change(
                request, "Смена производителя в группе" if old_father else "Добавление производителя в группу",
                group, [a.tag.tag_number for a in mothers],
                f"производитель: {old_tag or 'черновик'} → {father.tag.tag_number}; "
                f"дата постановки барана: {old_date or '-'} → {placed}; "
                f"прежний производитель переведён: {destination or '-'}",
            )
            return Response({"success": "Производитель сохранён", "group": self.get_serializer(group).data})
        except (ValueError, DjangoValidationError) as exc:
            return Response({"error": str(exc)}, status=400)

    @action(detail=True, methods=["post"], url_path="remove-father")
    @_atomic_animal_action
    def remove_father(self, request, pk=None):
        try:
            group = self.get_object()
            if not group.is_active:
                return Response(
                    {"error": "Эта группа уже снята"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            removal_date = _parse_iso_date(
                request.data.get("removal_date"),
                "дату снятия барана",
            )
            removal_note = (request.data.get("note") or "").strip()

            statuses, missing_statuses = _get_group_statuses()
            if missing_statuses:
                return Response(
                    {"error": "Не найдены статусы: " + ", ".join(missing_statuses)},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            father = group.get_father()
            if not father:
                return Response(
                    {"error": "У группы не найден отец"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if removal_date < group.get_father_placement_date():
                return Response({"error": "Дата снятия не может быть раньше постановки барана"}, status=400)

            mothers = []
            for mother in group.sheep.all():
                mothers.append((mother, "sheep"))
            for mother in group.ewes.all():
                mothers.append((mother, "ewe"))

            if not mothers:
                return Response(
                    {"error": "В группе нет матерей"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            created_lambings = []
            with transaction.atomic():
                list(Tag.objects.select_for_update().filter(
                    pk__in=[father.tag_id, *(mother.tag_id for mother, _ in mothers)],
                ).order_by("pk"))
                stint = _record_group_father(group, request.user)
                stint.removal_date = removal_date
                stint.save(update_fields=["removal_date"])
                group.removal_date = removal_date
                group.is_active = False
                if removal_note:
                    group.note = f"{group.note}\n{removal_note}" if group.note else removal_note
                group.save(update_fields=["removal_date", "is_active", "note"])

                for mother, mother_type in mothers:
                    mother.refresh_from_db(fields=["is_archived", "animal_status"])
                    if mother.is_archived or (
                        mother.animal_status and mother.animal_status.status_type in ARCHIVE_STATUS_NAMES
                    ):
                        continue
                    lambing_data = {
                        "start_date": removal_date,
                        "planned_lambing_date": planned_lambing_date_from_placement(group.get_father_placement_date()),
                        "source_group": group,
                        "tracked_veterinary_care": group.tracked_veterinary_care,
                        "tracked_veterinary_from_date": group.get_father_placement_date(),
                        "father_placement_date": group.get_father_placement_date(),
                        "note": group.note or "",
                        "is_active": True,
                    }
                    if mother_type == "sheep":
                        lambing_data["sheep"] = mother
                    else:
                        lambing_data["ewe"] = mother

                    if group.maker_id:
                        lambing_data["maker"] = group.maker
                    else:
                        lambing_data["ram"] = group.ram

                    lambing = Lambing(**lambing_data)
                    lambing._skip_parent_status_on_create = True
                    lambing.save()
                    created_lambings.append(lambing)
                    _set_animal_status(mother, statuses["mother_after_removal"])

                _set_animal_status(father, statuses["father_after_removal"])

            try:
                from .models_user_log import UserActionLog
                from django.contrib.auth.models import AnonymousUser

                if not isinstance(request.user, AnonymousUser):
                    mother_tags = [
                        mother.tag.tag_number
                        for mother, _ in mothers
                        if mother.tag
                    ]
                    UserActionLog.objects.create(
                        user=request.user,
                        action_type="Снятие барана из группы",
                        object_type="Группа случки",
                        object_id=str(group.id),
                        description=(
                            f"Снят баран {group.get_father_tag() or '-'}; "
                            f"матери: {', '.join(mother_tags)}; "
                            f"дата снятия: {removal_date.strftime('%d.%m.%Y')}; "
                            f"создано случек: {len(created_lambings)}"
                        ),
                    )
            except Exception as log_error:
                print(f"Ошибка логирования снятия барана из группы: {log_error}")

            return Response(
                {
                    "success": "Баран снят из группы",
                    "created_lambings_count": len(created_lambings),
                    "group": self.get_serializer(group).data,
                },
                status=status.HTTP_200_OK,
            )
        except ValueError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=False, methods=["get"], url_path="by-animal")
    def by_animal(self, request):
        animal_type = request.query_params.get("animal_type")
        tag_number = request.query_params.get("tag_number")
        if not animal_type or not tag_number:
            return Response(
                {"error": "Необходимо указать animal_type и tag_number"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            if animal_type == "sheep":
                animal = Sheep.objects.get(tag__tag_number=tag_number)
                groups = self.get_queryset().filter(sheep=animal)
            elif animal_type == "ewe":
                animal = Ewe.objects.get(tag__tag_number=tag_number)
                groups = self.get_queryset().filter(ewes=animal)
            else:
                return Response(
                    {"error": "Неподдерживаемый тип животного"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            serializer = self.get_serializer(groups.distinct(), many=True)
            return Response(serializer.data, status=status.HTTP_200_OK)
        except (Sheep.DoesNotExist, Ewe.DoesNotExist):
            return Response({"error": "Животное не найдено"}, status=status.HTTP_404_NOT_FOUND)

    @action(detail=False, methods=["get"], url_path="by-father")
    def by_father(self, request):
        animal_type = request.query_params.get("animal_type")
        tag_number = request.query_params.get("tag_number")
        if not animal_type or not tag_number:
            return Response(
                {"error": "Необходимо указать animal_type и tag_number"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            if animal_type == "maker":
                animal = Maker.objects.get(tag__tag_number=tag_number)
                groups = self.get_queryset().filter(maker=animal)
            elif animal_type == "ram":
                animal = Ram.objects.get(tag__tag_number=tag_number)
                groups = self.get_queryset().filter(ram=animal)
            else:
                return Response(
                    {"error": "Неподдерживаемый тип животного для роли отца"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            serializer = self.get_serializer(groups.distinct(), many=True)
            return Response(serializer.data, status=status.HTTP_200_OK)
        except (Maker.DoesNotExist, Ram.DoesNotExist):
            return Response({"error": "Животное не найдено"}, status=status.HTTP_404_NOT_FOUND)


class LambingViewSet(viewsets.ModelViewSet):
    queryset = Lambing.objects.select_related(
        'sheep__tag', 'ewe__tag', 'maker__tag', 'ram__tag', 'source_group', 'tracked_veterinary_care'
    ).order_by('-start_date')
    serializer_class = LambingSerializer
    permission_classes = [AllowAny]
    filter_backends = [DjangoFilterBackend, SearchFilter]
    search_fields = ['^sheep__tag__tag_number', '^ewe__tag__tag_number', '^maker__tag__tag_number', '^ram__tag__tag_number']
    pagination_class = PaginationSetting

    def _get_locked_lambing(self):
        lambing = self.get_object()
        parent_tag_ids = [
            parent.tag_id
            for parent in (lambing.get_mother(), lambing.get_father())
            if parent is not None
        ]
        # Retagging also locks tags first. Keep the same order before changing parents.
        list(Tag.objects.select_for_update().filter(pk__in=parent_tag_ids).order_by("pk"))
        return Lambing.objects.select_for_update().get(pk=lambing.pk)

    def get_queryset(self):
        """Фильтрация по активности окота и датам"""
        queryset = super().get_queryset()
        is_active = self.request.query_params.get('is_active', None)
        start_date_from = self.request.query_params.get('start_date_from', None)
        start_date_to = self.request.query_params.get('start_date_to', None)
        planned_date_from = self.request.query_params.get('planned_date_from', None)
        planned_date_to = self.request.query_params.get('planned_date_to', None)
        mother_tag = self.request.query_params.get('mother_tag', '').strip()
        father_tag = self.request.query_params.get('father_tag', '').strip()
        
        if is_active is not None:
            if is_active.lower() == 'true':
                queryset = queryset.filter(is_active=True)
            elif is_active.lower() == 'false':
                queryset = queryset.filter(is_active=False)
        
        # Фильтрация по диапазону дат начала окота
        if start_date_from:
            try:
                from_date = datetime.strptime(start_date_from, '%Y-%m-%d').date()
                queryset = queryset.filter(start_date__gte=from_date)
            except ValueError:
                pass  # Игнорируем неверный формат даты
        
        if start_date_to:
            try:
                to_date = datetime.strptime(start_date_to, '%Y-%m-%d').date()
                queryset = queryset.filter(start_date__lte=to_date)
            except ValueError:
                pass  # Игнорируем неверный формат даты
        
        # Фильтрация по диапазону дат планового окота
        if planned_date_from:
            try:
                from_date = datetime.strptime(planned_date_from, '%Y-%m-%d').date()
                queryset = queryset.filter(planned_lambing_date__gte=from_date)
            except ValueError:
                pass  # Игнорируем неверный формат даты
        
        if planned_date_to:
            try:
                to_date = datetime.strptime(planned_date_to, '%Y-%m-%d').date()
                queryset = queryset.filter(planned_lambing_date__lte=to_date)
            except ValueError:
                pass  # Игнорируем неверный формат даты

        # Фильтрация по биркам матери и отца (без учета регистра)
        def build_case_variants_q(field_name, value):
            return _build_case_variants_filter(field_name, value)

        if mother_tag:
            mother_filter = (
                build_case_variants_q('sheep__tag__tag_number', mother_tag) |
                build_case_variants_q('ewe__tag__tag_number', mother_tag) |
                _build_icontains_multi_filter('sheep__rshn_tag', mother_tag) |
                _build_icontains_multi_filter('ewe__rshn_tag', mother_tag) |
                build_case_variants_q('mother_tag_text', mother_tag)
            )
            queryset = queryset.filter(mother_filter)

        if father_tag:
            father_filter = (
                build_case_variants_q('maker__tag__tag_number', father_tag) |
                build_case_variants_q('ram__tag__tag_number', father_tag) |
                _build_icontains_multi_filter('maker__rshn_tag', father_tag) |
                _build_icontains_multi_filter('ram__rshn_tag', father_tag)
            )
            queryset = queryset.filter(father_filter)
        
        return queryset

    @action(detail=True, methods=['post'], url_path='complete')
    @_atomic_animal_action
    def complete_lambing(self, request, pk=None):
        """Завершить окот (простое завершение без детей)"""
        try:
            lambing = self._get_locked_lambing()
            if not lambing.is_active:
                return Response({"error": "Окот уже завершен"}, status=status.HTTP_400_BAD_REQUEST)
            
            lambing.complete_lambing()
            
            # Создаем лог завершения окота
            try:
                from .models_user_log import UserActionLog
                from django.contrib.auth.models import AnonymousUser
                import pytz
                
                if not isinstance(request.user, AnonymousUser):
                    moscow_tz = pytz.timezone('Europe/Moscow')
                    
                    # Безопасно получаем информацию о родителях
                    mother = lambing.get_mother()
                    father = lambing.get_father()
                    mother_tag = mother.tag.tag_number if mother and mother.tag else 'Неизвестно'
                    father_tag = father.tag.tag_number if father and father.tag else 'Неизвестно'
                    
                    start_date_str = lambing.start_date.strftime('%d.%m.%Y')
                    
                    with transaction.atomic():
                        UserActionLog.objects.create(
                            user=request.user,
                            action_type="Завершение окота",
                            object_type="Окот",
                            object_id=f"{mother_tag}, {father_tag}",
                            description=f"Завершен окот: Дата начала: {start_date_str}"
                        )
            except Exception as log_error:
                # Если логирование не удалось, не прерываем основную операцию
                print(f"Ошибка логирования завершения окота: {log_error}")
            
            return Response(
                {"success": "Окот завершен"}, 
                status=status.HTTP_200_OK
            )
        except Exception as e:
            return Response(
                {"error": str(e)}, 
                status=status.HTTP_400_BAD_REQUEST
            )

    @action(detail=True, methods=['post'], url_path='complete-with-children')
    @_atomic_animal_action
    def complete_lambing_with_children(self, request, pk=None):
        """Завершить окот с созданием детей"""
        try:
            lambing = self._get_locked_lambing()
            if not lambing.is_active:
                return Response({"error": "Окот уже завершен"}, status=status.HTTP_400_BAD_REQUEST)
            
            # Получаем данные из запроса
            actual_date_str = request.data.get('actual_lambing_date')
            number_of_lambs = request.data.get('number_of_lambs', 0)
            dead_lambs_count = request.data.get('dead_lambs_count', 0)
            note = request.data.get('note', '')
            lambs_data = request.data.get('lambs', [])
            use_common_place = _is_truthy_filter_value(request.data.get('use_common_place'))
            use_common_veterinary_care = _is_truthy_filter_value(
                request.data.get('use_common_veterinary_care')
            )
            common_veterinary_note = (request.data.get('common_veterinary_note') or '').strip()
            
            if not actual_date_str:
                return Response(
                    {"error": "Необходимо указать дату фактических родов"}, 
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            # Преобразуем строку даты в объект date
            try:
                actual_date = datetime.strptime(actual_date_str, '%Y-%m-%d').date()
            except ValueError:
                return Response(
                    {"error": "Неверный формат даты. Используйте YYYY-MM-DD"}, 
                    status=status.HTTP_400_BAD_REQUEST
                )

            # Валидация числовых полей
            try:
                number_of_lambs = int(number_of_lambs)
                dead_lambs_count = int(dead_lambs_count)
            except (TypeError, ValueError):
                return Response(
                    {"error": "Количество живых и мертвых ягнят должно быть целым числом"},
                    status=status.HTTP_400_BAD_REQUEST
                )

            if number_of_lambs < 0 or dead_lambs_count < 0:
                return Response(
                    {"error": "Количество живых и мертвых ягнят не может быть отрицательным"},
                    status=status.HTTP_400_BAD_REQUEST
                )

            if not isinstance(lambs_data, list):
                return Response(
                    {"error": "Некорректный список ягнят"},
                    status=status.HTTP_400_BAD_REQUEST
                )

            common_place = None
            if use_common_place:
                common_place_id = request.data.get('common_place_id')
                if not common_place_id:
                    return Response(
                        {"error": "Выберите общую овчарню"},
                        status=status.HTTP_400_BAD_REQUEST
                    )
                try:
                    common_place = Place.objects.get(pk=common_place_id)
                except (TypeError, ValueError, Place.DoesNotExist):
                    return Response(
                        {"error": "Выбранная общая овчарня не найдена"},
                        status=status.HTTP_400_BAD_REQUEST
                    )

            def parse_veterinary_care_ids(raw_value, lamb_label):
                if raw_value in (None, '', []):
                    return []
                if isinstance(raw_value, str):
                    raw_value = [
                        part.strip()
                        for part in raw_value.split(',')
                        if part.strip()
                    ]
                if not isinstance(raw_value, list):
                    raise ValueError(f"Некорректный список ветобработок для {lamb_label}")

                parsed_ids = []
                for raw_care_id in raw_value:
                    try:
                        care_id = int(raw_care_id)
                    except (TypeError, ValueError):
                        raise ValueError(f"Некорректная ветобработка для {lamb_label}")
                    if care_id <= 0:
                        raise ValueError(f"Некорректная ветобработка для {lamb_label}")
                    if care_id not in parsed_ids:
                        parsed_ids.append(care_id)
                return parsed_ids

            all_veterinary_care_ids = set()
            try:
                common_veterinary_care_ids = parse_veterinary_care_ids(
                    request.data.get('common_veterinary_care_ids') or [],
                    "всех детей",
                )
            except ValueError as exc:
                return Response(
                    {"error": str(exc)},
                    status=status.HTTP_400_BAD_REQUEST
                )
            if use_common_veterinary_care and lambs_data and not common_veterinary_care_ids:
                return Response(
                    {"error": "Выберите общие ветобработки для детей"},
                    status=status.HTTP_400_BAD_REQUEST
                )
            all_veterinary_care_ids.update(common_veterinary_care_ids)

            for index, lamb_data in enumerate(lambs_data, start=1):
                if not isinstance(lamb_data, dict):
                    return Response(
                        {"error": f"Некорректные данные ягненка №{index}"},
                        status=status.HTTP_400_BAD_REQUEST
                    )

                try:
                    parsed_veterinary_care_ids = (
                        common_veterinary_care_ids
                        if use_common_veterinary_care
                        else parse_veterinary_care_ids(
                            lamb_data.get('veterinary_care_ids') or [],
                            f"ягненка {lamb_data.get('tag_number', index)}",
                        )
                    )
                except ValueError as exc:
                    return Response(
                        {"error": str(exc)},
                        status=status.HTTP_400_BAD_REQUEST
                    )

                all_veterinary_care_ids.update(parsed_veterinary_care_ids)

                lamb_data['_parsed_veterinary_care_ids'] = parsed_veterinary_care_ids
                if use_common_veterinary_care:
                    lamb_data['veterinary_note'] = common_veterinary_note

            veterinary_cares_by_id = VeterinaryCare.objects.available().in_bulk(all_veterinary_care_ids)
            missing_veterinary_care_ids = sorted(all_veterinary_care_ids - set(veterinary_cares_by_id.keys()))
            if missing_veterinary_care_ids:
                return Response(
                    {
                        "error": (
                            "Выбранные ветобработки не найдены или устарели: "
                            + ", ".join(str(care_id) for care_id in missing_veterinary_care_ids)
                        )
                    },
                    status=status.HTTP_400_BAD_REQUEST
                )

            # Сохраняем дату обработки как полдень, чтобы дата не смещалась при timezone-конвертации.
            lamb_veterinary_datetime = timezone.make_aware(
                datetime.combine(actual_date, datetime.min.time().replace(hour=12))
            )

            target_mother_status = _get_required_status(
                STATUS_LAMBED if number_of_lambs > 0 else STATUS_NOT_INSEMINATED
            )
            
            # Обновляем данные окота
            lambing.actual_lambing_date = actual_date
            lambing.number_of_lambs = number_of_lambs
            lambing.dead_lambs_count = dead_lambs_count
            lambing.completion_type = Lambing.COMPLETION_NORMAL
            if note:
                lambing.note = note
            lambing.is_active = False
            
            lambing.save()
            
            # Если мать - ярка, преобразуем её в овцематку после первого окота
            mother = lambing.get_mother()
            if mother and lambing.get_mother_type() == "Ярка":
                # Преобразуем ярку в овцематку (окоты переносятся автоматически в методе to_sheep)
                sheep = mother.to_sheep()
                
                # Обновляем переменную mother для дальнейшего использования
                mother = sheep

            _set_animal_status(mother, target_mother_status)
            moved_mother_to_common_place = False
            if common_place:
                moved_mother_to_common_place = _move_animal_to_place_with_history(mother, common_place)
            
            # Создаем детей, если они указаны
            created_children = []
            father = lambing.get_father()
            default_child_status = get_default_child_status()
            default_ram_child_status = _get_required_status(STATUS_FATTENING)
            created_veterinary_records_count = 0
            
            for lamb_data in lambs_data:
                try:
                    live_weight = lamb_data.get('live_weight')
                    parsed_live_weight = None
                    if live_weight not in (None, ''):
                        try:
                            parsed_live_weight = float(live_weight)
                        except (TypeError, ValueError):
                            return Response(
                                {"error": f"Неверный живой вес для ягненка {lamb_data.get('tag_number', '')}"},
                                status=status.HTTP_400_BAD_REQUEST
                            )
                        if parsed_live_weight < 0:
                            return Response(
                                {"error": f"Живой вес ягненка {lamb_data.get('tag_number', '')} не может быть отрицательным"},
                                status=status.HTTP_400_BAD_REQUEST
                            )

                    # Создаем бирку для ребенка
                    tag, created = Tag.objects.get_or_create(
                        tag_number=lamb_data['tag_number']
                    )
                    
                    if not created:
                        return Response(
                            {"error": f"Бирка {lamb_data['tag_number']} уже используется"}, 
                            status=status.HTTP_400_BAD_REQUEST
                        )
                    
                    # Определяем тип животного и создаем его
                    if lamb_data['gender'] == 'male':
                        # Создаем баранчика
                        child = Ram.objects.create(
                            tag=tag,
                            birth_date=actual_date,
                            mother=mother.tag if mother else None,
                            father=father.tag if father else None,
                            animal_status=default_ram_child_status,
                            place_id=common_place.id if common_place else lamb_data.get('place_id'),
                            note=lamb_data.get('note', '')
                        )
                        tag.animal_type = 'Ram'
                    else:
                        selected_child_status = default_child_status
                        if lamb_data.get('animal_status_id'):
                            selected_child_status = Status.objects.filter(
                                pk=lamb_data.get('animal_status_id')
                            ).first()
                            if not selected_child_status:
                                return Response(
                                    {"error": f"Статус для ярки {lamb_data['tag_number']} не найден"},
                                    status=status.HTTP_400_BAD_REQUEST
                                )

                            status_error = get_animal_status_validation_error(
                                selected_child_status,
                                "Ewe",
                            )
                            if status_error:
                                return Response(
                                    {"error": f"Некорректный статус для ярки {lamb_data['tag_number']}: {status_error}"},
                                    status=status.HTTP_400_BAD_REQUEST
                                )

                        # Создаем ярку
                        child = Ewe.objects.create(
                            tag=tag,
                            birth_date=actual_date,
                            mother=mother.tag if mother else None,
                            father=father.tag if father else None,
                            animal_status=selected_child_status,
                            place_id=common_place.id if common_place else lamb_data.get('place_id'),
                            note=lamb_data.get('note', '')
                        )
                        tag.animal_type = 'Ewe'
                    
                    tag.save()

                    # Если передан живой вес, сразу создаем запись взвешивания
                    if parsed_live_weight is not None:
                        weight_record = WeightRecord.objects.create(
                            tag=tag,
                            weight=round(parsed_live_weight, 1),
                            weight_date=actual_date,
                        )
                        child.weight_records.add(weight_record)

                    child_veterinary_records_count = 0
                    veterinary_note = (lamb_data.get('veterinary_note') or '').strip()
                    for care_id in lamb_data.get('_parsed_veterinary_care_ids', []):
                        veterinary_care = veterinary_cares_by_id[care_id]
                        veterinary_record = Veterinary.objects.create(
                            tag=tag,
                            veterinary_care=veterinary_care,
                            date_of_care=lamb_veterinary_datetime,
                            duration_days=veterinary_care.default_duration_days,
                            comments=veterinary_note,
                        )
                        child.veterinary_history.add(veterinary_record)
                        child_veterinary_records_count += 1

                    created_veterinary_records_count += child_veterinary_records_count

                    created_children.append({
                        'tag_number': tag.tag_number,
                        'type': tag.animal_type,
                        'gender': lamb_data['gender'],
                        'veterinary_records_count': child_veterinary_records_count,
                    })
                    
                except Exception as child_error:
                    return Response(
                        {"error": f"Ошибка создания ягненка {lamb_data['tag_number']}: {str(child_error)}"}, 
                        status=status.HTTP_400_BAD_REQUEST
                    )
            
            # Создаем лог завершения окота с детьми
            try:
                from .models_user_log import UserActionLog
                from django.contrib.auth.models import AnonymousUser
                import pytz
                
                if not isinstance(request.user, AnonymousUser):
                    moscow_tz = pytz.timezone('Europe/Moscow')
                    
                    # Безопасно получаем информацию о родителях
                    mother = lambing.get_mother()
                    father = lambing.get_father()
                    mother_tag = mother.tag.tag_number if mother and mother.tag else 'Неизвестно'
                    father_tag = father.tag.tag_number if father and father.tag else 'Неизвестно'
                    
                    actual_date_str_formatted = actual_date.strftime('%d.%m.%Y')
                    
                    # Формируем описание с детьми
                    if created_children:
                        children_details = []
                        for child in created_children:
                            child_type = "баранчик" if child['type'] == 'Ram' else "ярка"
                            children_details.append(f"{child['tag_number']} ({child_type})")
                        children_info = f"дети: {', '.join(children_details)}"
                    else:
                        children_info = "без детей"
                    
                    with transaction.atomic():
                        UserActionLog.objects.create(
                            user=request.user,
                            action_type="Завершение окота с детьми",
                            object_type="Окот",
                            object_id=f"{mother_tag}, {father_tag}",
                            description=f"Завершен окот: Дата окота: {actual_date_str_formatted}; {children_info}"
                        )
            except Exception as log_error:
                # Если логирование не удалось, не прерываем основную операцию
                print(f"Ошибка логирования завершения окота: {log_error}")
            
            return Response({
                "success": "Окот завершен",
                "created_children": created_children,
                "created_veterinary_records_count": created_veterinary_records_count,
                "moved_mother_to_common_place": moved_mother_to_common_place,
                "lambing": LambingSerializer(lambing).data
            }, status=status.HTTP_200_OK)
            
        except Exception as e:
            return Response(
                {"error": str(e)}, 
                status=status.HTTP_400_BAD_REQUEST
            )

    @action(detail=True, methods=['post'], url_path='complete-early-failure')
    @_atomic_animal_action
    def complete_early_failure(self, request, pk=None):
        """Досрочно завершить случку/окот без создания детей и без преобразования ярки."""
        try:
            lambing = self._get_locked_lambing()
            if not lambing.is_active:
                return Response(
                    {"error": "Окот уже завершен"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            actual_date = _parse_iso_date(
                request.data.get('actual_lambing_date'),
                "дату досрочного завершения",
            )
            if lambing.planned_lambing_date and actual_date > lambing.planned_lambing_date:
                actual_date = lambing.planned_lambing_date
            note = (request.data.get('note') or '').strip()

            mother = lambing.get_mother()
            if mother:
                _set_animal_status(mother, _get_required_status(STATUS_NOT_INSEMINATED))

            note_parts = ["Досрочно завершен (неудача)"]
            if note:
                note_parts.append(note)
            old_note = (lambing.note or '').strip()
            if old_note and old_note not in note_parts:
                note_parts.append(old_note)

            lambing.actual_lambing_date = actual_date
            lambing.number_of_lambs = 0
            lambing.dead_lambs_count = 0
            lambing.completion_type = Lambing.COMPLETION_EARLY_FAILURE
            lambing.note = "\n".join(note_parts)
            lambing.is_active = False
            lambing._skip_father_status_on_complete = True
            lambing.save()

            try:
                from .models_user_log import UserActionLog
                from django.contrib.auth.models import AnonymousUser

                if not isinstance(request.user, AnonymousUser):
                    mother_tag = lambing.get_mother_tag() or 'Неизвестно'
                    father = lambing.get_father()
                    father_tag = father.tag.tag_number if father and father.tag else 'Неизвестно'
                    with transaction.atomic():
                        UserActionLog.objects.create(
                            user=request.user,
                            action_type="Досрочное завершение окота",
                            object_type="Окот",
                            object_id=f"{mother_tag}, {father_tag}",
                            description=(
                                f"Досрочно завершен окот: дата {actual_date.strftime('%d.%m.%Y')}; "
                                f"дети не создавались"
                            ),
                        )
            except Exception as log_error:
                print(f"Ошибка логирования досрочного завершения окота: {log_error}")

            return Response(
                {
                    "success": "Окот досрочно завершен",
                    "lambing": LambingSerializer(lambing).data,
                },
                status=status.HTTP_200_OK,
            )
        except ValueError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['get'], url_path='unsuccessful-insemination-warning')
    def unsuccessful_insemination_warning(self, request, pk=None):
        """Предупреждение перед фиксацией неудачного осеменения."""
        try:
            lambing = self.get_object()
            count = get_next_unsuccessful_insemination_count(lambing)
            return Response(
                {
                    "consecutive_count": count,
                    "warning": build_unsuccessful_insemination_modal_warning(count),
                },
                status=status.HTTP_200_OK,
            )
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=True, methods=['post'], url_path='complete-unsuccessful-insemination')
    @_atomic_animal_action
    def complete_unsuccessful_insemination(self, request, pk=None):
        """Завершить случку как неудачное осеменение без даты окота и без детей."""
        try:
            lambing = self._get_locked_lambing()
            if not lambing.is_active:
                return Response(
                    {"error": "Окот уже завершен"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            note = (request.data.get('note') or '').strip()
            previous_count = get_previous_unsuccessful_insemination_count(lambing)

            mother = lambing.get_mother()
            if mother:
                _set_animal_status(mother, _get_required_status(STATUS_NOT_INSEMINATED))

            if note:
                lambing.note = note
            lambing.actual_lambing_date = None
            lambing.number_of_lambs = 0
            lambing.dead_lambs_count = 0
            lambing.completion_type = Lambing.COMPLETION_UNSUCCESSFUL_INSEMINATION
            lambing.is_active = False
            lambing._skip_father_status_on_complete = True
            lambing.save()

            count = previous_count + 1
            warning = build_unsuccessful_insemination_modal_warning(count)

            try:
                from .models_user_log import UserActionLog
                from django.contrib.auth.models import AnonymousUser

                if not isinstance(request.user, AnonymousUser):
                    mother_tag = lambing.get_mother_tag() or 'Неизвестно'
                    father = lambing.get_father()
                    father_tag = father.tag.tag_number if father and father.tag else 'Неизвестно'
                    with transaction.atomic():
                        UserActionLog.objects.create(
                            user=request.user,
                            action_type="Неудачное осеменение",
                            object_type="Окот",
                            object_id=f"{mother_tag}, {father_tag}",
                            description=(
                                f"Отмечено неудачное осеменение; "
                                f"подряд: {count}; дети не создавались"
                            ),
                        )
            except Exception as log_error:
                print(f"Ошибка логирования неудачного осеменения: {log_error}")

            return Response(
                {
                    "success": "Неудачное осеменение отмечено",
                    "consecutive_count": count,
                    "warning": warning,
                    "lambing": LambingSerializer(lambing).data,
                },
                status=status.HTTP_200_OK,
            )
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

    @action(detail=False, methods=['get'], url_path='calendar')
    def calendar_data(self, request):
        """Получить данные для календаря ожидаемых родов"""
        try:
            # Получаем только активные окоты
            active_lambings = Lambing.objects.filter(is_active=True)
            
            calendar_data = {}
            for lambing in active_lambings:
                date_str = lambing.planned_lambing_date.strftime('%Y-%m-%d')
                mother = lambing.get_mother()
                father = lambing.get_father()
                
                if date_str not in calendar_data:
                    calendar_data[date_str] = []
                
                # Создаем URL для матери
                mother_url = None
                mother_tag = 'Неизвестно'
                if mother and mother.tag:
                    mother_tag = mother.tag.tag_number
                    mother_type = lambing.get_mother_type()
                    if mother_type == 'Ярка':
                        from django.urls import reverse
                        mother_url = reverse('animals:ewe-detail', kwargs={'tag_number': mother_tag})
                    elif mother_type == 'Овца':
                        from django.urls import reverse
                        mother_url = reverse('animals:sheep-detail', kwargs={'tag_number': mother_tag})
                
                # Создаем URL для отца
                father_url = None
                father_tag = 'Неизвестно'
                father_display_name = 'Неизвестно'
                if father and father.tag:
                    father_tag = father.tag.tag_number
                    father_type = lambing.get_father_type()
                    if father_type == 'Производитель':
                        from django.urls import reverse
                        father_url = reverse('animals:maker-detail', kwargs={'tag_number': father_tag})
                        father_display_name = father.get_display_name()
                    elif father_type == 'Баран':
                        from django.urls import reverse
                        father_url = reverse('animals:ram-detail', kwargs={'tag_number': father_tag})
                        father_display_name = father_tag
                
                calendar_data[date_str].append({
                    'id': lambing.id,
                    'mother_tag': mother_tag,
                    'mother_type': lambing.get_mother_type(),
                    'mother_url': mother_url,
                    'father_tag': father_tag,
                    'father_display_name': father_display_name,
                    'father_type': lambing.get_father_type(),
                    'father_url': father_url,
                    'start_date': lambing.start_date.strftime('%Y-%m-%d')
                })
            
            return Response(calendar_data, status=status.HTTP_200_OK)
        except Exception as e:
            return Response(
                {"error": str(e)}, 
                status=status.HTTP_400_BAD_REQUEST
            )

    @action(detail=False, methods=['get'], url_path='by-animal')
    def by_animal(self, request):
        """Получить окоты для конкретного животного"""
        animal_type = request.query_params.get('animal_type')
        tag_number = request.query_params.get('tag_number')
        
        if not animal_type or not tag_number:
            return Response(
                {"error": "Необходимо указать animal_type и tag_number"}, 
                status=status.HTTP_400_BAD_REQUEST
            )
        
        try:
            if animal_type == 'sheep':
                animal = Sheep.objects.get(tag__tag_number=tag_number)
                lambings = list(Lambing.objects.filter(sheep=animal).order_by('-start_date'))
            elif animal_type == 'ewe':
                animal = Ewe.objects.get(tag__tag_number=tag_number)
                lambings = list(Lambing.objects.filter(ewe=animal).order_by('-start_date'))
            else:
                return Response(
                    {"error": "Неподдерживаемый тип животного"}, 
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            serializer = self.get_serializer(lambings, many=True)
            response_data = list(serializer.data)
            _attach_live_lamb_links(lambings, response_data)
            for lambing, row in zip(lambings, response_data):
                _, mother_url = _get_mother_link_data(lambing)
                _, father_url = _get_father_link_data(lambing)
                row["mother_url"] = mother_url
                row["father_url"] = father_url
            return Response(response_data, status=status.HTTP_200_OK)
            
        except (Sheep.DoesNotExist, Ewe.DoesNotExist):
            return Response(
                {"error": "Животное не найдено"}, 
                status=status.HTTP_404_NOT_FOUND
            )
        except Exception as e:
            return Response(
                {"error": str(e)}, 
                status=status.HTTP_400_BAD_REQUEST
            )

    @action(detail=False, methods=['get'], url_path='by-father')
    def by_father(self, request):
        """Получить окоты, где животное выступает как отец"""
        animal_type = request.query_params.get('animal_type')
        tag_number = request.query_params.get('tag_number')
        
        if not animal_type or not tag_number:
            return Response(
                {"error": "Необходимо указать animal_type и tag_number"}, 
                status=status.HTTP_400_BAD_REQUEST
            )
        
        try:
            if animal_type == 'maker':
                animal = Maker.objects.get(tag__tag_number=tag_number)
                lambings = list(
                    Lambing.objects.filter(maker=animal).order_by('-is_active', '-start_date', '-id')
                )
            elif animal_type == 'ram':
                animal = Ram.objects.get(tag__tag_number=tag_number)
                lambings = list(
                    Lambing.objects.filter(ram=animal).order_by('-is_active', '-start_date', '-id')
                )
            else:
                return Response(
                    {"error": "Неподдерживаемый тип животного для роли отца"}, 
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            serializer = self.get_serializer(lambings, many=True)
            response_data = list(serializer.data)
            _attach_live_lamb_links(lambings, response_data)
            for lambing, row in zip(lambings, response_data):
                _, mother_url = _get_mother_link_data(lambing)
                row["mother_url"] = mother_url
            return Response(response_data, status=status.HTTP_200_OK)
            
        except (Maker.DoesNotExist, Ram.DoesNotExist):
            return Response(
                {"error": "Животное не найдено"}, 
                status=status.HTTP_404_NOT_FOUND
            )
        except Exception as e:
            return Response(
                {"error": str(e)}, 
                status=status.HTTP_400_BAD_REQUEST
            )

    @action(detail=False, methods=['get'], url_path='father-analytics')
    def father_analytics(self, request):
        """Показатели плодовитости и первоокотов для отца по выбранному году."""
        animal_type = request.query_params.get('animal_type')
        tag_number = request.query_params.get('tag_number')
        year_raw = request.query_params.get('year')

        if not animal_type or not tag_number:
            return Response(
                {"error": "Необходимо указать animal_type и tag_number"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            selected_year = int(year_raw) if year_raw else timezone.now().year
        except (TypeError, ValueError):
            return Response(
                {"error": "Некорректный year"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            if animal_type == 'maker':
                animal = Maker.objects.get(tag__tag_number=tag_number)
                base_qs = Lambing.objects.filter(maker=animal)
            elif animal_type == 'ram':
                animal = Ram.objects.get(tag__tag_number=tag_number)
                base_qs = Lambing.objects.filter(ram=animal)
            else:
                return Response(
                    {"error": "Неподдерживаемый тип животного для роли отца"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            completed_qs = base_qs.filter(
                is_active=False,
                actual_lambing_date__isnull=False,
            ).exclude(completion_type__in=Lambing.NON_PRODUCTIVE_COMPLETION_TYPES)
            available_years = sorted(
                {year for year in completed_qs.values_list('actual_lambing_date__year', flat=True) if year},
                reverse=True,
            )
            if selected_year not in available_years:
                available_years.append(selected_year)
                available_years = sorted(set(available_years), reverse=True)

            year_lambings = list(
                completed_qs.filter(actual_lambing_date__year=selected_year).order_by('actual_lambing_date', 'id')
            )

            live_lambs_total = 0
            dead_lambs_total = 0
            mother_keys = set()
            sheep_ids = set()
            ewe_ids = set()

            for lambing in year_lambings:
                live_lambs_total += lambing.number_of_lambs or 0
                dead_lambs_total += lambing.dead_lambs_count or 0

                if lambing.sheep_id:
                    key = ('sheep', lambing.sheep_id)
                    sheep_ids.add(lambing.sheep_id)
                elif lambing.ewe_id:
                    key = ('ewe', lambing.ewe_id)
                    ewe_ids.add(lambing.ewe_id)
                else:
                    mother_text = (lambing.mother_tag_text or '').strip().lower()
                    mother_type_text = (lambing.mother_type_text or '').strip().lower()
                    if not mother_text:
                        continue
                    key = ('text', mother_type_text, mother_text)
                mother_keys.add(key)

            mothers_count = len(mother_keys)
            all_lambs_total = live_lambs_total + dead_lambs_total
            fertility = round(all_lambs_total / mothers_count, 2) if mothers_count else None

            first_lambings_count = 0
            if year_lambings and (sheep_ids or ewe_ids):
                mother_filter = Q()
                if sheep_ids:
                    mother_filter |= Q(sheep_id__in=sheep_ids)
                if ewe_ids:
                    mother_filter |= Q(ewe_id__in=ewe_ids)

                mothers_history = Lambing.objects.filter(
                    mother_filter,
                    is_active=False,
                    actual_lambing_date__isnull=False,
                ).exclude(
                    completion_type__in=Lambing.NON_PRODUCTIVE_COMPLETION_TYPES
                ).order_by('actual_lambing_date', 'id')

                first_lambing_id_by_mother = {}
                for lambing in mothers_history:
                    if lambing.sheep_id:
                        mother_key = ('sheep', lambing.sheep_id)
                    elif lambing.ewe_id:
                        mother_key = ('ewe', lambing.ewe_id)
                    else:
                        continue

                    if mother_key not in first_lambing_id_by_mother:
                        first_lambing_id_by_mother[mother_key] = lambing.id

                for lambing in year_lambings:
                    if lambing.sheep_id:
                        mother_key = ('sheep', lambing.sheep_id)
                    elif lambing.ewe_id:
                        mother_key = ('ewe', lambing.ewe_id)
                    else:
                        continue

                    if first_lambing_id_by_mother.get(mother_key) == lambing.id:
                        first_lambings_count += 1

            return Response(
                {
                    "animal_tag": animal.tag.tag_number,
                    "year": selected_year,
                    "available_years": available_years,
                    "mothers_count": mothers_count,
                    "live_lambs_total": live_lambs_total,
                    "dead_lambs_total": dead_lambs_total,
                    "fertility": fertility,
                    "first_lambings_count": first_lambings_count,
                },
                status=status.HTTP_200_OK,
            )
        except (Maker.DoesNotExist, Ram.DoesNotExist):
            return Response(
                {"error": "Животное не найдено"},
                status=status.HTTP_404_NOT_FOUND,
            )
        except Exception as e:
            return Response(
                {"error": str(e)},
                status=status.HTTP_400_BAD_REQUEST,
            )


class CalendarNoteViewSet(viewsets.ModelViewSet):
    """
    ViewSet для управления заметками календаря
    """
    queryset = CalendarNote.objects.all().order_by('-date')
    serializer_class = CalendarNoteSerializer
    permission_classes = [AllowAny]
    filter_backends = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    search_fields = ['^text']
    ordering_fields = ['date', 'created_at']
    pagination_class = PaginationSetting
    RAM_REMOVAL_REMINDER_DAYS = RAM_GROUP_DAYS

    CALENDAR_EXPORT_HEADERS = [
        '№',
        'Тип животного',
        'Бирка',
        'Возраст (мес)',
        'Овчарня',
        'Примечание',
    ]
    CALENDAR_EXPORT_TYPE_LABELS = {
        'maker': 'Баран-Производитель',
        'ram': 'Баранчик',
        'ewe': 'Ярка',
        'sheep': 'Овцематка',
    }
    CALENDAR_EXPORT_EXTRA_HEADERS = {
        'Напоминание о снятии барана': [
            '№ группы', 'Дата постановки барана', 'Плановая дата снятия барана',
        ],
        'Ветобработка': [
            'Предыдущая ветобработка',
            'Дата предыдущей ветобработки',
            'Выполненная ветобработка',
            'Срок действия',
            'Дата окончания срока действия',
        ],
        'Стрижка': [
            'Дата предыдущей стрижки',
        ],
        'Напоминание о стрижке': ['Дата последней стрижки'],
        'Окончание срока ветобработки': [
            'Предыдущая ветобработка',
            'Дата предыдущей ветобработки',
            'Окончен срок действия ветобработки',
            'Дата ветобработки',
            'Срок действия',
        ],
        'Взвешивание': [
            'Этап взвешивания',
            'Плановая дата взвешивания',
            'Дата предыдущего взвешивания',
            'Предыдущее взвешивание',
            'Выполнено',
            'Вес',
        ],
        'Ожидаемые роды': ['Мать', 'Отец'],
    }
    CALENDAR_WEIGHING_LABELS = {
        'primary': 'Первичное взвешивание (3 месяца)',
        'secondary': 'Вторичное взвешивание (5 месяцев)',
        'final': 'Заключительное взвешивание (10 месяцев)',
    }
    CALENDAR_EXPORT_DATE_HEADERS = {
        'Дата события', 'Дата постановки барана', 'Плановая дата снятия барана',
        'Дата предыдущей ветобработки', 'Дата ветобработки', 'Дата окончания срока действия',
        'Дата предыдущей стрижки', 'Дата последней стрижки',
        'Плановая дата взвешивания', 'Дата предыдущего взвешивания', 'Выполнено',
    }

    def _get_ram_removal_reminders(self, start_date, end_date):
        if start_date > end_date:
            return []
        interval = timedelta(days=self.RAM_REMOVAL_REMINDER_DAYS)
        groups = (
            LambingGroup.objects.annotate(_father_start=Coalesce('father_placement_date', 'placement_date')).filter(
                is_active=True,
                removal_date__isnull=True,
                _father_start__range=(start_date - interval, end_date - interval),
            )
            .filter(Q(maker__is_archived=False) | Q(ram__is_archived=False))
            .select_related(
                'maker__tag', 'maker__place', 'maker__animal_status',
                'ram__tag', 'ram__place', 'ram__animal_status',
            )
            .order_by('_father_start', 'pk')
        )
        reminders = []
        for group in groups:
            father = group.get_father()
            if not father or father.is_archived:
                continue
            reminders.append({
                'group_id': group.pk,
                'animal': father,
                'animal_type': self._get_calendar_animal_type_key(father),
                'placement_date': group.get_father_placement_date(),
                'reminder_date': group.get_father_placement_date() + interval,
            })
        return reminders

    def _serialize_ram_removal_reminder(self, reminder):
        father = reminder['animal']
        animal_type = reminder['animal_type']
        return {
            'group_id': reminder['group_id'],
            'tag_number': father.tag.tag_number,
            'display_name': father.get_display_name() if animal_type == 'maker' else father.tag.tag_number,
            'animal_type': animal_type,
            'animal_type_display': self.CALENDAR_EXPORT_TYPE_LABELS[animal_type],
            'url': reverse(f'animals:{animal_type}-detail', kwargs={'tag_number': father.tag.tag_number}),
            'placement_date': reminder['placement_date'].isoformat(),
            'placement_date_display': reminder['placement_date'].strftime('%d.%m.%Y'),
            'reminder_date': reminder['reminder_date'].isoformat(),
        }

    @staticmethod
    def _is_shearing_care(care):
        if not care:
            return False

        searchable_values = (
            care.care_type,
            care.care_name,
            care.medication,
            care.purpose,
        )
        return any('стриж' in str(value).lower() for value in searchable_values if value)

    def _get_shearing_reminder_animals(self, reminder_date):
        if (reminder_date.month, reminder_date.day) not in ((4, 15), (10, 15)):
            return []

        care_ids = [
            care.id for care in VeterinaryCare.objects.all()
            if self._is_shearing_care(care)
        ]
        latest_shearings = (
            Veterinary.objects.filter(
                veterinary_care_id__in=care_ids,
                date_of_care__date__lte=timezone.localdate(),
            )
            .values('tag_id')
            .annotate(last_shearing_at=Max('date_of_care'))
        )
        threshold_date = reminder_date - relativedelta(months=7)
        last_shearing_by_tag = {}
        for item in latest_shearings:
            last_shearing_by_tag[item['tag_id']] = timezone.localdate(item['last_shearing_at'])

        reminders = []
        for animal_type, model in (('ewe', Ewe), ('sheep', Sheep)):
            animals = (
                model.objects.filter(is_archived=False, birth_date__lte=threshold_date)
                .select_related('tag', 'animal_status', 'place')
                .order_by('tag__tag_number')
            )
            for animal in animals:
                last_date = last_shearing_by_tag.get(animal.tag_id)
                if last_date is not None and last_date >= threshold_date:
                    continue
                reminders.append({
                    'animal': animal,
                    'animal_type': animal_type,
                    'last_shearing_date': last_date,
                })
        return reminders

    def _serialize_shearing_reminder(self, reminder):
        animal = reminder['animal']
        animal_type = reminder['animal_type']
        last_date = reminder['last_shearing_date']
        return {
            'tag_number': animal.tag.tag_number,
            'animal_type': animal_type,
            'animal_type_display': self.CALENDAR_EXPORT_TYPE_LABELS[animal_type],
            'display_name': animal.get_display_name() if animal_type == 'maker' else animal.tag.tag_number,
            'url': reverse(f'animals:{animal_type}-detail', kwargs={'tag_number': animal.tag.tag_number}),
            'last_shearing_date': last_date.isoformat() if last_date else None,
            'last_shearing_date_display': last_date.strftime('%d.%m.%Y') if last_date else 'Нет записей',
        }

    def _get_calendar_animal_type_key(self, animal):
        for type_key, model in (
            ('maker', Maker),
            ('ram', Ram),
            ('ewe', Ewe),
            ('sheep', Sheep),
        ):
            if isinstance(animal, model):
                return type_key
        return None

    def _get_calendar_animal_by_tag_id(self, tag_id):
        if not tag_id:
            return None, None

        for type_key, model in (
            ('maker', Maker),
            ('ram', Ram),
            ('ewe', Ewe),
            ('sheep', Sheep),
        ):
            animal = (
                model.objects
                .filter(tag_id=tag_id, is_archived=False)
                .select_related('tag', 'animal_status', 'place')
                .first()
            )
            if animal:
                return animal, type_key
        return None, None

    def _calendar_export_row(self, index, animal, animal_type):
        return [
            index,
            self.CALENDAR_EXPORT_TYPE_LABELS.get(animal_type, animal_type or '-'),
            animal.tag.tag_number if animal.tag else '-',
            age_months_for_export(animal.birth_date),
            animal.place.sheepfold if animal.place else 'Нет данных',
            animal.note if animal.note else '',
        ]

    def _format_calendar_export_vet_name(self, vet):
        care = vet.veterinary_care
        if not care:
            return 'Не указано'

        parts = [
            care.care_name,
            care.medication,
            care.purpose,
        ]
        return ' - '.join(str(part).strip() for part in parts if part)

    def _format_calendar_export_duration(self, duration_days):
        if duration_days in (None, ''):
            return '-'
        try:
            duration_days = int(duration_days)
        except (TypeError, ValueError):
            return str(duration_days)
        return 'Бессрочно' if duration_days == 0 else f'{duration_days} дней'

    def _calendar_previous_weight(self, tag_id, planned_date, completed=None):
        cutoff = min(timezone.localdate(), completed.weight_date if completed else planned_date)
        records = WeightRecord.objects.filter(tag_id=tag_id, weight_date__lte=cutoff)
        if completed:
            records = records.filter(Q(weight_date__lt=completed.weight_date) |
                                     Q(weight_date=completed.weight_date, pk__lt=completed.pk))
        else:
            records = records.filter(weight_date__lt=planned_date)
        return records.order_by('-weight_date', '-pk').first()

    def _calendar_weighing_values(self, event, completed=None):
        previous = self._calendar_previous_weight(event['animal'].tag_id, event['weighing_date'], completed)
        return [
            self.CALENDAR_WEIGHING_LABELS[event['weighing_type']],
            _format_date_for_excel(event['weighing_date']),
            _format_date_for_excel(previous.weight_date) if previous else '-',
            _format_weight_record_value(previous),
            _format_date_for_excel(completed.weight_date) if completed else '-',
            _format_weight_record_value(completed),
        ]

    def _calendar_previous_vet(self, vet, event_date, *, expiring=False):
        cutoff = min(timezone.localdate(), event_date)
        records = Veterinary.objects.filter(tag_id=vet.tag_id, date_of_care__date__lte=cutoff).exclude(pk=vet.pk)
        if not expiring:
            records = records.filter(Q(date_of_care__lt=vet.date_of_care) |
                                     Q(date_of_care=vet.date_of_care, pk__lt=vet.pk))
        records = records.select_related('veterinary_care').order_by('-date_of_care', '-pk')
        for previous in records:
            if self._is_shearing_care(previous.veterinary_care) == self._is_shearing_care(vet.veterinary_care):
                return previous
        return None

    def _calendar_vet_values(self, vet, event_date, *, expiring=False):
        previous = self._calendar_previous_vet(vet, event_date, expiring=expiring)
        previous_date = _format_date_for_excel(previous.get_care_date()) if previous else '-'
        if self._is_shearing_care(vet.veterinary_care):
            return [previous_date]
        values = [
            self._format_calendar_export_vet_name(previous) if previous else '-',
            previous_date,
            self._format_calendar_export_vet_name(vet),
        ]
        duration = self._format_calendar_export_duration(vet.duration_days)
        if expiring:
            return values + [_format_date_for_excel(vet.get_care_date()), duration]
        return values + [duration, _format_date_for_excel(vet.get_expiry_date())]

    def _merge_calendar_extra_values(self, old_values, new_values):
        old_values = list(old_values or [])
        new_values = list(new_values or [])
        max_length = max(len(old_values), len(new_values))
        merged_values = []

        for index in range(max_length):
            old_value = old_values[index] if index < len(old_values) else '-'
            new_value = new_values[index] if index < len(new_values) else '-'
            old_text = str(old_value or '-')
            new_text = str(new_value or '-')

            if new_text == '-':
                merged_values.append(old_text)
            elif old_text == '-':
                merged_values.append(new_text)
            elif new_text in old_text.split('\n'):
                merged_values.append(old_text)
            else:
                merged_values.append(f'{old_text}\n{new_text}')

        return merged_values

    def _add_calendar_export_animal(self, groups, group_name, animal, animal_type=None, extra_values=None, dedupe_key=None):
        if not animal or not getattr(animal, 'tag', None):
            return

        if animal_type is None:
            animal_type = self._get_calendar_animal_type_key(animal)
        if not animal_type:
            return

        groups.setdefault(group_name, {})
        key = dedupe_key if dedupe_key is not None else animal.tag_id
        if key in groups[group_name]:
            groups[group_name][key]['extra_values'] = self._merge_calendar_extra_values(
                groups[group_name][key].get('extra_values'),
                extra_values,
            )
            return

        groups[group_name][key] = {
            'animal': animal,
            'animal_type': animal_type,
            'extra_values': extra_values or [],
        }

    def _get_calendar_completed_weight_record(self, tag_id, weighing_date, delta_days=15):
        if not tag_id or not weighing_date:
            return None

        start_date = weighing_date - timedelta(days=delta_days)
        end_date = weighing_date + timedelta(days=delta_days)
        records = WeightRecord.objects.filter(
            tag_id=tag_id,
            weight_date__gte=start_date,
            weight_date__lte=end_date,
        ).order_by('weight_date', 'id')

        return min(
            records,
            key=lambda record: (
                abs((record.weight_date - weighing_date).days),
                record.weight_date,
                record.id,
            ),
            default=None,
        )

    def _build_calendar_weighing_groups_for_date(self, target_date, end_date=None):
        from dateutil.relativedelta import relativedelta

        end_date = end_date or target_date
        animals = []
        animal_sources = [
            (Maker, 'maker', False),
            (Ram, 'ram', False),
            (Ewe, 'ewe', True),
            (Sheep, 'sheep', False),
        ]
        for model, animal_type, include_final_weighing in animal_sources:
            queryset = (
                model.objects
                .filter(is_archived=False, birth_date__isnull=False)
                .select_related('tag', 'animal_status', 'place')
            )
            for animal in queryset:
                animals.append({
                    'animal': animal,
                    'animal_type': animal_type,
                    'birth_date': animal.birth_date,
                    'include_final_weighing': include_final_weighing,
                })

        weighing_events = []
        for item in animals:
            weighing_events.append({
                **item,
                'weighing_date': item['birth_date'] + relativedelta(months=3),
                'weighing_type': 'primary',
            })
            weighing_events.append({
                **item,
                'weighing_date': item['birth_date'] + relativedelta(months=5),
                'weighing_type': 'secondary',
            })
            if item['include_final_weighing']:
                weighing_events.append({
                    **item,
                    'weighing_date': item['birth_date'] + relativedelta(months=10),
                    'weighing_type': 'final',
                })

        groups_for_target = []
        for weighing_type in ('primary', 'secondary', 'final'):
            typed_events = sorted(
                [
                    event for event in weighing_events
                    if event['weighing_type'] == weighing_type
                ],
                key=lambda event: event['weighing_date'],
            )

            group_events = []
            group_start_date = None
            for event in typed_events:
                if (
                    not group_events
                    or (event['weighing_date'] - group_start_date).days <= 7
                ):
                    group_events.append(event)
                    if group_start_date is None:
                        group_start_date = event['weighing_date']
                    continue

                average_ordinal = round(
                    sum(group_event['weighing_date'].toordinal() for group_event in group_events)
                    / len(group_events)
                )
                calendar_date = datetime.fromordinal(average_ordinal).date()
                if target_date <= calendar_date <= end_date:
                    groups_for_target.extend({**item, 'calendar_date': calendar_date} for item in group_events)

                group_events = [event]
                group_start_date = event['weighing_date']

            if group_events:
                average_ordinal = round(
                    sum(group_event['weighing_date'].toordinal() for group_event in group_events)
                    / len(group_events)
                )
                calendar_date = datetime.fromordinal(average_ordinal).date()
                if target_date <= calendar_date <= end_date:
                    groups_for_target.extend({**item, 'calendar_date': calendar_date} for item in group_events)

        return groups_for_target

    def _build_calendar_export_groups(self, target_date):
        groups = {}

        for reminder in self._get_ram_removal_reminders(target_date, target_date):
            self._add_calendar_export_animal(
                groups,
                'Напоминание о снятии барана',
                reminder['animal'],
                reminder['animal_type'],
                extra_values=[
                    reminder['group_id'],
                    _format_date_for_excel(reminder['placement_date']),
                    _format_date_for_excel(reminder['reminder_date']),
                ],
            )

        for reminder in self._get_shearing_reminder_animals(target_date):
            self._add_calendar_export_animal(
                groups,
                'Напоминание о стрижке',
                reminder['animal'],
                reminder['animal_type'],
                extra_values=[_format_date_for_excel(reminder['last_shearing_date'])],
            )

        lambings = (
            Lambing.objects
            .filter(is_active=True, planned_lambing_date=target_date)
        )
        for lambing in lambings:
            mother = lambing.get_mother()
            father = lambing.get_father()
            parents = [mother.tag.tag_number if mother else (lambing.mother_tag_text or '-'),
                       father.tag.tag_number if father else '-']
            self._add_calendar_export_animal(
                groups,
                'Ожидаемые роды',
                mother,
                extra_values=parents,
                dedupe_key=('lambing', 'mother', getattr(getattr(mother, 'tag', None), 'id', None)),
            )
            self._add_calendar_export_animal(
                groups,
                'Ожидаемые роды',
                father,
                extra_values=parents,
                dedupe_key=('lambing', 'father', getattr(getattr(father, 'tag', None), 'id', None)),
            )

        vets = (
            Veterinary.objects
            .select_related('tag', 'veterinary_care')
            .filter(date_of_care__date=target_date)
        )
        for vet in vets:
            animal, animal_type = self._get_calendar_animal_by_tag_id(vet.tag_id)
            if not animal:
                continue
            group_name = 'Стрижка' if self._is_shearing_care(vet.veterinary_care) else 'Ветобработка'
            self._add_calendar_export_animal(
                groups,
                group_name,
                animal,
                animal_type,
                extra_values=self._calendar_vet_values(vet, target_date),
                dedupe_key=('veterinary', vet.pk),
            )

        expiring_vets = (
            Veterinary.objects
            .select_related('tag', 'veterinary_care')
            .filter(duration_days__gt=0)
        )
        for vet in expiring_vets:
            if self._is_shearing_care(vet.veterinary_care):
                continue
            if vet.get_expiry_date() != target_date:
                continue
            animal, animal_type = self._get_calendar_animal_by_tag_id(vet.tag_id)
            self._add_calendar_export_animal(
                groups,
                'Окончание срока ветобработки',
                animal,
                animal_type,
                extra_values=self._calendar_vet_values(vet, target_date, expiring=True),
                dedupe_key=('expiry', vet.pk),
            )

        for event in self._build_calendar_weighing_groups_for_date(target_date):
            completed_weight = self._get_calendar_completed_weight_record(
                event['animal'].tag_id,
                event['weighing_date'],
            )
            self._add_calendar_export_animal(
                groups,
                'Взвешивание',
                event['animal'],
                event['animal_type'],
                extra_values=self._calendar_weighing_values(event, completed_weight),
                dedupe_key=('weighing', event['weighing_type'], event['animal'].tag_id),
            )

        return groups

    def _build_upcoming_calendar_events(self, start_date, end_date, today):
        events = []
        if start_date > end_date:
            return events

        def add_event(event_date, event_type, animal=None, animal_type=None, details='', *, category=None, extra_values=None):
            if animal is not None and animal.is_archived:
                return
            events.append({
                'date': event_date, 'event_type': event_type, 'animal': animal,
                'animal_type': animal_type or self._get_calendar_animal_type_key(animal),
                'details': details,
                'category': category or event_type,
                'extra_values': extra_values or [],
            })

        for reminder in self._get_ram_removal_reminders(start_date, end_date):
            add_event(
                reminder['reminder_date'], 'Напоминание о снятии барана',
                reminder['animal'], reminder['animal_type'],
                f"Группа № {reminder['group_id']}; дата постановки: {reminder['placement_date']:%d.%m.%Y}; "
                f"снять барана через {self.RAM_REMOVAL_REMINDER_DAYS} дней после постановки",
                extra_values=[reminder['group_id'], _format_date_for_excel(reminder['placement_date']),
                              _format_date_for_excel(reminder['reminder_date'])],
            )

        lambings = Lambing.objects.filter(
            is_active=True, planned_lambing_date__range=(start_date, end_date),
        ).select_related('sheep__tag', 'ewe__tag', 'maker__tag', 'ram__tag')
        for lambing in lambings:
            mother, father = lambing.get_mother(), lambing.get_father()
            mother_tag = mother.tag.tag_number if mother else (lambing.mother_tag_text or '-')
            father_tag = father.tag.tag_number if father else '-'
            details = f'Мать: {mother_tag}; отец: {father_tag}'
            parents = [mother_tag, father_tag]
            if mother:
                add_event(lambing.planned_lambing_date, 'Ожидаемые роды', mother, details=details, extra_values=parents)
            elif not father:
                add_event(lambing.planned_lambing_date, 'Ожидаемые роды', details=details, extra_values=parents)
            if father:
                add_event(lambing.planned_lambing_date, 'Ожидаемые роды', father, details=details, extra_values=parents)

        animal_cache = {}
        vets = Veterinary.objects.filter(duration_days__gt=0, is_hidden=False, date_of_care__date__lte=today).select_related('veterinary_care')
        for vet in vets:
            if self._is_shearing_care(vet.veterinary_care):
                continue
            expiry = vet.get_expiry_date()
            if expiry is None or not start_date <= expiry <= end_date:
                continue
            if vet.tag_id not in animal_cache:
                animal_cache[vet.tag_id] = self._get_calendar_animal_by_tag_id(vet.tag_id)
            animal, animal_type = animal_cache[vet.tag_id]
            if animal:
                details = (
                    f'{self._format_calendar_export_vet_name(vet)}; '
                    f'срок действия: {self._format_calendar_export_duration(vet.duration_days)}; '
                    f'дата обработки: {vet.get_care_date():%d.%m.%Y}'
                )
                add_event(expiry, 'Окончание срока ветобработки', animal, animal_type, details,
                          extra_values=self._calendar_vet_values(vet, expiry, expiring=True))

        weighings = self._build_calendar_weighing_groups_for_date(start_date, end_date)
        if weighings:
            # Load measurements once, keeping the calendar's +/-15-day completion rule.
            records_by_tag = defaultdict(list)
            min_date = min(item['weighing_date'] for item in weighings) - timedelta(days=15)
            max_date = min(today, max(item['weighing_date'] for item in weighings) + timedelta(days=15))
            records = WeightRecord.objects.filter(
                tag_id__in=[item['animal'].tag_id for item in weighings],
                weight_date__range=(min_date, max_date),
            ).values_list('tag_id', 'weight_date')
            for tag_id, weight_date in records:
                records_by_tag[tag_id].append(weight_date)
            for event in weighings:
                if any(abs((measured - event['weighing_date']).days) <= 15
                       for measured in records_by_tag[event['animal'].tag_id]):
                    continue
                add_event(event['calendar_date'], self.CALENDAR_WEIGHING_LABELS[event['weighing_type']], event['animal'],
                          event['animal_type'], f"Плановая дата: {event['weighing_date']:%d.%m.%Y}; допуск: 15 дней",
                          category='Взвешивание', extra_values=self._calendar_weighing_values(event))

        for month in (4, 10):
            reminder_date = date(start_date.year, month, 15)
            if start_date <= reminder_date <= end_date:
                for reminder in self._get_shearing_reminder_animals(reminder_date):
                    last_date = reminder['last_shearing_date']
                    details = f'Последняя стрижка: {last_date:%d.%m.%Y}' if last_date else 'Стрижка ещё не проводилась'
                    add_event(reminder_date, 'Напоминание о стрижке', reminder['animal'], reminder['animal_type'], details,
                              extra_values=[_format_date_for_excel(last_date)])

        for note in CalendarNote.objects.filter(date__range=(start_date, end_date)):
            add_event(note.date, 'Заметка', details=note.text, category='Заметки')

        return sorted(events, key=lambda item: (
            item['date'], item['event_type'],
            item['animal'].tag.tag_number if item['animal'] else '', item['details'],
        ))

    @action(detail=False, methods=['get'], url_path='calendar-upcoming-export-excel')
    def calendar_upcoming_export_excel(self, request):
        today = timezone.localdate()
        try:
            year = int(request.query_params.get('year', today.year))
            month = int(request.query_params.get('month', today.month))
            month_start = date(year, month, 1)
            next_month = month_start + relativedelta(months=1)
        except (TypeError, ValueError, OverflowError):
            return Response({'error': 'Укажите корректный год и месяц (от 1 до 12).'}, status=status.HTTP_400_BAD_REQUEST)

        from io import BytesIO
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter

        end_date = next_month - timedelta(days=1)
        start_date = max(today, month_start)
        events = self._build_upcoming_calendar_events(start_date, end_date, today)
        workbook = Workbook()
        workbook.remove(workbook.active)
        groups = defaultdict(list)
        for event in events:
            groups[event['category']].append(event)
        header_fill = PatternFill(start_color='4472C4', end_color='4472C4', fill_type='solid')
        header_font = Font(bold=True, color='FFFFFF')
        for category, entries in groups.items():
            worksheet = workbook.create_sheet(category[:31])
            extra_headers = self.CALENDAR_EXPORT_EXTRA_HEADERS.get(category, [])
            extra_columns = [index for index, header in enumerate(extra_headers)
                             if header not in {'Выполнено', 'Вес', 'Плановая дата снятия барана'}]
            headers = (['№', 'Дата события', 'Текст'] if category == 'Заметки' else
                       ['№', 'Дата события'] + self.CALENDAR_EXPORT_HEADERS[1:] +
                       [extra_headers[index] for index in extra_columns])
            for column, header in enumerate(headers, 1):
                cell = worksheet.cell(1, column, header)
                cell.font = header_font
                cell.fill = header_fill
                cell.alignment = Alignment(horizontal='center', vertical='center')
                worksheet.column_dimensions[get_column_letter(column)].width = 15
            for index, event in enumerate(entries, 1):
                if category == 'Заметки':
                    values = [index, event['date'], event['details']]
                else:
                    animal_row = (self._calendar_export_row(index, event['animal'], event['animal_type'])
                                  if event['animal'] else ['-'] * len(self.CALENDAR_EXPORT_HEADERS))
                    values = ([index, event['date']] + animal_row[1:] +
                              [event['extra_values'][column] for column in extra_columns])
                for column, value in enumerate(values, 1):
                    if headers[column - 1] in self.CALENDAR_EXPORT_DATE_HEADERS:
                        cell = _write_excel_cell(worksheet, index + 1, column, value)
                    else:
                        cell = worksheet.cell(index + 1, column, value)
                    if isinstance(cell.value, str):
                        cell.data_type = 's'
        if not events:
            worksheet = workbook.create_sheet('Предстоящие события')
            for column, header in enumerate(['№', 'Дата события', 'Событие'], 1):
                cell = worksheet.cell(1, column, header)
                cell.font, cell.fill = header_font, header_fill
                cell.alignment = Alignment(horizontal='center', vertical='center')
                worksheet.column_dimensions[get_column_letter(column)].width = 15
            worksheet.cell(2, 1, 'Предстоящих событий нет')
        output = BytesIO()
        workbook.save(output)
        response = HttpResponse(output.getvalue(), content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
        response['Content-Disposition'] = f'attachment; filename="calendar_upcoming_{year:04d}-{month:02d}.xlsx"'
        return response

    @action(detail=False, methods=['get'], url_path='calendar-export-excel')
    def calendar_export_excel(self, request):
        date_str = request.query_params.get('date')
        if not date_str:
            return Response(
                {'error': 'Необходимо указать дату'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            target_date = datetime.strptime(date_str, '%Y-%m-%d').date()
        except ValueError:
            return Response(
                {'error': 'Неверный формат даты. Используйте YYYY-MM-DD'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            from io import BytesIO
            from openpyxl import Workbook
            from openpyxl.styles import Alignment, Font, PatternFill
            from openpyxl.utils import get_column_letter
        except ImportError:
            return Response(
                {'error': 'Библиотека openpyxl не установлена. Экспорт XLSX недоступен.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        groups = self._build_calendar_export_groups(target_date)
        workbook = Workbook()
        default_sheet = workbook.active
        workbook.remove(default_sheet)

        header_fill = PatternFill(start_color='4472C4', end_color='4472C4', fill_type='solid')
        header_font = Font(bold=True, color='FFFFFF')
        title_font = Font(bold=True, size=13)

        if not groups:
            worksheet = workbook.create_sheet('Нет данных')
            worksheet.cell(row=1, column=1, value=f'За {target_date.strftime("%d.%m.%Y")} животных для экспорта не найдено')
            worksheet.cell(row=1, column=1).font = title_font
        else:
            used_titles = set()
            for group_name, group_rows in groups.items():
                base_title = group_name[:31] or 'Группа'
                sheet_title = base_title
                suffix = 2
                while sheet_title in used_titles:
                    sheet_title = f'{base_title[:28]} {suffix}'
                    suffix += 1
                used_titles.add(sheet_title)

                headers = self.CALENDAR_EXPORT_HEADERS + self.CALENDAR_EXPORT_EXTRA_HEADERS.get(group_name, [])
                worksheet = workbook.create_sheet(sheet_title)
                worksheet.cell(row=1, column=1, value=f'{group_name}: {target_date.strftime("%d.%m.%Y")}')
                worksheet.cell(row=1, column=1).font = title_font
                worksheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(headers))

                for col_num, header in enumerate(headers, 1):
                    cell = worksheet.cell(row=3, column=col_num, value=header)
                    cell.fill = header_fill
                    cell.font = header_font
                    cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)

                sorted_rows = sorted(
                    group_rows.values(),
                    key=lambda item: (
                        self.CALENDAR_EXPORT_TYPE_LABELS.get(item['animal_type'], item['animal_type']),
                        item['animal'].tag.tag_number if item['animal'].tag else '',
                        str(item.get('extra_values') or ''),
                    )
                )
                for row_index, item in enumerate(sorted_rows, start=4):
                    row_data = self._calendar_export_row(
                        row_index - 3,
                        item['animal'],
                        item['animal_type'],
                    )
                    row_data.extend(item.get('extra_values') or [])
                    for col_num, value in enumerate(row_data, 1):
                        if headers[col_num - 1] in self.CALENDAR_EXPORT_DATE_HEADERS:
                            cell = _write_excel_cell(worksheet, row_index, col_num, value)
                        else:
                            cell = worksheet.cell(row_index, col_num, value)
                        if isinstance(cell.value, str):
                            cell.data_type = 's'
                        cell.alignment = Alignment(vertical='top', wrap_text=True)

                for col_index in range(1, len(headers) + 1):
                    max_length = 0
                    for cell in worksheet[get_column_letter(col_index)]:
                        value = cell.value
                        if value is not None:
                            max_length = max(max_length, len(str(value)))
                    worksheet.column_dimensions[get_column_letter(col_index)].width = min(max(max_length + 2, 12), 45)

        output = BytesIO()
        workbook.save(output)
        output.seek(0)

        filename = f"calendar_{target_date.strftime('%Y-%m-%d')}.xlsx"
        response = HttpResponse(
            output.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        return response

    def get_queryset(self):
        """Фильтрация заметок по дате"""
        queryset = super().get_queryset()
        date = self.request.query_params.get('date', None)
        
        if date:
            try:
                from datetime import datetime
                date_obj = datetime.strptime(date, '%Y-%m-%d').date()
                queryset = queryset.filter(date=date_obj)
            except ValueError:
                pass  # Игнорируем неверный формат даты
        
        return queryset

    @action(detail=False, methods=['get'], url_path='by-week')
    def by_week(self, request):
        """Получить заметки для недели"""
        from datetime import datetime, timedelta
        
        date_str = request.query_params.get('date')
        if not date_str:
            return Response(
                {"error": "Необходимо указать дату"}, 
                status=status.HTTP_400_BAD_REQUEST
            )
        
        try:
            date_obj = datetime.strptime(date_str, '%Y-%m-%d').date()
            
            # Переданная дата уже должна быть понедельником
            start_of_week = date_obj
            if date_obj.weekday() != 0:  # Если не понедельник
                start_of_week = date_obj - timedelta(days=date_obj.weekday())
            
            end_of_week = start_of_week + timedelta(days=6)
            
            notes = CalendarNote.objects.filter(
                date__gte=start_of_week,
                date__lte=end_of_week
            ).order_by('date')
            
            serializer = CalendarNoteSerializer(notes, many=True)
            return Response({
                'start_date': start_of_week,
                'end_date': end_of_week,
                'notes': serializer.data
            }, status=status.HTTP_200_OK)
            
        except ValueError:
            return Response(
                {"error": "Неверный формат даты. Используйте YYYY-MM-DD"}, 
                status=status.HTTP_400_BAD_REQUEST
            )
        except Exception as e:
            return Response(
                {"error": str(e)}, 
                status=status.HTTP_400_BAD_REQUEST
            )

    @action(detail=False, methods=['get'], url_path='calendar-data')
    def calendar_data(self, request):
        """Получить данные заметок для календаря"""
        try:
            year = request.query_params.get('year')
            month = request.query_params.get('month')
            
            queryset = CalendarNote.objects.all()
            
            if year:
                queryset = queryset.filter(date__year=int(year))
            if month:
                queryset = queryset.filter(date__month=int(month))
            
            # Группируем заметки по датам
            calendar_data = {}
            for note in queryset:
                date_str = note.date.strftime('%Y-%m-%d')
                if date_str not in calendar_data:
                    calendar_data[date_str] = []
                
                calendar_data[date_str].append({
                    'id': note.id,
                    'text': note.text[:100] + '...' if len(note.text) > 100 else note.text,
                    'formatted_text': note.get_formatted_text()
                })
            
            return Response(calendar_data, status=status.HTTP_200_OK)
        except Exception as e:
            return Response(
                {"error": str(e)}, 
                status=status.HTTP_400_BAD_REQUEST
            )

    @action(detail=False, methods=['get'], url_path='ram-removal-calendar-data')
    def ram_removal_calendar_data(self, request):
        today = timezone.localdate()
        try:
            year = int(request.query_params.get('year', today.year))
            month = int(request.query_params.get('month', today.month))
            month_start = date(year, month, 1)
            month_end = month_start + relativedelta(months=1) - timedelta(days=1)
            reminders = self._get_ram_removal_reminders(month_start, month_end)
        except (TypeError, ValueError, OverflowError):
            return Response(
                {'error': 'Укажите корректный год и месяц (от 1 до 12).'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        calendar_data = {}
        for reminder in reminders:
            calendar_data.setdefault(reminder['reminder_date'].isoformat(), []).append(
                self._serialize_ram_removal_reminder(reminder)
            )
        return Response(calendar_data, status=status.HTTP_200_OK)

    @action(detail=False, methods=['get'], url_path='vet-calendar-data')
    def vet_calendar_data(self, request):
        """Получить данные ветобработок для календаря"""
        try:
            year = request.query_params.get('year')
            month = request.query_params.get('month')
            
            from datetime import date, timedelta
            from django.utils import timezone
            
            # Получаем текущую дату в московском времени
            moscow_now = timezone.localtime(timezone.now())
            today = moscow_now.date()
            
            calendar_data = {}

            def serialize_vet_record(vet, care_date_str):
                return {
                    'id': vet.id,
                    'tag_number': vet.tag.tag_number,
                    'animal_type': vet.tag.animal_type,
                    'care_name': vet.veterinary_care.care_name if vet.veterinary_care else 'Не указано',
                    'care_type': vet.veterinary_care.care_type if vet.veterinary_care else 'Не указан',
                    'medication': vet.veterinary_care.medication if vet.veterinary_care and vet.veterinary_care.medication else 'Не указан препарат',
                    'purpose': vet.veterinary_care.purpose if vet.veterinary_care and vet.veterinary_care.purpose else 'Не указана цель',
                    'date_of_care': care_date_str,
                    'duration_days': vet.duration_days,
                    'expiry_date': vet.get_expiry_date().strftime('%Y-%m-%d') if vet.get_expiry_date() else None
                }
            
            # 1. Загружаем ветобработки за указанный период (для оранжевых меток)
            vet_queryset = Veterinary.objects.select_related('tag', 'veterinary_care').all()
            
            if year:
                vet_queryset = vet_queryset.filter(date_of_care__year=int(year))
            if month:
                vet_queryset = vet_queryset.filter(date_of_care__month=int(month))
            
            for vet in vet_queryset:
                care_date = vet.get_care_date()
                if not care_date:
                    continue
                    
                care_date_str = care_date.strftime('%Y-%m-%d')
                
                # Инициализируем структуру данных для даты
                if care_date_str not in calendar_data:
                    calendar_data[care_date_str] = {}
                
                event_key = 'shearing_treatments' if self._is_shearing_care(vet.veterinary_care) else 'vet_treatments'
                if event_key not in calendar_data[care_date_str]:
                    calendar_data[care_date_str][event_key] = []

                calendar_data[care_date_str][event_key].append(serialize_vet_record(vet, care_date_str))
            
            # 2. Отдельно загружаем все ветобработки для поиска истекающих в указанном периоде (для желтых меток)
            all_vets = Veterinary.objects.select_related('tag', 'veterinary_care').filter(duration_days__gt=0)
            
            for vet in all_vets:
                if self._is_shearing_care(vet.veterinary_care):
                    continue

                expiry_date = vet.get_expiry_date()
                if expiry_date:
                    # Проверяем, попадает ли дата окончания в указанный период
                    if year and month:
                        if expiry_date.year == int(year) and expiry_date.month == int(month):
                            expiry_date_str = expiry_date.strftime('%Y-%m-%d')
                            
                            # Инициализируем структуру данных для даты окончания
                            if expiry_date_str not in calendar_data:
                                calendar_data[expiry_date_str] = {}
                            
                            if 'vet_expiring' not in calendar_data[expiry_date_str]:
                                calendar_data[expiry_date_str]['vet_expiring'] = []
                            
                            care_date = vet.get_care_date()
                            if not care_date:
                                continue
                            
                            calendar_data[expiry_date_str]['vet_expiring'].append({
                                'id': vet.id,
                                'tag_number': vet.tag.tag_number,
                                'animal_type': vet.tag.animal_type,
                                'care_name': vet.veterinary_care.care_name if vet.veterinary_care else 'Не указано',
                                'care_type': vet.veterinary_care.care_type if vet.veterinary_care else 'Не указан',
                                'medication': vet.veterinary_care.medication if vet.veterinary_care and vet.veterinary_care.medication else 'Не указан препарат',
                                'purpose': vet.veterinary_care.purpose if vet.veterinary_care and vet.veterinary_care.purpose else 'Не указана цель',
                                'date_of_care': care_date.strftime('%Y-%m-%d'),
                                'expiry_date': expiry_date_str
                            })
                    elif year:
                        # Если указан только год
                        if expiry_date.year == int(year):
                            expiry_date_str = expiry_date.strftime('%Y-%m-%d')
                            
                            # Инициализируем структуру данных для даты окончания
                            if expiry_date_str not in calendar_data:
                                calendar_data[expiry_date_str] = {}
                            
                            if 'vet_expiring' not in calendar_data[expiry_date_str]:
                                calendar_data[expiry_date_str]['vet_expiring'] = []
                            
                            care_date = vet.get_care_date()
                            if not care_date:
                                continue
                            
                            calendar_data[expiry_date_str]['vet_expiring'].append({
                                'id': vet.id,
                                'tag_number': vet.tag.tag_number,
                                'animal_type': vet.tag.animal_type,
                                'care_name': vet.veterinary_care.care_name if vet.veterinary_care else 'Не указано',
                                'care_type': vet.veterinary_care.care_type if vet.veterinary_care else 'Не указан',
                                'medication': vet.veterinary_care.medication if vet.veterinary_care and vet.veterinary_care.medication else 'Не указан препарат',
                                'purpose': vet.veterinary_care.purpose if vet.veterinary_care and vet.veterinary_care.purpose else 'Не указана цель',
                                'date_of_care': care_date.strftime('%Y-%m-%d'),
                                'expiry_date': expiry_date_str
                            })
            
            reminder_year = int(year) if year else today.year
            for reminder_month in (4, 10):
                if month and int(month) != reminder_month:
                    continue
                reminder_date = date(reminder_year, reminder_month, 15)
                reminders = self._get_shearing_reminder_animals(reminder_date)
                calendar_data.setdefault(reminder_date.isoformat(), {})['shearing_reminders'] = [
                    self._serialize_shearing_reminder(reminder) for reminder in reminders
                ]

            return Response(calendar_data, status=status.HTTP_200_OK)
        except Exception as e:
            return Response(
                {"error": str(e)}, 
                status=status.HTTP_400_BAD_REQUEST
            )
    @action(detail=False, methods=['get'], url_path='weighing-calendar-data')
    def weighing_calendar_data(self, request):
        """Получить данные напоминаний о взвешивании для календаря"""
        try:
            from datetime import timedelta
            from dateutil.relativedelta import relativedelta
            from django.urls import reverse

            year = request.query_params.get('year')
            month = request.query_params.get('month')

            calendar_data = {}

            # Напоминания о взвешивании считаются от даты рождения.
            from .models import Maker, Ram, Ewe, Sheep

            animals = []

            animal_sources = [
                (Maker, 'maker', 'animals:maker-detail', lambda animal: animal.get_display_name(), False),
                (Ram, 'ram', 'animals:ram-detail', lambda animal: animal.tag.tag_number, False),
                (Ewe, 'ewe', 'animals:ewe-detail', lambda animal: animal.tag.tag_number, True),
                (Sheep, 'sheep', 'animals:sheep-detail', lambda animal: animal.tag.tag_number, False),
            ]

            for model, animal_type, route_name, display_getter, include_final_weighing in animal_sources:
                queryset = model.objects.filter(
                    is_archived=False,
                    birth_date__isnull=False,
                ).select_related('tag')
                for animal in queryset:
                    url = reverse(route_name, kwargs={'tag_number': animal.tag.tag_number})
                    animals.append({
                        'tag': animal.tag.tag_number,
                        'tag_id': animal.tag_id,
                        'birth_date': animal.birth_date,
                        'animal_type': animal_type,
                        'display_name': display_getter(animal),
                        'url': url,
                        'include_final_weighing': include_final_weighing,
                    })

            weighing_events = []

            def add_weighing_event(animal, weighing_date, weighing_type, weighing_type_display):
                weighing_events.append({
                    'animal': animal,
                    'weighing_date': weighing_date,
                    'weighing_type': weighing_type,
                    'weighing_type_display': weighing_type_display,
                })

            def get_completed_weight_record(tag_id, weighing_date, delta_days=15):
                if not tag_id or not weighing_date:
                    return None

                start_date = weighing_date - timedelta(days=delta_days)
                end_date = weighing_date + timedelta(days=delta_days)
                records = WeightRecord.objects.filter(
                    tag_id=tag_id,
                    weight_date__gte=start_date,
                    weight_date__lte=end_date,
                ).order_by('weight_date', 'id')

                return min(
                    records,
                    key=lambda record: (
                        abs((record.weight_date - weighing_date).days),
                        record.weight_date,
                        record.id,
                    ),
                    default=None,
                )

            def get_average_date(group_events):
                average_ordinal = round(
                    sum(event['weighing_date'].toordinal() for event in group_events)
                    / len(group_events)
                )
                return datetime.fromordinal(average_ordinal).date()

            def add_grouped_weighing_events(group_events):
                if not group_events:
                    return

                grouped_date = get_average_date(group_events)
                if year and grouped_date.year != int(year):
                    return
                if month and grouped_date.month != int(month):
                    return

                date_str = grouped_date.strftime('%Y-%m-%d')
                if date_str not in calendar_data:
                    calendar_data[date_str] = []

                group_start = min(event['weighing_date'] for event in group_events)
                group_end = max(event['weighing_date'] for event in group_events)
                group_size = len(group_events)

                for event in group_events:
                    animal = event['animal']
                    completed_weight = get_completed_weight_record(animal['tag_id'], event['weighing_date'])
                    is_completed = completed_weight is not None
                    calendar_data[date_str].append({
                        'tag': animal['tag'],
                        'animal_type': animal['animal_type'],
                        'display_name': animal['display_name'],
                        'birth_date': animal['birth_date'].strftime('%Y-%m-%d'),
                        'weighing_type': event['weighing_type'],
                        'weighing_type_display': event['weighing_type_display'],
                        'original_weighing_date': event['weighing_date'].strftime('%Y-%m-%d'),
                        'group_start_date': group_start.strftime('%Y-%m-%d'),
                        'group_end_date': group_end.strftime('%Y-%m-%d'),
                        'group_size': group_size,
                        'is_completed': is_completed,
                        'completed_date': completed_weight.weight_date.strftime('%Y-%m-%d') if completed_weight else None,
                        'completed_date_display': completed_weight.weight_date.strftime('%d.%m.%Y') if completed_weight else None,
                        'completed_weight': _format_weight_value(completed_weight.weight) if completed_weight else None,
                        'url': animal['url']
                    })

            def add_grouped_weighings_to_calendar():
                for weighing_type in ('primary', 'secondary', 'final'):
                    typed_events = sorted(
                        [
                            event for event in weighing_events
                            if event['weighing_type'] == weighing_type
                        ],
                        key=lambda event: event['weighing_date'],
                    )

                    group_events = []
                    group_start_date = None
                    for event in typed_events:
                        if (
                            not group_events
                            or (event['weighing_date'] - group_start_date).days <= 7
                        ):
                            group_events.append(event)
                            if group_start_date is None:
                                group_start_date = event['weighing_date']
                            continue

                        add_grouped_weighing_events(group_events)
                        group_events = [event]
                        group_start_date = event['weighing_date']

                    add_grouped_weighing_events(group_events)

            # Для каждого животного создаем напоминания о взвешивании от даты рождения.
            for animal in animals:
                add_weighing_event(
                    animal,
                    animal['birth_date'] + relativedelta(months=3),
                    'primary',
                    'Первичное взвешивание',
                )
                add_weighing_event(
                    animal,
                    animal['birth_date'] + relativedelta(months=5),
                    'secondary',
                    'Вторичное взвешивание',
                )
                if animal['include_final_weighing']:
                    add_weighing_event(
                        animal,
                        animal['birth_date'] + relativedelta(months=10),
                        'final',
                        'Заключительное взвешивание',
                    )

            add_grouped_weighings_to_calendar()

            return Response(calendar_data, status=status.HTTP_200_OK)
        except Exception as e:
            return Response(
                {"error": str(e)},
                status=status.HTTP_400_BAD_REQUEST
            )


class MakersView(TemplateView):
    template_name = "makers.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        return context


def _get_rshn_assignment_timestamp(animal):
    rshn_tag = (getattr(animal, "rshn_tag", "") or "").strip()
    if not rshn_tag or not getattr(animal, "tag", None):
        return None

    from .models_user_log import UserActionLog

    tag_number = animal.tag.tag_number
    rshn_log_filter = (
        Q(action_type__in=["Присвоение РСХН", "Перепривязка РСХН"])
        | Q(description__icontains="Бирка РСХН:")
    )
    animal_filter = (
        Q(object_id__iexact=tag_number)
        | Q(description__icontains=f"Бирке {tag_number} ")
        | Q(description__icontains=f"{tag_number}:")
    )

    log = (
        UserActionLog.objects
        .filter(rshn_log_filter, animal_filter, description__icontains=rshn_tag)
        .order_by("-timestamp", "-id")
        .first()
    )
    return log.timestamp if log else None


class AnimalDetailView(TemplateView):
    template_name = "animal_detail.html" # Унифицированный шаблон
    model = None

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        tag_number = self.kwargs.get("tag_number")
        try:
            animal = self.model.objects.get(tag__tag_number=tag_number)
            preload_archive_age_dates([animal])
            model_name = self.model._meta.model_name
            animal_type_labels = {
                "maker": "баран-производитель",
                "ram": "баранчик",
                "ewe": "ярка",
                "sheep": "овцематка",
            }
            context["animal"] = animal
            context["animal_type"] = model_name
            context["animal_type_label"] = animal_type_labels.get(model_name, "животное")
            context["has_animal_certificate"] = find_animal_certificate(animal) is not None
            if animal.birth_date and not animal.date_otbivka:
                age_date = animal_age_reference_date(animal)
                context["weaning_date_missing"] = bool(
                    age_date and age_date > animal.birth_date + relativedelta(months=3)
                )
            context["rshn_assignment_timestamp"] = _get_rshn_assignment_timestamp(animal)
            context["can_convert_to_maker"] = (
                self.model is Ram and animal.is_older_than_two_years()
            )
            context["can_convert_ewe_ram"] = _can_convert_ewe_ram(self.request.user)
        except self.model.DoesNotExist:
            raise Http404(f"{self.model._meta.verbose_name.capitalize()} не найден")
        return context

class MakerDetailView(AnimalDetailView):
    model = Maker

class RamDetailView(AnimalDetailView):
    model = Ram

class EweDetailView(AnimalDetailView):
    model = Ewe

class SheepDetailView(AnimalDetailView):
    model = Sheep


class AnimalAnalyticsView(TemplateView):
    template_name = "animal_analytics.html" # Унифицированный шаблон
    model = None
    serializer_class = None
    child_serializer_class = None

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        tag_number = self.kwargs.get("tag_number")
        
        try:
            animal = self.model.objects.get(tag__tag_number=tag_number)
        except self.model.DoesNotExist:
            raise Http404(f"{self.model._meta.verbose_name.capitalize()} не найден")

        serialized_animal = self.serializer_class(animal).data
        children = animal.get_children()
        children_serialized = self.child_serializer_class(children, many=True).data if self.child_serializer_class else []

        context.update({
            "animal": serialized_animal,
            "animal_type": self.model._meta.model_name,
            "children": children_serialized,
            "status_history": StatusHistorySerializer(
                StatusHistory.objects.filter(tag=animal.tag).order_by("-change_date", "-id"),
                many=True
            ).data,
            "place_movements": PlaceMovementSerializer(
                PlaceMovement.objects.filter(tag=animal.tag).order_by("-created_at"),
                many=True
            ).data,
            "veterinary_history": VeterinarySerializer(
                Veterinary.objects.filter(tag=animal.tag).order_by("-date_of_care"),
                many=True
            ).data,
            "weight_records": WeightRecordSerializer(
                WeightRecord.objects.filter(tag=animal.tag).order_by("-weight_date"),
                many=True
            ).data,
        })
        return context

class MakerAnalyticsView(AnimalAnalyticsView):
    model = Maker
    serializer_class = MakerSerializer
    child_serializer_class = UniversalChildSerializer

class RamAnalyticsView(AnimalAnalyticsView):
    model = Ram
    serializer_class = RamSerializer
    child_serializer_class = UniversalChildSerializer

class EweAnalyticsView(AnimalAnalyticsView):
    model = Ewe
    serializer_class = EweSerializer
    child_serializer_class = UniversalChildSerializer

class SheepAnalyticsView(AnimalAnalyticsView):
    model = Sheep
    serializer_class = SheepSerializer
    child_serializer_class = UniversalChildSerializer  # Используем универсальный сериализатор для детей


class ArchiveView(TemplateView):
    """
    Представление для страницы архива с поддержкой фильтрации по типу животного.
    """
    template_name = "archive.html"
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Получаем параметр type из URL
        animal_type = self.request.GET.get('type', '')
        context['animal_type'] = animal_type
        context['is_lamb_archive'] = animal_type == 'Lamb'
        return context


class AnimalActionsViewSet(viewsets.ViewSet):
    permission_classes = [AllowAny]

    @action(detail=False, methods=["post"], url_path="bulk_archive")
    @_atomic_animal_action
    def bulk_archive(self, request):
        if not can_archive_animals(request.user):
            return Response({'error': ANIMAL_ARCHIVE_DENIED_MESSAGE}, status=status.HTTP_403_FORBIDDEN)

        animal_ids = request.data.get("animal_ids", [])
        status_id = request.data.get("status_id")

        if not animal_ids or not status_id:
            return Response(
                {"error": "Необходимо указать ID животных и статус."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            archive_status = Status.objects.get(pk=status_id)
        except Status.DoesNotExist:
            return Response(
                {"error": "Указанный статус не найден."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if archive_status.status_type not in ARCHIVE_STATUS_NAMES:
            return Response(
                {"error": "Для архивирования можно выбрать только архивный статус."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            archive_date = (
                _parse_iso_date(str(request.data["status_date"]), "дату архивирования")
                if request.data.get("status_date") else timezone.localdate()
            )
        except ValueError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        # CLINICAL BRIDGE: bulk QuerySet.update bypasses model signals.
        list(Tag.objects.select_for_update().filter(pk__in=animal_ids).order_by("pk"))
        from begunici.app_types.clinical.models import Episode
        treatment = Episode.objects.filter(tag_id__in=animal_ids, closed_on__isnull=True).first()
        if treatment:
            return Response({"treatment_required": "Сначала завершите лечение и подтвердите расход.", "treatment_url": f"/animals/treatment/{treatment.pk}/?finish=1"}, status=409)

        updated_count = 0
        animal_models = [Maker, Ram, Ewe, Sheep]
        for model in animal_models:
            # Мы используем tag__id, так как animal_ids - это ID бирок
            queryset = model.objects.filter(tag__id__in=animal_ids)
            mothers = list(queryset.filter(is_archived=False).select_related("tag")) if model in (Ewe, Sheep) else []
            model_updated_count = queryset.update(animal_status=archive_status, is_archived=True)
            for mother in mothers:
                mother.animal_status = archive_status
                mother.is_archived = True
                try:
                    close_active_lambings_on_archive(mother, archive_date, actor=request.user)
                except DjangoValidationError as exc:
                    return Response({"error": exc.messages}, status=status.HTTP_400_BAD_REQUEST)
            updated_count += model_updated_count
            if model is Sheep and model_updated_count:
                record_dashboard_culling_snapshot()

        return Response(
            {"success": f"Статус обновлен для {updated_count} животных."},
            status=status.HTTP_200_OK,
        )


class ArchiveViewSet(ListModelMixin, GenericViewSet):
    """
    ViewSet для общего архива животных.
    """

    serializer_class = ArchiveAnimalSerializer
    filter_backends = [OrderingFilter]  # Убираем DjangoFilterBackend, так как работаем со списком
    ordering_fields = ["birth_date", "tag__tag_number"]
    pagination_class = PaginationSetting  # Возвращаем пагинацию по 10 записей

    def _build_archive_act_rows(self, animals_list):
        """Группирует архивные животные в строки актов для страницы актов выбытия."""
        from .act_numbering import act_sort_key, archive_number, archive_source
        from .age_utils import as_local_date
        rows_by_key = {}

        for animal in animals_list:
            tag = getattr(animal, "tag", None)
            if not tag:
                continue

            archive_act = tag.archive_acts.order_by("-updated_at", "-id").first()
            group_key = str(archive_act.act_group_key) if archive_act and archive_act.act_group_key else ""
            row_key = group_key or f"{animal.get_animal_type()}::{tag.tag_number}"

            if row_key in rows_by_key:
                continue

            group_animals = [animal]
            if group_key:
                group_animals = []
                group_acts = (
                    ArchiveAct.objects.filter(act_group_key=archive_act.act_group_key)
                    .select_related("tag")
                    .order_by("id")
                )
                for group_act in group_acts:
                    group_tag_number = group_act.tag.tag_number if group_act.tag else ""
                    group_animal = find_archive_act_animal(group_act.animal_type, group_tag_number)
                    if group_animal and getattr(group_animal, "is_archived", False):
                        group_animals.append(group_animal)

                if not group_animals:
                    group_animals = [animal]

            first_animal = group_animals[0]
            first_tag = first_animal.tag
            first_status = first_animal.animal_status
            tag_items = []
            for group_animal in group_animals:
                group_tag = group_animal.tag
                if not group_tag:
                    continue
                tag_items.append(
                    {
                        "animal_type": group_animal.get_animal_type(),
                        "tag_number": group_tag.tag_number,
                        "display_name": (
                            group_animal.get_display_name()
                            if hasattr(group_animal, "get_display_name")
                            else group_tag.tag_number
                        ),
                    }
                )

            archived_date = ArchiveAnimalSerializer._get_archive_date_from_act(
                first_tag, first_status.status_type if first_status else None,
            )
            rows_by_key[row_key] = {
                "act_number": archive_number(archive_act, first_animal),
                "act_date": archive_source(archive_act).date if archive_act else as_local_date(archived_date),
                "tag_number": first_tag.tag_number if first_tag else "",
                "animal_type": first_animal.get_animal_type(),
                "display_name": ", ".join(item["display_name"] for item in tag_items) or (first_tag.tag_number if first_tag else ""),
                "group_animals": tag_items,
                "status": first_status.status_type if first_status else "Нет данных",
                "status_color": first_status.color if first_status else "#FFFFFF",
                "archived_date": archived_date,
                "can_download_act": bool(
                    get_archive_act_template_config(first_status.status_type if first_status else "")
                ),
            }

        return sorted(
            rows_by_key.values(),
            key=lambda row: act_sort_key(row["act_number"], row["act_date"]),
            reverse=True,
        )

    def get_queryset(self):
        """
        Получаем архив всех животных, объединяя модели Maker, Sheep, Ewe и Ram.
        Сортируем по дате архивирования (самые свежие первыми).
        """
        from django.db.models import Q
        from begunici.app_types.veterinary.vet_models import StatusHistory
        
        animal_type = self.request.query_params.get("type", None)
        search = self.request.query_params.get('search', '').strip()
        status_filter = self.request.query_params.get('animal_status', None)
        place_filter = self.request.query_params.get('place', None)
        archive_date_from = self.request.query_params.get('archive_date_from', None)
        archive_date_to = self.request.query_params.get('archive_date_to', None)
        mother_tag_filter = self.request.query_params.get('mother_tag', '').strip()

        # Создаем варианты поиска в разных регистрах если есть поиск
        search_filter = Q()
        if search:
            search_filter = (
                _build_case_variants_filter("tag__tag_number", search)
                | _build_case_variants_filter("animal_status__status_type", search)
                | _build_icontains_multi_filter("rshn_tag", search)
                | _build_case_variants_filter("place__sheepfold", search)
            )

        def apply_filters(queryset):
            """Применяем фильтры к queryset"""
            if search:
                queryset = queryset.filter(search_filter)
            if status_filter:
                queryset = queryset.filter(animal_status_id=status_filter)
            if place_filter:
                queryset = queryset.filter(place_id=place_filter)
            if mother_tag_filter:
                queryset = queryset.filter(_build_case_variants_filter('mother', mother_tag_filter))
            return queryset

        def sort_by_archive_date(animals_list):
            """Сортируем список животных по дате архивирования и фильтруем по диапазону дат"""
            from datetime import datetime, date
            
            def get_archive_date(animal):
                try:
                    archive_act = (
                        animal.tag.archive_acts.order_by("-updated_at", "-id").first()
                        if getattr(animal, "tag", None)
                        else None
                    )
                    if archive_act and archive_act.status_date:
                        return archive_act.status_date

                    # Fallback для старых архивных животных без ArchiveAct.
                    status_history = StatusHistory.objects.filter(
                        tag=animal.tag,
                        new_status=animal.animal_status,
                    ).order_by('-change_date', '-id').first()
                    if status_history and status_history.change_date:
                        return (
                            status_history.change_date.date()
                            if hasattr(status_history.change_date, "date")
                            else status_history.change_date
                        )

                    return animal.birth_date or date.min
                except Exception as e:
                    # В случае ошибки используем минимальную дату
                    print(f"Ошибка сортировки для {animal.tag.tag_number}: {e}")
                    return date.min
            
            # Фильтруем по диапазону дат архивирования
            if archive_date_from or archive_date_to:
                filtered_animals = []
                
                for animal in animals_list:
                    archive_date = get_archive_date(animal)
                    
                    # Преобразуем datetime в date для сравнения
                    if hasattr(archive_date, 'date'):
                        archive_date = archive_date.date()
                    elif isinstance(archive_date, datetime):
                        archive_date = archive_date.date()
                    
                    # Проверяем диапазон дат
                    date_matches = True
                    
                    if archive_date_from:
                        try:
                            from_date = datetime.strptime(archive_date_from, '%Y-%m-%d').date()
                            if archive_date < from_date:
                                date_matches = False
                        except ValueError:
                            pass  # Игнорируем неверный формат даты
                    
                    if archive_date_to and date_matches:
                        try:
                            to_date = datetime.strptime(archive_date_to, '%Y-%m-%d').date()
                            if archive_date > to_date:
                                date_matches = False
                        except ValueError:
                            pass  # Игнорируем неверный формат даты
                    
                    if date_matches:
                        filtered_animals.append(animal)
                
                animals_list = filtered_animals
            
            # Сортируем по дате архивирования (новые первыми)
            try:
                animals_list.sort(key=get_archive_date, reverse=True)
            except Exception as e:
                print(f"Ошибка при сортировке: {e}")
                # Fallback - сортируем по ID
                animals_list.sort(key=lambda x: x.id, reverse=True)
            
            return animals_list

        if animal_type == "Maker":
            queryset = Maker.objects.filter(is_archived=True).select_related('tag', 'animal_status', 'place')
            queryset = apply_filters(queryset)
            # Для конкретного типа тоже применяем сортировку по дате архивирования
            animals_list = list(queryset)
            return sort_by_archive_date(animals_list)
        elif animal_type == "Sheep":
            queryset = Sheep.objects.filter(is_archived=True).select_related('tag', 'animal_status', 'place')
            queryset = apply_filters(queryset)
            animals_list = list(queryset)
            return sort_by_archive_date(animals_list)
        elif animal_type == "Ewe":
            queryset = Ewe.objects.filter(is_archived=True).select_related('tag', 'animal_status', 'place')
            queryset = apply_filters(queryset)
            animals_list = list(queryset)
            return sort_by_archive_date(animals_list)
        elif animal_type == "Ram":
            queryset = Ram.objects.filter(is_archived=True).select_related('tag', 'animal_status', 'place')
            queryset = apply_filters(queryset)
            animals_list = list(queryset)
            return sort_by_archive_date(animals_list)
        elif animal_type == "Lamb":
            # Отдельный архив ягнят:
            # - только ярки/баранчики
            # - без отбивки
            # - младше 100 дней
            # - независимо от архивных животных
            lamb_cutoff_date = timezone.localdate() - timedelta(days=100)
            archive_status_names = ARCHIVE_STATUS_NAMES

            ewes_qs = Ewe.objects.filter(
                animal_status__status_type__in=archive_status_names,
                date_otbivka__isnull=True,
                birth_date__isnull=False,
                birth_date__gt=lamb_cutoff_date,
            ).select_related('tag', 'animal_status', 'place')
            rams_qs = Ram.objects.filter(
                animal_status__status_type__in=archive_status_names,
                date_otbivka__isnull=True,
                birth_date__isnull=False,
                birth_date__gt=lamb_cutoff_date,
            ).select_related('tag', 'animal_status', 'place')

            ewes_qs = apply_filters(ewes_qs)
            rams_qs = apply_filters(rams_qs)

            lambs = list(ewes_qs) + list(rams_qs)
            return sort_by_archive_date(lambs)
        else:
            # Для общего архива объединяем все типы животных
            makers_qs = Maker.objects.filter(is_archived=True).select_related('tag', 'animal_status', 'place')
            sheep_qs = Sheep.objects.filter(is_archived=True).select_related('tag', 'animal_status', 'place')
            ewes_qs = Ewe.objects.filter(is_archived=True).select_related('tag', 'animal_status', 'place')
            rams_qs = Ram.objects.filter(is_archived=True).select_related('tag', 'animal_status', 'place')
            
            # Применяем фильтры к каждому queryset
            makers_qs = apply_filters(makers_qs)
            sheep_qs = apply_filters(sheep_qs)
            ewes_qs = apply_filters(ewes_qs)
            rams_qs = apply_filters(rams_qs)
            
            # Объединяем все QuerySet'ы в список
            all_animals = list(makers_qs) + list(sheep_qs) + list(ewes_qs) + list(rams_qs)
            
            # Сортируем по дате архивирования
            all_animals = sort_by_archive_date(all_animals)
            
            return all_animals

    def list(self, request, *args, **kwargs):
        """
        Переопределяем list для работы со списком животных
        """
        queryset = self.get_queryset()
        
        # Если это список (общий архив), применяем пагинацию вручную
        if isinstance(queryset, list):
            page = self.paginate_queryset(queryset)
            if page is not None:
                serializer = self.get_serializer(page, many=True)
                return self.get_paginated_response(serializer.data)
            
            serializer = self.get_serializer(queryset, many=True)
            return Response(serializer.data)
        else:
            # Если это QuerySet (конкретный тип), используем стандартную логику
            return super().list(request, *args, **kwargs)

# Представления для страниц


COMMON_ANIMAL_TYPE_MAP = {
    "maker": (Maker, "Баран-Производитель"),
    "ram": (Ram, "Баранчик"),
    "ewe": (Ewe, "Ярка"),
    "sheep": (Sheep, "Овцематка"),
}


def _split_multi_search_terms(value):
    if value is None:
        return []
    return [term.strip() for term in str(value).split(",") if term.strip()]


def _build_single_case_variants_filter(field_name, value):
    lowered = value.lower()
    uppered = value.upper()
    titled = value.title()
    return (
        Q(**{f"{field_name}__exact": value})
        | Q(**{f"{field_name}__exact": lowered})
        | Q(**{f"{field_name}__exact": uppered})
        | Q(**{f"{field_name}__exact": titled})
        | Q(**{f"{field_name}__contains": value})
        | Q(**{f"{field_name}__contains": lowered})
        | Q(**{f"{field_name}__contains": uppered})
        | Q(**{f"{field_name}__contains": titled})
    )


def _build_case_variants_filter(field_name, value):
    combined_q = Q()
    for term in _split_multi_search_terms(value):
        combined_q |= _build_single_case_variants_filter(field_name, term)
    return combined_q


def _build_icontains_multi_filter(field_name, value):
    combined_q = Q()
    for term in _split_multi_search_terms(value):
        combined_q |= Q(**{f"{field_name}__icontains": term})
    return combined_q


def _get_tag_ids_by_rshn_search(search):
    rshn_filter = _build_icontains_multi_filter("rshn_tag", search)
    if not rshn_filter:
        return []

    tag_ids = set()
    for model, _ in COMMON_ANIMAL_TYPE_MAP.values():
        tag_ids.update(
            model.objects.filter(rshn_filter, tag__isnull=False).values_list("tag_id", flat=True)
        )
    return list(tag_ids)


def _build_tag_or_rshn_relation_filter(tag_relation_name, search):
    search_filter = _build_case_variants_filter(f"{tag_relation_name}__tag_number", search)
    rshn_tag_ids = _get_tag_ids_by_rshn_search(search)
    if rshn_tag_ids:
        search_filter |= Q(**{f"{tag_relation_name}_id__in": rshn_tag_ids})
    return search_filter


def _matches_multi_search(value, search):
    terms = [term.lower() for term in _split_multi_search_terms(search)]
    if not terms:
        return True
    text = str(value or "").lower()
    return any(term in text for term in terms)


def _matches_tag_or_rshn_search(tag_number, rshn_tag, search):
    return _matches_multi_search(tag_number, search) or _matches_multi_search(rshn_tag, search)


def _format_dorper_display(animal):
    if animal.dorper_percentage is None:
        return None

    percentage = float(animal.dorper_percentage)
    if percentage == int(percentage):
        formatted = f"{int(percentage)}%"
    else:
        formatted = f"{percentage:g}%"

    if getattr(animal, "is_manual_dorper", False):
        formatted += "*"
    return formatted


@api_view(["GET"])
@permission_classes([AllowAny])
def common_animals_api(request):
    """
    Объединенный список животных (makers/rams/ewes/sheeps) с общей пагинацией и фильтрами.
    """
    search = request.query_params.get("search", "").strip()
    birth_date_from_raw = request.query_params.get("birth_date_from", "").strip()
    birth_date_to_raw = request.query_params.get("birth_date_to", "").strip()
    date_otbivka_from_raw = request.query_params.get("date_otbivka_from", "").strip()
    date_otbivka_to_raw = request.query_params.get("date_otbivka_to", "").strip()
    age_min_raw = request.query_params.get("age_min", "").strip()
    age_max_raw = request.query_params.get("age_max", "").strip()
    weight_min_raw = request.query_params.get("weight_min", "").strip()
    weight_max_raw = request.query_params.get("weight_max", "").strip()
    father_tag = request.query_params.get("father_tag", "").strip()
    mother_tag = request.query_params.get("mother_tag", "").strip()
    animal_type_filter = request.query_params.get("animal_type", "").strip().lower()
    status_filter = request.query_params.get("animal_status", "").strip()
    place_filter = request.query_params.get("place", "").strip()
    has_rshn_tag = request.query_params.get("has_rshn_tag", "").strip()
    is_reject = request.query_params.get("is_reject", "").strip()
    is_for_sale = request.query_params.get("is_for_sale", "").strip()

    page_raw = request.query_params.get("page", "1")
    page_size_raw = request.query_params.get("page_size", "10")

    try:
        page_number = max(int(page_raw), 1)
    except (TypeError, ValueError):
        page_number = 1

    try:
        page_size = int(page_size_raw)
    except (TypeError, ValueError):
        page_size = 10
    page_size = min(max(page_size, 1), 100)

    birth_date_from = None
    if birth_date_from_raw:
        try:
            birth_date_from = datetime.strptime(birth_date_from_raw, "%Y-%m-%d").date()
        except ValueError:
            birth_date_from = None

    birth_date_to = None
    if birth_date_to_raw:
        try:
            birth_date_to = datetime.strptime(birth_date_to_raw, "%Y-%m-%d").date()
        except ValueError:
            birth_date_to = None

    date_otbivka_from = None
    if date_otbivka_from_raw:
        try:
            date_otbivka_from = datetime.strptime(date_otbivka_from_raw, "%Y-%m-%d").date()
        except ValueError:
            date_otbivka_from = None

    date_otbivka_to = None
    if date_otbivka_to_raw:
        try:
            date_otbivka_to = datetime.strptime(date_otbivka_to_raw, "%Y-%m-%d").date()
        except ValueError:
            date_otbivka_to = None

    age_min = None
    if age_min_raw:
        try:
            age_min = Decimal(age_min_raw.replace(",", "."))
        except Exception:
            age_min = None

    age_max = None
    if age_max_raw:
        try:
            age_max = Decimal(age_max_raw.replace(",", "."))
        except Exception:
            age_max = None

    def apply_filters(queryset, model_key):
        queryset = queryset.filter(is_archived=False).select_related("tag", "animal_status", "place")

        if search:
            search_filter = _build_case_variants_filter("tag__tag_number", search) | _build_case_variants_filter(
                "animal_status__status_type", search
            ) | _build_icontains_multi_filter("rshn_tag", search) | _build_case_variants_filter("place__sheepfold", search)

            if model_key == "maker":
                search_filter |= Q(name__icontains=search)

            queryset = queryset.filter(search_filter)

        if status_filter:
            queryset = queryset.filter(animal_status_id=status_filter)

        if place_filter:
            queryset = queryset.filter(place_id=place_filter)

        if birth_date_from:
            queryset = queryset.filter(birth_date__gte=birth_date_from)

        if birth_date_to:
            queryset = queryset.filter(birth_date__lte=birth_date_to)

        if date_otbivka_from:
            queryset = queryset.filter(date_otbivka__gte=date_otbivka_from)

        if date_otbivka_to:
            queryset = queryset.filter(date_otbivka__lte=date_otbivka_to)

        queryset = filter_queryset_by_age(queryset, age_min, age_max)

        if father_tag:
            queryset = queryset.filter(_build_case_variants_filter("father", father_tag))

        if mother_tag:
            queryset = queryset.filter(_build_case_variants_filter("mother", mother_tag))

        if _is_truthy_filter_value(has_rshn_tag):
            queryset = _filter_queryset_with_rshn_tag(queryset)

        if _is_truthy_filter_value(is_reject):
            queryset = queryset.filter(is_reject=True)
        if _is_truthy_filter_value(is_for_sale):
            queryset = queryset.filter(is_for_sale=True)

        queryset = _filter_queryset_by_latest_weight(queryset, weight_min_raw, weight_max_raw)

        return queryset

    if animal_type_filter:
        if animal_type_filter in COMMON_ANIMAL_TYPE_MAP:
            selected_types = [animal_type_filter]
        else:
            selected_types = []
    else:
        selected_types = list(COMMON_ANIMAL_TYPE_MAP.keys())

    if request.query_params.get("selection") == "1":
        selected = []
        for type_key in selected_types:
            model, _ = COMMON_ANIMAL_TYPE_MAP[type_key]
            selected.extend(
                {"animalType": type_key, "tagNumber": tag, "tagId": tag_id}
                for tag, tag_id in apply_filters(model.objects.all(), type_key).values_list("tag__tag_number", "tag_id")
            )
        return Response({"results": selected})

    combined_animals = []
    for type_key in selected_types:
        model, type_label = COMMON_ANIMAL_TYPE_MAP[type_key]
        queryset = apply_filters(model.objects.all(), type_key)
        for animal in queryset:
            combined_animals.append((type_key, type_label, animal))

    # Общая сортировка по фактическому созданию через ID бирки (новые сверху)
    combined_animals.sort(key=lambda item: item[2].tag_id, reverse=True)

    paginator = Paginator(combined_animals, page_size)
    page_obj = paginator.get_page(page_number)

    results = []
    for animal_type, animal_type_label, animal in page_obj.object_list:
        display_name = animal.tag.tag_number
        if animal_type == "maker" and getattr(animal, "name", None):
            display_name = f"{animal.name}({animal.tag.tag_number})"

        last_weight = WeightRecord.objects.filter(tag=animal.tag).order_by("-weight_date", "-id").first()
        last_vet = (
            Veterinary.objects.filter(tag=animal.tag)
            .select_related("veterinary_care")
            .order_by("-date_of_care")
            .first()
        )
        last_vet_care_date = last_vet.get_care_date() if last_vet else None

        results.append(
            {
                "id": animal.id,
                "tag_id": animal.tag_id,
                "animal_type": animal_type,
                "animal_type_label": animal_type_label,
                "display_name": display_name,
                "tag": {"tag_number": animal.tag.tag_number},
                "animal_status": (
                    {
                        "status_type": animal.animal_status.status_type,
                        "color": animal.animal_status.color,
                    }
                    if animal.animal_status
                    else None
                ),
                "age": animal.get_age_display(),
                "place": {"sheepfold": animal.place.sheepfold} if animal.place else None,
                "dorper_display": _format_dorper_display(animal),
                "is_reject": animal.is_reject,
                "is_for_sale": animal.is_for_sale,
                "is_in_treatment": animal.is_in_treatment,
                "last_weight": float(last_weight.weight) if last_weight else None,
                "last_weight_date": last_weight.weight_date.strftime("%Y-%m-%d") if last_weight else None,
                "last_vet_date": last_vet_care_date.isoformat() if last_vet_care_date else None,
                "last_vet_name": (
                    last_vet.veterinary_care.care_name
                    if last_vet and last_vet.veterinary_care
                    else None
                ),
                "last_vet_medication": (
                    last_vet.veterinary_care.medication
                    if last_vet and last_vet.veterinary_care
                    else None
                ),
                "working_condition": getattr(animal, "working_condition", None),
                "rshn_tag": animal.rshn_tag,
                "note": animal.note or "",
            }
        )

    def build_page_url(page_value):
        query_params = request.query_params.copy()
        query_params["page"] = page_value
        return request.build_absolute_uri(f"{request.path}?{query_params.urlencode()}")

    return Response(
        {
            "count": paginator.count,
            "next": build_page_url(page_obj.next_page_number()) if page_obj.has_next() else None,
            "previous": build_page_url(page_obj.previous_page_number()) if page_obj.has_previous() else None,
            "results": results,
        },
        status=status.HTTP_200_OK,
    )


def animals(request):
    return render(request, "animals.html")


def create_animal(request):
    return render(request, "create_animal.html")


def common_animals(request):
    return render(request, "common.html")


def young_stock(request):
    return render(request, "young_stock.html")


def _get_young_stock_cutoff_date():
    return timezone.localdate() - relativedelta(months=7)


def _get_animal_url_by_type(animal_type, tag_number):
    route_map = {
        "maker": "animals:maker-detail",
        "ram": "animals:ram-detail",
        "ewe": "animals:ewe-detail",
        "sheep": "animals:sheep-detail",
    }
    route_name = route_map.get(animal_type)
    if not route_name or not tag_number:
        return None
    return reverse(route_name, kwargs={"tag_number": tag_number})


def _get_mother_link_by_tag(mother_tag):
    mother_tag = (mother_tag or "").strip()
    if not mother_tag:
        return "-", None

    for model, route_name in ((Sheep, "animals:sheep-detail"), (Ewe, "animals:ewe-detail")):
        mother = model.objects.select_related("tag").filter(
            _build_case_variants_filter("tag__tag_number", mother_tag)
        ).first()
        if mother and mother.tag:
            tag_number = mother.tag.tag_number
            return tag_number, reverse(route_name, kwargs={"tag_number": tag_number})

    return mother_tag, None


def _parse_date_filter(raw_value):
    raw_value = (raw_value or "").strip()
    if not raw_value:
        return None
    try:
        return datetime.strptime(raw_value, "%Y-%m-%d").date()
    except ValueError:
        return None


def _parse_decimal_filter(raw_value):
    if raw_value is None:
        return None
    try:
        value = Decimal(str(raw_value).strip().replace(",", "."))
    except InvalidOperation:
        return None
    return value if value.is_finite() else None


def _get_young_stock_filtered_items(query_params):
    search = query_params.get("search", "").strip()
    birth_date_from = _parse_date_filter(query_params.get("birth_date_from"))
    birth_date_to = _parse_date_filter(query_params.get("birth_date_to"))
    date_otbivka_from = _parse_date_filter(query_params.get("date_otbivka_from"))
    date_otbivka_to = _parse_date_filter(query_params.get("date_otbivka_to"))
    age_min = _parse_decimal_filter(query_params.get("age_min"))
    age_max = _parse_decimal_filter(query_params.get("age_max"))
    father_tag = query_params.get("father_tag", "").strip()
    mother_tag = query_params.get("mother_tag", "").strip()
    animal_type_filter = query_params.get("animal_type", "").strip().lower()
    has_rshn_tag = query_params.get("has_rshn_tag", "").strip()
    is_reject = query_params.get("is_reject", "").strip()
    is_for_sale = query_params.get("is_for_sale", "").strip()
    cutoff_date = _get_young_stock_cutoff_date()

    if animal_type_filter:
        selected_types = [animal_type_filter] if animal_type_filter in COMMON_ANIMAL_TYPE_MAP else []
    else:
        selected_types = list(COMMON_ANIMAL_TYPE_MAP.keys())

    items = []
    for animal_type, type_data in COMMON_ANIMAL_TYPE_MAP.items():
        if animal_type not in selected_types:
            continue

        model, type_label = type_data
        queryset = model.objects.filter(
            is_archived=False,
            birth_date__isnull=False,
            birth_date__gt=cutoff_date,
        ).select_related("tag", "animal_status", "place")

        if search:
            search_filter = (
                _build_case_variants_filter("tag__tag_number", search)
                | _build_icontains_multi_filter("rshn_tag", search)
                | _build_case_variants_filter("animal_status__status_type", search)
            )
            if animal_type == "maker":
                search_filter |= Q(name__icontains=search)
            queryset = queryset.filter(search_filter)

        if birth_date_from:
            queryset = queryset.filter(birth_date__gte=birth_date_from)
        if birth_date_to:
            queryset = queryset.filter(birth_date__lte=birth_date_to)
        if date_otbivka_from:
            queryset = queryset.filter(date_otbivka__gte=date_otbivka_from)
        if date_otbivka_to:
            queryset = queryset.filter(date_otbivka__lte=date_otbivka_to)
        queryset = filter_queryset_by_age(queryset, age_min, age_max)
        if father_tag:
            queryset = queryset.filter(_build_case_variants_filter("father", father_tag))
        if mother_tag:
            queryset = queryset.filter(_build_case_variants_filter("mother", mother_tag))
        if _is_truthy_filter_value(has_rshn_tag):
            queryset = _filter_queryset_with_rshn_tag(queryset)
        if _is_truthy_filter_value(is_reject):
            queryset = queryset.filter(is_reject=True)
        if _is_truthy_filter_value(is_for_sale):
            queryset = queryset.filter(is_for_sale=True)

        for animal in queryset:
            items.append((animal_type, type_label, animal))

    items.sort(key=lambda item: (item[2].birth_date or datetime.min.date(), item[2].tag_id), reverse=True)
    return items


def _build_young_stock_row(animal_type, type_label, animal):
    tag_number = animal.tag.tag_number if animal.tag else "-"
    mother_tag, mother_url = _get_mother_link_by_tag(animal.mother)

    return {
        "id": animal.id,
        "tag_id": animal.tag_id,
        "animal_type": animal_type,
        "animal_type_label": type_label,
        "tag_number": tag_number,
        "tag_url": _get_animal_url_by_type(animal_type, tag_number),
        "birth_type": format_birth_type_for_animal(animal),
        "birth_date": animal.birth_date.strftime("%Y-%m-%d") if animal.birth_date else "-",
        "birth_weight": _format_ewe_birth_weight(animal),
        "weaning": _format_ewe_weaning(animal),
        "mother_tag": mother_tag,
        "mother_url": mother_url,
        "is_reject": animal.is_reject,
        "is_for_sale": animal.is_for_sale,
        "is_in_treatment": animal.is_in_treatment,
    }


@api_view(["GET"])
@permission_classes([AllowAny])
def young_stock_api(request):
    page_raw = request.query_params.get("page", "1")
    page_size_raw = request.query_params.get("page_size", "10")

    try:
        page_number = max(int(page_raw), 1)
    except (TypeError, ValueError):
        page_number = 1

    try:
        page_size = int(page_size_raw)
    except (TypeError, ValueError):
        page_size = 10
    page_size = min(max(page_size, 1), 100)

    items = _get_young_stock_filtered_items(request.query_params)
    if request.query_params.get("selection") == "1":
        return Response({"results": [
            {"animalType": animal_type, "tagNumber": animal.tag.tag_number}
            for animal_type, _, animal in items
        ]})
    paginator = Paginator(items, page_size)
    page_obj = paginator.get_page(page_number)
    results = [
        _build_young_stock_row(animal_type, type_label, animal)
        for animal_type, type_label, animal in page_obj.object_list
    ]

    def build_page_url(page_value):
        query_params = request.query_params.copy()
        query_params["page"] = page_value
        return request.build_absolute_uri(f"{request.path}?{query_params.urlencode()}")

    return Response(
        {
            "count": paginator.count,
            "next": build_page_url(page_obj.next_page_number()) if page_obj.has_next() else None,
            "previous": build_page_url(page_obj.previous_page_number()) if page_obj.has_previous() else None,
            "results": results,
        },
        status=status.HTTP_200_OK,
    )


def _filter_young_stock_selected_items(items, selected_raw):
    selected_terms = selected_raw if isinstance(selected_raw, list) else _split_multi_search_terms(selected_raw)
    if not selected_terms:
        return items

    selected_keys = set()
    for term in selected_terms:
        if ":" not in term:
            continue
        animal_type, tag_number = term.split(":", 1)
        animal_type = animal_type.strip().lower()
        tag_number = tag_number.strip().lower()
        if animal_type and tag_number:
            selected_keys.add((animal_type, tag_number))

    if not selected_keys:
        return items

    return [
        item
        for item in items
        if (item[0], item[2].tag.tag_number.lower() if item[2].tag else "") in selected_keys
    ]


@api_view(["GET", "POST"])
@permission_classes([AllowAny])
def young_stock_export_excel(request):
    if request.method == "POST":
        tags = request.data.get("selected")
        if not isinstance(tags, list) or not tags or any(
            not isinstance(tag, str) or not all(part.strip() for part in tag.split(":", 1)) or ":" not in tag
            for tag in tags
        ):
            return Response({"error": "Не удалось прочитать список выбранных животных."}, status=status.HTTP_400_BAD_REQUEST)
        items = _filter_young_stock_selected_items(_get_young_stock_filtered_items({}), tags)
    else:
        items = _filter_young_stock_selected_items(_get_young_stock_filtered_items(request.query_params), request.GET.get("selected", ""))

    rows = []
    for idx, (animal_type, type_label, animal) in enumerate(items, start=1):
        row = _build_young_stock_row(animal_type, type_label, animal)
        rows.append(
            [
                idx,
                row["tag_number"],
                row["birth_type"],
                _format_date_for_excel(animal.birth_date),
                row["birth_weight"],
                row["weaning"],
                row["mother_tag"],
            ]
        )

    headers, rows = _add_animal_breed_export_columns(
        ["№", "Номер приплода (бирка)", "Тип рождения", "Дата рождения", "Вес при рождении",
         "Отбивка", "Номер матери (бирка)"],
        rows, [animal for _, _, animal in items],
    )
    return _build_excel_response(
        filename_prefix="young_stock",
        sheet_title="Приплод",
        headers=headers,
        rows=rows,
    )


JOURNAL_MONTHS = [
    (1, "Январь"),
    (2, "Февраль"),
    (3, "Март"),
    (4, "Апрель"),
    (5, "Май"),
    (6, "Июнь"),
    (7, "Июль"),
    (8, "Август"),
    (9, "Сентябрь"),
    (10, "Октябрь"),
    (11, "Ноябрь"),
    (12, "Декабрь"),
]


def _parse_int_param(value, min_value=None, max_value=None):
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None

    if min_value is not None and parsed < min_value:
        return None
    if max_value is not None and parsed > max_value:
        return None
    return parsed


def _get_month_year_filters(request):
    month = _parse_int_param(request.GET.get("month"), 1, 12)
    year = _parse_int_param(request.GET.get("year"), 1900, 9999)
    month_from = _parse_int_param(request.GET.get("month_from"), 1, 12)
    month_to = _parse_int_param(request.GET.get("month_to"), 1, 12)
    return month, year, month_from, month_to


def _build_base_query(request):
    query = request.GET.copy()
    query.pop("page", None)
    query.pop("export", None)
    return query.urlencode()


def _apply_month_year_filter(
    queryset,
    field_name,
    month=None,
    year=None,
    month_from=None,
    month_to=None,
):
    if year:
        queryset = queryset.filter(**{f"{field_name}__year": year})

    if month:
        return queryset.filter(**{f"{field_name}__month": month})

    # Keep range filter safe if user selected reversed bounds.
    if month_from and month_to and month_from > month_to:
        month_from, month_to = month_to, month_from

    if month_from:
        queryset = queryset.filter(**{f"{field_name}__month__gte": month_from})
    if month_to:
        queryset = queryset.filter(**{f"{field_name}__month__lte": month_to})
    return queryset


def _get_year_options_from_queryset(queryset, field_name):
    years = sorted(
        {
            dt.year
            for dt in queryset.values_list(field_name, flat=True)
            if dt is not None
        },
        reverse=True,
    )
    if not years:
        years = [timezone.now().year]
    return years


def _build_compact_pagination(page_obj, window=2):
    total_pages = page_obj.paginator.num_pages
    if total_pages <= 1:
        return [1]

    current_page = page_obj.number
    pages = {1, total_pages}

    start_page = max(1, current_page - window)
    end_page = min(total_pages, current_page + window)
    pages.update(range(start_page, end_page + 1))

    sorted_pages = sorted(pages)
    compact_pages = []
    prev_page = None

    for page in sorted_pages:
        if prev_page is not None and page - prev_page > 1:
            if page - prev_page == 2:
                compact_pages.append(prev_page + 1)
            else:
                compact_pages.append(None)
        compact_pages.append(page)
        prev_page = page

    return compact_pages


def _format_weight_value(value):
    if value is None:
        return "-"
    try:
        dec = Decimal(value)
    except Exception:
        return "-"
    return f"{dec:.2f}".rstrip("0").rstrip(".")


def _format_weight_kg_fixed(value):
    if value is None:
        return "-"
    try:
        return f"{Decimal(value):.2f} кг"
    except Exception:
        return "-"


EXCEL_DATE_FORMAT = "dd.mm.yyyy"


def _format_weight_record_date_text(record):
    if not record:
        return "-"
    return f"{record.weight_date.strftime('%d.%m.%Y')}: {_format_weight_kg_fixed(record.weight)}"


def _format_weight_record_value(record):
    if not record:
        return "-"
    return _format_weight_kg_fixed(record.weight)


def _format_weight_record_export_parts(record):
    if not record:
        return "-", "-"
    return _format_date_for_excel(record.weight_date), _format_weight_record_value(record)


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


def _format_ewe_birth_weight(animal):
    weight_record = _get_weight_record_near_date(animal.tag, animal.birth_date)
    return _format_weight_kg_fixed(weight_record.weight) if weight_record else "-"


def _format_ewe_weaning(animal):
    weight_record = _get_weight_record_near_date(animal.tag, animal.date_otbivka)
    return _format_weight_record_date_text(weight_record)


def _get_ewe_weaning_export_parts(animal):
    weight_record = _get_weight_record_near_date(animal.tag, animal.date_otbivka)
    return _format_weight_record_export_parts(weight_record)


def _format_scheduled_weighing(animal, months_after_birth, delta_days=15):
    if not animal.birth_date:
        return "-"
    target_date = animal.birth_date + relativedelta(months=months_after_birth)
    weight_record = _get_weight_record_near_date(animal.tag, target_date, delta_days=delta_days)
    return _format_weight_record_date_text(weight_record)


def _get_scheduled_weighing_export_parts(animal, months_after_birth, delta_days=15):
    if not animal.birth_date:
        return "-", "-"
    target_date = animal.birth_date + relativedelta(months=months_after_birth)
    weight_record = _get_weight_record_near_date(animal.tag, target_date, delta_days=delta_days)
    return _format_weight_record_export_parts(weight_record)


def _format_last_vet(animal):
    care_date, care_text = _get_last_vet_parts(animal)
    if not care_date:
        return "-"
    return f"{care_date.strftime('%d.%m.%Y')}: {care_text}"


def _get_last_vet_parts(animal):
    vet_record = (
        Veterinary.objects.filter(tag=animal.tag)
        .select_related("veterinary_care")
        .order_by("-date_of_care", "-id")
        .first()
    )
    if not vet_record or not vet_record.veterinary_care:
        return None, "-"

    care = vet_record.veterinary_care
    care_type = care.care_name or "-"
    medication = care.medication or "без препарата"
    care_date = vet_record.get_care_date()
    return care_date, f"{care_type} ({medication})"


ANIMAL_EXPORT_MASS_HEADERS = {
    'Первичное взвешивание': 'Живая масса (первичное взвешивание), кг',
    'Вторичное взвешивание': 'Живая масса (вторичное взвешивание), кг',
    'Заключительное взвешивание': 'Живая масса (заключительное взвешивание), кг',
    'Последнее взвешивание': 'Живая масса (последнее взвешивание), кг',
}


def _add_animal_breed_export_columns(headers, rows, animals):
    position = headers.index('Тип животного') + 1 if 'Тип животного' in headers else headers.index('№') + 1
    headers = [ANIMAL_EXPORT_MASS_HEADERS.get(header, header) for header in headers]
    headers[position:position] = ['Порода', DORPER_EXPORT_LABEL]
    result = [
        [*row[:position], animal.get_breed_display(), _format_dorper_display(animal) or '-', *row[position:]]
        for row, animal in zip(rows, animals, strict=True)
    ]
    return headers, result


def _get_ewe_insemination_export_dates(animals):
    ewe_ids = {animal.pk for animal in animals}
    dates = {}

    def remember(pk, value):
        if value is not None and (pk not in dates or dates[pk] < value):
            dates[pk] = value

    groups = (LambingGroup.objects.filter(ewes__pk__in=ewe_ids)
              .filter(Q(maker__isnull=False) | Q(ram__isnull=False))
              .distinct().prefetch_related('ewes'))
    for group in groups:
        for ewe in group.ewes.all():
            if ewe.pk in ewe_ids:
                remember(ewe.pk, group.get_father_placement_date())
    for lambing in Lambing.objects.filter(ewe_id__in=ewe_ids).select_related('source_group'):
        remember(lambing.ewe_id, get_lambing_placement_date(lambing))
    return dates


def _split_sheep_last_insemination(animal):
    data = build_sheep_last_insemination_data(animal)
    if not data:
        return None, "-"
    return _format_date_for_excel(data.get("date")), data.get("father_tag") or "-"


def _split_sheep_last_lambing(animal):
    summary = build_sheep_last_lambing_summary(animal)
    if not summary:
        return None, "-"

    lambing_date = _format_date_for_excel(summary.get("date"))
    if summary.get("is_early_failure"):
        return lambing_date, "Досрочно завершен"

    children = summary.get("children") or []
    children_text = ", ".join(
        f"{child.get('tag_number', '-')} ({child.get('birth_weight') or '-'})"
        for child in children
    ) or "детей: 0"
    return lambing_date, f"{children_text}; м/р: {summary.get('dead_lambs_count', 0)}"


def _build_excel_response(filename_prefix, sheet_title, headers, rows, summary_lines=None, row_fills=None, text_columns=None, wrap_columns=None):
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, Alignment, PatternFill
        from openpyxl.utils import get_column_letter
    except ImportError:
        import csv
        import io

        output = io.StringIO()
        writer = csv.writer(output)
        if summary_lines:
            for summary_line in summary_lines:
                writer.writerow([summary_line])
            writer.writerow([])
        writer.writerow(headers)
        for row in rows:
            writer.writerow([_format_export_value_for_csv(value) for value in row])

        response = HttpResponse(output.getvalue(), content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = (
            f'attachment; filename="{filename_prefix}_{datetime.now().strftime("%Y-%m-%d")}.csv"'
        )
        return response

    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = sheet_title[:31]

    row_index = 1
    if summary_lines:
        for summary_line in summary_lines:
            worksheet.cell(row=row_index, column=1, value=summary_line)
            row_index += 1
        row_index += 1

    header_fill = PatternFill(start_color="4472C4", end_color="4472C4", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF")

    for col_index, header in enumerate(headers, start=1):
        cell = worksheet.cell(row=row_index, column=col_index, value=header)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")
        if wrap_columns:
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    row_fills = row_fills or {}

    for data_row_idx, data_row in enumerate(rows, start=row_index + 1):
        fill_color = row_fills.get(data_row_idx - row_index - 1)
        data_fill = (
            PatternFill(start_color=fill_color, end_color=fill_color, fill_type="solid")
            if fill_color
            else None
        )
        for col_index, value in enumerate(data_row, start=1):
            if text_columns and col_index in text_columns:
                cell = worksheet.cell(row=data_row_idx, column=col_index, value=str(value))
                cell.data_type = "s"
            else:
                _write_excel_cell(worksheet, data_row_idx, col_index, value)
            if data_fill:
                worksheet.cell(row=data_row_idx, column=col_index).fill = data_fill
            if wrap_columns and col_index in wrap_columns:
                worksheet.cell(row=data_row_idx, column=col_index).alignment = Alignment(vertical="top", wrap_text=True)

    for col_index in range(1, len(headers) + 1):
        max_length = len(str(headers[col_index - 1]))
        for row_idx in range(row_index + 1, row_index + 1 + len(rows)):
            cell_value = worksheet.cell(row=row_idx, column=col_index).value
            if cell_value is not None:
                max_length = max(max_length, len(str(cell_value)))
        worksheet.column_dimensions[get_column_letter(col_index)].width = min(max_length + 2, 60)

    response = HttpResponse(
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    response["Content-Disposition"] = (
        f'attachment; filename="{filename_prefix}_{datetime.now().strftime("%Y-%m-%d")}.xlsx"'
    )
    workbook.save(response)
    return response


def _get_mother_link_data(lambing):
    if lambing.sheep and lambing.sheep.tag:
        tag_number = lambing.sheep.tag.tag_number
        return tag_number, reverse("animals:sheep-detail", kwargs={"tag_number": tag_number})
    if lambing.ewe and lambing.ewe.tag:
        tag_number = lambing.ewe.tag.tag_number
        return tag_number, reverse("animals:ewe-detail", kwargs={"tag_number": tag_number})
    return lambing.get_mother_tag() or "-", None


def _get_father_link_data(lambing):
    if lambing.maker and lambing.maker.tag:
        tag_number = lambing.maker.tag.tag_number
        return tag_number, reverse("animals:maker-detail", kwargs={"tag_number": tag_number})
    if lambing.ram and lambing.ram.tag:
        tag_number = lambing.ram.tag.tag_number
        return tag_number, reverse("animals:ram-detail", kwargs={"tag_number": tag_number})
    return "-", None


def _get_lamb_child_link_data(child):
    if not child or not child.tag:
        return None

    tag_number = child.tag.tag_number
    animal_type = child.get_animal_type() if hasattr(child, "get_animal_type") else None
    url_map = {
        "Ewe": "animals:ewe-detail",
        "Sheep": "animals:sheep-detail",
        "Ram": "animals:ram-detail",
    }
    url_name = url_map.get(animal_type)
    url = reverse(url_name, kwargs={"tag_number": tag_number}) if url_name else None
    return {"tag_number": tag_number, "url": url}


def _normalize_tag_value(value):
    return (value or "").strip().lower()


def _get_lambing_mother_key(lambing):
    return _normalize_tag_value(lambing.get_mother_tag())


def _parse_checkbox_param(raw_value):
    return str(raw_value).lower() in {"1", "true", "on", "yes"}


def _build_last_completed_lambings_map():
    completed_lambings = (
        Lambing.objects.filter(is_active=False, actual_lambing_date__isnull=False)
        .exclude(completion_type__in=Lambing.NON_PRODUCTIVE_COMPLETION_TYPES)
        .select_related("sheep__tag", "ewe__tag")
        .order_by("-actual_lambing_date", "-id")
    )

    last_map = {}
    for lambing in completed_lambings:
        mother_key = _get_lambing_mother_key(lambing)
        if mother_key and mother_key not in last_map:
            last_map[mother_key] = {
                "id": lambing.id,
                "actual_lambing_date": lambing.actual_lambing_date,
            }
    return last_map


def _build_first_completed_lambings_map():
    completed_lambings = (
        Lambing.objects.filter(is_active=False, actual_lambing_date__isnull=False)
        .exclude(completion_type__in=Lambing.NON_PRODUCTIVE_COMPLETION_TYPES)
        .select_related("sheep__tag", "ewe__tag")
        .order_by("actual_lambing_date", "id")
    )
    first_map = {}
    for lambing in completed_lambings:
        mother_key = _get_lambing_mother_key(lambing)
        if mother_key and mother_key not in first_map:
            first_map[mother_key] = (lambing.actual_lambing_date, lambing.id)
    return first_map


def _get_progeny_mother_age_group(lambing, first_completed_map):
    category_label = _format_mother_age_group_from_category(lambing.mother_category_at_start)
    if category_label:
        return category_label

    historical_label = _format_mother_age_group_from_text(lambing.mother_type_text)
    if historical_label in {"Ярка", "Овцематка"}:
        return historical_label

    mother_key = _get_lambing_mother_key(lambing)
    if not mother_key:
        return "-"

    # Legacy records lack a type snapshot; use the full history, not journal filters.
    first_lambing = first_completed_map.get(mother_key)
    if first_lambing and (lambing.actual_lambing_date, lambing.id) > first_lambing:
        return "Овцематка"

    mother = lambing.get_mother()
    if (
        mother
        and mother.birth_date
        and lambing.actual_lambing_date > mother.birth_date + relativedelta(years=2)
    ):
        return "Овцематка"
    return "Ярка"


def _build_active_lambing_mother_keys():
    active_lambings = Lambing.objects.filter(is_active=True).select_related("sheep__tag", "ewe__tag")
    return {
        mother_key
        for mother_key in (_get_lambing_mother_key(lambing) for lambing in active_lambings)
        if mother_key
    }


def _build_lambing_children_map(lambings):
    key_set = set()
    date_set = set()
    for lambing in lambings:
        if not lambing.actual_lambing_date:
            continue
        mother_tag = _get_lambing_mother_key(lambing)
        if not mother_tag:
            continue
        key = (lambing.actual_lambing_date, mother_tag)
        key_set.add(key)
        date_set.add(lambing.actual_lambing_date)

    children_map = defaultdict(lambda: {"ewes": [], "rams": []})
    if not key_set:
        return children_map

    ewe_children = Ewe.objects.select_related("tag").filter(birth_date__in=date_set)
    sheep_children = Sheep.objects.select_related("tag").filter(birth_date__in=date_set)
    ram_children = Ram.objects.select_related("tag").filter(birth_date__in=date_set)
    maker_children = Maker.objects.select_related("tag").filter(birth_date__in=date_set)

    for ewe_child in ewe_children:
        key = (ewe_child.birth_date, (ewe_child.mother or "").strip().lower())
        if key in key_set:
            children_map[key]["ewes"].append(ewe_child)

    for sheep_child in sheep_children:
        key = (sheep_child.birth_date, (sheep_child.mother or "").strip().lower())
        if key in key_set:
            children_map[key]["ewes"].append(sheep_child)

    for ram_child in ram_children:
        key = (ram_child.birth_date, (ram_child.mother or "").strip().lower())
        if key in key_set:
            children_map[key]["rams"].append(ram_child)

    # Бывшие баранчики могли быть преобразованы в баранов-производителей — тоже считаем их
    # как родившихся "баранчиков" в истории окота.
    for maker_child in maker_children:
        key = (maker_child.birth_date, (maker_child.mother or "").strip().lower())
        if key in key_set:
            children_map[key]["rams"].append(maker_child)

    for key in children_map:
        children_map[key]["ewes"].sort(key=lambda child: child.tag.tag_number if child.tag else "")
        children_map[key]["rams"].sort(key=lambda child: child.tag.tag_number if child.tag else "")

    return children_map


def _get_lambing_grouped_children(lambing, children_map):
    key = (
        lambing.actual_lambing_date,
        _get_lambing_mother_key(lambing),
    )
    return children_map.get(key, {"ewes": [], "rams": []})


def _attach_live_lamb_links(lambings, serialized_rows):
    if not lambings or not serialized_rows:
        return

    children_map = _build_lambing_children_map(lambings)
    for lambing, row in zip(lambings, serialized_rows):
        live_lamb_links = []
        if lambing.actual_lambing_date:
            key = (
                lambing.actual_lambing_date,
                _get_lambing_mother_key(lambing),
            )
            grouped_children = children_map.get(key, {"ewes": [], "rams": []})
            children = list(grouped_children["ewes"]) + list(grouped_children["rams"])
            children.sort(key=lambda child: child.tag.tag_number if child.tag else "")
            for child in children:
                child_data = _get_lamb_child_link_data(child)
                if child_data and child_data.get("tag_number"):
                    live_lamb_links.append(child_data)

        row["live_lamb_links"] = live_lamb_links


def _build_first_weight_map(children):
    weight_windows = {}
    for child in children:
        if not child.tag_id or not child.birth_date:
            continue
        weight_windows[child.tag_id] = (
            child.birth_date,
            child.birth_date + relativedelta(months=1),
        )

    if not weight_windows:
        return {}

    first_date = min(window[0] for window in weight_windows.values())
    last_date = max(window[1] for window in weight_windows.values())

    records = (
        WeightRecord.objects.filter(
            tag_id__in=weight_windows.keys(),
            weight_date__gte=first_date,
            weight_date__lte=last_date,
        )
        .order_by("tag_id", "weight_date", "id")
        .values("tag_id", "weight", "weight_date")
    )

    weights_map = {}
    for record in records:
        tag_id = record["tag_id"]
        start_date, end_date = weight_windows[tag_id]
        if (
            tag_id not in weights_map
            and start_date <= record["weight_date"] <= end_date
        ):
            weights_map[tag_id] = record["weight"]

    return weights_map


def _numbered_tags_as_text(tag_numbers):
    if not tag_numbers:
        return "-"
    return "; ".join([f"{idx}. {tag}" for idx, tag in enumerate(tag_numbers, start=1)])


def journals_menu(request):
    return render(request, "journals_menu.html")


def journal_progeny(request):
    month, year, month_from, month_to = _get_month_year_filters(request)
    mother_tag_search = request.GET.get("mother_tag", "").strip()
    abortion_only = _parse_checkbox_param(request.GET.get("abortion_only"))
    all_dead_only = _parse_checkbox_param(request.GET.get("all_dead_only"))
    has_dead_only = _parse_checkbox_param(request.GET.get("has_dead_only"))
    last_lambing_only = _parse_checkbox_param(request.GET.get("last_lambing_only"))
    bad_mother_only = _parse_checkbox_param(request.GET.get("bad_mother_only"))
    barren_only = _parse_checkbox_param(request.GET.get("barren_only"))

    base_queryset = Lambing.objects.filter(
        is_active=False,
        actual_lambing_date__isnull=False,
    ).select_related("sheep__tag", "ewe__tag", "maker__tag", "ram__tag")

    years = _get_year_options_from_queryset(base_queryset, "actual_lambing_date")
    filtered_queryset = _apply_month_year_filter(
        base_queryset,
        "actual_lambing_date",
        month,
        year,
        month_from,
        month_to,
    )

    if mother_tag_search:
        mother_filter = (
            _build_case_variants_q("sheep__tag__tag_number", mother_tag_search)
            | _build_case_variants_q("ewe__tag__tag_number", mother_tag_search)
            | _build_icontains_multi_filter("sheep__rshn_tag", mother_tag_search)
            | _build_icontains_multi_filter("ewe__rshn_tag", mother_tag_search)
            | _build_case_variants_q("mother_tag_text", mother_tag_search)
        )
        filtered_queryset = filtered_queryset.filter(mother_filter)

    if abortion_only:
        filtered_queryset = filtered_queryset.filter(
            completion_type=Lambing.COMPLETION_EARLY_FAILURE
        )

    filtered_queryset = filtered_queryset.order_by("-actual_lambing_date", "-id")

    lambings = list(filtered_queryset)

    last_completed_map = None
    active_mother_keys = set()
    if last_lambing_only or bad_mother_only:
        last_completed_map = _build_last_completed_lambings_map()
    if bad_mother_only:
        active_mother_keys = _build_active_lambing_mother_keys()

    if all_dead_only:
        lambings = [
            lambing
            for lambing in lambings
            if (lambing.number_of_lambs or 0) == 0 and (lambing.dead_lambs_count or 0) > 0
        ]

    if has_dead_only:
        lambings = [lambing for lambing in lambings if (lambing.dead_lambs_count or 0) > 0]

    if last_lambing_only and last_completed_map is not None:
        lambings = [
            lambing
            for lambing in lambings
            if (
                last_completed_map.get(_get_lambing_mother_key(lambing), {}).get("id")
                == lambing.id
            )
        ]

    if bad_mother_only and last_completed_map is not None:
        today = timezone.localdate()
        lambings = [
            lambing
            for lambing in lambings
            if (
                last_completed_map.get(_get_lambing_mother_key(lambing), {}).get("id")
                == lambing.id
                and (
                    today
                    - last_completed_map.get(_get_lambing_mother_key(lambing), {}).get(
                        "actual_lambing_date"
                    )
                ).days
                >= 305
                and _get_lambing_mother_key(lambing) not in active_mother_keys
            )
        ]

    children_map = _build_lambing_children_map(lambings)
    if barren_only:
        lambings = [
            lambing
            for lambing in lambings
            if (
                lambing.completion_type != Lambing.COMPLETION_EARLY_FAILURE
                and
                (lambing.number_of_lambs or 0) == 0
                and (lambing.dead_lambs_count or 0) == 0
                and not _get_lambing_grouped_children(lambing, children_map)["ewes"]
                and not _get_lambing_grouped_children(lambing, children_map)["rams"]
            )
        ]

    all_children = []
    for lambing in lambings:
        grouped_children = _get_lambing_grouped_children(lambing, children_map)
        all_children.extend(grouped_children["ewes"])
        all_children.extend(grouped_children["rams"])
    first_weight_map = _build_first_weight_map(all_children)
    first_completed_map = _build_first_completed_lambings_map() if lambings else {}

    rows = []
    total_ewes = 0
    total_rams = 0
    total_dead = 0
    ewe_birth_weights = []
    ram_birth_weights = []
    lambed_mothers = {"Ярка": set(), "Овцематка": set()}

    for lambing in lambings:
        mother_tag, mother_url = _get_mother_link_data(lambing)
        mother_age_group = _get_progeny_mother_age_group(lambing, first_completed_map)
        grouped_children = _get_lambing_grouped_children(lambing, children_map)
        ewe_tag_links = []
        for child in grouped_children["ewes"]:
            child_data = _get_lamb_child_link_data(child)
            if not child_data or not child_data.get("tag_number"):
                continue

            weight = first_weight_map.get(child.tag_id)
            weight_display = (
                f"{_format_weight_value(weight)} кг" if weight is not None else ""
            )
            ewe_tag_links.append(
                {
                    **child_data,
                    "weight_display": weight_display,
                    "display_with_weight": (
                        f"{child_data['tag_number']} ({weight_display})"
                        if weight_display
                        else child_data["tag_number"]
                    ),
                }
            )

        ram_tag_links = []
        for child in grouped_children["rams"]:
            child_data = _get_lamb_child_link_data(child)
            if not child_data or not child_data.get("tag_number"):
                continue

            weight = first_weight_map.get(child.tag_id)
            weight_display = (
                f"{_format_weight_value(weight)} кг" if weight is not None else ""
            )
            ram_tag_links.append(
                {
                    **child_data,
                    "weight_display": weight_display,
                    "display_with_weight": (
                        f"{child_data['tag_number']} ({weight_display})"
                        if weight_display
                        else child_data["tag_number"]
                    ),
                }
            )

        ewe_tags = [child_data["display_with_weight"] for child_data in ewe_tag_links]
        ram_tags = [child_data["display_with_weight"] for child_data in ram_tag_links]
        dead_count = lambing.dead_lambs_count or 0

        total_ewes += len(ewe_tags)
        total_rams += len(ram_tags)
        total_dead += dead_count

        for ewe_child in grouped_children["ewes"]:
            weight = first_weight_map.get(ewe_child.tag_id)
            if weight is not None:
                ewe_birth_weights.append(Decimal(weight))

        for ram_child in grouped_children["rams"]:
            weight = first_weight_map.get(ram_child.tag_id)
            if weight is not None:
                ram_birth_weights.append(Decimal(weight))

        live_count = lambing.number_of_lambs or 0
        if (
            lambing.completion_type not in Lambing.NON_PRODUCTIVE_COMPLETION_TYPES
            and (live_count + dead_count > 0 or ewe_tags or ram_tags)
            and mother_age_group in lambed_mothers
        ):
            mother_key = _get_lambing_mother_key(lambing)
            if mother_key:
                lambed_mothers[mother_age_group].add(mother_key)
        rows.append(
            {
                "mother_tag": mother_tag,
                "mother_url": mother_url,
                "mother_age_group": mother_age_group,
                "actual_lambing_date": lambing.actual_lambing_date,
                "total_born": live_count + dead_count,
                "ewe_tags": ewe_tags,
                "ram_tags": ram_tags,
                "ewe_tag_links": ewe_tag_links,
                "ram_tag_links": ram_tag_links,
                "dead_count": dead_count,
                "is_abortion": lambing.completion_type == Lambing.COMPLETION_EARLY_FAILURE,
            }
        )

    avg_ewe_weight = (
        (sum(ewe_birth_weights, Decimal("0")) / len(ewe_birth_weights))
        if ewe_birth_weights
        else None
    )
    avg_ram_weight = (
        (sum(ram_birth_weights, Decimal("0")) / len(ram_birth_weights))
        if ram_birth_weights
        else None
    )

    totals = {
        "lambed_ewes_count": len(lambed_mothers["Ярка"]),
        "lambed_sheep_count": len(lambed_mothers["Овцематка"]),
        "ewes_count": total_ewes,
        "rams_count": total_rams,
        "dead_count": total_dead,
        "avg_ewe_weight": avg_ewe_weight,
        "avg_ram_weight": avg_ram_weight,
        "avg_ewe_weight_display": (
            f"{_format_weight_value(avg_ewe_weight)} кг" if avg_ewe_weight is not None else "-"
        ),
        "avg_ram_weight_display": (
            f"{_format_weight_value(avg_ram_weight)} кг" if avg_ram_weight is not None else "-"
        ),
    }

    if request.GET.get("export") == "1":
        export_rows = []
        row_fills = {}
        for idx, row in enumerate(rows, start=1):
            export_rows.append(
                [
                    idx,
                    row["mother_tag"],
                    row["mother_age_group"],
                    _format_date_for_excel(row["actual_lambing_date"]),
                    row["total_born"],
                    _numbered_tags_as_text(row["ewe_tags"]),
                    _numbered_tags_as_text(row["ram_tags"]),
                    row["dead_count"],
                ]
            )
            if row.get("is_abortion"):
                row_fills[idx - 1] = "FFF1F1"

        summary_lines = [
            f"Итого объягнилось ярок: {totals['lambed_ewes_count']}",
            f"Итого объягнилось овцематок: {totals['lambed_sheep_count']}",
            f"Итого родившихся ярок: {totals['ewes_count']}",
            f"Итого родившихся баранчиков: {totals['rams_count']}",
            f"Итого мертвых ягнят: {totals['dead_count']}",
            f"Средний живой вес ярок при рождении: {totals['avg_ewe_weight_display']}",
            f"Средний живой вес баранчиков при рождении: {totals['avg_ram_weight_display']}",
        ]
        headers = [
            "№",
            "Бирка матери",
            "Половозрастная группа матери",
            "Дата окота",
            "Родилось всего",
            "Бирки ярок",
            "Бирки баранчиков",
            "Мертворожденные",
        ]
        return _build_excel_response(
            filename_prefix="journal_progeny",
            sheet_title="Приплод",
            headers=headers,
            rows=export_rows,
            summary_lines=summary_lines,
            row_fills=row_fills,
        )

    paginator = Paginator(rows, 10)
    page_obj = paginator.get_page(request.GET.get("page"))

    context = {
        "page_obj": page_obj,
        "pagination_items": _build_compact_pagination(page_obj),
        "months": JOURNAL_MONTHS,
        "years": years,
        "selected_month": month,
        "selected_year": year,
        "selected_month_from": month_from,
        "selected_month_to": month_to,
        "selected_mother_tag": mother_tag_search,
        "selected_abortion_only": abortion_only,
        "selected_all_dead_only": all_dead_only,
        "selected_has_dead_only": has_dead_only,
        "selected_last_lambing_only": last_lambing_only,
        "selected_bad_mother_only": bad_mother_only,
        "selected_barren_only": barren_only,
        "base_query": _build_base_query(request),
        "totals": totals,
    }
    return render(request, "journal_progeny.html", context)


def _get_lambing_placement_date(lambing):
    return get_lambing_placement_date(lambing)


def _date_matches_month_year_filters(value, month=None, year=None, month_from=None, month_to=None):
    if not any([month, year, month_from, month_to]):
        return True
    if not value:
        return False

    if year and value.year != year:
        return False

    if month:
        return value.month == month

    if month_from and month_to and month_from > month_to:
        month_from, month_to = month_to, month_from

    if month_from and value.month < month_from:
        return False
    if month_to and value.month > month_to:
        return False
    return True


def _get_animal_link_data(animal):
    if not animal or not getattr(animal, "tag", None):
        return "-", None

    tag_number = animal.tag.tag_number
    if isinstance(animal, Sheep):
        return tag_number, reverse("animals:sheep-detail", kwargs={"tag_number": tag_number})
    if isinstance(animal, Ewe):
        return tag_number, reverse("animals:ewe-detail", kwargs={"tag_number": tag_number})
    if isinstance(animal, Maker):
        return tag_number, reverse("animals:maker-detail", kwargs={"tag_number": tag_number})
    if isinstance(animal, Ram):
        return tag_number, reverse("animals:ram-detail", kwargs={"tag_number": tag_number})
    return tag_number, None


def _passes_insemination_tag_filters(
    mother_tag,
    father_tag,
    mother_tag_search,
    father_tag_search,
    mother_rshn_tag="",
    father_rshn_tag="",
):
    if mother_tag_search and not _matches_tag_or_rshn_search(mother_tag, mother_rshn_tag, mother_tag_search):
        return False
    if father_tag_search and not _matches_tag_or_rshn_search(father_tag, father_rshn_tag, father_tag_search):
        return False
    return True


def _build_insemination_rows(mother_tag_search="", father_tag_search=""):
    rows = []
    for event in iter_insemination_events():
        mother, father = event["mother"], event["father"]
        lambing = event["lambing"]
        if event["source_group"] is not None:
            mother_tag, mother_url = _get_animal_link_data(mother)
            father_tag, father_url = _get_animal_link_data(father)
        else:
            mother_tag, mother_url = _get_mother_link_data(lambing)
            father_tag, father_url = _get_father_link_data(lambing)
        if not _passes_insemination_tag_filters(
            mother_tag,
            father_tag,
            mother_tag_search,
            father_tag_search,
            getattr(mother, "rshn_tag", "") or "",
            getattr(father, "rshn_tag", "") or "",
        ):
            continue

        mother_age_group = (
            _format_lambing_mother_age_group(lambing) if lambing else _format_group_mother_age_group(mother)
        )
        rows.append(
            {
                "mother_tag": mother_tag,
                "mother_url": mother_url,
                "mother_age_group": mother_age_group if mother_age_group in {"Овцематка", "Ярка"} else "-",
                "father_tag": father_tag,
                "father_url": father_url,
                "placement_date": event["placement_date"],
                "actual_lambing_date": event["actual_lambing_date"],
                "sort_id": event["sort_id"],
            }
        )

    rows.sort(
        key=lambda row: (
            row["placement_date"] or datetime.min.date(),
            row["sort_id"],
        ),
        reverse=True,
    )
    return rows


def journal_insemination(request):
    month, year, month_from, month_to = _get_month_year_filters(request)
    mother_tag_search = request.GET.get("mother_tag", "").strip()
    father_tag_search = request.GET.get("father_tag", "").strip()
    show_actual_lambing_date = request.GET.get("show_actual_lambing_date") == "1"

    all_rows = _build_insemination_rows(mother_tag_search, father_tag_search)
    years = sorted(
        {
            row["placement_date"].year
            for row in all_rows
            if row["placement_date"]
        },
        reverse=True,
    )
    rows = [
        row
        for row in all_rows
        if _date_matches_month_year_filters(
            row["placement_date"],
            month=month,
            year=year,
            month_from=month_from,
            month_to=month_to,
        )
    ]

    totals = {"records_count": len(rows)}
    column_headers = (
        "Бирка матери / Инвентарный номер овцематки, ярки",
        "Половозрастная группа",
        "Бирка отца / Инвентарный номер барана",
        "Дата постановки барана на случку",
    )

    if request.GET.get("export") == "1":
        export_rows = []
        for idx, row in enumerate(rows, start=1):
            export_row = [
                idx,
                row["mother_tag"],
                row["mother_age_group"],
                row["father_tag"],
                _format_date_for_excel(row["placement_date"]) if row["placement_date"] else "-",
            ]
            if show_actual_lambing_date:
                export_row.append(
                    _format_date_for_excel(row["actual_lambing_date"])
                    if row["actual_lambing_date"]
                    else "-"
                )
            export_rows.append(export_row)

        headers = ["№", *column_headers]
        if show_actual_lambing_date:
            headers.append("Дата фактических родов")
        summary_lines = [f"Итого записей: {totals['records_count']}"]
        return _build_excel_response(
            filename_prefix="journal_insemination",
            sheet_title="Осеменение - случки",
            headers=headers,
            rows=export_rows,
            summary_lines=summary_lines,
        )

    paginator = Paginator(rows, 10)
    page_obj = paginator.get_page(request.GET.get("page"))

    context = {
        "page_obj": page_obj,
        "pagination_items": _build_compact_pagination(page_obj),
        "months": JOURNAL_MONTHS,
        "years": years,
        "selected_month": month,
        "selected_year": year,
        "selected_month_from": month_from,
        "selected_month_to": month_to,
        "selected_mother_tag": mother_tag_search,
        "selected_father_tag": father_tag_search,
        "show_actual_lambing_date": show_actual_lambing_date,
        "column_headers": column_headers,
        "table_colspan": 1 + len(column_headers) + int(show_actual_lambing_date),
        "base_query": _build_base_query(request),
        "totals": totals,
    }
    return render(request, "journal_insemination.html", context)


def journal_three(request):
    return redirect("animals:main_archive")


def journal_shift_transfer(request):
    if request.method == "POST":
        action_type = request.POST.get("action")
        return_query = request.POST.get("return_query", "")

        if action_type == "create":
            date_raw = request.POST.get("note_date", "")
            text = request.POST.get("note_text", "").strip()
            if date_raw and text:
                try:
                    parsed_date = datetime.strptime(date_raw, "%Y-%m-%d").date()
                    ShiftTransferNote.objects.create(date=parsed_date, text=text)
                except ValueError:
                    pass

        if action_type == "update":
            note_id = _parse_int_param(request.POST.get("note_id"), 1)
            updated_text = request.POST.get("updated_text", "").strip()
            if note_id and updated_text:
                note = ShiftTransferNote.objects.filter(id=note_id).first()
                if note:
                    note.text = updated_text
                    note.save(update_fields=["text", "updated_at"])

        redirect_url = reverse("animals:journal-shift-transfer")
        if return_query:
            redirect_url = f"{redirect_url}?{return_query}"
        return redirect(redirect_url)

    month, year, month_from, month_to = _get_month_year_filters(request)
    base_queryset = ShiftTransferNote.objects.all()
    years = _get_year_options_from_queryset(base_queryset, "date")
    filtered_queryset = _apply_month_year_filter(
        base_queryset,
        "date",
        month,
        year,
        month_from,
        month_to,
    ).order_by("-date", "-id")

    if request.GET.get("export") == "1":
        export_rows = []
        for idx, note in enumerate(filtered_queryset, start=1):
            export_rows.append([idx, _format_date_for_excel(note.date), note.text])
        return _build_excel_response(
            filename_prefix="journal_shift_transfer",
            sheet_title="Передача смены",
            headers=["№", "Дата", "Заметка"],
            rows=export_rows,
            summary_lines=None,
        )

    paginator = Paginator(filtered_queryset, 10)
    page_obj = paginator.get_page(request.GET.get("page"))

    context = {
        "page_obj": page_obj,
        "pagination_items": _build_compact_pagination(page_obj),
        "months": JOURNAL_MONTHS,
        "years": years,
        "selected_month": month,
        "selected_year": year,
        "selected_month_from": month_from,
        "selected_month_to": month_to,
        "base_query": _build_base_query(request),
        "today": timezone.localdate().strftime("%Y-%m-%d"),
    }
    return render(request, "journal_shift_transfer.html", context)


ANIMAL_RETAGGING_CONFIG = {
    "maker": {
        "model": Maker,
        "label": "Баран-производитель",
        "detail_route": "animals:maker-detail",
    },
    "ram": {
        "model": Ram,
        "label": "Баранчик",
        "detail_route": "animals:ram-detail",
    },
    "ewe": {
        "model": Ewe,
        "label": "Ярка",
        "detail_route": "animals:ewe-detail",
    },
    "sheep": {
        "model": Sheep,
        "label": "Овцематка",
        "detail_route": "animals:sheep-detail",
    },
}


def tags_management(request):
    return render(request, "tags_management.html")


def _log_tag_action(request, action_type, object_type, object_id, description):
    from django.contrib.auth.models import AnonymousUser
    from .models_user_log import UserActionLog

    if isinstance(request.user, AnonymousUser):
        return

    UserActionLog.objects.create(
        user=request.user,
        action_type=action_type,
        object_type=object_type,
        object_id=object_id,
        description=description,
    )


def _get_animal_detail_url_for_type(animal_type, tag_number):
    config = ANIMAL_RETAGGING_CONFIG.get(animal_type)
    if not config:
        return "#"
    return reverse(config["detail_route"], kwargs={"tag_number": tag_number})


def _format_retagging_display_name(animal, animal_type):
    if animal_type == "maker" and getattr(animal, "name", None):
        return f"{animal.name}({animal.tag.tag_number})"
    return animal.tag.tag_number


def _build_retagging_animal_payload(animal, animal_type):
    tag_number = animal.tag.tag_number if animal.tag else ""
    config = ANIMAL_RETAGGING_CONFIG[animal_type]
    return {
        "id": animal.id,
        "animal_type": animal_type,
        "animal_type_label": config["label"],
        "tag_number": tag_number,
        "display_name": _format_retagging_display_name(animal, animal_type),
        "status": animal.animal_status.status_type if animal.animal_status else "-",
        "place": animal.place.sheepfold if animal.place else "-",
        "url": _get_animal_detail_url_for_type(animal_type, tag_number),
    }


def _find_animal_for_temporary_tag(tag_number):
    normalized_tag = str(tag_number or "").strip()
    if not normalized_tag:
        return None, None

    for animal_type, config in ANIMAL_RETAGGING_CONFIG.items():
        animal = (
            config["model"].objects
            .filter(tag__tag_number__iexact=normalized_tag)
            .select_related("tag")
            .first()
        )
        if animal:
            return animal, animal_type
    return None, None


def _build_temporary_tag_payload(tag):
    animal, animal_type = _find_animal_for_temporary_tag(tag.tag_number)
    animal_url = None
    if animal and animal.tag:
        animal_url = _get_animal_detail_url_for_type(animal_type, animal.tag.tag_number)

    return {
        "id": tag.id,
        "tag_number": tag.tag_number,
        "created_at": tag.created_at,
        "created_by": tag.created_by.username if tag.created_by else "-",
        "is_occupied": bool(animal),
        "animal_url": animal_url,
    }


def _find_active_animal_for_retagging(animal_type, tag_number):
    config = ANIMAL_RETAGGING_CONFIG.get(str(animal_type or "").strip().lower())
    if not config:
        return None, None
    animal = (
        config["model"].objects
        .filter(is_archived=False, tag__tag_number__iexact=str(tag_number or "").strip())
        .select_related("tag", "animal_status", "place")
        .first()
    )
    return animal, config


def _validate_tag_number_for_retagging(tag_number, current_tag=None):
    tag_number = str(tag_number or "").strip()
    if not tag_number:
        return None, "Укажите бирку"
    if any(char.isspace() for char in tag_number):
        return None, "Бирка не должна содержать пробелы"

    existing_tags = Tag.objects.filter(tag_number__iexact=tag_number)
    if current_tag is not None:
        existing_tags = existing_tags.exclude(pk=current_tag.pk)
    if existing_tags.exists():
        return None, f"Бирка {tag_number} уже есть у животного"
    if TemporaryTag.objects.filter(tag_number__iexact=tag_number).exists():
        return None, f"Бирка {tag_number} уже есть во временных бирках"
    return tag_number, None


def _update_text_tag_references(old_tag_number, new_tag_number):
    updated = {
        "mother": 0,
        "father": 0,
        "lambing_mother_text": 0,
    }
    for model in (Maker, Ram, Ewe, Sheep):
        updated["mother"] += model.objects.filter(mother__iexact=old_tag_number).update(mother=new_tag_number)
        updated["father"] += model.objects.filter(father__iexact=old_tag_number).update(father=new_tag_number)
    updated["lambing_mother_text"] = (
        Lambing.objects
        .filter(mother_tag_text__iexact=old_tag_number)
        .update(mother_tag_text=new_tag_number)
    )
    return updated


@api_view(["GET", "POST"])
@permission_classes([AllowAny])
def temporary_tags_api(request):
    if request.method == "GET":
        tags = TemporaryTag.objects.select_related("created_by").order_by("tag_number")
        return Response([
            _build_temporary_tag_payload(tag)
            for tag in tags
        ], status=status.HTTP_200_OK)

    tag_number, error = _validate_tag_number_for_retagging(request.data.get("tag_number"))
    if error:
        return Response({"error": error}, status=status.HTTP_400_BAD_REQUEST)

    tag = TemporaryTag.objects.create(
        tag_number=tag_number,
        created_by=request.user if request.user and request.user.is_authenticated else None,
    )
    _log_tag_action(
        request,
        "Создание временной бирки",
        "Временная бирка",
        tag.tag_number,
        f"Создана временная бирка: {tag.tag_number}",
    )
    return Response(_build_temporary_tag_payload(tag), status=status.HTTP_201_CREATED)


@api_view(["DELETE"])
@permission_classes([AllowAny])
def temporary_tag_delete_api(request, tag_id):
    tag = TemporaryTag.objects.filter(pk=tag_id).first()
    if not tag:
        return Response({"error": "Временная бирка не найдена"}, status=status.HTTP_404_NOT_FOUND)

    tag_number = tag.tag_number
    tag.delete()
    _log_tag_action(
        request,
        "Удаление временной бирки",
        "Временная бирка",
        tag_number,
        f"Удалена временная бирка: {tag_number}",
    )
    return Response({"success": True}, status=status.HTTP_200_OK)


@api_view(["GET"])
@permission_classes([AllowAny])
def retagging_animals_api(request):
    animals = []
    for animal_type, config in ANIMAL_RETAGGING_CONFIG.items():
        queryset = (
            config["model"].objects
            .filter(is_archived=False, needs_retagging=True)
            .select_related("tag", "animal_status", "place")
        )
        for animal in queryset:
            animals.append(_build_retagging_animal_payload(animal, animal_type))

    animals.sort(key=lambda item: item["tag_number"])
    return Response(animals, status=status.HTTP_200_OK)


@api_view(["GET"])
@permission_classes([AllowAny])
def retagging_search_animals_api(request):
    search = request.GET.get("search", "").strip()
    animals = []

    if not search:
        return Response([], status=status.HTTP_200_OK)

    for animal_type, config in ANIMAL_RETAGGING_CONFIG.items():
        queryset = (
            config["model"].objects
            .filter(is_archived=False)
            .select_related("tag", "animal_status", "place")
        )
        for animal in queryset:
            tag_number = animal.tag.tag_number if animal.tag else ""
            display_name = _format_retagging_display_name(animal, animal_type)
            if (
                _matches_tag_or_rshn_search(tag_number, animal.rshn_tag, search)
                or search.lower() in display_name.lower()
                or (animal.animal_status and search.lower() in animal.animal_status.status_type.lower())
            ):
                animals.append(_build_retagging_animal_payload(animal, animal_type))

    animals.sort(key=lambda item: (item["animal_type_label"], item["tag_number"]))
    return Response(animals[:50], status=status.HTTP_200_OK)


@api_view(["POST"])
@permission_classes([AllowAny])
def retagging_mark_api(request):
    animal_type = request.data.get("animal_type")
    tag_number = request.data.get("tag_number")
    animal, config = _find_active_animal_for_retagging(animal_type, tag_number)
    if not animal:
        return Response({"error": "Активное животное не найдено"}, status=status.HTTP_404_NOT_FOUND)

    animal.needs_retagging = True
    animal.save(update_fields=["needs_retagging"])
    _log_tag_action(
        request,
        "Добавление в перебиркование",
        config["label"],
        animal.tag.tag_number,
        f"Животное добавлено в список перебиркования: {config['label']} {animal.tag.tag_number}",
    )
    return Response(_build_retagging_animal_payload(animal, str(animal_type).strip().lower()), status=status.HTTP_200_OK)


@api_view(["POST"])
@permission_classes([AllowAny])
def retagging_unmark_api(request):
    animal_type = request.data.get("animal_type")
    tag_number = request.data.get("tag_number")
    animal, config = _find_active_animal_for_retagging(animal_type, tag_number)
    if not animal:
        return Response({"error": "Активное животное не найдено"}, status=status.HTTP_404_NOT_FOUND)

    animal.needs_retagging = False
    animal.save(update_fields=["needs_retagging"])
    _log_tag_action(
        request,
        "Удаление из перебиркования",
        config["label"],
        animal.tag.tag_number,
        f"Животное убрано из списка перебиркования: {config['label']} {animal.tag.tag_number}",
    )
    return Response(_build_retagging_animal_payload(animal, str(animal_type).strip().lower()), status=status.HTTP_200_OK)


@api_view(["POST"])
@permission_classes([AllowAny])
@_atomic_animal_action
def retagging_change_tag_api(request):
    animal_type = request.data.get("animal_type")
    tag_number = request.data.get("tag_number")
    new_tag_number_raw = request.data.get("new_tag_number")
    animal_type_key = str(animal_type or "").strip().lower()
    animal, config = _find_active_animal_for_retagging(animal_type_key, tag_number)
    if not animal:
        return Response({"error": "Активное животное не найдено"}, status=status.HTTP_404_NOT_FOUND)

    old_tag_number = animal.tag.tag_number
    new_tag_number, error = _validate_tag_number_for_retagging(new_tag_number_raw, current_tag=animal.tag)
    if error:
        return Response({"error": error}, status=status.HTTP_400_BAD_REQUEST)
    if old_tag_number.lower() == new_tag_number.lower():
        return Response({"error": "Новая бирка совпадает с текущей"}, status=status.HTTP_400_BAD_REQUEST)

    with transaction.atomic():
        tag = Tag.objects.select_for_update().get(pk=animal.tag_id)
        if tag.tag_number != old_tag_number:
            return Response(
                {"error": "Бирка уже изменена другим сотрудником. Обновите страницу"},
                status=status.HTTP_409_CONFLICT,
            )
        animal = config["model"].objects.select_for_update().get(pk=animal.pk)
        if animal.is_archived:
            return Response({"error": "Животное уже архивировано"}, status=status.HTTP_409_CONFLICT)
        new_tag_number, error = _validate_tag_number_for_retagging(new_tag_number_raw, current_tag=tag)
        if error:
            return Response({"error": error}, status=status.HTTP_400_BAD_REQUEST)
        tag.tag_number = new_tag_number
        tag.save(update_fields=["tag_number"])
        old_note = animal.note or ""
        updated_note = append_tag_change_note(old_note, old_tag_number, new_tag_number)

        # AnimalBase.save() also saves the cached tag object. A direct update avoids
        # overwriting the new tag number with the old cached relation.
        config["model"].objects.filter(pk=animal.pk).update(
            needs_retagging=False,
            note=updated_note,
        )
        animal.needs_retagging = False
        animal.note = updated_note
        if old_note.strip() != updated_note.strip():
            AnimalNoteHistory.objects.create(
                tag=tag,
                old_note=old_note,
                new_note=updated_note,
            )

        updated_references = _update_text_tag_references(old_tag_number, new_tag_number)

    _log_tag_action(
        request,
        "Перебиркование животного",
        config["label"],
        new_tag_number,
        (
            f"Перебирковано животное: {config['label']} {old_tag_number} → {new_tag_number}; "
            f"обновлено ссылок: мать {updated_references['mother']}, "
            f"отец {updated_references['father']}, исторические матери {updated_references['lambing_mother_text']}"
        ),
    )

    animal.refresh_from_db()
    animal.tag.refresh_from_db()
    return Response({
        "old_tag_number": old_tag_number,
        "new_tag_number": new_tag_number,
        "animal": _build_retagging_animal_payload(animal, animal_type_key),
    }, status=status.HTTP_200_OK)


# API для экспорта в Excel

@api_view(['POST'])
def export_to_excel(request):
    # Пробуем импортировать openpyxl, если не получается - используем CSV
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, Alignment, PatternFill
        from openpyxl.utils import get_column_letter
        use_excel = True
        print("Используем Excel формат (openpyxl)")
    except ImportError as e:
        print(f"openpyxl не доступен: {e}. Используем CSV формат.")
        use_excel = False
        import csv
        import io
    
    try:
        """
        Экспорт животных в Excel с фильтрами:
        - animal_type: 'maker', 'ram', 'ewe', 'sheep'
        - limit: количество животных от начала списка
        - weight_min: минимальный вес
        - weight_max: максимальный вес
        - age_min: минимальный возраст
        - age_max: максимальный возраст
        - include_details: включить родителей, детей и историю (true/false)
        """
        print(f"Получен запрос на экспорт: {request.data}")  # Отладочный вывод
        animal_type = request.data.get('animal_type', 'maker')
        include_details = request.data.get('include_details', False)
        selected_animals = request.data.get('selected_animals', []) or []
        selected_tags = set()
        if 'selected_tags' in request.data:
            tags = request.data['selected_tags']
            if not isinstance(tags, list) or not tags or any(not isinstance(tag, str) or not tag.strip() for tag in tags):
                return Response({"error": "Не удалось прочитать список выбранных животных."},
                                status=status.HTTP_400_BAD_REQUEST)
            selected_tags = {tag.strip() for tag in tags}

        # A selection can span different searches and pages.
        filters = {} if selected_tags else request.data
        limit = filters.get('limit')
        weight_min = filters.get('weight_min')
        weight_max = filters.get('weight_max')
        age_min = filters.get('age_min')
        age_max = filters.get('age_max')
        has_rshn_tag = filters.get('has_rshn_tag', False)
        search = str(filters.get('search', '') or '').strip()
        birth_date_from = _parse_date_filter(filters.get('birth_date_from'))
        birth_date_to = _parse_date_filter(filters.get('birth_date_to'))
        date_otbivka_from = _parse_date_filter(filters.get('date_otbivka_from'))
        date_otbivka_to = _parse_date_filter(filters.get('date_otbivka_to'))
        father_tag = str(filters.get('father_tag', '') or '').strip()
        mother_tag = str(filters.get('mother_tag', '') or '').strip()
        animal_status = filters.get('animal_status')
        place = filters.get('place')
        is_reject = filters.get('is_reject', False)
        is_for_sale = filters.get('is_for_sale', False)
        common_animal_type = str(filters.get('common_animal_type', '') or '').strip().lower()
        
        print(f"Параметры экспорта: type={animal_type}, limit={limit}, weight_min={weight_min}, weight_max={weight_max}, age_min={age_min}, age_max={age_max}, include_details={include_details}")
        
        # Выбираем модель
        model_map = {
            'maker': Maker,
            'ram': Ram,
            'ewe': Ewe,
            'sheep': Sheep
        }
        
        animals_list = []
        selected_ids = set()
        for item_id in selected_animals:
            try:
                selected_ids.add(int(item_id))
            except (TypeError, ValueError):
                continue

        if animal_type == 'common':
            combined_animals = []
            common_model_items = model_map.items()
            if common_animal_type in model_map:
                common_model_items = [(common_animal_type, model_map[common_animal_type])]

            for type_key, model in common_model_items:
                queryset = model.objects.filter(is_archived=False).select_related('tag', 'animal_status', 'place')

                if search:
                    search_filter = (
                        _build_case_variants_filter("tag__tag_number", search)
                        | _build_icontains_multi_filter("rshn_tag", search)
                        | _build_case_variants_filter("animal_status__status_type", search)
                        | _build_case_variants_filter("place__sheepfold", search)
                    )
                    if type_key == "maker":
                        search_filter |= Q(name__icontains=search)
                    queryset = queryset.filter(search_filter)

                if animal_status:
                    queryset = queryset.filter(animal_status_id=animal_status)
                if place:
                    queryset = queryset.filter(place_id=place)
                if birth_date_from:
                    queryset = queryset.filter(birth_date__gte=birth_date_from)
                if birth_date_to:
                    queryset = queryset.filter(birth_date__lte=birth_date_to)
                if date_otbivka_from:
                    queryset = queryset.filter(date_otbivka__gte=date_otbivka_from)
                if date_otbivka_to:
                    queryset = queryset.filter(date_otbivka__lte=date_otbivka_to)
                queryset = filter_queryset_by_age(queryset, age_min, age_max)
                if father_tag:
                    queryset = queryset.filter(_build_case_variants_filter("father", father_tag))
                if mother_tag:
                    queryset = queryset.filter(_build_case_variants_filter("mother", mother_tag))

                if _is_truthy_filter_value(has_rshn_tag):
                    queryset = _filter_queryset_with_rshn_tag(queryset)
                if _is_truthy_filter_value(is_reject):
                    queryset = queryset.filter(is_reject=True)
                if _is_truthy_filter_value(is_for_sale):
                    queryset = queryset.filter(is_for_sale=True)

                queryset = _filter_queryset_by_latest_weight(queryset, weight_min, weight_max)

                if selected_tags:
                    queryset = queryset.filter(tag__tag_number__in=selected_tags)
                elif selected_ids:
                    queryset = queryset.filter(tag_id__in=selected_ids)

                for animal in queryset:
                    combined_animals.append({
                        'animal': animal,
                        'animal_type': type_key
                    })

            combined_animals.sort(key=lambda item: item['animal'].tag_id, reverse=True)

            if limit and not selected_ids:
                combined_animals = combined_animals[:int(limit)]

            for item in combined_animals:
                animal = item['animal']
                last_weight = WeightRecord.objects.filter(tag=animal.tag).order_by('-weight_date', '-id').first()
                weight_value = float(last_weight.weight) if last_weight else None

                animals_list.append({
                    'animal': animal,
                    'animal_type': item['animal_type'],
                    'last_weight': weight_value,
                    'last_weight_date': last_weight.weight_date if last_weight else None
                })
        else:
            model = model_map.get(animal_type, Maker)
            queryset = model.objects.filter(is_archived=False).select_related('tag', 'animal_status', 'place').order_by('-id')

            if search:
                search_filter = (
                    _build_case_variants_filter("tag__tag_number", search)
                    | _build_icontains_multi_filter("rshn_tag", search)
                    | _build_case_variants_filter("animal_status__status_type", search)
                    | _build_case_variants_filter("place__sheepfold", search)
                )
                if animal_type == "maker":
                    search_filter |= Q(name__icontains=search)
                queryset = queryset.filter(search_filter)

            if animal_status:
                queryset = queryset.filter(animal_status_id=animal_status)
            if place:
                queryset = queryset.filter(place_id=place)
            if birth_date_from:
                queryset = queryset.filter(birth_date__gte=birth_date_from)
            if birth_date_to:
                queryset = queryset.filter(birth_date__lte=birth_date_to)
            if date_otbivka_from:
                queryset = queryset.filter(date_otbivka__gte=date_otbivka_from)
            if date_otbivka_to:
                queryset = queryset.filter(date_otbivka__lte=date_otbivka_to)
            queryset = filter_queryset_by_age(queryset, age_min, age_max)
            if father_tag:
                queryset = queryset.filter(_build_case_variants_filter("father", father_tag))
            if mother_tag:
                queryset = queryset.filter(_build_case_variants_filter("mother", mother_tag))

            if _is_truthy_filter_value(has_rshn_tag):
                queryset = _filter_queryset_with_rshn_tag(queryset)
            if _is_truthy_filter_value(is_reject):
                queryset = queryset.filter(is_reject=True)
            if _is_truthy_filter_value(is_for_sale):
                queryset = queryset.filter(is_for_sale=True)

            queryset = _filter_queryset_by_latest_weight(queryset, weight_min, weight_max)

            if selected_tags:
                queryset = queryset.filter(tag__tag_number__in=selected_tags)
            elif selected_ids:
                queryset = queryset.filter(id__in=selected_ids)
            elif limit:
                queryset = queryset[:int(limit)]

            for animal in queryset:
                last_weight = WeightRecord.objects.filter(tag=animal.tag).order_by('-weight_date', '-id').first()
                weight_value = float(last_weight.weight) if last_weight else None

                animals_list.append({
                    'animal': animal,
                    'animal_type': animal_type,
                    'last_weight': weight_value,
                    'last_weight_date': last_weight.weight_date if last_weight else None
                })

        if selected_tags and not animals_list:
            return Response({"error": "Выбранные животные не найдены в этом списке. Очистите выбор и отметьте их заново."},
                            status=status.HTTP_400_BAD_REQUEST)

        print(f"Найдено {len(animals_list)} животных для экспорта")
        if animal_type == 'ewe':
            headers = [
                '№',
                'Индивидуальный номер (бирка)',
                'Дата рождения',
                'Тип рождения',
                'Вес при рождении',
                'Статус',
                'Назначение',
                'Дата первичного взвешивания',
                'Первичное взвешивание',
                'Дата вторичного взвешивания',
                'Вторичное взвешивание',
                'Дата заключительного взвешивания',
                'Заключительное взвешивание',
                'Овчарня',
                'Дата последнего взвешивания',
                'Последнее взвешивание',
                'Дата отбивки',
                'Вес при отбивке',
                'Дата осеменения',
                'Дата последней ветобработки',
                'Последняя ветобработка',
                'Бирка РСХН',
                'Примечание',
            ]
            export_data = []
            insemination_dates = _get_ewe_insemination_export_dates([item['animal'] for item in animals_list])
            for idx, item in enumerate(animals_list, start=1):
                animal = item['animal']
                last_weight_record = WeightRecord.objects.filter(
                    tag=animal.tag
                ).order_by('-weight_date', '-id').first()
                last_vet_date, last_vet_text = _get_last_vet_parts(animal)
                primary_date, primary_weight = _get_scheduled_weighing_export_parts(animal, 3)
                secondary_date, secondary_weight = _get_scheduled_weighing_export_parts(animal, 5)
                final_date, final_weight = _get_scheduled_weighing_export_parts(animal, 10)
                weaning_date, weaning_weight = _get_ewe_weaning_export_parts(animal)
                export_data.append([
                    idx,
                    animal.tag.tag_number,
                    _format_date_for_excel(animal.birth_date),
                    format_birth_type_for_animal(animal),
                    _format_ewe_birth_weight(animal),
                    animal.animal_status.status_type if animal.animal_status else 'Нет статуса',
                    animal.get_assignment_display(),
                    primary_date,
                    primary_weight,
                    secondary_date,
                    secondary_weight,
                    final_date,
                    final_weight,
                    animal.place.sheepfold if animal.place else 'Нет данных',
                    _format_date_for_excel(last_weight_record.weight_date) if last_weight_record else '-',
                    _format_weight_record_value(last_weight_record),
                    weaning_date,
                    weaning_weight,
                    _format_date_for_excel(insemination_dates.get(animal.pk)),
                    _format_date_for_excel(last_vet_date) if last_vet_date else '-',
                    last_vet_text,
                    animal.rshn_tag or '-',
                    animal.note or '',
                ])
        elif animal_type == 'sheep':
            headers = [
                '№',
                'Индивидуальный номер (бирка)',
                'Дата рождения',
                'Статус',
                'Назначение',
                'Дата первичного взвешивания',
                'Первичное взвешивание',
                'Дата вторичного взвешивания',
                'Вторичное взвешивание',
                'Дата заключительного взвешивания',
                'Заключительное взвешивание',
                'Овчарня',
                'Дата последнего взвешивания',
                'Последнее взвешивание',
                'Дата последнего осеменения',
                'Последнее осеменение',
                'Дата последнего окота',
                'Последний окот',
                'Дата последней ветобработки',
                'Последняя ветобработка',
                'Бирка РСХН',
                'Примечание',
            ]
            export_data = []
            for idx, item in enumerate(animals_list, start=1):
                animal = item['animal']
                last_weight_record = WeightRecord.objects.filter(
                    tag=animal.tag
                ).order_by('-weight_date', '-id').first()
                last_insemination_date, last_insemination_text = _split_sheep_last_insemination(animal)
                last_lambing_date, last_lambing_text = _split_sheep_last_lambing(animal)
                last_vet_date, last_vet_text = _get_last_vet_parts(animal)
                primary_date, primary_weight = _get_scheduled_weighing_export_parts(animal, 3)
                secondary_date, secondary_weight = _get_scheduled_weighing_export_parts(animal, 5)
                final_date, final_weight = _get_scheduled_weighing_export_parts(animal, 10)
                export_data.append([
                    idx,
                    animal.tag.tag_number,
                    _format_date_for_excel(animal.birth_date),
                    animal.animal_status.status_type if animal.animal_status else 'Нет статуса',
                    animal.get_assignment_display(),
                    primary_date,
                    primary_weight,
                    secondary_date,
                    secondary_weight,
                    final_date,
                    final_weight,
                    animal.place.sheepfold if animal.place else 'Нет данных',
                    _format_date_for_excel(last_weight_record.weight_date) if last_weight_record else '-',
                    _format_weight_record_value(last_weight_record),
                    last_insemination_date or '-',
                    last_insemination_text,
                    last_lambing_date or '-',
                    last_lambing_text,
                    _format_date_for_excel(last_vet_date) if last_vet_date else '-',
                    last_vet_text,
                    animal.rshn_tag or '-',
                    animal.note or '',
                ])
        else:
            headers = [
                '№',
                'Бирка',
                'Статус',
                'Возраст (мес)',
                'Овчарня',
                'Назначение',
                'Дата последнего взвешивания',
                'Последнее взвешивание',
                'Дата последней ветобработки',
                'Последняя ветобработка',
            ]
            if animal_type in ('maker', 'ram'):
                assignment_index = headers.index('Назначение') + 1
                headers[assignment_index:assignment_index] = [
                    'Дата первичного взвешивания',
                    'Первичное взвешивание',
                    'Дата вторичного взвешивания',
                    'Вторичное взвешивание',
                ]

            if animal_type == 'common':
                headers.insert(1, 'Тип животного')
            elif animal_type == 'ram':
                headers[2:2] = [
                    'Дата рождения',
                    'Тип рождения',
                    'Вес при рождении',
                ]
            
            if animal_type == 'maker':
                headers.extend(['Племенной статус', 'Рабочее состояние'])
            elif animal_type == 'common':
                headers.append('Рабочее состояние')
            
            headers.append('Бирка РСХН')
            headers.append('Примечание')
            
            if include_details:
                headers.extend(['Мать', 'Отец', 'Дети', 'История веса', 'История ветобработок'])
            
            # Подготавливаем данные для экспорта
            export_data = []
            for idx, item in enumerate(animals_list, start=1):
                animal = item['animal']
                last_vet_date, last_vet_text = _get_last_vet_parts(animal)
                row_data = [
                    idx,  # №
                    animal.tag.tag_number,
                    animal.animal_status.status_type if animal.animal_status else 'Нет статуса',
                    age_months_for_export(animal.birth_date),
                    animal.place.sheepfold if animal.place else 'Нет данных',
                    animal.get_assignment_display(),
                    _format_date_for_excel(item['last_weight_date']) if item['last_weight_date'] else '-',
                    _format_weight_kg_fixed(item['last_weight']) if item['last_weight'] is not None else '-',
                    _format_date_for_excel(last_vet_date) if last_vet_date else '-',
                    last_vet_text,
                ]

                if animal_type == 'common':
                    type_labels = {
                        'maker': 'Баран-Производитель',
                        'ram': 'Баранчик',
                        'ewe': 'Ярка',
                        'sheep': 'Овцематка'
                    }
                    row_data.insert(1, type_labels.get(item.get('animal_type'), item.get('animal_type', '-')))
                elif animal_type in ('maker', 'ram'):
                    primary_date, primary_weight = _get_scheduled_weighing_export_parts(animal, 3)
                    secondary_date, secondary_weight = _get_scheduled_weighing_export_parts(animal, 5)
                    row_data[assignment_index:assignment_index] = [
                        primary_date,
                        primary_weight,
                        secondary_date,
                        secondary_weight,
                    ]

                    if animal_type == 'ram':
                        row_data[2:2] = [
                            _format_date_for_excel(animal.birth_date),
                            format_birth_type_for_animal(animal),
                            _format_ewe_birth_weight(animal),
                        ]
                
                if animal_type == 'maker':
                    row_data.extend([
                        animal.plemstatus if hasattr(animal, 'plemstatus') else '-',
                        animal.working_condition if hasattr(animal, 'working_condition') else '-'
                    ])
                elif animal_type == 'common':
                    row_data.append(animal.working_condition if hasattr(animal, 'working_condition') and animal.working_condition else '-')
                
                row_data.append(animal.rshn_tag or '-')
                row_data.append(animal.note if animal.note else '')
                
                if include_details:
                    # Родители
                    mother = animal.mother if animal.mother else 'Нет данных'
                    father = animal.father if animal.father else 'Нет данных'
                    
                    # Дети
                    children = preload_archive_age_dates(animal.get_children())
                    # Словарь переводов типов животных
                    type_translations = {
                        'Maker': 'Баран-Производитель',
                        'Ram': 'Баранчик',
                        'Ewe': 'Ярка',
                        'Sheep': 'Овцематка'
                    }
                    children_str = '; '.join([
                        f"{child.tag.tag_number} ({type_translations.get(child.get_animal_type(), child.get_animal_type())}" + 
                        (f", {child_age}" if (child_age := child.get_age_display()) else "") + ")"
                        for child in children[:10]  # Ограничиваем до 10 детей для читаемости
                    ]) if children else 'Нет данных'
                    
                    # История веса
                    weight_history = WeightRecord.objects.filter(tag=animal.tag).order_by('-weight_date')[:5]
                    weight_str = '; '.join([f"{w.weight_date}: {w.weight}кг" for w in weight_history])
                    
                    # История ветобработок
                    vet_history = Veterinary.objects.filter(tag=animal.tag).select_related('veterinary_care').order_by('-date_of_care')[:5]
                    vet_items = []
                    for v in vet_history:
                        care_date = v.get_care_date()
                        care_date_text = care_date.strftime('%d.%m.%Y') if care_date else '-'
                        vet_items.append(f"{care_date_text}: {v.veterinary_care.care_name}")
                    vet_str = '; '.join(vet_items)
                    
                    row_data.extend([mother, father, children_str, weight_str or 'Нет данных', vet_str or 'Нет данных'])
                
                export_data.append(row_data)
        
        headers, export_data = _add_animal_breed_export_columns(
            headers, export_data, [item['animal'] for item in animals_list],
        )

        # Создаем файл в зависимости от доступности openpyxl
        if use_excel:
            # Создаём Excel файл
            wb = Workbook()
            ws = wb.active
            ws.title = f"{animal_type.capitalize()}s"
            
            # Стилизация заголовков
            header_fill = PatternFill(start_color="4472C4", end_color="4472C4", fill_type="solid")
            header_font = Font(bold=True, color="FFFFFF")
            
            # Добавляем заголовки
            for col_num, header in enumerate(headers, 1):
                cell = ws.cell(row=1, column=col_num, value=header)
                cell.fill = header_fill
                cell.font = header_font
                cell.alignment = Alignment(horizontal='center', vertical='center')
                if header in (DORPER_EXPORT_LABEL, 'Дата осеменения') or header in ANIMAL_EXPORT_MASS_HEADERS.values():
                    cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
            ws.row_dimensions[1].height = 60
            
            # Добавляем данные
            for row_num, row_data in enumerate(export_data, start=2):
                for col_num, value in enumerate(row_data, 1):
                    _write_excel_cell(ws, row_num, col_num, value)
            
            # Автоширина колонок
            for col in range(1, len(headers) + 1):
                header = headers[col - 1]
                width = 27 if header in ANIMAL_EXPORT_MASS_HEADERS.values() else 15
                if header == DORPER_EXPORT_LABEL:
                    width = 26
                ws.column_dimensions[get_column_letter(col)].width = width
            
            # Сохраняем в response
            filename = f"{animal_type}s_{datetime.now().strftime('%Y-%m-%d')}.xlsx"
            
            response = HttpResponse(
                content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
            )
            response['Content-Disposition'] = f'attachment; filename="{filename}"'
            wb.save(response)
        else:
            # Создаём CSV файл
            output = io.StringIO()
            writer = csv.writer(output)
            
            # Добавляем заголовки
            writer.writerow(headers)
            
            # Добавляем данные
            for row_data in export_data:
                writer.writerow([_format_export_value_for_csv(value) for value in row_data])
            
            # Сохраняем в response
            filename = f"{animal_type}s_{datetime.now().strftime('%Y-%m-%d')}.csv"
            
            response = HttpResponse(
                output.getvalue(),
                content_type='text/csv; charset=utf-8'
            )
            response['Content-Disposition'] = f'attachment; filename="{filename}"'
        
        return response
    
    except Exception as e:
        import traceback
        error_details = traceback.format_exc()
        print(f"Ошибка экспорта: {error_details}")  # Для логов сервера
        return Response(
            {"error": f"Ошибка при создании Excel файла: {str(e)}"},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )


# API для статистики на главной странице

@api_view(['POST'])
@permission_classes([AllowAny])
def export_animal_detail_excel(request, animal_type, tag_number):
    """
    Экспорт данных карточки животного в XLSX.
    Выбор разделов передаётся в request.data['sections'].
    """
    model_map = {
        'maker': Maker,
        'ram': Ram,
        'ewe': Ewe,
        'sheep': Sheep,
    }
    type_translations = {
        'Maker': 'Баран-Производитель',
        'Ram': 'Баранчик',
        'Ewe': 'Ярка',
        'Sheep': 'Овцематка',
    }

    model = model_map.get(animal_type)
    if not model:
        return Response({'error': 'Неверный тип животного'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        animal = model.objects.select_related('tag', 'animal_status', 'place').get(tag__tag_number=tag_number)
        preload_archive_age_dates([animal])
    except model.DoesNotExist:
        return Response({'error': 'Животное не найдено'}, status=status.HTTP_404_NOT_FOUND)

    requested_sections = request.data.get('sections', [])
    if not isinstance(requested_sections, list):
        return Response({'error': 'Некорректный формат sections'}, status=status.HTTP_400_BAD_REQUEST)

    section_order = [
        'basic_info',
        'current_vet_treatments',
        'weight_history',
        'vet_history',
        'children',
        'place_history',
        'status_history',
    ]
    selected_sections = [section for section in section_order if section in set(requested_sections)]
    if not selected_sections:
        return Response({'error': 'Не выбраны разделы для экспорта'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, Alignment, PatternFill
        from openpyxl.utils import get_column_letter
    except ImportError:
        return Response(
            {'error': 'Библиотека openpyxl не установлена. Экспорт XLSX недоступен.'},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )

    def format_date(date_value):
        if not date_value:
            return '-'
        return _format_date_for_excel(date_value)

    def format_datetime(datetime_value):
        if not datetime_value:
            return '-'
        if timezone.is_aware(datetime_value):
            datetime_value = timezone.localtime(datetime_value)
        return _format_date_for_excel(datetime_value)

    def auto_width(worksheet):
        for col_cells in worksheet.columns:
            max_length = 0
            column_letter = get_column_letter(col_cells[0].column)
            for cell in col_cells:
                cell_value = '' if cell.value is None else str(cell.value)
                if len(cell_value) > max_length:
                    max_length = len(cell_value)
            worksheet.column_dimensions[column_letter].width = min(max(12, max_length + 2), 60)

    def add_table_sheet(workbook, title, headers, rows):
        worksheet = workbook.create_sheet(title=title[:31])
        header_fill = PatternFill(start_color='4472C4', end_color='4472C4', fill_type='solid')
        header_font = Font(bold=True, color='FFFFFF')

        for col_num, header in enumerate(headers, 1):
            cell = worksheet.cell(row=1, column=col_num, value=header)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)

        for row_num, row in enumerate(rows, 2):
            for col_num, value in enumerate(row, 1):
                cell = _write_excel_cell(worksheet, row_num, col_num, value)
                cell.alignment = Alignment(vertical='top', wrap_text=True)

        worksheet.freeze_panes = 'A2'
        auto_width(worksheet)
        return worksheet

    def get_child_archive_date(child_animal):
        if not child_animal.is_archived:
            return '-'
        return format_date(animal_age_reference_date(child_animal))

    workbook = Workbook()
    workbook.remove(workbook.active)

    if 'basic_info' in selected_sections:
        dorper_value = '-'
        if animal.dorper_percentage is not None:
            dorper_value = f"{float(animal.dorper_percentage):g}%"
            if getattr(animal, 'is_manual_dorper', False):
                dorper_value += '*'

        rows = [
            ('Бирка', animal.tag.tag_number),
            ('Тип животного', type_translations.get(animal.get_animal_type(), animal.get_animal_type())),
            ('Статус', animal.animal_status.status_type if animal.animal_status else '-'),
            ('Дата рождения', format_date(animal.birth_date)),
            ('Возраст', animal.get_age_display() or '-'),
            ('Место', animal.place.sheepfold if animal.place else '-'),
            ('Порода', animal.get_breed_display()),
            (DORPER_EXPORT_LABEL, dorper_value),
            ('Мать', animal.mother or '-'),
            ('Отец', animal.father or '-'),
            ('Бирка РСХН', animal.rshn_tag or '-'),
            ('Дата отбивки', format_date(animal.date_otbivka)),
            ('В архиве', 'Да' if animal.is_archived else 'Нет'),
            ('Примечание', animal.note or '-'),
        ]
        if hasattr(animal, 'name'):
            rows.insert(8, ('Имя', animal.name or '-'))
        if hasattr(animal, 'plemstatus'):
            rows.append(('Племенной статус', animal.plemstatus or '-'))
        if hasattr(animal, 'working_condition'):
            rows.append(('Рабочее состояние', animal.working_condition or '-'))

        add_table_sheet(workbook, 'Основная информация', ['Поле', 'Значение'], rows)

    if 'current_vet_treatments' in selected_sections:
        current_vets = (
            Veterinary.objects.filter(tag=animal.tag, duration_days__gt=0, is_hidden=False)
            .select_related('veterinary_care')
            .order_by('-date_of_care')
        )
        rows = []
        for idx, vet in enumerate(current_vets, 1):
            care = vet.veterinary_care
            expiry_date = vet.get_expiry_date()
            remaining_days = vet.get_days_remaining()
            rows.append([
                idx,
                care.care_type if care else '-',
                care.care_name if care else '-',
                care.medication if care and care.medication else '-',
                format_datetime(vet.date_of_care),
                vet.duration_days,
                format_date(expiry_date) if expiry_date else 'Бессрочно',
                remaining_days if remaining_days is not None else 'Бессрочно',
                vet.comments or '-',
            ])
        add_table_sheet(
            workbook,
            'Текущие ветобработки',
            ['№', 'Класс', 'Тип', 'Препарат', 'Дата обработки', 'Срок (дней)', 'Дата окончания', 'Дней осталось', 'Комментарий'],
            rows,
        )

    if 'vet_history' in selected_sections:
        vet_history = (
            Veterinary.objects.filter(tag=animal.tag)
            .select_related('veterinary_care')
            .order_by('-date_of_care')
        )
        rows = []
        for idx, vet in enumerate(vet_history, 1):
            care = vet.veterinary_care
            expiry_date = vet.get_expiry_date()
            rows.append([
                idx,
                care.care_type if care else '-',
                care.care_name if care else '-',
                care.medication if care and care.medication else '-',
                format_datetime(vet.date_of_care),
                vet.duration_days if vet.duration_days > 0 else 'Бессрочно',
                format_date(expiry_date) if expiry_date else 'Бессрочно',
                'Да' if vet.is_hidden else 'Нет',
                vet.comments or '-',
            ])
        add_table_sheet(
            workbook,
            'История ветобработок',
            ['№', 'Класс', 'Тип', 'Препарат', 'Дата обработки', 'Срок (дней)', 'Дата окончания', 'Скрыто', 'Комментарий'],
            rows,
        )

    if 'weight_history' in selected_sections:
        weights = WeightRecord.objects.filter(tag=animal.tag).order_by('-weight_date')
        rows = []
        for idx, weight_item in enumerate(weights, 1):
            rows.append([
                idx,
                format_date(weight_item.weight_date),
                float(weight_item.weight) if weight_item.weight is not None else '-',
            ])
        add_table_sheet(
            workbook,
            'История веса',
            ['№', 'Дата взвешивания', 'Вес (кг)'],
            rows,
        )

    if 'children' in selected_sections:
        children = preload_archive_age_dates(animal.get_children())
        rows = []
        for idx, child in enumerate(children, 1):
            child_display_name = child.tag.tag_number
            if hasattr(child, 'name') and child.name:
                child_display_name = f"{child.name}({child.tag.tag_number})"
            child_type = type_translations.get(child.get_animal_type(), child.get_animal_type())
            child_status = child.animal_status.status_type if child.animal_status else '-'
            rows.append([
                idx,
                child.tag.tag_number,
                child_display_name,
                child_type,
                child_status,
                'Да' if child.is_archived else 'Нет',
                get_child_archive_date(child),
                format_date(child.birth_date),
                child.get_age_display() or '-',
                child.mother or '-',
                child.father or '-',
            ])
        add_table_sheet(
            workbook,
            'Список детей',
            ['№', 'Бирка', 'Отображение', 'Тип', 'Статус', 'Архив', 'Дата архива', 'Дата рождения', 'Возраст', 'Мать', 'Отец'],
            rows,
        )

    if 'place_history' in selected_sections:
        movements = (
            PlaceMovement.objects.filter(tag=animal.tag)
            .select_related('old_place', 'new_place')
            .order_by('-created_at')
        )
        rows = []
        for idx, movement in enumerate(movements, 1):
            rows.append([
                idx,
                format_datetime(movement.created_at),
                movement.old_place.sheepfold if movement.old_place else '-',
                movement.new_place.sheepfold if movement.new_place else '-',
            ])
        add_table_sheet(workbook, 'История перемещений', ['№', 'Дата', 'Из', 'В'], rows)

    if 'status_history' in selected_sections:
        status_rows = (
            StatusHistory.objects.filter(tag=animal.tag)
            .select_related('old_status', 'new_status')
            .order_by('-change_date', '-id')
        )
        rows = []
        for idx, status_item in enumerate(status_rows, 1):
            rows.append([
                idx,
                format_datetime(status_item.change_date),
                status_item.old_status.status_type if status_item.old_status else '-',
                status_item.new_status.status_type if status_item.new_status else '-',
            ])
        add_table_sheet(workbook, 'История статусов', ['№', 'Дата', 'Старый статус', 'Новый статус'], rows)

    from urllib.parse import quote
    import re

    timestamp = timezone.localtime(timezone.now()).strftime('%Y%m%d_%H%M%S')
    safe_tag = re.sub(r'[^\w\-]+', '_', tag_number, flags=re.UNICODE).strip('_') or 'animal'
    filename = f"{animal_type}_{safe_tag}_{timestamp}.xlsx"

    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = f"attachment; filename*=UTF-8''{quote(filename)}"
    workbook.save(response)
    return response


DASHBOARD_PLAN_WEIGHT_ROWS = [
    ("birth_weight", "Вес при рождении", "0"),
    ("weight_3m", "3 мес", "3"),
    ("weight_4m", "4 мес", "4"),
    ("weight_5m", "5 мес", "5"),
    ("weight_6m", "6 мес", "6"),
    ("weight_7m", "7 мес", "7"),
    ("weight_8m", "8 мес", "8"),
    ("weight_9m", "9 мес", "9"),
    ("weight_10m", "10 мес", "10"),
    ("weight_11m", "11 мес", "11"),
    ("weight_12m", "12 мес", "12"),
]

DASHBOARD_PLAN_DEFAULTS = {
    "ram_birth_weight": "3.5",
    "ewe_birth_weight": "3.2",
    "ram_weight_3m": "29",
    "ewe_weight_3m": "27",
    "ram_weight_4m": "32",
    "ewe_weight_4m": "29",
    "ram_weight_5m": "36",
    "ewe_weight_5m": "33",
    "ram_weight_6m": "40",
    "ewe_weight_6m": "36",
    "ram_weight_7m": "44",
    "ewe_weight_7m": "40",
    "ram_weight_8m": "48",
    "ewe_weight_8m": "44",
    "ram_weight_9m": "52",
    "ewe_weight_9m": "48",
    "ram_weight_10m": "55",
    "ewe_weight_10m": "50",
    "ram_weight_11m": "58",
    "ewe_weight_11m": "52",
    "ram_weight_12m": "60",
    "ewe_weight_12m": "54",
    "weaned_lambs_per_100_mothers": "180",
    "survival_to_weaning_percent": "94",
    "ewe_culling_percent": "25",
    "ewe_weight_365d": "50",
    "ewe_weight_300d": "45",
    "ram_weight_210d": "48",
    "daily_gain_before_weaning": "200",
    "daily_gain_after_weaning": "115",
}

def _get_dashboard_plan_definitions():
    definitions = []
    order = 1
    for key_part, label, _months in DASHBOARD_PLAN_WEIGHT_ROWS:
        definitions.append({
            "key": f"ram_{key_part}",
            "label": f"{label}, баранчики, кг",
            "default": DASHBOARD_PLAN_DEFAULTS[f"ram_{key_part}"],
            "sort_order": order,
            "actual_decimals": 1,
        })
        order += 1
        definitions.append({
            "key": f"ewe_{key_part}",
            "label": f"{label}, ярочки, кг",
            "default": DASHBOARD_PLAN_DEFAULTS[f"ewe_{key_part}"],
            "sort_order": order,
            "actual_decimals": 1,
        })
        order += 1

    extra_rows = [
        ("weaned_lambs_per_100_mothers", "Выход живых ягнят к отбивке на 100 маток, гол", 1),
        ("survival_to_weaning_percent", "Сохранность до отбивки, %", 1),
        ("ewe_culling_percent", "Выбраковка овцематок, %", 1, "lower_is_better"),
        ("ewe_weight_365d", "Вес ярочек в 365 дней, кг", 1),
        ("ewe_weight_300d", "Вес ярочек в 300 дней, кг", 1),
        ("ram_weight_210d", "Вес баранчиков в 210 дней, кг", 1),
        ("daily_gain_before_weaning", "с/сут до отбивки, г", 0),
        ("daily_gain_after_weaning", "с/сут после отбивки, г", 0),
    ]
    for row in extra_rows:
        key, label, actual_decimals = row[:3]
        comparison = row[3] if len(row) > 3 else "higher_is_better"
        definitions.append({
            "key": key,
            "label": label,
            "default": DASHBOARD_PLAN_DEFAULTS[key],
            "sort_order": order,
            "actual_decimals": actual_decimals,
            "comparison": comparison,
        })
        order += 1

    return definitions


def _format_dashboard_decimal(value, decimal_places=None):
    if value is None:
        return "-"
    try:
        decimal_value = Decimal(str(value))
    except Exception:
        return "-"
    if not decimal_value.is_finite():
        return "-"

    if decimal_places is not None:
        quant = Decimal("1") if decimal_places == 0 else Decimal("1").scaleb(-decimal_places)
        decimal_value = decimal_value.quantize(quant)

    text = format(decimal_value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return (text or "0").replace(".", ",")


def _parse_dashboard_plan_decimal(value):
    text = str(value if value is not None else "").strip().replace(",", ".").replace("*", "")
    if not text:
        raise ValueError("значение не заполнено")
    parsed_value = Decimal(text)
    if not parsed_value.is_finite():
        raise ValueError("значение должно быть конечным числом")
    if parsed_value < 0:
        raise ValueError("значение не может быть отрицательным")
    return parsed_value.quantize(Decimal("0.01"))


def _ensure_dashboard_plan_parameters():
    definitions = _get_dashboard_plan_definitions()
    by_key = {definition["key"]: definition for definition in definitions}
    for definition in definitions:
        parameter, created = DashboardPlanParameter.objects.get_or_create(
            key=definition["key"],
            defaults={
                "label": definition["label"],
                "plan_value": Decimal(definition["default"]),
                "sort_order": definition["sort_order"],
            },
        )
        updates = []
        if parameter.label != definition["label"]:
            parameter.label = definition["label"]
            updates.append("label")
        if parameter.sort_order != definition["sort_order"]:
            parameter.sort_order = definition["sort_order"]
            updates.append("sort_order")
        if created:
            continue
        if updates:
            parameter.save(update_fields=updates + ["updated_at"])
    return by_key


def _get_dashboard_animals_for_year(models_to_read, year):
    animals = []
    for model in models_to_read:
        animals.extend(
            list(
                model.objects.filter(birth_date__year=year)
                .select_related("tag")
                .order_by("birth_date", "id")
            )
        )
    return animals


def _get_dashboard_animals_with_birth_date(models_to_read):
    animals = []
    for model in models_to_read:
        animals.extend(
            list(
                model.objects.filter(birth_date__isnull=False)
                .select_related("tag")
                .order_by("birth_date", "id")
            )
        )
    return animals


def _get_dashboard_weights_by_tag(tag_ids, cutoff_date=None):
    weights_by_tag = defaultdict(list)
    if not tag_ids:
        return weights_by_tag

    records = WeightRecord.objects.filter(tag_id__in=tag_ids, weight__gt=0)
    if cutoff_date is not None:
        records = records.filter(weight_date__lte=cutoff_date)
    for record in records.order_by("tag_id", "weight_date", "id"):
        if record.weight.is_finite():
            weights_by_tag[record.tag_id].append(record)
    return weights_by_tag


def _find_dashboard_weight_near_date(records, target_date, delta_days, min_date=None, max_date=None):
    if not records or not target_date:
        return None

    start_date = target_date - timedelta(days=delta_days)
    end_date = target_date + timedelta(days=delta_days)
    if min_date is not None:
        start_date = max(start_date, min_date)
    if max_date is not None:
        end_date = min(end_date, max_date)
    candidates = [
        record for record in records
        if start_date <= record.weight_date <= end_date
        and record.weight is not None and record.weight.is_finite() and record.weight > 0
    ]
    return min(
        candidates,
        key=lambda record: (abs((record.weight_date - target_date).days), record.weight_date, -record.id),
        default=None,
    )


def _average_dashboard_weight(animals, weights_by_tag, target_date_getter, delta_days, cutoff_date=None):
    weights = []
    for animal in animals:
        target_date = target_date_getter(animal)
        if not target_date:
            continue
        record = _find_dashboard_weight_near_date(
            weights_by_tag.get(animal.tag_id, []),
            target_date,
            delta_days,
            min_date=animal.birth_date,
            max_date=cutoff_date,
        )
        if record and record.weight is not None:
            weights.append(Decimal(record.weight))

    if not weights:
        return None
    return sum(weights, Decimal("0")) / Decimal(len(weights))


def _average_dashboard_weight_for_year(animals, weights_by_tag, target_date_getter, delta_days, year, cutoff_date):
    def target_date_in_year(animal):
        target_date = target_date_getter(animal)
        if not target_date or target_date.year != year or target_date > cutoff_date:
            return None
        return target_date

    return _average_dashboard_weight(
        animals, weights_by_tag, target_date_in_year, delta_days, cutoff_date=cutoff_date
    )


def _count_weaned_dashboard_animals(animals, cutoff_date=None):
    cutoff_date = cutoff_date or timezone.localdate()
    return sum(
        1 for animal in animals
        if animal.birth_date and animal.date_otbivka
        and animal.birth_date <= animal.date_otbivka <= cutoff_date
    )


def _calculate_dashboard_daily_gain(animals, weights_by_tag, after_weaning=False, cutoff_date=None):
    cutoff_date = cutoff_date or timezone.localdate()
    gains = []
    for animal in animals:
        if not animal.birth_date or not animal.date_otbivka:
            continue
        if not animal.birth_date <= animal.date_otbivka <= cutoff_date:
            continue

        records = weights_by_tag.get(animal.tag_id, [])
        weaning_record = _find_dashboard_weight_near_date(
            records,
            animal.date_otbivka,
            5,
            min_date=animal.birth_date,
            max_date=cutoff_date,
        )
        if not weaning_record or not weaning_record.weight:
            continue

        if after_weaning:
            later_records = [
                record for record in records
                if max(animal.date_otbivka, weaning_record.weight_date) < record.weight_date <= cutoff_date
                and record.weight is not None and record.weight.is_finite() and record.weight > 0
            ]
            if not later_records:
                continue
            latest_record = max(later_records, key=lambda record: (record.weight_date, record.id))
            days = (latest_record.weight_date - weaning_record.weight_date).days
            start_weight = Decimal(weaning_record.weight)
            end_weight = Decimal(latest_record.weight)
        else:
            birth_record = _find_dashboard_weight_near_date(
                records,
                animal.birth_date,
                10,
                min_date=animal.birth_date,
                max_date=weaning_record.weight_date,
            )
            if not birth_record or not birth_record.weight:
                continue
            days = (weaning_record.weight_date - birth_record.weight_date).days
            start_weight = Decimal(birth_record.weight)
            end_weight = Decimal(weaning_record.weight)

        if days <= 0:
            continue
        # Weight loss also affects the herd's average daily gain.
        gains.append((end_weight - start_weight) * Decimal("1000") / Decimal(days))

    if not gains:
        return None
    return sum(gains, Decimal("0")) / Decimal(len(gains))


def _get_dashboard_mother_key(lambing):
    mother_tag = (lambing.get_mother_tag() or "").strip().casefold()
    if mother_tag:
        return ("tag", mother_tag)
    return None


def _parse_dashboard_plan_period(request):
    year = int(request.GET.get('year') or timezone.localdate().year)
    date(year, 1, 1)
    raw_month = request.GET.get('month')
    month = None if raw_month in (None, '', 'all') else int(raw_month)
    if month is not None and not 1 <= month <= 12:
        raise ValueError('Invalid month')
    return year, month


def _get_dashboard_plan_cutoff(year, month=None):
    from calendar import monthrange

    today = timezone.localdate()
    if date(year, month or 1, 1) > today:
        return None
    period_end = date(year, month, monthrange(year, month)[1]) if month else date(year, 12, 31)
    return min(today, period_end)


def _get_dashboard_culling_percent(cutoff_date):
    if cutoff_date >= timezone.localdate():
        population = Sheep.objects.filter(is_archived=False).aggregate(
            active=Count('pk'), rejected=Count('pk', filter=Q(is_reject=True)),
        )
        active, rejected = population['active'], population['rejected']
    else:
        snapshot = DashboardCullingSnapshot.objects.filter(
            recorded_at__date__lte=cutoff_date,
        ).order_by('-recorded_at', '-id').first()
        if snapshot is None:
            return None
        active, rejected = snapshot.active_sheep_count, snapshot.rejected_sheep_count
    return Decimal(rejected) * Decimal('100') / Decimal(active) if active else None


def _calculate_dashboard_plan_actuals(year, month=None):
    cutoff_date = _get_dashboard_plan_cutoff(year, month)
    if cutoff_date is None:
        return {definition['key']: None for definition in _get_dashboard_plan_definitions()}
    # Retain juvenile measurements after promotion to a breeding animal.
    male_weight_animals = _get_dashboard_animals_with_birth_date([Ram, Maker])
    female_weight_animals = _get_dashboard_animals_with_birth_date([Ewe, Sheep])
    all_weight_animals = male_weight_animals + female_weight_animals
    children_born_in_year = [
        animal for animal in all_weight_animals
        if animal.birth_date.year == year and animal.birth_date <= cutoff_date
    ]
    tag_ids = [
        animal.tag_id for animal in (all_weight_animals + children_born_in_year)
        if animal.tag_id
    ]
    weights_by_tag = _get_dashboard_weights_by_tag(tag_ids, cutoff_date=cutoff_date)

    actuals = {}
    for key_part, _label, months_text in DASHBOARD_PLAN_WEIGHT_ROWS:
        if key_part == "birth_weight":
            target_getter = lambda animal: animal.birth_date
            delta_days = 10
        else:
            months = int(months_text)
            target_getter = lambda animal, months=months: (
                animal.birth_date + relativedelta(months=months)
                if animal.birth_date else None
            )
            delta_days = 15

        actuals[f"ram_{key_part}"] = _average_dashboard_weight_for_year(
            male_weight_animals,
            weights_by_tag,
            target_getter,
            delta_days,
            year,
            cutoff_date,
        )
        actuals[f"ewe_{key_part}"] = _average_dashboard_weight_for_year(
            female_weight_animals,
            weights_by_tag,
            target_getter,
            delta_days,
            year,
            cutoff_date,
        )

    actuals["ewe_weight_365d"] = _average_dashboard_weight_for_year(
        female_weight_animals,
        weights_by_tag,
        lambda animal: animal.birth_date + timedelta(days=365) if animal.birth_date else None,
        15,
        year,
        cutoff_date,
    )
    actuals["ewe_weight_300d"] = _average_dashboard_weight_for_year(
        female_weight_animals,
        weights_by_tag,
        lambda animal: animal.birth_date + timedelta(days=300) if animal.birth_date else None,
        15,
        year,
        cutoff_date,
    )
    actuals["ram_weight_210d"] = _average_dashboard_weight_for_year(
        male_weight_animals,
        weights_by_tag,
        lambda animal: animal.birth_date + timedelta(days=210) if animal.birth_date else None,
        15,
        year,
        cutoff_date,
    )

    normal_lambings = list(
        Lambing.objects.filter(
            is_active=False,
            completion_type=Lambing.COMPLETION_NORMAL,
            actual_lambing_date__year=year,
            actual_lambing_date__lte=cutoff_date,
        )
        .select_related("sheep__tag", "ewe__tag")
        .order_by("actual_lambing_date", "id")
    )
    live_born_count = sum(lambing.number_of_lambs or 0 for lambing in normal_lambings)
    mother_keys = {
        key for key in (_get_dashboard_mother_key(lambing) for lambing in normal_lambings)
        if key
    }
    weaned_count = _count_weaned_dashboard_animals(children_born_in_year, cutoff_date=cutoff_date)
    actuals["weaned_lambs_per_100_mothers"] = (
        Decimal(weaned_count) * Decimal("100") / Decimal(len(mother_keys))
        if mother_keys else None
    )
    actuals["survival_to_weaning_percent"] = (
        Decimal(weaned_count) * Decimal("100") / Decimal(live_born_count)
        if live_born_count else None
    )

    actuals["ewe_culling_percent"] = _get_dashboard_culling_percent(cutoff_date)

    actuals["daily_gain_before_weaning"] = _calculate_dashboard_daily_gain(
        children_born_in_year,
        weights_by_tag,
        after_weaning=False,
        cutoff_date=cutoff_date,
    )
    actuals["daily_gain_after_weaning"] = _calculate_dashboard_daily_gain(
        children_born_in_year,
        weights_by_tag,
        after_weaning=True,
        cutoff_date=cutoff_date,
    )
    return actuals


def _get_dashboard_actual_class(actual_value, plan_value, decimal_places=None, comparison="higher_is_better"):
    if actual_value is None or plan_value in (None, 0):
        return ""

    try:
        actual_decimal = Decimal(actual_value)
        plan_decimal = Decimal(plan_value)
    except Exception:
        return ""

    if plan_decimal <= 0:
        return ""

    if decimal_places is not None:
        quant = Decimal("1") if decimal_places == 0 else Decimal("1").scaleb(-decimal_places)
        actual_decimal = actual_decimal.quantize(quant)
        plan_decimal = plan_decimal.quantize(quant)

    if comparison == "lower_is_better":
        if actual_decimal <= plan_decimal:
            return "plan-actual-good"
        if actual_decimal <= plan_decimal * Decimal("1.1"):
            return "plan-actual-warning"
        return "plan-actual-danger"

    if actual_decimal >= plan_decimal:
        return "plan-actual-good"
    if actual_decimal >= plan_decimal * Decimal("0.9"):
        return "plan-actual-warning"
    return "plan-actual-danger"


def _build_dashboard_plan_payload(year, month=None):
    definitions_by_key = _ensure_dashboard_plan_parameters()
    actuals = _calculate_dashboard_plan_actuals(year, month)
    today = timezone.localdate()
    if month:
        previous = date(year, month, 1) - timedelta(days=1) if (year, month) != (1, 1) else None
    else:
        previous = today.replace(day=1) - timedelta(days=1) if year >= today.year else date(year, 12, 31)
    previous_actuals = _calculate_dashboard_plan_actuals(previous.year, previous.month) if previous else {}
    parameters_by_key = {
        parameter.key: parameter
        for parameter in DashboardPlanParameter.objects.filter(key__in=definitions_by_key.keys())
    }

    rows = []
    for definition in sorted(definitions_by_key.values(), key=lambda item: item["sort_order"]):
        parameter = parameters_by_key.get(definition["key"])
        plan_value = parameter.plan_value if parameter else Decimal(definition["default"])
        actual_value = actuals.get(definition["key"])
        previous_value = previous_actuals.get(definition["key"])
        trend = ""
        if previous_value is not None and actual_value is not None:
            decimals = definition["actual_decimals"]
            rounding = Decimal(1).scaleb(-decimals)
            previous_rounded = Decimal(previous_value).quantize(rounding)
            actual_rounded = Decimal(actual_value).quantize(rounding)
            trend = "up" if actual_rounded > previous_rounded else "down" if actual_rounded < previous_rounded else ""
        rows.append({
            "key": definition["key"],
            "label": definition["label"],
            "plan_value": _format_dashboard_decimal(plan_value),
            "plan_display": _format_dashboard_decimal(plan_value),
            "actual_display": _format_dashboard_decimal(
                actual_value,
                definition["actual_decimals"],
            ),
            "previous_actual_display": _format_dashboard_decimal(previous_value, definition["actual_decimals"]),
            "actual_trend": trend,
            "previous_actual_class": _get_dashboard_actual_class(
                previous_value, plan_value, definition["actual_decimals"],
                definition.get("comparison", "higher_is_better"),
            ),
            "actual_class": _get_dashboard_actual_class(
                actual_value,
                plan_value,
                definition["actual_decimals"],
                definition.get("comparison", "higher_is_better"),
            ),
            "suffix": "",
        })

    cutoff_date = _get_dashboard_plan_cutoff(year, month)
    history_start = DashboardCullingSnapshot.objects.order_by('recorded_at', 'id').values_list('recorded_at', flat=True).first()
    period_label = (
        f'Фактически накопительно с 01.01.{year} по {cutoff_date:%d.%m.%Y}'
        if cutoff_date else f'{DASHBOARD_MONTH_NAMES[month - 1] + " " if month else ""}{year}: период ещё не наступил'
    )
    return {
        "year": year,
        "month": month,
        "cutoff_date": cutoff_date.isoformat() if cutoff_date else None,
        "period_label": period_label,
        "previous_period_label": f"{DASHBOARD_MONTH_NAMES[previous.month - 1]} {previous.year}" if previous else "",
        "actual_period_label": f"{DASHBOARD_MONTH_NAMES[month - 1]} {year}" if month else f"{year} год",
        "culling_history_start": timezone.localtime(history_start).date().isoformat() if history_start else None,
        "parameters": rows,
    }


def _log_dashboard_plan_parameters_update(request, year, changed_labels):
    if not changed_labels or not request.user or not request.user.is_authenticated:
        return

    from .models_user_log import UserActionLog

    UserActionLog.objects.create(
        user=request.user,
        action_type="Редактирование плановых параметров",
        object_type="Плановые параметры",
        object_id=str(year),
        description=(
            f"Обновлены плановые параметры на {year} год: "
            + ", ".join(changed_labels)
        ),
    )


@api_view(["GET", "POST"])
def dashboard_plan_parameters(request):
    if request.method == "POST" and not can_edit_dashboard_plans(request.user):
        return Response(
            {"error": "У вас нет прав на редактирование плановых параметров"},
            status=status.HTTP_403_FORBIDDEN,
        )
    try:
        year, month = _parse_dashboard_plan_period(request)
    except (TypeError, ValueError):
        return Response({"error": "Укажите корректный год и месяц от 1 до 12"}, status=status.HTTP_400_BAD_REQUEST)

    definitions_by_key = _ensure_dashboard_plan_parameters()
    if request.method == "POST":
        values = request.data.get("values") or {}
        if not isinstance(values, dict):
            return Response(
                {"error": "Передайте значения плана в объекте values."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        errors = {}
        parsed_values = {}
        for key, raw_value in values.items():
            if key not in definitions_by_key:
                errors[key] = "Неизвестный параметр плана."
                continue
            try:
                parsed_values[key] = _parse_dashboard_plan_decimal(raw_value)
            except Exception as exc:
                errors[key] = f"Некорректное значение: {exc}"

        if errors:
            return Response({"errors": errors}, status=status.HTTP_400_BAD_REQUEST)

        previous_values = {
            parameter.key: parameter.plan_value
            for parameter in DashboardPlanParameter.objects.filter(key__in=parsed_values.keys())
        }
        changed_labels = [
            definitions_by_key[key]["label"]
            for key, plan_value in parsed_values.items()
            if previous_values.get(key) != plan_value
        ]

        with transaction.atomic():
            for key, plan_value in parsed_values.items():
                definition = definitions_by_key[key]
                DashboardPlanParameter.objects.update_or_create(
                    key=key,
                    defaults={
                        "label": definition["label"],
                        "plan_value": plan_value,
                        "sort_order": definition["sort_order"],
                    },
                )

        _log_dashboard_plan_parameters_update(request, year, changed_labels)

    return Response(_build_dashboard_plan_payload(year, month))


@api_view(['GET'])
def dashboard_plan_export_excel(request):
    try:
        year, _month = _parse_dashboard_plan_period(request)
    except (TypeError, ValueError):
        return Response({'error': 'Укажите корректный год и месяц от 1 до 12'}, status=status.HTTP_400_BAD_REQUEST)

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    definitions = _get_dashboard_plan_definitions()
    plans = dict(DashboardPlanParameter.objects.values_list('key', 'plan_value'))
    monthly_actuals = [_calculate_dashboard_plan_actuals(year, month) for month in range(1, 13)]
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = 'Плановые параметры'
    headers = ['Параметр', 'План'] + DASHBOARD_MONTH_NAMES
    header_fill = PatternFill(start_color='4472C4', end_color='4472C4', fill_type='solid')
    header_font = Font(bold=True, color='FFFFFF')
    for column, label in enumerate(headers, 1):
        cell = worksheet.cell(1, column, label)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal='center', vertical='center')
        worksheet.column_dimensions[get_column_letter(column)].width = 58 if column == 1 else 15

    for row_number, definition in enumerate(definitions, 2):
        key = definition['key']
        values = [definition['label'], plans.get(key, Decimal(definition['default']))]
        quant = Decimal('1').scaleb(-definition['actual_decimals'])
        for actuals in monthly_actuals:
            actual = actuals.get(key)
            values.append(Decimal(actual).quantize(quant) if actual is not None else '-')
        for column, value in enumerate(values, 1):
            cell = worksheet.cell(row_number, column, value)
            if isinstance(value, str):
                cell.data_type = 's'

    response = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = f'attachment; filename="plan_parameters_{year}.xlsx"'
    workbook.save(response)
    return response


@api_view(['GET'])
def dashboard_statistics(request):
    """
    Возвращает статистику для главной страницы:
    - Всего активных животных (по типам)
    - Перенесено в архив за текущий календарный месяц (по типам и статусам)
    - Родилось за текущий календарный месяц (только молодняк Ram и Ewe, по типам)
    """
    from django.utils import timezone
    
    # Текущий календарный месяц: с 1 числа по последнее число месяца.
    today = timezone.localdate()
    month_start = today.replace(day=1)
    month_end = month_start + relativedelta(months=1) - timedelta(days=1)
    
    # 1. Всего активных животных
    active_makers = Maker.objects.filter(is_archived=False).count()
    active_rams = Ram.objects.filter(is_archived=False).count()
    active_ewes = Ewe.objects.filter(is_archived=False).count()
    active_sheep = Sheep.objects.filter(is_archived=False).count()
    total_active = active_makers + active_rams + active_ewes + active_sheep
    
    # 2. Перенесено в архив за текущий месяц.
    # Для бизнес-отчетов используем дату статуса из модалки архивации,
    # а не техническое время записи StatusHistory.
    archive_stats = _get_dashboard_period_archive_stats(month_start, month_end)
    archived_tag_ids = set().union(*archive_stats.values())

    def archived_by_type(model):
        tag_ids = set(model.objects.filter(
            is_archived=True, tag_id__in=archived_tag_ids,
        ).values_list('tag_id', flat=True))
        return [
            {'animal_status__status_type': status_name, 'count': len(tags & tag_ids)}
            for status_name, tags in sorted(archive_stats.items()) if tags & tag_ids
        ]

    archived_makers = archived_by_type(Maker)
    archived_rams = archived_by_type(Ram)
    archived_ewes = archived_by_type(Ewe)
    archived_sheep = archived_by_type(Sheep)
    
    # Подсчёт общего количества архивированных
    total_archived_makers = sum(item['count'] for item in archived_makers)
    total_archived_rams = sum(item['count'] for item in archived_rams)
    total_archived_ewes = sum(item['count'] for item in archived_ewes)
    total_archived_sheep = sum(item['count'] for item in archived_sheep)
    total_archived = total_archived_makers + total_archived_rams + total_archived_ewes + total_archived_sheep
    
    # 3. Родилось за текущий месяц (только молодняк)
    born_rams = Ram.objects.filter(birth_date__gte=month_start, birth_date__lte=month_end).count()
    born_ewes = Ewe.objects.filter(birth_date__gte=month_start, birth_date__lte=month_end).count()
    total_born = born_rams + born_ewes
    
    return Response({
        'active_animals': {
            'total': total_active,
            'by_type': {
                'makers': active_makers,
                'rams': active_rams,
                'ewes': active_ewes,
                'sheep': active_sheep
            }
        },
        'archived_last_month': {
            'total': total_archived,
            'by_type': {
                'makers': {
                    'total': total_archived_makers,
                    'by_status': list(archived_makers)
                },
                'rams': {
                    'total': total_archived_rams,
                    'by_status': list(archived_rams)
                },
                'ewes': {
                    'total': total_archived_ewes,
                    'by_status': list(archived_ewes)
                },
                'sheep': {
                    'total': total_archived_sheep,
                    'by_status': list(archived_sheep)
                }
            }
        },
        'born_last_month': {
            'total': total_born,
            'by_type': {
                'rams': born_rams,
                'ewes': born_ewes
            }
        }
    })


DASHBOARD_STATUSES_ORDER = [
    STATUS_NOT_INSEMINATED,
    STATUS_INSEMINATED,
    STATUS_LAMBED,
    STATUS_FATTENING,
    STATUS_REPAIR,
    STATUS_UNDEFINED,
    STATUS_IN_GROUP,
]

DASHBOARD_EWE_STATUSES_ORDER = [
    STATUS_UNDEFINED,
    STATUS_NOT_INSEMINATED,
    STATUS_INSEMINATED,
    STATUS_REPAIR,
]

DASHBOARD_RAM_STATUSES_ORDER = [
    STATUS_FATTENING,
    STATUS_REPAIR,
]

DASHBOARD_ARCHIVE_STATUSES_ORDER = [
    "Падеж",
    "Вынужденная прирезка",
    "Реализация в живом весе",
    "Убой на мясо",
]

DASHBOARD_MONTH_NAMES = [
    "Январь",
    "Февраль",
    "Март",
    "Апрель",
    "Май",
    "Июнь",
    "Июль",
    "Август",
    "Сентябрь",
    "Октябрь",
    "Ноябрь",
    "Декабрь",
]


def _format_dashboard_percent(value):
    return f"{_format_dashboard_decimal(value, 1)}%"


def _get_dashboard_statistics_period(year, selected_month):
    year_start = date(year, 1, 1)
    year_end = date(year, 12, 31)
    if selected_month:
        period_start = date(year, selected_month, 1)
        period_end = period_start + relativedelta(months=1) - timedelta(days=1)
        period_label = f"{DASHBOARD_MONTH_NAMES[selected_month - 1]} {year}"
    else:
        period_start = year_start
        period_end = year_end
        period_label = str(year)
    return year_start, year_end, period_start, period_end, period_label


def _get_dashboard_active_animals():
    return {
        "sheep": list(
            Sheep.objects.filter(is_archived=False)
            .select_related("tag", "animal_status")
        ),
        "ewes": list(
            Ewe.objects.filter(is_archived=False)
            .select_related("tag", "animal_status")
        ),
        "rams": list(
            Ram.objects.filter(is_archived=False)
            .select_related("tag", "animal_status")
        ),
        "makers": list(
            Maker.objects.filter(is_archived=False)
            .select_related("tag", "animal_status")
        ),
    }


def _get_dashboard_status_name(animal):
    return animal.animal_status.status_type if animal.animal_status else "Без статуса"


def _get_dashboard_ordered_statuses(stats_by_status, allowed_statuses=None):
    if allowed_statuses is not None:
        allowed_set = set(allowed_statuses)
        statuses = [status_name for status_name in allowed_statuses if status_name in allowed_set]
        return statuses

    statuses = list(DASHBOARD_STATUSES_ORDER)
    extra_statuses = sorted(
        status_name
        for status_name in stats_by_status.keys()
        if status_name not in DASHBOARD_STATUSES_ORDER
    )
    return statuses + extra_statuses


def _get_dashboard_age_bucket(animal, as_of_date):
    if not animal.birth_date:
        return "older_3m"

    if animal.birth_date > as_of_date - relativedelta(months=1):
        return "under_1m"

    if animal.birth_date >= as_of_date - relativedelta(months=3):
        return "one_three_weaned" if animal.date_otbivka else "one_three_not_weaned"

    return "older_3m"


def _build_dashboard_status_table(active_animals):
    stats_by_status = defaultdict(lambda: {"sheep": 0, "ewes": 0, "rams": 0, "makers": 0})
    for type_key, animals in active_animals.items():
        for animal in animals:
            stats_by_status[_get_dashboard_status_name(animal)][type_key] += 1

    rows = []
    for status_name in _get_dashboard_ordered_statuses(stats_by_status):
        counts = stats_by_status[status_name]
        rows.append([
            status_name,
            counts["sheep"] + counts["ewes"] + counts["rams"] + counts["makers"],
            counts["sheep"],
            counts["ewes"],
            counts["rams"],
            counts["makers"],
        ])

    return {
        "title": "Актуальное поголовье по статусам",
        "accent": "blue",
        "columns": ["Статус", "Всего", "Овцематки", "Ярки", "Баранчики", "Бараны-пр."],
        "rows": rows,
    }


def _build_dashboard_young_stock_table(active_animals, as_of_date):
    buckets = [
        ("under_1m", "До 1 мес."),
        ("one_three_not_weaned", "1-3 мес., не отбиты"),
        ("one_three_weaned", "1-3 мес., уже отбиты"),
        ("older_3m", "Старше 3 мес."),
    ]
    counts = {
        bucket_key: {"ewes": 0, "rams": 0}
        for bucket_key, _label in buckets
    }

    for animal in active_animals["ewes"]:
        counts[_get_dashboard_age_bucket(animal, as_of_date)]["ewes"] += 1
    for animal in active_animals["rams"]:
        counts[_get_dashboard_age_bucket(animal, as_of_date)]["rams"] += 1

    total_young_stock = sum(
        bucket_counts["ewes"] + bucket_counts["rams"]
        for bucket_counts in counts.values()
    )

    rows = []
    for bucket_key, label in buckets:
        ewe_count = counts[bucket_key]["ewes"]
        ram_count = counts[bucket_key]["rams"]
        total = ewe_count + ram_count
        share = (
            Decimal(total) * Decimal("100") / Decimal(total_young_stock)
            if total_young_stock else Decimal("0")
        )
        rows.append([label, ewe_count, ram_count, total, _format_dashboard_percent(share)])

    return {
        "title": "Молодняк по возрасту и отбивке",
        "accent": "green",
        "columns": ["Возрастная группа", "Ярки", "Баранчики", "Всего", "Доля молодняка"],
        "rows": rows,
    }


def _build_dashboard_status_age_table(animals, title, accent, as_of_date, allowed_statuses=None):
    buckets = [
        ("under_1m", "До 1 мес."),
        ("one_three_not_weaned", "1-3 не отб."),
        ("one_three_weaned", "1-3 отб."),
        ("older_3m", "Старше 3 мес."),
    ]
    stats_by_status = defaultdict(lambda: {bucket_key: 0 for bucket_key, _label in buckets})
    for animal in animals:
        status_name = _get_dashboard_status_name(animal)
        stats_by_status[status_name][_get_dashboard_age_bucket(animal, as_of_date)] += 1

    rows = []
    for status_name in _get_dashboard_ordered_statuses(stats_by_status, allowed_statuses):
        row = [status_name]
        total = 0
        for bucket_key, _label in buckets:
            value = stats_by_status[status_name][bucket_key]
            row.append(value)
            total += value
        row.append(total)
        rows.append(row)

    return {
        "title": title,
        "accent": accent,
        "columns": ["Статус"] + [label for _bucket_key, label in buckets] + ["Всего"],
        "rows": rows,
    }


def _get_dashboard_period_archive_stats(period_start, period_end, acts_only=False, *, archive_events=None):
    archive_statuses = defaultdict(set)
    if archive_events is None:
        archive_events = get_latest_archive_events(acts_only=acts_only)
    for tag_id, status_name, _archive_date in get_archive_events_for_period(
        archive_events, period_start, period_end,
    ):
        archive_statuses[status_name].add(tag_id)

    return archive_statuses


def _get_dashboard_insemination_stats(period_start, period_end):
    groups = (
        LambingGroup.objects.annotate(_father_start=Coalesce('father_placement_date', 'placement_date')).filter(
            Q(maker__isnull=False) | Q(ram__isnull=False),
            _father_start__gte=period_start,
            _father_start__lte=period_end,
        )
        .select_related("maker__tag", "ram__tag")
        .prefetch_related("sheep__tag", "ewes__tag")
    )

    records_count = 0
    unique_mothers = set()
    unique_fathers = set()

    for group in groups:
        father = group.get_father()
        if father and father.tag_id:
            unique_fathers.add((father.__class__.__name__, father.tag_id))

        for mother in group.sheep.all():
            records_count += 1
            if mother.tag_id:
                unique_mothers.add((mother.__class__.__name__, mother.tag_id))

        for mother in group.ewes.all():
            records_count += 1
            if mother.tag_id:
                unique_mothers.add((mother.__class__.__name__, mother.tag_id))

    return {
        "insemination_records": records_count,
        "unique_mothers": len(unique_mothers),
        "unique_fathers": len(unique_fathers),
    }


def _count_dashboard_weaned_animals(period_start, period_end):
    ewe_count = Ewe.objects.filter(date_otbivka__gte=period_start, date_otbivka__lte=period_end).count()
    ram_count = Ram.objects.filter(date_otbivka__gte=period_start, date_otbivka__lte=period_end).count()
    return ewe_count, ram_count


def _get_dashboard_lambing_reproduction_stats(period_start, period_end):
    insemination_stats = _get_dashboard_insemination_stats(period_start, period_end)

    lambings = list(
        Lambing.objects.filter(
            is_active=False,
            completion_type=Lambing.COMPLETION_NORMAL,
            actual_lambing_date__gte=period_start,
            actual_lambing_date__lte=period_end,
        )
        .select_related("sheep__tag", "ewe__tag", "maker__tag", "ram__tag")
        .order_by("actual_lambing_date", "id")
    )
    children_map = _build_lambing_children_map(lambings)

    live_born = 0
    dead_born = 0
    ewe_children_count = 0
    ram_children_count = 0
    unspecified_children_count = 0

    for lambing in lambings:
        live_count = lambing.number_of_lambs or 0
        dead_count = lambing.dead_lambs_count or 0
        grouped_children = _get_lambing_grouped_children(lambing, children_map)
        ewe_count = len(grouped_children["ewes"])
        ram_count = len(grouped_children["rams"])

        live_born += live_count
        dead_born += dead_count
        ewe_children_count += ewe_count
        ram_children_count += ram_count
        unspecified_children_count += max(live_count - ewe_count - ram_count, 0)

    weaned_ewes, weaned_rams = _count_dashboard_weaned_animals(period_start, period_end)

    return {
        "insemination_records": insemination_stats["insemination_records"],
        "unique_mothers": insemination_stats["unique_mothers"],
        "unique_fathers": insemination_stats["unique_fathers"],
        "lambings": len(lambings),
        "total_progeny": live_born + dead_born,
        "live_born": live_born,
        "dead_born": dead_born,
        "ewe_children_count": ewe_children_count,
        "ram_children_count": ram_children_count,
        "unspecified_children_count": unspecified_children_count,
        "weaned_total": weaned_ewes + weaned_rams,
        "weaned_ewes": weaned_ewes,
        "weaned_rams": weaned_rams,
    }


def _build_dashboard_reproduction_table(period_start, period_end, period_label, year, selected_month, archive_by_acts):
    reproduction_stats = _get_dashboard_lambing_reproduction_stats(period_start, period_end)
    archive_stats = _get_dashboard_period_archive_stats(period_start, period_end, acts_only=archive_by_acts)
    archived_total = len(set().union(*archive_stats.values())) if archive_stats else 0

    left_rows = [
        ["Случки", reproduction_stats["insemination_records"], "", ""],
        ["Уникальные матки в случке", reproduction_stats["unique_mothers"], "", ""],
        ["Бараны, использованные в случках", reproduction_stats["unique_fathers"], "", ""],
        ["Окоты", reproduction_stats["lambings"], "", ""],
        ["Приплод всего", reproduction_stats["total_progeny"], "", ""],
        ["Живорожденные", reproduction_stats["live_born"], "", ""],
        ["Мертворожденные", reproduction_stats["dead_born"], "", ""],
        ["Ярки с указанной биркой", reproduction_stats["ewe_children_count"], "", ""],
        ["Баранчики с указанной биркой", reproduction_stats["ram_children_count"], "", ""],
        ["Пол/бирка не указаны", reproduction_stats["unspecified_children_count"], "", ""],
        ["Отбито всего", reproduction_stats["weaned_total"], "", ""],
        ["Отбито ярок", reproduction_stats["weaned_ewes"], "", ""],
        ["Отбито баранчиков", reproduction_stats["weaned_rams"], "", ""],
    ]

    archive_rows = [["", "", "Всего выбыло", archived_total]]
    for status_name in DASHBOARD_ARCHIVE_STATUSES_ORDER:
        archive_rows.append(["", "", status_name, len(archive_stats.get(status_name, set()))])

    row_count = max(len(left_rows), len(archive_rows))
    rows = []
    for index in range(row_count):
        left = left_rows[index] if index < len(left_rows) else ["", "", "", ""]
        archive = archive_rows[index] if index < len(archive_rows) else ["", "", "", ""]
        rows.append([left[0], left[1], archive[2], archive[3]])

    return {
        "key": "reproduction_movement",
        "title": "Воспроизводство и движение за выбранный период",
        "accent": "orange",
        "controls": {
            "type": "period",
            "year": year,
            "month": selected_month or "",
            "archive_by_acts": archive_by_acts,
        },
        "columns": ["Показатель", "Значение", "Выбытие / архив", "Количество"],
        "rows": rows,
    }


def _build_dashboard_monthly_dynamics_table(year, archive_by_acts=False):
    rows = []
    archive_events = get_latest_archive_events(acts_only=archive_by_acts)
    for month_index, month_name in enumerate(DASHBOARD_MONTH_NAMES, start=1):
        month_start = date(year, month_index, 1)
        month_end = month_start + relativedelta(months=1) - timedelta(days=1)
        reproduction_stats = _get_dashboard_lambing_reproduction_stats(month_start, month_end)
        archive_stats = _get_dashboard_period_archive_stats(
            month_start, month_end, acts_only=archive_by_acts, archive_events=archive_events,
        )
        archived_total = len(set().union(*archive_stats.values())) if archive_stats else 0

        rows.append([
            f"{month_name} {year}",
            reproduction_stats["insemination_records"],
            reproduction_stats["lambings"],
            reproduction_stats["total_progeny"],
            reproduction_stats["dead_born"],
            reproduction_stats["weaned_total"],
            archived_total,
        ])

    return {
        "key": "monthly_dynamics",
        "title": "Динамика по месяцам",
        "accent": "blue",
        "controls": {
            "type": "year",
            "year": year,
            "archive_by_acts": archive_by_acts,
        },
        "columns": ["Месяц", "Случки", "Окоты", "Приплод всего", "Мертворожденные", "Отбито", "Выбыло"],
        "rows": rows,
    }


def _build_dashboard_chipping_table(active_animals):
    labels = [
        ("makers", "Бараны-пр."),
        ("rams", "Баранчики"),
        ("ewes", "Ярки"),
        ("sheep", "Овцематки"),
    ]
    rows = []
    total = 0
    for type_key, label in labels:
        count = sum(1 for animal in active_animals[type_key] if (animal.rshn_tag or "").strip())
        total += count
        rows.append([label, count])
    rows.append(["Всего", total])

    return {
        "title": "Чипирование",
        "accent": "purple",
        "columns": ["Тип животного", "Количество чипированных"],
        "rows": rows,
    }


def _build_dashboard_statistics_tables(period_year, selected_month, dynamics_year=None, archive_by_acts=False):
    dynamics_year = dynamics_year or period_year
    _year_start, _year_end, period_start, period_end, period_label = _get_dashboard_statistics_period(
        period_year,
        selected_month,
    )
    active_animals = _get_dashboard_active_animals()
    as_of_date = timezone.localdate()

    return [
        _build_dashboard_status_table(active_animals),
        _build_dashboard_young_stock_table(active_animals, as_of_date),
        _build_dashboard_status_age_table(
            active_animals["ewes"],
            "Ярки — статусы по возрастным группам",
            "green",
            as_of_date,
            DASHBOARD_EWE_STATUSES_ORDER,
        ),
        _build_dashboard_status_age_table(
            active_animals["rams"],
            "Баранчики — статусы по возрастным группам",
            "yellow",
            as_of_date,
            DASHBOARD_RAM_STATUSES_ORDER,
        ),
        _build_dashboard_reproduction_table(period_start, period_end, period_label, period_year, selected_month, archive_by_acts),
        _build_dashboard_monthly_dynamics_table(dynamics_year, archive_by_acts=archive_by_acts),
        _build_dashboard_chipping_table(active_animals),
    ]


@api_view(['GET'])
def yearly_statistics(request):
    """
    Возвращает статистику за выбранный год:
    - Средний набор веса по месяцам
    - Количество вакцинаций по препаратам
    - Количество животных по статусам на конец года
    - Количество рождений мальчиков и девочек
    """
    from django.utils import timezone
    from datetime import date, datetime, time
    from django.db.models import Avg, Count, F, Q, Sum
    from begunici.app_types.veterinary.vet_models import VeterinaryCare, Place, StatusHistory
    
    default_year = timezone.localdate().year
    year = request.GET.get('period_year') or request.GET.get('year') or default_year
    dynamics_year = request.GET.get('dynamics_year') or year
    archive_by_acts = str(request.GET.get('archive_by_acts') or '').lower() in {'1', 'true', 'yes', 'on'}
    selected_month = request.GET.get('period_month')
    if selected_month is None:
        selected_month = request.GET.get('month')
    try:
        year = int(year)
    except (ValueError, TypeError):
        return Response({'error': 'Неверный формат года'}, status=status.HTTP_400_BAD_REQUEST)
    try:
        dynamics_year = int(dynamics_year)
    except (ValueError, TypeError):
        return Response({'error': 'Неверный формат года динамики'}, status=status.HTTP_400_BAD_REQUEST)

    if selected_month in (None, '', 'all'):
        selected_month = None
    else:
        try:
            selected_month = int(selected_month)
        except (ValueError, TypeError):
            return Response({'error': 'Неверный формат месяца'}, status=status.HTTP_400_BAD_REQUEST)

        if selected_month < 1 or selected_month > 12:
            return Response({'error': 'Месяц должен быть от 1 до 12'}, status=status.HTTP_400_BAD_REQUEST)
    
    try:
        year_start = date(year, 1, 1)
        year_end = date(year, 12, 31)
        if selected_month:
            period_start = date(year, selected_month, 1)
            period_end = period_start + relativedelta(months=1) - timedelta(days=1)
            months_to_calculate = [selected_month]
        else:
            period_start = year_start
            period_end = year_end
            months_to_calculate = range(1, 13)

        current_tz = timezone.get_current_timezone()
        period_end_exclusive_dt = timezone.make_aware(
            datetime.combine(period_end + timedelta(days=1), time.min),
            current_tz,
        )
        
        # 1. ОПТИМИЗИРОВАННЫЙ расчет среднего набора веса по месяцам
        monthly_weight_gain = {}
        
        # Получаем все взвешивания за выбранный период одним запросом
        all_weights = WeightRecord.objects.filter(
            weight_date__gte=period_start,
            weight_date__lte=period_end
        ).select_related('tag').order_by('tag', 'weight_date')
        
        # Группируем по месяцам и тегам
        from collections import defaultdict
        weights_by_month_tag = defaultdict(list)
        
        for weight in all_weights:
            month = weight.weight_date.month
            tag_id = weight.tag.id
            weights_by_month_tag[(month, tag_id)].append(weight)
        
        # Рассчитываем прирост по месяцам
        for month in months_to_calculate:
            total_weight_gain = 0
            animals_with_gain = 0
            
            for (m, tag_id), weights in weights_by_month_tag.items():
                if m == month and len(weights) >= 2:
                    first_weight = weights[0].weight
                    last_weight = weights[-1].weight
                    weight_gain = float(last_weight - first_weight)
                    total_weight_gain += weight_gain
                    animals_with_gain += 1
            
            avg_gain = round(total_weight_gain / animals_with_gain, 2) if animals_with_gain > 0 else 0
            monthly_weight_gain[f'month_{month}'] = {
                'month': month,
                'avg_gain': avg_gain,
                'animals_count': animals_with_gain
            }
        
        # 2. ОПТИМИЗИРОВАННЫЙ подсчет вакцинаций
        treatment_stats = {}
        vet_treatments = Veterinary.objects.filter(
            date_of_care__date__gte=period_start,
            date_of_care__date__lte=period_end
        ).select_related('veterinary_care').values(
            'veterinary_care__care_name',
            'veterinary_care__medication'
        ).annotate(count=Count('id'))
        
        for treatment in vet_treatments:
            care_name = treatment['veterinary_care__care_name'] or 'Без названия'
            medication = treatment['veterinary_care__medication'] or 'Без препарата'
            key = f"{care_name} ({medication})"
            treatment_stats[key] = treatment['count']
        
        # 3. Подсчет животных по статусам на конец выбранного периода.
        # Животное попадает в статистику ровно один раз, по статусу на конец периода.
        status_stats = {}

        animals_for_status = []
        for model in [Ram, Ewe, Sheep, Maker]:
            animals = model.objects.filter(
                Q(birth_date__lte=period_end)
                | Q(birth_date__isnull=True, tag__issue_date__lte=period_end)
            ).select_related('animal_status', 'tag')
            animals_for_status.extend(animals)

        animals_by_tag = {}
        for animal in animals_for_status:
            if getattr(animal, 'tag_id', None) and animal.tag_id not in animals_by_tag:
                animals_by_tag[animal.tag_id] = animal
        animals_for_status = list(animals_by_tag.values())

        tag_ids_for_status = [
            animal.tag_id for animal in animals_for_status
            if getattr(animal, 'tag_id', None)
        ]
        histories_by_tag = defaultdict(list)
        status_histories = (
            StatusHistory.objects.filter(tag_id__in=tag_ids_for_status)
            .select_related('old_status', 'new_status')
            .order_by('tag_id', 'change_date', 'id')
        )
        for history in status_histories:
            histories_by_tag[history.tag_id].append(history)

        archive_acts_by_tag = defaultdict(list)
        archive_acts = (
            ArchiveAct.objects.filter(
                tag_id__in=tag_ids_for_status,
                status_date__isnull=False,
            )
            .order_by("tag_id", "status_date", "id")
        )
        for archive_act in archive_acts:
            archive_acts_by_tag[archive_act.tag_id].append(archive_act)

        for animal in animals_for_status:
            status_type = None
            tag_histories = histories_by_tag.get(animal.tag_id, [])
            last_change_before_year_end = None
            first_change_after_year_end = None

            for history in tag_histories:
                if history.change_date < period_end_exclusive_dt:
                    last_change_before_year_end = history
                elif first_change_after_year_end is None:
                    first_change_after_year_end = history

            if last_change_before_year_end and last_change_before_year_end.new_status:
                status_type = last_change_before_year_end.new_status.status_type
            elif first_change_after_year_end and first_change_after_year_end.old_status:
                status_type = first_change_after_year_end.old_status.status_type
            elif animal.animal_status:
                status_type = animal.animal_status.status_type

            if animal.is_archived:
                latest_archive_act = None
                for archive_act in archive_acts_by_tag.get(animal.tag_id, []):
                    if archive_act.status_date <= period_end:
                        latest_archive_act = archive_act
                    else:
                        break
                if latest_archive_act:
                    status_type = latest_archive_act.status_name

            if status_type:
                status_stats[status_type] = status_stats.get(status_type, 0) + 1
        
        # 4. ОПТИМИЗИРОВАННЫЙ подсчет рождений
        # Используем агрегацию вместо count()
        boys_born = (
            Ram.objects.filter(birth_date__gte=period_start, birth_date__lte=period_end).count() +
            Maker.objects.filter(birth_date__gte=period_start, birth_date__lte=period_end).count()
        )
        
        girls_born = (
            Ewe.objects.filter(birth_date__gte=period_start, birth_date__lte=period_end).count() +
            Sheep.objects.filter(birth_date__gte=period_start, birth_date__lte=period_end).count()
        )

        dead_lambs_born = (
            Lambing.objects.filter(
                is_active=False,
                actual_lambing_date__gte=period_start,
                actual_lambing_date__lte=period_end,
            ).aggregate(total=Sum('dead_lambs_count'))['total'] or 0
        )

        # 5. Молодняк (в рамках выбранного года/месяца):
        # животные, рожденные с начала года и достигшие возраста более 7 месяцев к концу периода
        young_stock_cutoff = period_end - relativedelta(months=7)
        if young_stock_cutoff < year_start:
            young_stock_total = 0
        else:
            young_stock_end = min(young_stock_cutoff, period_end)
            young_stock_total = (
                Maker.objects.filter(birth_date__gte=year_start, birth_date__lte=young_stock_end).count() +
                Ram.objects.filter(birth_date__gte=year_start, birth_date__lte=young_stock_end).count() +
                Ewe.objects.filter(birth_date__gte=year_start, birth_date__lte=young_stock_end).count() +
                Sheep.objects.filter(birth_date__gte=year_start, birth_date__lte=young_stock_end).count()
            )
        
        return Response({
            'year': year,
            'month': selected_month,
            'dynamics_year': dynamics_year,
            'archive_by_acts': archive_by_acts,
            'tables': _build_dashboard_statistics_tables(year, selected_month, dynamics_year, archive_by_acts),
            'monthly_weight_gain': monthly_weight_gain,
            'veterinary_treatments': treatment_stats,
            'animals_by_status': status_stats,
            'births': {
                'boys': boys_born,
                'girls': girls_born,
                'total': boys_born + girls_born,
                'deadborn': dead_lambs_born,
                'young_stock_total': young_stock_total,
            }
        })
        
    except Exception as e:
        import traceback
        print(f"Ошибка в yearly_statistics: {str(e)}")
        print(traceback.format_exc())
        return Response({
            'error': f'Ошибка при получении статистики: {str(e)}'
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET'])
def get_all_tags(request):
    """
    Возвращает список всех бирок с информацией о животных
    """
    try:
        search = request.GET.get('search', '').strip()

        def build_case_variants_q(field_name, value):
            return _build_case_variants_filter(field_name, value)

        tags_data = []

        animals_models = [
            (Maker, 'Баран-Производитель'),
            (Ram, 'Баранчик'),
            (Ewe, 'Ярка'),
            (Sheep, 'Овцематка'),
        ]

        # Сначала добавляем активных животных
        for model, type_name in animals_models:
            animals = model.objects.filter(is_archived=False).select_related('tag')
            if search:
                animals = animals.filter(
                    build_case_variants_q('tag__tag_number', search)
                    | _build_icontains_multi_filter('rshn_tag', search)
                )

            for animal in animals:
                if not animal.tag:
                    continue
                tag_number = animal.tag.tag_number or ''
                if search and not _matches_tag_or_rshn_search(tag_number, animal.rshn_tag, search):
                    continue
                tags_data.append({
                    'tag_number': tag_number,
                    'rshn_tag': animal.rshn_tag or '',
                    'animal_type': type_name,
                    'is_active': True,
                    'display_name': f'{type_name} {tag_number}'
                })

        # Затем добавляем архивных животных
        for model, type_name in animals_models:
            animals = model.objects.filter(is_archived=True).select_related('tag')
            if search:
                animals = animals.filter(
                    build_case_variants_q('tag__tag_number', search)
                    | _build_icontains_multi_filter('rshn_tag', search)
                )

            for animal in animals:
                if not animal.tag:
                    continue
                tag_number = animal.tag.tag_number or ''
                if search and not _matches_tag_or_rshn_search(tag_number, animal.rshn_tag, search):
                    continue
                tags_data.append({
                    'tag_number': tag_number,
                    'rshn_tag': animal.rshn_tag or '',
                    'animal_type': type_name,
                    'is_active': False,
                    'display_name': f'{type_name} {tag_number} (архив)'
                })

        # Сортируем: сначала активные, потом по номеру бирки
        tags_data.sort(key=lambda x: (not x['is_active'], x['tag_number'].lower()))

        return Response(tags_data[:100])  # Ограничиваем до 100 результатов

    except Exception as e:
        return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)


@api_view(['GET'])
def get_all_statuses(request):
    """
    Возвращает список всех статусов с их цветами
    """
    try:
        statuses = Status.objects.exclude(status_type__iexact="Брак")
        exclude_archive = str(request.query_params.get("exclude_archive", "")).lower()
        if exclude_archive in {"1", "true", "yes"}:
            statuses = statuses.exclude(status_type__in=ARCHIVE_STATUS_NAMES)
        statuses_data = []
        
        for status_obj in statuses:
            statuses_data.append({
                'id': status_obj.id,
                'status_type': status_obj.status_type,
                'color': status_obj.color
            })
        
        return Response(statuses_data)
        
    except Exception as e:
        return Response({'error': str(e)}, status=status.HTTP_400_BAD_REQUEST)


# API для работы с бэкапами
@api_view(['POST'])
def create_backup(request):
    """
    Создает ручной бэкап базы данных
    """
    try:
        success, message = backup_manager.create_manual_backup()
        
        if success:
            return Response({
                'success': True,
                'message': message
            })
        else:
            return Response({
                'success': False,
                'error': message
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
            
    except Exception as e:
        return Response({
            'success': False,
            'error': str(e)
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET'])
def backup_info(request):
    """
    Возвращает информацию о последнем бэкапе
    """
    try:
        last_backup = backup_manager.get_last_backup_info()
        
        return Response({
            'last_backup': last_backup
        })
        
    except Exception as e:
        return Response({
            'error': str(e)
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['POST'])
def check_auto_backup(request):
    """
    Проверяет и создает автобэкап если нужно
    """
    try:
        if backup_manager.should_create_auto_backup():
            success, message = backup_manager.create_auto_backup()
            return Response({
                'created': success,
                'message': message
            })
        else:
            return Response({
                'created': False,
                'message': 'Автобэкап не требуется'
            })
            
    except Exception as e:
        return Response({
            'created': False,
            'error': str(e)
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET'])
@permission_classes([AllowAny])
def get_inactive_mothers(request):
    """
    Получить список неактивных матерей (овцематок и ярок без активных окотов)
    """
    try:
        search = request.GET.get('search', '').strip()
        include_busy = request.GET.get('include_busy', '').strip().lower() in ('1', 'true', 'yes')
        
        sheep_query = Sheep.objects.filter(is_archived=False)
        ewes_query = Ewe.objects.filter(is_archived=False)

        if not include_busy:
            # Для постановки в группу показываем только матерей без активных случек/групп.
            sheep_query = sheep_query.exclude(lambings__is_active=True).exclude(lambing_groups__is_active=True)
            ewes_query = ewes_query.exclude(lambings__is_active=True).exclude(lambing_groups__is_active=True)

        sheep_query = sheep_query.select_related('tag', 'animal_status', 'place').distinct()
        ewes_query = ewes_query.select_related('tag', 'animal_status', 'place').distinct()
        
        # Формируем единый список
        inactive_mothers = []
        
        for sheep in sheep_query:
            inactive_mothers.append({
                'id': sheep.id,
                'tag_number': sheep.tag.tag_number if sheep.tag else '',
                'rshn_tag': sheep.rshn_tag or '',
                'animal_type': 'Овцематка',
                'type_code': 'sheep',
                'age': sheep.get_age_months(),
                'status': sheep.animal_status.status_type if sheep.animal_status else 'Нет статуса',
                'place': sheep.place.sheepfold if sheep.place else 'Нет места'
            })
        
        for ewe in ewes_query:
            inactive_mothers.append({
                'id': ewe.id,
                'tag_number': ewe.tag.tag_number if ewe.tag else '',
                'rshn_tag': ewe.rshn_tag or '',
                'animal_type': 'Ярка',
                'type_code': 'ewe',
                'age': ewe.get_age_months(),
                'status': ewe.animal_status.status_type if ewe.animal_status else 'Нет статуса',
                'place': ewe.place.sheepfold if ewe.place else 'Нет места'
            })
        
        # Применяем поиск без учета регистра если указан
        if search:
            inactive_mothers = [
                mother for mother in inactive_mothers
                if _matches_tag_or_rshn_search(mother['tag_number'], mother.get('rshn_tag'), search)
            ]
        
        # Сортируем по номеру бирки
        inactive_mothers.sort(key=lambda x: x['tag_number'])
        
        return Response(inactive_mothers, status=status.HTTP_200_OK)
        
    except Exception as e:
        return Response(
            {"error": str(e)}, 
            status=status.HTTP_400_BAD_REQUEST
        )


@api_view(['GET'])
@permission_classes([AllowAny])
def get_all_fathers(request):
    """
    Получить список всех отцов (баранов-производителей и баранчиков)
    """
    try:
        search = request.GET.get('search', '').strip()
        include_busy = request.GET.get('include_busy', '').strip().lower() in ('1', 'true', 'yes')
        
        makers_query = Maker.objects.filter(is_archived=False)
        rams_query = Ram.objects.filter(is_archived=False)
        busy_groups = LambingGroup.objects.filter(is_active=True)
        editing_group_id = request.GET.get('group_id')
        if editing_group_id:
            busy_groups = busy_groups.exclude(pk=int(editing_group_id))

        if not include_busy:
            makers_query = makers_query.exclude(pk__in=busy_groups.exclude(maker_id=None).values('maker_id'))
            rams_query = rams_query.exclude(pk__in=busy_groups.exclude(ram_id=None).values('ram_id'))

        makers_query = (
            makers_query
            .select_related('tag', 'animal_status', 'place')
            .annotate(first_group_placement_date=Min(Coalesce('lambing_groups_as_father__father_placement_date', 'lambing_groups_as_father__placement_date')))
            .distinct()
        )
        rams_query = (
            rams_query
            .select_related('tag', 'animal_status', 'place')
            .annotate(first_group_placement_date=Min(Coalesce('lambing_groups_as_father__father_placement_date', 'lambing_groups_as_father__placement_date')))
            .distinct()
        )
        
        # Формируем единый список
        all_fathers = []
        today = timezone.localdate()
        old_father_threshold = today - relativedelta(years=2)
        historical_dates = dict(LambingGroupFatherHistory.objects.values('father_tag_id')
                                .annotate(first=Min('placement_date')).values_list('father_tag_id', 'first'))

        def first_placement_for(animal):
            dates = [value for value in (animal.first_group_placement_date, historical_dates.get(animal.tag_id)) if value]
            return min(dates) if dates else None

        def build_father_age_warning(first_placement_date):
            if first_placement_date and first_placement_date < old_father_threshold:
                return (
                    "Баран-производитель/баранчик старый - "
                    "С момента первой постановки барана-производителя/баранчика прошлое более двух лет"
                )
            return ""
        
        for maker in makers_query:
            first_placement_date = first_placement_for(maker)
            all_fathers.append({
                'id': maker.id,
                'tag_number': maker.tag.tag_number if maker.tag else '',
                'rshn_tag': maker.rshn_tag or '',
                'name': maker.name,  # Добавляем поле имени
                'animal_type': 'Баран-Производитель',
                'type_code': 'maker',
                'age': maker.get_age_months(),
                'status': maker.animal_status.status_type if maker.animal_status else 'Нет статуса',
                'place': maker.place.sheepfold if maker.place else 'Нет места',
                'first_group_placement_date': first_placement_date.isoformat() if first_placement_date else None,
                'old_father_warning': build_father_age_warning(first_placement_date),
            })
        
        for ram in rams_query:
            first_placement_date = first_placement_for(ram)
            all_fathers.append({
                'id': ram.id,
                'tag_number': ram.tag.tag_number if ram.tag else '',
                'rshn_tag': ram.rshn_tag or '',
                'animal_type': 'Баранчик',
                'type_code': 'ram',
                'age': ram.get_age_months(),
                'status': ram.animal_status.status_type if ram.animal_status else 'Нет статуса',
                'place': ram.place.sheepfold if ram.place else 'Нет места',
                'first_group_placement_date': first_placement_date.isoformat() if first_placement_date else None,
                'old_father_warning': build_father_age_warning(first_placement_date),
            })
        
        # Применяем поиск без учета регистра если указан
        if search:
            all_fathers = [
                father for father in all_fathers
                if _matches_tag_or_rshn_search(father['tag_number'], father.get('rshn_tag'), search)
            ]
        
        # Сортируем по номеру бирки
        all_fathers.sort(key=lambda x: x['tag_number'])
        
        return Response(all_fathers, status=status.HTTP_200_OK)
        
    except Exception as e:
        return Response(
            {"error": str(e)}, 
            status=status.HTTP_400_BAD_REQUEST
        )


@api_view(['POST'])
@permission_classes([AllowAny])
def bulk_create_lambings(request):
    """
    Массовое создание окотов
    """
    try:
        start_date = request.data.get('start_date')
        father_tag_number = request.data.get('father_tag_number')
        mother_tag_numbers = request.data.get('mother_tag_numbers', [])
        note = request.data.get('note', '')
        
        if not start_date:
            return Response(
                {"error": "Необходимо указать дату начала окота"}, 
                status=status.HTTP_400_BAD_REQUEST
            )
        
        if not father_tag_number:
            return Response(
                {"error": "Необходимо указать бирку отца"}, 
                status=status.HTTP_400_BAD_REQUEST
            )
        
        if not mother_tag_numbers:
            return Response(
                {"error": "Необходимо выбрать хотя бы одну мать"}, 
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Проверяем существование отца
        father = None
        try:
            maker = Maker.objects.get(tag__tag_number=father_tag_number)
            father = maker
            father_type = 'maker'
        except Maker.DoesNotExist:
            try:
                ram = Ram.objects.get(tag__tag_number=father_tag_number)
                father = ram
                father_type = 'ram'
            except Ram.DoesNotExist:
                return Response(
                    {"error": f"Отец с биркой {father_tag_number} не найден"}, 
                    status=status.HTTP_400_BAD_REQUEST
                )
        
        created_lambings = []
        errors = []
        
        # Создаем окоты для каждой матери
        for mother_tag_number in mother_tag_numbers:
            try:
                # Ищем мать среди овцематок и ярок
                mother = None
                mother_type = None
                
                try:
                    sheep = Sheep.objects.get(tag__tag_number=mother_tag_number)
                    mother = sheep
                    mother_type = 'sheep'
                except Sheep.DoesNotExist:
                    try:
                        ewe = Ewe.objects.get(tag__tag_number=mother_tag_number)
                        mother = ewe
                        mother_type = 'ewe'
                    except Ewe.DoesNotExist:
                        errors.append(f"Мать с биркой {mother_tag_number} не найдена")
                        continue
                
                # Проверяем, что у матери нет активного окота
                if mother_type == 'sheep':
                    existing_active = Lambing.objects.filter(sheep=mother, is_active=True)
                else:
                    existing_active = Lambing.objects.filter(ewe=mother, is_active=True)
                
                if existing_active.exists():
                    errors.append(f"У животного {mother_tag_number} уже есть активный окот")
                    continue
                
                # Создаем окот
                lambing_data = {
                    'start_date': start_date,
                    'note': note
                }
                
                if mother_type == 'sheep':
                    lambing_data['sheep'] = mother
                else:
                    lambing_data['ewe'] = mother
                
                if father_type == 'maker':
                    lambing_data['maker'] = father
                else:
                    lambing_data['ram'] = father
                
                lambing = Lambing.objects.create(**lambing_data)
                
                created_lambings.append({
                    'id': lambing.id,
                    'mother_tag': mother_tag_number,
                    'father_tag': father_tag_number,
                    'start_date': start_date,
                    'planned_lambing_date': lambing.planned_lambing_date.strftime('%Y-%m-%d')
                })
                
            except Exception as e:
                errors.append(f"Ошибка создания окота для {mother_tag_number}: {str(e)}")
        
        response_data = {
            'created_count': len(created_lambings),
            'created_lambings': created_lambings
        }
        
        if errors:
            response_data['errors'] = errors
        
        # Создаем лог создания окотов - отдельная запись для каждого окота
        if created_lambings:
            from .models_user_log import UserActionLog
            from django.contrib.auth.models import AnonymousUser
            import pytz
            
            if not isinstance(request.user, AnonymousUser):
                moscow_tz = pytz.timezone('Europe/Moscow')
                
                start_date_obj = datetime.strptime(start_date, '%Y-%m-%d').date()
                date_str = start_date_obj.strftime('%d.%m.%Y')
                
                # Создаем отдельную запись для каждого окота
                for lambing_info in created_lambings:
                    mother_tag = lambing_info['mother_tag']
                    
                    UserActionLog.objects.create(
                        user=request.user,
                        action_type="Создание окота",
                        object_type="Окот",
                        object_id=f"{mother_tag}, {father_tag_number}",
                        description=f"Создан окот: Мать {mother_tag} × Отец {father_tag_number}; Дата: {date_str}"
                    )
        
        return Response(response_data, status=status.HTTP_200_OK)
        
    except Exception as e:
        return Response(
            {"error": str(e)}, 
            status=status.HTTP_400_BAD_REQUEST
        )


def otbivka_list(request):
    """
    Страница со списком отбивки животных.
    """
    return render(request, 'otbivka_list.html')


def vet_list(request):
    """Страница списка ветобработок"""
    return render(request, 'vet_list.html')


def weight_list(request):
    return render(request, "weight_list.html", {"is_gain": request.GET.get("tab") == "gain"})


def _get_weight_list_queryset(params):
    queryset = WeightRecord.objects.select_related("tag").order_by("-weight_date", "-id")
    search = params.get("tag_search", "").strip()
    if search:
        queryset = queryset.filter(_build_tag_or_rshn_relation_filter("tag", search))

    dates = {}
    for key, lookup in (("weight_date_from", "gte"), ("weight_date_to", "lte")):
        raw_value = params.get(key, "").strip()
        if not raw_value:
            continue
        value = _parse_filter_date(raw_value)
        if value is None:
            raise DRFValidationError({key: "Укажите корректную дату взвешивания."})
        dates[key] = value
        queryset = queryset.filter(**{f"weight_date__{lookup}": value})
    if len(dates) == 2 and dates["weight_date_from"] > dates["weight_date_to"]:
        raise DRFValidationError({"weight_date_to": "Дата «по» не может быть раньше даты «с»."})

    weights = {}
    for key, lookup in (("weight_min", "gte"), ("weight_max", "lte")):
        raw_value = params.get(key, "").strip()
        if not raw_value:
            continue
        try:
            value = Decimal(raw_value.replace(",", "."))
        except InvalidOperation:
            raise DRFValidationError({key: "Укажите корректный вес."})
        if not value.is_finite() or value < 0 or value > Decimal("999.99"):
            raise DRFValidationError({key: "Укажите вес от 0 до 999,99 кг."})
        weights[key] = value
        queryset = queryset.filter(**{f"weight__{lookup}": value})
    if len(weights) == 2 and weights["weight_min"] > weights["weight_max"]:
        raise DRFValidationError({"weight_max": "Вес «до» не может быть меньше веса «от»."})
    return queryset


def _build_weight_list_rows(records, *, include_gain_type=False):
    records = list(records)
    tag_ids = {record.tag_id for record in records}
    animals_by_tag = {}
    for code, (model, label) in COMMON_ANIMAL_TYPE_MAP.items():
        for animal in model.objects.filter(tag_id__in=tag_ids).values("tag_id", "rshn_tag", "birth_date", "is_archived"):
            animals_by_tag[animal["tag_id"]] = (code, label, animal["rshn_tag"], animal["birth_date"], animal["is_archived"])

    rows = []
    today = timezone.localdate() if include_gain_type else None
    archive_dates = {}
    if include_gain_type:
        archived_tags = {tag_id for tag_id, animal in animals_by_tag.items()
                         if animal[0] in {"ram", "ewe"} and animal[4]}
        archive_dates = {tag_id: archived_date for tag_id, _status, archived_date in get_latest_archive_events(archived_tags)}
    for record in records:
        animal = animals_by_tag.get(record.tag_id)
        row = {
            "id": record.id,
            "tag_number": record.tag.tag_number,
            "animal_type": animal[1] if animal else "Не определено",
            "rshn_tag": (animal[2] or "") if animal else "",
            "animal_url": reverse(
                f"animals:{animal[0]}-detail", kwargs={"tag_number": record.tag.tag_number}
            ) if animal else None,
            "weight_date": record.weight_date.isoformat(),
            "weight": str(record.weight),
        }
        if include_gain_type:
            label = row["animal_type"]
            if animal and animal[0] == "maker":
                label = "Баран-производитель"
            if animal and animal[0] in {"ram", "ewe"}:
                reference_date = archive_dates.get(record.tag_id) if animal[4] else today
                delta = get_age_delta(animal[3], reference_date=reference_date) if reference_date else None
                months = delta.years * 12 + delta.months if delta is not None else None
                if months is not None:
                    label = f"{months} мес., {label.lower()}"
            row["type_display"] = label
        rows.append(row)
    return rows


def _weight_page_response(request, records, row_builder):
    try:
        page_number = int(request.query_params.get("page", 1))
        page_size = int(request.query_params.get("page_size", 10))
    except (ValueError, TypeError):
        raise DRFValidationError({"error": "Некорректные параметры страницы."})
    if page_number < 1 or not 1 <= page_size <= 100:
        raise DRFValidationError({"error": "Номер страницы должен быть положительным, размер страницы — от 1 до 100."})
    paginator = Paginator(records, page_size)
    page = paginator.get_page(page_number)
    return Response({
        "results": row_builder(page.object_list),
        "count": paginator.count,
        "total_pages": paginator.num_pages,
        "current_page": page.number,
        "has_next": page.has_next(),
        "has_previous": page.has_previous(),
    })


@api_view(["GET"])
@permission_classes([AllowAny])
def weight_list_api(request):
    return _weight_page_response(request, _get_weight_list_queryset(request.query_params), _build_weight_list_rows)


@api_view(["GET"])
@permission_classes([AllowAny])
def weight_list_export_excel(request):
    records = _build_weight_list_rows(_get_weight_list_queryset(request.query_params))
    return _build_excel_response(
        filename_prefix="weight_list",
        sheet_title="Взвешивания",
        headers=["Бирка", "Тип", "Бирка РСХН", "Дата взвешивания", "Вес, кг"],
        rows=[[
            record["tag_number"], record["animal_type"], record["rshn_tag"] or "-",
            date.fromisoformat(record["weight_date"]), Decimal(record["weight"]),
        ] for record in records],
        summary_lines=[f"Итого записей: {len(records)}"],
        text_columns={1, 2, 3},
    )


def _get_daily_gain_records(params):
    dates = {}
    for prefix in ("last_weight_date", "previous_weight_date"):
        for bound in ("from", "to"):
            key = f"{prefix}_{bound}"
            raw = params.get(key, "").strip()
            if raw:
                value = _parse_filter_date(raw)
                if value is None:
                    raise DRFValidationError({key: "Укажите корректную дату взвешивания."})
                dates[key] = value
        if dates.get(f"{prefix}_from") and dates.get(f"{prefix}_to") and dates[f"{prefix}_from"] > dates[f"{prefix}_to"]:
            raise DRFValidationError({f"{prefix}_to": "Дата «по» не может быть раньше даты «с»."})
    limits = {}
    for key in ("daily_gain_min", "daily_gain_max"):
        raw = params.get(key, "").strip()
        if raw:
            try:
                value = Decimal(raw.replace(",", "."))
            except InvalidOperation:
                raise DRFValidationError({key: "Укажите корректный среднесуточный привес."})
            if not value.is_finite() or value < Decimal("-999990") or value > Decimal("999990"):
                raise DRFValidationError({key: "Среднесуточный привес должен быть от -999990 до 999990 г."})
            limits[key] = value
    if len(limits) == 2 and limits["daily_gain_min"] > limits["daily_gain_max"]:
        raise DRFValidationError({"daily_gain_max": "Привес «до» не может быть меньше привеса «от»."})

    latest = WeightRecord.objects.filter(tag_id=OuterRef("tag_id")).order_by("-weight_date", "-pk")
    previous = WeightRecord.objects.filter(
        tag_id=OuterRef("tag_id"), weight_date__lt=OuterRef("weight_date")
    ).order_by("-weight_date", "-pk")
    # Select the actual last pair first; filters must not replace it with older weights.
    queryset = WeightRecord.objects.select_related("tag").filter(pk=Subquery(latest.values("pk")[:1])).annotate(
        previous_weight_date=Subquery(previous.values("weight_date")[:1]),
        previous_weight=Subquery(previous.values("weight")[:1]),
    ).filter(previous_weight_date__isnull=False).order_by("-weight_date", "-pk")
    search = params.get("tag_search", "").strip()
    if search:
        queryset = queryset.filter(_build_tag_or_rshn_relation_filter("tag", search))
    for prefix, field in (("last_weight_date", "weight_date"), ("previous_weight_date", "previous_weight_date")):
        for bound, lookup in (("from", "gte"), ("to", "lte")):
            if (value := dates.get(f"{prefix}_{bound}")) is not None:
                queryset = queryset.filter(**{f"{field}__{lookup}": value})

    records = []
    for record in queryset:
        record.days_between = (record.weight_date - record.previous_weight_date).days
        record.gain = record.weight - record.previous_weight
        record.daily_gain = (record.gain * 1000 / record.days_between).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if "daily_gain_min" in limits and record.daily_gain < limits["daily_gain_min"]:
            continue
        if "daily_gain_max" in limits and record.daily_gain > limits["daily_gain_max"]:
            continue
        records.append(record)
    return records


def _build_daily_gain_rows(records):
    records = list(records)
    rows = _build_weight_list_rows(records, include_gain_type=True)
    for record, row in zip(records, rows):
        row.update(previous_weight_date=record.previous_weight_date.isoformat(),
                   previous_weight=str(record.previous_weight), last_weight_date=row.pop("weight_date"),
                   last_weight=row.pop("weight"), daily_gain=str(record.daily_gain),
                   days_between=record.days_between, gain=str(record.gain))
    return rows


@api_view(["GET"])
@permission_classes([AllowAny])
def daily_gain_api(request):
    return _weight_page_response(request, _get_daily_gain_records(request.query_params), _build_daily_gain_rows)


@api_view(["GET"])
@permission_classes([AllowAny])
def daily_gain_export_excel(request):
    records = _build_daily_gain_rows(_get_daily_gain_records(request.query_params))
    return _build_excel_response(
        filename_prefix="daily_gain", sheet_title="Среднесуточный привес",
        headers=["Бирка", "Тип", "Дата предпоследнего взвешивания", "Предпоследний вес, кг",
                 "Дата последнего взвешивания", "Последний вес, кг", "Среднесуточный привес, г",
                 "Дней между взвешиваниями", "Привес, кг"],
        rows=[[row["tag_number"], row["type_display"], date.fromisoformat(row["previous_weight_date"]), Decimal(row["previous_weight"]),
               date.fromisoformat(row["last_weight_date"]), Decimal(row["last_weight"]), Decimal(row["daily_gain"]),
               row["days_between"], Decimal(row["gain"])] for row in records],
        summary_lines=[f"Итого животных: {len(records)}"], text_columns={1, 2},
    )


def _parse_filter_date(raw_value):
    value = (raw_value or '').strip()
    if not value:
        return None
    try:
        return datetime.strptime(value, '%Y-%m-%d').date()
    except ValueError:
        return None


def _coerce_excel_date(value):
    if not value or value == "-":
        return None

    if isinstance(value, datetime):
        return value.date()

    if isinstance(value, date):
        return value

    if isinstance(value, str):
        value = value.strip()
        if not value or value == "-":
            return None
        for pattern in (
            "%Y-%m-%d",
            "%d.%m.%Y",
            "%Y-%m-%dT%H:%M:%S",
            "%Y-%m-%d %H:%M:%S",
        ):
            try:
                return datetime.strptime(value[:19], pattern).date()
            except ValueError:
                continue

    return None


def _format_date_for_excel(value):
    if not value:
        return '-'

    parsed_date = _coerce_excel_date(value)
    if parsed_date:
        return parsed_date

    return str(value)


def _format_export_value_for_csv(value):
    parsed_date = _coerce_excel_date(value)
    if parsed_date:
        return parsed_date.strftime("%d.%m.%Y")
    return value


def _write_excel_cell(worksheet, row_index, column_index, value):
    parsed_date = _coerce_excel_date(value)
    if parsed_date:
        value = parsed_date
    cell = worksheet.cell(row=row_index, column=column_index, value=value)
    if parsed_date:
        cell.number_format = EXCEL_DATE_FORMAT
    return cell


def _build_case_variants_q(field_name, value):
    return _build_case_variants_filter(field_name, value)


def _format_mother_age_group_from_category(category):
    if category == Lambing.MOTHER_CATEGORY_EWE:
        return 'Ярка'
    if category == Lambing.MOTHER_CATEGORY_SHEEP:
        return 'Овцематка'
    return None


def _format_mother_age_group_from_text(value):
    value = (value or '').strip()
    lowered = value.lower()
    if 'яр' in lowered:
        return 'Ярка'
    if 'овц' in lowered or 'матк' in lowered:
        return 'Овцематка'
    return value or '-'


def _format_lambing_mother_age_group(lambing):
    category_label = _format_mother_age_group_from_category(lambing.mother_category_at_start)
    if category_label:
        return category_label
    return _format_mother_age_group_from_text(lambing.get_mother_type())


def _format_group_mother_age_group(mother):
    animal_type = mother.get_animal_type() if hasattr(mother, 'get_animal_type') else ''
    if animal_type == 'Ewe':
        return 'Ярка'
    if animal_type == 'Sheep':
        return 'Овцематка'
    return '-'


@api_view(['GET'])
@permission_classes([AllowAny])
def lambings_export_excel(request):
    queryset = Lambing.objects.select_related(
        'sheep__tag', 'ewe__tag', 'maker__tag', 'ram__tag', 'source_group', 'tracked_veterinary_care'
    ).order_by('-start_date')

    is_active = request.GET.get('is_active', None)
    start_date_from = _parse_filter_date(request.GET.get('start_date_from', None))
    start_date_to = _parse_filter_date(request.GET.get('start_date_to', None))
    planned_date_from = _parse_filter_date(request.GET.get('planned_date_from', None))
    planned_date_to = _parse_filter_date(request.GET.get('planned_date_to', None))
    mother_tag = request.GET.get('mother_tag', '').strip()
    father_tag = request.GET.get('father_tag', '').strip()

    if is_active is not None:
        if str(is_active).lower() == 'true':
            queryset = queryset.filter(is_active=True)
        elif str(is_active).lower() == 'false':
            queryset = queryset.filter(is_active=False)

    if start_date_from:
        queryset = queryset.filter(start_date__gte=start_date_from)
    if start_date_to:
        queryset = queryset.filter(start_date__lte=start_date_to)
    if planned_date_from:
        queryset = queryset.filter(planned_lambing_date__gte=planned_date_from)
    if planned_date_to:
        queryset = queryset.filter(planned_lambing_date__lte=planned_date_to)

    if mother_tag:
        mother_filter = (
            _build_case_variants_q('sheep__tag__tag_number', mother_tag)
            | _build_case_variants_q('ewe__tag__tag_number', mother_tag)
            | _build_icontains_multi_filter('sheep__rshn_tag', mother_tag)
            | _build_icontains_multi_filter('ewe__rshn_tag', mother_tag)
            | _build_case_variants_q('mother_tag_text', mother_tag)
        )
        queryset = queryset.filter(mother_filter)

    if father_tag:
        father_filter = (
            _build_case_variants_q('maker__tag__tag_number', father_tag)
            | _build_case_variants_q('ram__tag__tag_number', father_tag)
            | _build_icontains_multi_filter('maker__rshn_tag', father_tag)
            | _build_icontains_multi_filter('ram__rshn_tag', father_tag)
        )
        queryset = queryset.filter(father_filter)

    lambings = list(queryset)
    tracking = build_lambing_tracking_data(lambings)
    row_fills = {}
    rows = []
    for idx, lambing in enumerate(lambings, start=1):
        treatment = tracking[id(lambing)]
        if treatment['done'] is False:
            row_fills[idx - 1] = 'FFF1F1'
        mother_value = lambing.get_mother_tag() or '-'

        father_value = '-'
        father = lambing.get_father()
        if father and father.tag:
            if hasattr(father, 'name') and getattr(father, 'name', None):
                father_value = f"{father.name}({father.tag.tag_number})"
            else:
                father_value = father.tag.tag_number

        rows.append(
            [
                idx,
                mother_value,
                _format_lambing_mother_age_group(lambing),
                father_value,
                _format_date_for_excel(lambing.father_placement_date),
                _format_date_for_excel(lambing.start_date),
                _format_date_for_excel(lambing.planned_lambing_date),
                treatment['display'],
                lambing.note or '-',
            ]
        )

    return _build_excel_response(
        filename_prefix='lambings',
        sheet_title='Окоты',
        headers=[
            '№',
            'Бирка матери',
            'Половозрастная группа',
            'Бирка отца',
            'Дата постановки барана',
            'Дата снятия барана',
            'Планируемые роды',
            'Отслеживаемая ветобработка',
            'Примечание',
        ],
        rows=rows,
        summary_lines=[f'Итого записей: {len(rows)}'],
        row_fills=row_fills,
    )


@api_view(['GET'])
@permission_classes([AllowAny])
def lambing_groups_export_excel(request):
    queryset = (
        LambingGroup.objects.all()
        .select_related('maker__tag', 'ram__tag', 'tracked_veterinary_care')
        .prefetch_related('sheep__tag', 'ewes__tag')
        .order_by('-is_active', '-placement_date', '-id')
    )

    is_active = request.GET.get('is_active', None)
    placement_date_from = _parse_filter_date(request.GET.get('placement_date_from', None))
    placement_date_to = _parse_filter_date(request.GET.get('placement_date_to', None))
    mother_tag = request.GET.get('mother_tag', '').strip()
    father_tag = request.GET.get('father_tag', '').strip()

    if is_active is not None:
        if str(is_active).lower() == 'true':
            queryset = queryset.filter(is_active=True)
        elif str(is_active).lower() == 'false':
            queryset = queryset.filter(is_active=False)

    queryset = _filter_groups_by_placement_date(queryset, placement_date_from, placement_date_to)

    if mother_tag:
        queryset = queryset.filter(
            _build_case_variants_q('sheep__tag__tag_number', mother_tag)
            | _build_case_variants_q('ewes__tag__tag_number', mother_tag)
            | _build_icontains_multi_filter('sheep__rshn_tag', mother_tag)
            | _build_icontains_multi_filter('ewes__rshn_tag', mother_tag)
        )

    if father_tag:
        queryset = queryset.filter(
            _build_case_variants_q('maker__tag__tag_number', father_tag)
            | _build_case_variants_q('ram__tag__tag_number', father_tag)
            | _build_icontains_multi_filter('maker__rshn_tag', father_tag)
            | _build_icontains_multi_filter('ram__rshn_tag', father_tag)
        )

    rows = []
    groups = list(queryset.distinct())
    tracking = build_lambing_tracking_data(groups)
    row_fills = {}
    for idx, group in enumerate(groups, start=1):
        treatment = tracking[id(group)]
        father_value = 'Без производителя (черновик)' if group.is_draft else '-'
        father = group.get_father()
        if father and father.tag:
            if hasattr(father, 'get_display_name'):
                father_value = father.get_display_name()
            else:
                father_value = father.tag.tag_number

        mothers = group.get_mothers()
        if not mothers:
            rows.append(
                [
                    idx,
                    '-',
                    '-',
                    father_value,
                    _format_date_for_excel(group.get_father_placement_date()),
                    '-',
                    group.note or '-',
                ]
            )
            continue

        for mother in mothers:
            done = treatment['mother_results'].get(mother.tag_id, False)
            if treatment['care_id'] and treatment['started'] and not done:
                row_fills[len(rows)] = 'FFF1F1'
            rows.append(
                [
                    idx,
                    mother.tag.tag_number if mother.tag else '-',
                    _format_group_mother_age_group(mother),
                    father_value,
                    _format_date_for_excel(group.get_father_placement_date()),
                    format_lambing_tracking_result(treatment['name'], done) if treatment['started'] else '-',
                    group.note or '-',
                ]
            )

    return _build_excel_response(
        filename_prefix='lambing_groups',
        sheet_title='Группы',
        headers=[
            '№ Группы',
            'Бирка матери',
            'Половозрастная группа',
            'Отец',
            'Дата постановки барана',
            'Отслеживаемая ветобработка',
            'Примечание',
        ],
        rows=rows,
        summary_lines=[f'Итого групп: {len(groups)}'],
        row_fills=row_fills,
    )


@api_view(['GET'])
@permission_classes([AllowAny])
def vet_list_export_excel(request):
    tag_search = request.GET.get('tag_search', '').strip()
    care_name = request.GET.get('care_name', '')
    medication = request.GET.get('medication', '')
    care_date_from = _parse_filter_date(request.GET.get('care_date_from', ''))
    care_date_to = _parse_filter_date(request.GET.get('care_date_to', ''))
    expiry_date_from = _parse_filter_date(request.GET.get('expiry_date_from', ''))
    expiry_date_to = _parse_filter_date(request.GET.get('expiry_date_to', ''))
    is_hidden = request.GET.get('is_hidden', '')
    sort_by = request.GET.get('sort_by', 'date_of_care').strip()
    sort_order = request.GET.get('sort_order', 'desc').strip().lower()

    sort_fields_map = {
        'id': 'id',
        'date_of_care': 'date_of_care',
    }
    sort_field = sort_fields_map.get(sort_by, 'date_of_care')
    sort_prefix = '' if sort_order == 'asc' else '-'
    order_fields = [f'{sort_prefix}{sort_field}']
    if sort_field != 'id':
        order_fields.append(f'{sort_prefix}id')

    queryset = Veterinary.objects.select_related('tag', 'veterinary_care').all().order_by(*order_fields)

    if tag_search:
        queryset = queryset.filter(_build_tag_or_rshn_relation_filter('tag', tag_search))
    if care_name:
        queryset = queryset.filter(veterinary_care__care_name=care_name)
    if medication:
        queryset = queryset.filter(veterinary_care__medication=medication)
    if care_date_from:
        queryset = queryset.filter(date_of_care__date__gte=care_date_from)
    if care_date_to:
        queryset = queryset.filter(date_of_care__date__lte=care_date_to)
    if is_hidden == 'true':
        queryset = queryset.filter(is_hidden=True)
    elif is_hidden == 'false':
        queryset = queryset.filter(is_hidden=False)

    vet_records = list(queryset)
    if expiry_date_from or expiry_date_to:
        filtered_records = []
        for vet in vet_records:
            expiry_date = vet.get_expiry_date()
            if expiry_date is None:
                continue
            if expiry_date_from and expiry_date < expiry_date_from:
                continue
            if expiry_date_to and expiry_date > expiry_date_to:
                continue
            filtered_records.append(vet)
        vet_records = filtered_records

    rows = []
    for idx, vet in enumerate(vet_records, start=1):
        display_name = vet.tag.tag_number if vet.tag else '-'
        if vet.tag and vet.tag.animal_type == 'Maker':
            maker = Maker.objects.filter(tag=vet.tag).first()
            if maker:
                display_name = maker.get_display_name()

        care_date_value = vet.get_care_date()
        expiry_date = vet.get_expiry_date()
        duration_text = 'Бессрочно' if vet.duration_days == 0 else f'{vet.duration_days} дней'

        rows.append(
            [
                idx,
                display_name,
                vet.veterinary_care.care_name if vet.veterinary_care else 'Не указано',
                (
                    vet.veterinary_care.medication
                    if vet.veterinary_care and vet.veterinary_care.medication
                    else 'Не указан'
                ),
                duration_text,
                _format_date_for_excel(care_date_value),
                _format_date_for_excel(expiry_date) if expiry_date else 'Бессрочно',
                vet.comments or 'Нет комментария',
                'Да' if vet.is_hidden else 'Нет',
            ]
        )

    return _build_excel_response(
        filename_prefix='vet_list',
        sheet_title='Ветобработки',
        headers=[
            '№',
            'Бирка',
            'Тип обработки',
            'Препарат',
            'Срок действия',
            'Дата обработки',
            'Дата окончания',
            'Примечание',
            'Завершена',
        ],
        rows=rows,
        summary_lines=[f'Итого записей: {len(rows)}'],
    )


@api_view(['GET'])
@permission_classes([AllowAny])
def archive_export_excel(request):
    archive_viewset = ArchiveViewSet()
    archive_viewset.request = request
    queryset = archive_viewset.get_queryset()
    if not isinstance(queryset, list):
        queryset = list(queryset)

    serialized = ArchiveAnimalSerializer(queryset, many=True).data
    is_lamb_archive = request.query_params.get("type") == "Lamb"
    animal_type_labels = {
        "Maker": "Баран-Производитель",
        "Ram": "Баранчик",
        "Ewe": "Ярка",
        "Sheep": "Овцематка",
    }

    headers = [
        "№",
        "Тип животного",
        "Бирка",
        "Статус",
    ]
    if is_lamb_archive:
        headers.append("Бирка матери")
    headers.extend([
        "Дата архивирования",
        "Возраст",
        "Овчарня",
        "Живой вес",
        "Вес туши",
    ])

    rows = []
    for idx, animal in enumerate(serialized, start=1):
        row = [
            idx,
            animal_type_labels.get(animal.get("animal_type"), animal.get("animal_type") or "-"),
            animal.get("display_name") or animal.get("tag_number") or "-",
            animal.get("status") or "-",
        ]
        if is_lamb_archive:
            row.append(animal.get("mother_tag") or "-")

        row.extend([
            _format_date_for_excel(animal.get("archived_date")),
            animal.get("age") or "-",
            animal.get("place") or "-",
            animal.get("last_live_weight") or "-",
            animal.get("carcass_weight") or "-",
        ])
        rows.append(row)

    headers, rows = _add_animal_breed_export_columns(headers, rows, queryset)
    return _build_excel_response(
        filename_prefix="archive",
        sheet_title="Архив",
        headers=headers,
        rows=rows,
        summary_lines=[f"Итого записей: {len(rows)}"],
    )


@api_view(["POST"])
@permission_classes([AllowAny])
def archive_act_preview(request):
    """Возвращает автозаполняемые поля акта для выбранных животных."""
    selected_animals = request.data.get("animals", [])
    status_name = (request.data.get("status_name") or "").strip()

    if not isinstance(selected_animals, list):
        return Response(
            {"error": "Некорректный список животных"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # CLINICAL BRIDGE: предупредить до заполнения обычного акта архивации.
    from begunici.app_types.clinical.models import Episode
    treatment = Episode.objects.filter(closed_on__isnull=True, tag__tag_number__in=[str(item.get("tag_number") or item.get("tagNumber") or "") for item in selected_animals if isinstance(item, dict)]).first()
    if treatment:
        return Response({"treatment_required": "Сначала завершите лечение и подтвердите расход.", "treatment_url": f"/animals/treatment/{treatment.pk}/?finish=1"}, status=409)

    results = []
    errors = []
    for item in selected_animals:
        if not isinstance(item, dict):
            errors.append("Некорректный элемент списка животных")
            continue

        animal_type = (item.get("animal_type") or "").strip()
        tag_number = (item.get("tag_number") or "").strip()

        if not animal_type or not tag_number:
            errors.append("Не передан тип животного или бирка")
            continue

        animal = find_archive_act_animal(animal_type, tag_number)
        if not animal:
            errors.append(f"Животное {tag_number} не найдено")
            continue

        results.append(build_archive_act_preview_item(animal, status_name))

    return Response(
        {
            "results": results,
            "errors": errors,
            "has_template": bool(get_archive_act_template_config(status_name)),
        }
    )


@api_view(["GET"])
@permission_classes([AllowAny])
def archive_acts_api(request):
    """Возвращает список актов выбытия с учетом общих актов."""
    viewset = ArchiveViewSet()
    viewset.request = request
    archive_rows = viewset._build_archive_act_rows(list(viewset.get_queryset()))

    paginator = PaginationSetting()
    page = paginator.paginate_queryset(archive_rows, request)
    serializer = ArchiveAnimalSerializer(page, many=True)
    return paginator.get_paginated_response(serializer.data)


@api_view(["GET"])
@permission_classes([AllowAny])
def archive_act_download(request, animal_type, tag_number):
    """Скачивает индивидуальный акт архивирования для животного."""
    animal = find_archive_act_animal(animal_type, tag_number)
    if not animal:
        return Response(
            {"error": "Животное не найдено"},
            status=status.HTTP_404_NOT_FOUND,
        )

    response = archive_act_response(animal, user=request.user)
    if response is None:
        return Response(
            {"error": "Для архивного статуса этого животного нет шаблона акта"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    return response


@api_view(["GET"])
@permission_classes([AllowAny])
def transfer_acts_api(request):
    """Возвращает список актов перевода, собранных из истории перемещений."""
    page_number = request.GET.get("page", 1)
    page_size = request.GET.get("page_size", 10)
    transfer_date = request.GET.get("transfer_date", "")
    month = request.GET.get("month", "")
    year = request.GET.get("year", "")

    try:
        page_size = max(1, min(int(page_size), 100))
    except (TypeError, ValueError):
        page_size = 10

    return Response(
        get_transfer_acts_page(
            page_number=page_number,
            page_size=page_size,
            transfer_date=transfer_date,
            month=month,
            year=year,
        )
    )


@api_view(["GET"])
@permission_classes([AllowAny])
def transfer_act_download(request, act_number):
    """Скачивает акт перевода по автоматически рассчитанному номеру."""
    response = transfer_act_response(act_number, user=request.user)
    if response is None:
        return Response(
            {"error": "Акт перевода не найден"},
            status=status.HTTP_404_NOT_FOUND,
        )
    return response


@api_view(["GET"])
@permission_classes([AllowAny])
def weight_acts_api(request):
    """Возвращает список актов взвешивания, собранных по парам дат весов."""
    page_number = request.GET.get("page", 1)
    page_size = request.GET.get("page_size", 10)
    weighing_date = request.GET.get("weighing_date", "")
    previous_weight_date = request.GET.get("previous_weight_date", "")
    month = request.GET.get("month", "")
    year = request.GET.get("year", "")

    try:
        page_size = max(1, min(int(page_size), 100))
    except (TypeError, ValueError):
        page_size = 10

    return Response(
        get_weight_acts_page(
            page_number=page_number,
            page_size=page_size,
            weighing_date=weighing_date,
            previous_weight_date=previous_weight_date,
            month=month,
            year=year,
        )
    )


@api_view(["GET"])
@permission_classes([AllowAny])
def weight_act_download(request, act_number):
    """Скачивает акт взвешивания по автоматически рассчитанному номеру."""
    response = weight_act_response(act_number, user=request.user)
    if response is None:
        return Response(
            {"error": "Акт взвешивания не найден"},
            status=status.HTTP_404_NOT_FOUND,
        )
    return response


@api_view(["GET"])
@permission_classes([AllowAny])
def progeny_acts_api(request):
    """Возвращает список актов оприходования приплода по месяцам."""
    page_number = request.GET.get("page", 1)
    page_size = request.GET.get("page_size", 10)

    try:
        page_size = max(1, min(int(page_size), 100))
    except (TypeError, ValueError):
        page_size = 10

    return Response(
        get_progeny_acts_page(
            page_number=page_number,
            page_size=page_size,
        )
    )


@api_view(["GET"])
@permission_classes([AllowAny])
def progeny_act_download(request, act_number):
    """Скачивает акт оприходования приплода СП-39."""
    response = progeny_act_response(act_number)
    if response is None:
        return Response(
            {"error": "Акт оприходования приплода не найден"},
            status=status.HTTP_404_NOT_FOUND,
        )
    return response


@api_view(["GET"])
@permission_classes([AllowAny])
def rejection_acts_api(request):
    page_size = request.GET.get("page_size", 10)
    try:
        page_size = max(1, min(int(page_size), 100))
    except (TypeError, ValueError):
        page_size = 10
    return Response(get_rejection_acts_page(
        page_number=request.GET.get("page", 1),
        page_size=page_size,
        act_date=request.GET.get("act_date"),
        month=request.GET.get("month"),
        year=request.GET.get("year"),
    ))


@api_view(["GET"])
@permission_classes([AllowAny])
def rejection_act_download(request, act_number):
    try:
        response = rejection_act_response(act_number)
    except FileNotFoundError:
        return Response({"error": "Шаблон акта 406-АПК не найден"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
    if response is None:
        return Response({"error": "Акт выбраковки не найден"}, status=status.HTTP_404_NOT_FOUND)
    return response


@api_view(["POST"])
@permission_classes([AllowAny])
def manual_transfer_act_download(request):
    """Скачивает акт перевода для только что выбранных животных без номера акта."""
    try:
        animals = request.data.get("animals") or []
        old_place_id = request.data.get("old_place_id")
        new_place_id = request.data.get("new_place_id")

        if not animals:
            return Response(
                {"error": "Не переданы животные для акта перевода"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not old_place_id or not new_place_id:
            return Response(
                {"error": "Не передано место отправления или назначения"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return manual_transfer_act_response(
            animals,
            old_place_id,
            new_place_id,
            user=request.user,
        )
    except ValueError as exc:
        return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    except FileNotFoundError as exc:
        return Response({"error": str(exc)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["GET"])
@permission_classes([AllowAny])
def monthly_breeding_act_download(request):
    """Скачивает акт осеменения и окотов по месяцам за выбранный год."""
    year_raw = request.GET.get("year") or timezone.localdate().year
    try:
        year = int(year_raw)
    except (TypeError, ValueError):
        return Response(
            {"error": "Некорректный год"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if year < 1900 or year > 2200:
        return Response(
            {"error": "Год должен быть в диапазоне 1900-2200"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        return monthly_breeding_act_response(year)
    except FileNotFoundError as exc:
        return Response({"error": str(exc)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
    except RuntimeError as exc:
        return Response({"error": str(exc)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["GET"])
@permission_classes([AllowAny])
def livestock_movement_act_download(request):
    """Скачивает отчет о движении скота и птицы на ферме СП-51 за выбранный месяц."""
    today = timezone.localdate()
    year_raw = request.GET.get("year") or today.year
    month_raw = request.GET.get("month") or today.month

    try:
        year = int(year_raw)
    except (TypeError, ValueError):
        return Response(
            {"error": "Некорректный год"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        month = int(month_raw)
    except (TypeError, ValueError):
        return Response(
            {"error": "Некорректный месяц"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if year < 1900 or year > 2200:
        return Response(
            {"error": "Год должен быть в диапазоне 1900-2200"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if month < 1 or month > 12:
        return Response(
            {"error": "Месяц должен быть в диапазоне 1-12"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        return livestock_movement_act_response(year, month)
    except FileNotFoundError as exc:
        return Response({"error": str(exc)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
    except RuntimeError as exc:
        return Response({"error": str(exc)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(["GET"])
@permission_classes([AllowAny])
def non_auto_act_templates_api(request):
    """Возвращает список ручных шаблонов актов из excel_templates/non_auto."""
    templates = []
    for path in list_non_auto_act_template_paths():
        purpose = (
            NON_AUTO_ACT_TEMPLATE_PURPOSES.get(path.stem)
            or NON_AUTO_ACT_TEMPLATE_PURPOSES.get(path.name)
            or "назначение не указано"
        )
        templates.append(
            {
                "filename": path.name,
                "title": path.stem,
                "purpose": purpose,
            }
        )

    return Response({"results": templates})


@api_view(["GET"])
@permission_classes([AllowAny])
def non_auto_act_template_download(request):
    """Скачивает выбранный ручной шаблон акта без автоматического заполнения."""
    from urllib.parse import quote

    filename = (request.GET.get("filename") or "").strip()
    if not filename:
        return Response(
            {"error": "Не передано название шаблона"},
            status=status.HTTP_400_BAD_REQUEST,
        )

    allowed_templates = {path.name: path for path in list_non_auto_act_template_paths()}
    template_path = allowed_templates.get(filename)
    if not template_path:
        return Response(
            {"error": "Шаблон не найден"},
            status=status.HTTP_404_NOT_FOUND,
        )

    content_type = NON_AUTO_ACT_TEMPLATE_EXTENSIONS.get(
        template_path.suffix.lower(),
        "application/octet-stream",
    )
    response = HttpResponse(template_path.read_bytes(), content_type=content_type)
    response["Content-Disposition"] = (
        f"attachment; filename*=UTF-8''{quote(template_path.name)}"
    )
    return response


def vet_list_api(request):
    """API для списка ветобработок с фильтрацией и пагинацией"""
    try:
        # Получаем параметры фильтрации
        tag_search = request.GET.get('tag_search', '').strip()
        care_name = request.GET.get('care_name', '')
        medication = request.GET.get('medication', '')
        care_date_from = request.GET.get('care_date_from', '')
        care_date_to = request.GET.get('care_date_to', '')
        expiry_date_from = request.GET.get('expiry_date_from', '')
        expiry_date_to = request.GET.get('expiry_date_to', '')
        is_hidden = request.GET.get('is_hidden', '')
        sort_by = request.GET.get('sort_by', 'date_of_care').strip()
        sort_order = request.GET.get('sort_order', 'desc').strip().lower()
        
        # Параметры пагинации
        page = int(request.GET.get('page', 1))
        page_size = int(request.GET.get('page_size', 10))
        
        # Базовый запрос
        sort_fields_map = {
            'id': 'id',
            'date_of_care': 'date_of_care',
        }
        sort_field = sort_fields_map.get(sort_by, 'date_of_care')
        sort_prefix = '' if sort_order == 'asc' else '-'
        order_fields = [f'{sort_prefix}{sort_field}']
        if sort_field != 'id':
            order_fields.append(f'{sort_prefix}id')

        queryset = Veterinary.objects.select_related(
            'tag', 'veterinary_care'
        ).all().order_by(*order_fields)
        
        # Применяем фильтры
        if tag_search:
            queryset = queryset.filter(_build_tag_or_rshn_relation_filter('tag', tag_search))
        
        if care_name:
            queryset = queryset.filter(veterinary_care__care_name=care_name)
        
        if medication:
            queryset = queryset.filter(veterinary_care__medication=medication)
        
        if care_date_from:
            try:
                from_date = datetime.strptime(care_date_from, '%Y-%m-%d').date()
                queryset = queryset.filter(date_of_care__date__gte=from_date)
            except ValueError:
                pass
        
        if care_date_to:
            try:
                to_date = datetime.strptime(care_date_to, '%Y-%m-%d').date()
                queryset = queryset.filter(date_of_care__date__lte=to_date)
            except ValueError:
                pass
        
        # Фильтр по скрытым/не скрытым
        if is_hidden == 'true':
            queryset = queryset.filter(is_hidden=True)
        elif is_hidden == 'false':
            queryset = queryset.filter(is_hidden=False)
        
        # Фильтр по дате окончания действия (упрощенный подход)
        if expiry_date_from or expiry_date_to:
            # Для фильтрации по дате окончания используем Python-код
            # Сначала получаем все записи, затем фильтруем
            all_records = list(queryset)
            filtered_records = []
            
            for vet in all_records:
                expiry_date = vet.get_expiry_date()
                if expiry_date is None:  # Бессрочные пропускаем при фильтрации по дате окончания
                    continue
                
                include = True
                
                if expiry_date_from:
                    try:
                        from_date = datetime.strptime(expiry_date_from, '%Y-%m-%d').date()
                        if expiry_date < from_date:
                            include = False
                    except ValueError:
                        pass
                
                if expiry_date_to and include:
                    try:
                        to_date = datetime.strptime(expiry_date_to, '%Y-%m-%d').date()
                        if expiry_date > to_date:
                            include = False
                    except ValueError:
                        pass
                
                if include:
                    filtered_records.append(vet)
            
            # Заменяем queryset на отфильтрованный список
            queryset = filtered_records
            total_count = len(filtered_records)
            
            # Применяем пагинацию к списку
            start = (page - 1) * page_size
            end = start + page_size
            vet_records = filtered_records[start:end]
        else:
            # Подсчет общего количества
            total_count = queryset.count()
            
            # Пагинация
            start = (page - 1) * page_size
            end = start + page_size
            vet_records = list(queryset[start:end])
        
        # Формируем данные для ответа
        results = []
        for vet in vet_records:
            # Определяем тип животного и создаем URL
            animal_type_map = {
                'Maker': 'maker',
                'Ram': 'ram', 
                'Ewe': 'ewe',
                'Sheep': 'sheep'
            }
            
            animal_type_code = animal_type_map.get(vet.tag.animal_type, 'maker')
            from django.urls import reverse
            animal_url = reverse(f'animals:{animal_type_code}-detail', kwargs={'tag_number': vet.tag.tag_number})
            
            # Получаем display_name для животного
            display_name = vet.tag.tag_number  # По умолчанию используем номер бирки
            
            # Для баранов-производителей получаем display_name
            if vet.tag.animal_type == 'Maker':
                try:
                    maker = Maker.objects.get(tag=vet.tag)
                    display_name = maker.get_display_name()
                except Maker.DoesNotExist:
                    pass
            
            # Получаем дату окончания
            expiry_date = vet.get_expiry_date()
            expiry_date_str = expiry_date.strftime('%Y-%m-%d') if expiry_date else None
            
            care_date = vet.get_care_date()
            care_date_str = care_date.strftime('%Y-%m-%d') if care_date else None
            
            results.append({
                'id': vet.id,
                'tag_number': vet.tag.tag_number,
                'display_name': display_name,
                'animal_url': animal_url,
                'care_name': vet.veterinary_care.care_name if vet.veterinary_care else 'Не указано',
                'medication': vet.veterinary_care.medication if vet.veterinary_care and vet.veterinary_care.medication else 'Не указан',
                'purpose': vet.veterinary_care.purpose if vet.veterinary_care and vet.veterinary_care.purpose else 'Не указана',
                'duration_days': vet.duration_days,
                'care_date': care_date_str,
                'expiry_date': expiry_date_str,
                'comments': vet.comments or 'Нет комментария',
                'is_hidden': vet.is_hidden
            })
        
        # Подсчет страниц
        total_pages = (total_count + page_size - 1) // page_size
        
        return JsonResponse({
            'results': results,
            'count': total_count,
            'total_pages': total_pages,
            'current_page': page,
            'has_next': page < total_pages,
            'has_previous': page > 1
        })
        
    except Exception as e:
        return JsonResponse({
            'error': f'Ошибка получения списка ветобработок: {str(e)}'
        }, status=500)


def vet_filter_options(request):
    """API для получения опций фильтров ветобработок"""
    try:
        # Получаем уникальные типы обработок
        care_names = VeterinaryCare.objects.values_list('care_name', flat=True).distinct().order_by('care_name')
        
        # Получаем уникальные препараты (исключаем пустые и None)
        medications = VeterinaryCare.objects.exclude(
            medication__isnull=True
        ).exclude(
            medication__exact=''
        ).values_list('medication', flat=True).distinct().order_by('medication')

        # Опции для выпадающих списков выбора ветобработки: отображаем только препарат и цель
        care_options = []
        for care in VeterinaryCare.objects.available().order_by('id'):
            medication_text = (care.medication or '').strip() or 'Не указан препарат'
            purpose_text = (care.purpose or '').strip() or 'Не указана цель'
            care_options.append(
                {
                    'id': care.id,
                    'label': f'{medication_text} — {purpose_text}',
                    'medication': care.medication,
                    'purpose': care.purpose,
                }
            )
        
        return JsonResponse({
            'care_names': list(care_names),
            'medications': list(medications),
            'care_options': care_options,
            'default_lambing_tracking_care_id': getattr(get_default_lambing_tracking_care(), 'pk', None),
        })
        
    except Exception as e:
        return JsonResponse({
            'error': f'Ошибка получения опций фильтров: {str(e)}'
        }, status=500)


def _calculate_age_days_at_date(birth_date, target_date):
    if not birth_date or not target_date:
        return None

    try:
        days = (target_date - birth_date).days
    except (ValueError, TypeError):
        return None

    if days < 0:
        return None
    return f"{days} сут."


def _format_otbivka_weight(animal):
    weight_record = _get_weight_record_near_date(animal.tag, animal.date_otbivka, delta_days=5)
    return _format_weight_kg_fixed(weight_record.weight) if weight_record else "-"


def _get_weight_value_near_date(tag, target_date, delta_days=5):
    weight_record = _get_weight_record_near_date(tag, target_date, delta_days=delta_days)
    return weight_record.weight if weight_record else None


def _calculate_age_days_number(birth_date, target_date):
    if not birth_date or not target_date:
        return None

    try:
        days = (target_date - birth_date).days
    except (ValueError, TypeError):
        return None

    return days if days >= 0 else None


@api_view(['GET'])
@permission_classes([AllowAny])
def otbivka_api(request):
    """
    API для получения списка отбивки животных.
    Показывает только животных с заполненной датой отбивки.
    """
    # Получаем параметры
    search_query = request.GET.get('search', '').strip()
    date_from = request.GET.get('date_from', '').strip()
    date_to = request.GET.get('date_to', '').strip()
    page = int(request.GET.get('page', 1))
    page_size = int(request.GET.get('page_size', 10))
    
    # Парсим даты
    date_from_obj = None
    date_to_obj = None
    
    if date_from:
        try:
            from datetime import datetime
            date_from_obj = datetime.strptime(date_from, '%Y-%m-%d').date()
        except ValueError:
            pass
    
    if date_to:
        try:
            from datetime import datetime
            date_to_obj = datetime.strptime(date_to, '%Y-%m-%d').date()
        except ValueError:
            pass
    
    # Собираем всех животных с датой отбивки из всех типов
    animals = []
    
    # Makers
    makers_qs = Maker.objects.filter(date_otbivka__isnull=False).select_related('tag', 'animal_status')
    if date_from_obj:
        makers_qs = makers_qs.filter(date_otbivka__gte=date_from_obj)
    if date_to_obj:
        makers_qs = makers_qs.filter(date_otbivka__lte=date_to_obj)
        
    for maker in makers_qs:
        # Формируем отображаемое имя для барана-производителя
        display_name = maker.tag.tag_number
        if maker.name:
            display_name = f"{maker.name}({maker.tag.tag_number})"
        
        animals.append({
            'date_otbivka': maker.date_otbivka,
            'tag_number': maker.tag.tag_number,
            'rshn_tag': maker.rshn_tag or '',
            'display_name': display_name,  # Добавляем поле для отображения
            'animal_type': 'maker',
            'birth_date': maker.birth_date,
            'age_at_otbivka': _calculate_age_days_at_date(maker.birth_date, maker.date_otbivka),
            'weaning_weight': _format_otbivka_weight(maker),
        })
    
    # Rams
    rams_qs = Ram.objects.filter(date_otbivka__isnull=False).select_related('tag', 'animal_status')
    if date_from_obj:
        rams_qs = rams_qs.filter(date_otbivka__gte=date_from_obj)
    if date_to_obj:
        rams_qs = rams_qs.filter(date_otbivka__lte=date_to_obj)
        
    for ram in rams_qs:
        animals.append({
            'date_otbivka': ram.date_otbivka,
            'tag_number': ram.tag.tag_number,
            'rshn_tag': ram.rshn_tag or '',
            'display_name': ram.tag.tag_number,  # Для баранчиков просто бирка
            'animal_type': 'ram',
            'birth_date': ram.birth_date,
            'age_at_otbivka': _calculate_age_days_at_date(ram.birth_date, ram.date_otbivka),
            'weaning_weight': _format_otbivka_weight(ram),
        })
    
    # Ewes
    ewes_qs = Ewe.objects.filter(date_otbivka__isnull=False).select_related('tag', 'animal_status')
    if date_from_obj:
        ewes_qs = ewes_qs.filter(date_otbivka__gte=date_from_obj)
    if date_to_obj:
        ewes_qs = ewes_qs.filter(date_otbivka__lte=date_to_obj)
        
    for ewe in ewes_qs:
        animals.append({
            'date_otbivka': ewe.date_otbivka,
            'tag_number': ewe.tag.tag_number,
            'rshn_tag': ewe.rshn_tag or '',
            'display_name': ewe.tag.tag_number,  # Для ярок просто бирка
            'animal_type': 'ewe',
            'birth_date': ewe.birth_date,
            'age_at_otbivka': _calculate_age_days_at_date(ewe.birth_date, ewe.date_otbivka),
            'weaning_weight': _format_otbivka_weight(ewe),
        })
    
    # Sheeps
    sheeps_qs = Sheep.objects.filter(date_otbivka__isnull=False).select_related('tag', 'animal_status')
    if date_from_obj:
        sheeps_qs = sheeps_qs.filter(date_otbivka__gte=date_from_obj)
    if date_to_obj:
        sheeps_qs = sheeps_qs.filter(date_otbivka__lte=date_to_obj)
        
    for sheep in sheeps_qs:
        animals.append({
            'date_otbivka': sheep.date_otbivka,
            'tag_number': sheep.tag.tag_number,
            'rshn_tag': sheep.rshn_tag or '',
            'display_name': sheep.tag.tag_number,  # Для овцематок просто бирка
            'animal_type': 'sheep',
            'birth_date': sheep.birth_date,
            'age_at_otbivka': _calculate_age_days_at_date(sheep.birth_date, sheep.date_otbivka),
            'weaning_weight': _format_otbivka_weight(sheep),
        })
    
    # Фильтрация по поиску (по номеру бирки)
    if search_query:
        animals = [
            animal for animal in animals
            if _matches_tag_or_rshn_search(animal['tag_number'], animal.get('rshn_tag'), search_query)
        ]
    
    # Сортировка по дате отбивки (сначала новые)
    animals.sort(key=lambda x: x['date_otbivka'], reverse=True)
    
    # Пагинация
    paginator = Paginator(animals, page_size)
    page_obj = paginator.get_page(page)
    
    # Форматируем данные для JSON
    results = []
    for animal in page_obj:
        results.append({
            'date_otbivka': animal['date_otbivka'].strftime('%d.%m.%Y'),
            'tag_number': animal['tag_number'],
            'rshn_tag': animal.get('rshn_tag', ''),
            'display_name': animal['display_name'],  # Добавляем display_name
            'animal_type': animal['animal_type'],
            'age_at_otbivka': animal['age_at_otbivka'],
            'weaning_weight': animal['weaning_weight'],
        })
    
    return JsonResponse({
        'results': results,
        'count': paginator.count,
        'next': page_obj.has_next(),
        'previous': page_obj.has_previous(),
        'current_page': page,
        'total_pages': paginator.num_pages
    })


@api_view(['GET'])
@permission_classes([AllowAny])
def otbivka_export_excel(request):
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Border, Font, Side
        from openpyxl.utils import get_column_letter
    except ImportError:
        return Response(
            {'error': 'Библиотека openpyxl не установлена. Экспорт XLSX недоступен.'},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    search_query = request.GET.get('search', '').strip()
    date_from_obj = _parse_filter_date(request.GET.get('date_from', '').strip())
    date_to_obj = _parse_filter_date(request.GET.get('date_to', '').strip())

    def apply_date_filters(queryset):
        if date_from_obj:
            queryset = queryset.filter(date_otbivka__gte=date_from_obj)
        if date_to_obj:
            queryset = queryset.filter(date_otbivka__lte=date_to_obj)
        return queryset

    def add_animals(model, export_status, sheet_key):
        queryset = apply_date_filters(
            model.objects.filter(date_otbivka__isnull=False).select_related('tag', 'animal_status')
        )
        rows = []
        for animal in queryset:
            tag_number = animal.tag.tag_number if animal.tag else ''
            if search_query and not _matches_tag_or_rshn_search(tag_number, animal.rshn_tag, search_query):
                continue

            rows.append(
                {
                    'sheet_key': sheet_key,
                    'status': export_status,
                    'tag_number': tag_number,
                    'breed': animal.get_breed_display(),
                    'birth_date': animal.birth_date,
                    'date_otbivka': animal.date_otbivka,
                    'age_days': _calculate_age_days_number(animal.birth_date, animal.date_otbivka),
                    'birth_weight': _get_weight_value_near_date(animal.tag, animal.birth_date, delta_days=5),
                    'weaning_weight': _get_weight_value_near_date(animal.tag, animal.date_otbivka, delta_days=5),
                    'father_tag': (animal.father or '').strip(),
                }
            )
        return rows

    animals = (
        add_animals(Ram, 'Баранчик', 'male') +
        add_animals(Maker, 'Баранчик', 'male') +
        add_animals(Ewe, 'Ярка', 'female') +
        add_animals(Sheep, 'Ярка', 'female')
    )
    animals.sort(key=lambda item: (item['date_otbivka'], item['tag_number']), reverse=True)

    workbook = Workbook()
    workbook.remove(workbook.active)

    headers = [
        'Статус',
        'Инв. номер на правом ухе',
        'Инв. номер на левом ухе',
        'Порода',
        'Поколение',
        'Дата рождения',
        'Дата отбивки',
        'Возр. при отбивке, дней',
        'Живая масса при рожд.',
        'Живая масса при отбивке',
        'Инв.№ на правом ухе предка - M',
    ]
    column_widths = [14, 24, 24, 16, 18, 14, 14, 20, 20, 23, 28]
    thin_side = Side(style='thin', color='000000')
    cell_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)
    header_font = Font(bold=True)
    center_alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)

    def normalize_number(value):
        if value is None:
            return None
        try:
            decimal_value = Decimal(value)
        except Exception:
            return None
        if decimal_value == decimal_value.to_integral_value():
            return int(decimal_value)
        return float(decimal_value)

    def sum_or_blank(values):
        clean_values = [value for value in values if value is not None]
        if not clean_values:
            return None
        return sum(clean_values)

    def write_sheet(sheet_title, sheet_key):
        worksheet = workbook.create_sheet(sheet_title)
        worksheet.append(headers)
        for column_index, width in enumerate(column_widths, start=1):
            worksheet.column_dimensions[get_column_letter(column_index)].width = width

        for cell in worksheet[1]:
            cell.font = header_font
            cell.alignment = center_alignment
            cell.border = cell_border

        sheet_animals = [animal for animal in animals if animal['sheet_key'] == sheet_key]
        for animal in sheet_animals:
            worksheet.append([
                animal['status'],
                animal['tag_number'],
                '',
                animal['breed'],
                '',
                animal['birth_date'],
                animal['date_otbivka'],
                animal['age_days'],
                normalize_number(animal['birth_weight']),
                normalize_number(animal['weaning_weight']),
                animal['father_tag'],
            ])

        last_data_row = worksheet.max_row
        worksheet.append([''] * len(headers))
        total_row = worksheet.max_row + 1
        worksheet.cell(row=total_row, column=7, value=len(sheet_animals))
        worksheet.cell(
            row=total_row,
            column=8,
            value=sum_or_blank(animal['age_days'] for animal in sheet_animals),
        )
        worksheet.cell(
            row=total_row,
            column=9,
            value=sum_or_blank(normalize_number(animal['birth_weight']) for animal in sheet_animals),
        )
        worksheet.cell(
            row=total_row,
            column=10,
            value=sum_or_blank(normalize_number(animal['weaning_weight']) for animal in sheet_animals),
        )
        worksheet.append([''] * len(headers))
        daily_gain_row = worksheet.max_row + 1
        worksheet.cell(row=daily_gain_row, column=7, value='с/сут')

        for row in worksheet.iter_rows(min_row=2, max_row=worksheet.max_row, max_col=len(headers)):
            for cell in row:
                cell.alignment = center_alignment
                cell.border = cell_border

        for row in range(2, last_data_row + 1):
            worksheet.cell(row=row, column=6).number_format = 'dd.mm.yyyy'
            worksheet.cell(row=row, column=7).number_format = 'dd.mm.yyyy'
            worksheet.cell(row=row, column=9).number_format = '0.0'
            worksheet.cell(row=row, column=10).number_format = '0.0'

        worksheet.freeze_panes = 'A2'

    write_sheet('баранчики', 'male')
    write_sheet('ярки', 'female')

    import io

    output = io.BytesIO()
    workbook.save(output)
    output.seek(0)

    response = HttpResponse(
        output.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = (
        f'attachment; filename="otbivka_{datetime.now().strftime("%Y-%m-%d")}.xlsx"'
    )
    return response

def calculate_age_at_date(birth_date, target_date):
    """
    Вычисляет возраст животного на определенную дату в формате 'X мес. (Y сут.)'.
    """
    if not birth_date or not target_date:
        return None
    return format_age(birth_date, target_date)


@api_view(['POST'])
@permission_classes([AllowAny])
def check_kinship(request):
    """
    API для проверки родства между двумя животными до 4-го колена.
    Принимает номера бирок отца и матери, возвращает информацию о совпадениях в родословной.
    """
    father_tag = request.data.get('father_tag', '').strip()
    mother_tag = request.data.get('mother_tag', '').strip()
    
    if not father_tag or not mother_tag:
        return Response({
            'error': 'Необходимо указать номера бирок отца и матери'
        }, status=status.HTTP_400_BAD_REQUEST)
    
    try:
        return Response(_evaluate_kinship_pair(father_tag, mother_tag, max_generations=4))

    except Exception as e:
        return Response({
            'error': f'Ошибка при проверке родства: {str(e)}'
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


def _get_kinship_animal_display(tag_number):
    animal = find_animal_by_tag(tag_number)
    if animal and hasattr(animal, 'get_display_name'):
        return animal.get_display_name()
    if animal and getattr(animal, 'tag', None):
        return animal.tag.tag_number
    return tag_number


def _get_kinship_animal_link(tag_number):
    animal = find_animal_by_tag(tag_number)
    display_name = _get_kinship_animal_display(tag_number)
    safe_display_name = escape(display_name)

    if not animal:
        return str(safe_display_name)

    animal_type = animal.get_animal_type().lower()
    safe_tag = escape(tag_number)
    url = f"/animals/{animal_type}/{safe_tag}/info/"
    return (
        f'<a href="{url}" class="text-decoration-none" '
        f'style="color: #007bff; text-decoration: underline; font-weight: bold;">'
        f'{safe_display_name}</a>'
    )


def _build_kinship_pair_messages(father_tag, mother_tag):
    father_display = _get_kinship_animal_display(father_tag)
    mother_display = _get_kinship_animal_display(mother_tag)

    return {
        'father_display': father_display,
        'mother_display': mother_display,
        'pair_message': f'Конфликтующая пара: {father_display} и {mother_display}',
        'pair_message_with_links': (
            f'Конфликтующая пара: '
            f'{_get_kinship_animal_link(father_tag)} и {_get_kinship_animal_link(mother_tag)}'
        ),
    }


def _evaluate_kinship_pair(father_tag, mother_tag, max_generations=4):
    pair_messages = _build_kinship_pair_messages(father_tag, mother_tag)

    # Проверяем прямое родство (отец-ребенок или мать-ребенок)
    direct_kinship = check_direct_kinship(father_tag, mother_tag)
    if direct_kinship:
        return {
            'has_kinship': True,
            'message': (
                f'{pair_messages["pair_message"]}. '
                f'Обнаружено прямое родство: {direct_kinship["message"]}'
            ),
            'message_with_links': (
                f'{pair_messages["pair_message_with_links"]}. '
                f'Обнаружено прямое родство: {direct_kinship["message_with_links"]}'
            ),
            'common_ancestors': [direct_kinship["message"]],
            'warning': True,
            **pair_messages,
        }

    # Строим родословные деревья для обоих животных
    father_ancestors = build_genealogy_tree(father_tag, max_generations=max_generations)
    mother_ancestors = build_genealogy_tree(mother_tag, max_generations=max_generations)

    # Ищем общих предков
    common_ancestors = find_common_ancestors(father_ancestors, mother_ancestors)

    if common_ancestors:
        # Создаем ссылки для общих предков
        ancestor_links = []
        ancestor_display_names = []
        for ancestor_tag in common_ancestors:
            animal = find_animal_by_tag(ancestor_tag)
            if animal:
                animal_type = animal.get_animal_type().lower()
                url = f"/animals/{animal_type}/{ancestor_tag}/info/"

                # Получаем display_name для предка
                display_name = animal.get_display_name() if hasattr(animal, 'get_display_name') else ancestor_tag

                ancestor_links.append(
                    f'<a href="{url}" class="text-decoration-none" style="color: #007bff; text-decoration: underline; font-weight: bold;">{display_name}</a>'
                )
                ancestor_display_names.append(display_name)
            else:
                ancestor_links.append(ancestor_tag)
                ancestor_display_names.append(ancestor_tag)

        return {
            'has_kinship': True,
            'message': (
                f'{pair_messages["pair_message"]}. '
                f'Обнаружены общие предки до {max_generations}-го колена: '
                f'{", ".join(ancestor_display_names)}'
            ),
            'message_with_links': (
                f'{pair_messages["pair_message_with_links"]}. '
                f'Обнаружены общие предки до {max_generations}-го колена: '
                f'{", ".join(ancestor_links)}'
            ),
            'common_ancestors': common_ancestors,
            'warning': True,
            **pair_messages,
        }

    return {
        'has_kinship': False,
        'message': f'Общих предков до {max_generations}-го колена не обнаружено',
        'message_with_links': f'Общих предков до {max_generations}-го колена не обнаружено',
        'common_ancestors': [],
        'warning': False,
        **pair_messages,
    }


@api_view(['POST'])
@permission_classes([AllowAny])
def kinship_pairs_export_excel(request):
    father_tag = (request.data.get('father_tag') or '').strip()
    mother_tags_raw = request.data.get('mother_tags', [])

    if not father_tag:
        return Response(
            {'error': 'Не указана бирка барана-производителя/баранчика'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if not isinstance(mother_tags_raw, list):
        return Response(
            {'error': 'Список матерей должен быть массивом'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    mother_tags = []
    seen = set()
    for raw_tag in mother_tags_raw:
        tag = (str(raw_tag) if raw_tag is not None else '').strip()
        if tag and tag not in seen:
            seen.add(tag)
            mother_tags.append(tag)

    if not mother_tags:
        return Response(
            {'error': 'Не выбраны овцематки/ярки для экспорта'},
            status=status.HTTP_400_BAD_REQUEST,
        )

    father_animal = find_animal_by_tag(father_tag)
    father_display = father_tag
    if father_animal and hasattr(father_animal, 'get_display_name'):
        father_display = father_animal.get_display_name()

    selected_rows = []
    problem_rows = []

    for mother_tag in mother_tags:
        result = _evaluate_kinship_pair(father_tag, mother_tag, max_generations=4)

        mother_animal = find_animal_by_tag(mother_tag)
        mother_display = mother_tag
        if mother_animal and mother_animal.tag:
            mother_display = mother_animal.tag.tag_number

        if result.get('has_kinship'):
            problem_rows.append([father_display, mother_display, result.get('message') or 'Есть родство'])
        else:
            selected_rows.append([father_display, mother_display])

    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, Alignment, PatternFill
        from openpyxl.utils import get_column_letter
    except ImportError:
        return Response(
            {'error': 'Библиотека openpyxl не установлена. Экспорт XLSX недоступен.'},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )

    workbook = Workbook()
    header_fill = PatternFill(start_color="4472C4", end_color="4472C4", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF")

    def fill_sheet(worksheet, headers, rows, summary_lines):
        row_index = 1
        for line in summary_lines:
            worksheet.cell(row=row_index, column=1, value=line)
            row_index += 1
        row_index += 1

        for col_index, header in enumerate(headers, start=1):
            cell = worksheet.cell(row=row_index, column=col_index, value=header)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center")

        data_start_row = row_index + 1
        if rows:
            for data_row_idx, data_row in enumerate(rows, start=data_start_row):
                for col_index, value in enumerate(data_row, start=1):
                    data_cell = worksheet.cell(row=data_row_idx, column=col_index, value=value)
                    data_cell.alignment = Alignment(vertical="top", wrap_text=True)
        else:
            empty_cell = worksheet.cell(row=data_start_row, column=1, value="Нет записей")
            empty_cell.alignment = Alignment(vertical="top")

        for col_index in range(1, len(headers) + 1):
            max_length = len(str(headers[col_index - 1]))
            for current_row in range(1, worksheet.max_row + 1):
                cell_value = worksheet.cell(row=current_row, column=col_index).value
                if cell_value is not None:
                    max_length = max(max_length, len(str(cell_value)))
            worksheet.column_dimensions[get_column_letter(col_index)].width = min(max_length + 2, 80)

    selected_sheet = workbook.active
    selected_sheet.title = "Подобранные"
    fill_sheet(
        selected_sheet,
        ["Баран-Производитель/баранчик", "Мать"],
        selected_rows,
        [
            f"Проверка родства до 4-го колена",
            f"Выбранный баран-производитель/баранчик: {father_display}",
            f"Подобрано без проблем: {len(selected_rows)}",
        ],
    )

    problem_sheet = workbook.create_sheet(title="Проблемные")
    fill_sheet(
        problem_sheet,
        ["Баран-Производитель/баранчик", "Мать", "Комментарий"],
        problem_rows,
        [
            f"Проверка родства до 4-го колена",
            f"Выбранный баран-производитель/баранчик: {father_display}",
            f"Проблемных пар: {len(problem_rows)}",
        ],
    )

    response = HttpResponse(
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    response["Content-Disposition"] = (
        f'attachment; filename="kinship_pairs_{datetime.now().strftime("%Y-%m-%d")}.xlsx"'
    )
    workbook.save(response)
    return response


def check_direct_kinship(tag1, tag2):
    """
    Проверяет прямое родство между двумя животными (отец-ребенок или мать-ребенок).
    Возвращает словарь с описанием родства и ссылками или None, если прямого родства нет.
    """
    if not tag1 or not tag2:
        return None
    
    # Ищем первое животное
    animal1 = find_animal_by_tag(tag1)
    if not animal1:
        return None
    
    # Ищем второе животное
    animal2 = find_animal_by_tag(tag2)
    if not animal2:
        return None
    
    def create_animal_link(tag, animal):
        """Создает ссылку на страницу животного с правильным отображением имени"""
        animal_type = animal.get_animal_type().lower()
        url = f"/animals/{animal_type}/{tag}/info/"
        
        # Для баранов-производителей используем display_name
        if hasattr(animal, 'get_display_name'):
            display_name = animal.get_display_name()
        else:
            display_name = tag
            
        return f'<a href="{url}" class="text-decoration-none" style="color: #007bff; text-decoration: underline; font-weight: bold;">{display_name}</a>'
    
    # Получаем display_name для животных
    animal1_display = animal1.get_display_name() if hasattr(animal1, 'get_display_name') else tag1
    animal2_display = animal2.get_display_name() if hasattr(animal2, 'get_display_name') else tag2
    
    # Проверяем, является ли animal1 родителем animal2
    if animal2.father and animal2.father.strip() == tag1:
        message = f"{animal1_display} является отцом {animal2_display}"
        message_with_links = f"{create_animal_link(tag1, animal1)} является отцом {create_animal_link(tag2, animal2)}"
        return {
            "message": message,
            "message_with_links": message_with_links
        }
    if animal2.mother and animal2.mother.strip() == tag1:
        message = f"{animal1_display} является матерью {animal2_display}"
        message_with_links = f"{create_animal_link(tag1, animal1)} является матерью {create_animal_link(tag2, animal2)}"
        return {
            "message": message,
            "message_with_links": message_with_links
        }
    
    # Проверяем, является ли animal2 родителем animal1
    if animal1.father and animal1.father.strip() == tag2:
        message = f"{animal2_display} является отцом {animal1_display}"
        message_with_links = f"{create_animal_link(tag2, animal2)} является отцом {create_animal_link(tag1, animal1)}"
        return {
            "message": message,
            "message_with_links": message_with_links
        }
    if animal1.mother and animal1.mother.strip() == tag2:
        message = f"{animal2_display} является матерью {animal1_display}"
        message_with_links = f"{create_animal_link(tag2, animal2)} является матерью {create_animal_link(tag1, animal1)}"
        return {
            "message": message,
            "message_with_links": message_with_links
        }
    
    return None


def build_genealogy_tree(tag_number, max_generations=5):
    """
    Строит дерево предков для животного до указанного количества поколений.
    Возвращает множество всех номеров бирок предков.
    """
    ancestors = set()
    current_generation = {tag_number}
    
    for generation in range(max_generations):
        if not current_generation:
            break
            
        next_generation = set()
        
        for animal_tag in current_generation:
            # Ищем животное во всех типах
            animal = find_animal_by_tag(animal_tag)
            
            if animal:
                # Добавляем родителей в следующее поколение
                if animal.mother and animal.mother.strip():
                    mother_tag = animal.mother.strip()
                    ancestors.add(mother_tag)
                    next_generation.add(mother_tag)
                    
                if animal.father and animal.father.strip():
                    father_tag = animal.father.strip()
                    ancestors.add(father_tag)
                    next_generation.add(father_tag)
        
        current_generation = next_generation
    
    return ancestors


def find_animal_by_tag(tag_number):
    """
    Ищет животное по номеру бирки во всех типах животных.
    Возвращает первое найденное животное или None.
    """
    if not tag_number or not tag_number.strip():
        return None
        
    tag_number = tag_number.strip()
    
    # Ищем в баранах-производителях
    try:
        return Maker.objects.get(tag__tag_number=tag_number)
    except Maker.DoesNotExist:
        pass
    
    # Ищем в баранчиках
    try:
        return Ram.objects.get(tag__tag_number=tag_number)
    except Ram.DoesNotExist:
        pass
    
    # Ищем в ярках
    try:
        return Ewe.objects.get(tag__tag_number=tag_number)
    except Ewe.DoesNotExist:
        pass
    
    # Ищем в овцематках
    try:
        return Sheep.objects.get(tag__tag_number=tag_number)
    except Sheep.DoesNotExist:
        pass
    
    return None


def find_common_ancestors(ancestors1, ancestors2):
    """
    Находит общих предков в двух множествах.
    Возвращает список общих номеров бирок.
    """
    common = ancestors1.intersection(ancestors2)
    return sorted(list(common))


@api_view(['GET'])
@permission_classes([AllowAny])
def get_animals_without_otbivka(request):
    """
    API для получения активных животных:
    - по умолчанию: только без даты отбивки
    - при include_with_otbivka=true|1|yes: с датой отбивки и без
    """
    search_query = request.GET.get('search', '').strip()
    place_id_raw = request.GET.get('place_id', '').strip()
    include_with_otbivka = request.GET.get('include_with_otbivka', '').strip().lower() in ('1', 'true', 'yes')

    place_id = None
    if place_id_raw:
        try:
            place_id = int(place_id_raw)
        except ValueError:
            return Response({
                'error': 'Некорректный ID овчарни'
            }, status=status.HTTP_400_BAD_REQUEST)
    
    try:
        animals = []
        
        # Базовые queryset: только неархивные
        makers = Maker.objects.filter(is_archived=False)
        rams = Ram.objects.filter(is_archived=False)
        ewes = Ewe.objects.filter(is_archived=False)
        sheep = Sheep.objects.filter(is_archived=False)

        if place_id is not None:
            makers = makers.filter(place_id=place_id)
            rams = rams.filter(place_id=place_id)
            ewes = ewes.filter(place_id=place_id)
            sheep = sheep.filter(place_id=place_id)

        # Для массовой отбивки по умолчанию показываем только животных без даты отбивки
        if not include_with_otbivka:
            makers = makers.filter(date_otbivka__isnull=True)
            rams = rams.filter(date_otbivka__isnull=True)
            ewes = ewes.filter(date_otbivka__isnull=True)
            sheep = sheep.filter(date_otbivka__isnull=True)

        makers = makers.select_related('tag', 'animal_status')
        rams = rams.select_related('tag', 'animal_status')
        ewes = ewes.select_related('tag', 'animal_status')
        sheep = sheep.select_related('tag', 'animal_status')
        
        # Добавляем баранов-производителей
        for maker in makers:
            display_name = maker.tag.tag_number
            if maker.name:
                display_name = f"{maker.name}({maker.tag.tag_number})"
            
            animals.append({
                'tag_number': maker.tag.tag_number,
                'rshn_tag': maker.rshn_tag or '',
                'display_name': display_name,
                'animal_type': 'Баран-Производитель',
                'type_code': 'maker',
                'status': maker.animal_status.status_type if maker.animal_status else 'Неизвестно'
            })
        
        # Добавляем баранчиков
        for ram in rams:
            animals.append({
                'tag_number': ram.tag.tag_number,
                'rshn_tag': ram.rshn_tag or '',
                'display_name': ram.tag.tag_number,
                'animal_type': 'Баранчик',
                'type_code': 'ram',
                'status': ram.animal_status.status_type if ram.animal_status else 'Неизвестно'
            })
        
        # Добавляем ярок
        for ewe in ewes:
            animals.append({
                'tag_number': ewe.tag.tag_number,
                'rshn_tag': ewe.rshn_tag or '',
                'display_name': ewe.tag.tag_number,
                'animal_type': 'Ярка',
                'type_code': 'ewe',
                'status': ewe.animal_status.status_type if ewe.animal_status else 'Неизвестно'
            })
        
        # Добавляем овцематок
        for sheep_animal in sheep:
            animals.append({
                'tag_number': sheep_animal.tag.tag_number,
                'rshn_tag': sheep_animal.rshn_tag or '',
                'display_name': sheep_animal.tag.tag_number,
                'animal_type': 'Овцематка',
                'type_code': 'sheep',
                'status': sheep_animal.animal_status.status_type if sheep_animal.animal_status else 'Неизвестно'
            })
        
        # Фильтрация по поиску
        if search_query:
            animals = [
                animal for animal in animals
                if _matches_tag_or_rshn_search(animal['tag_number'], animal.get('rshn_tag'), search_query)
            ]
        
        # Ограничиваем до 100 результатов
        animals = animals[:100]
        
        return Response(animals)
        
    except Exception as e:
        return Response({
            'error': f'Ошибка получения животных: {str(e)}'
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['POST'])
@permission_classes([AllowAny])
def bulk_otbivka(request):
    """
    API для массовой отбивки животных.
    """
    otbivka_date = request.data.get('otbivka_date')
    animal_tags = request.data.get('animal_tags', [])
    animal_weights = request.data.get('animal_weights') or {}
    place_id = request.data.get('place_id')
    
    if not otbivka_date:
        return Response({
            'error': 'Необходимо указать дату отбивки'
        }, status=status.HTTP_400_BAD_REQUEST)
    
    if not animal_tags:
        return Response({
            'error': 'Необходимо выбрать животных'
        }, status=status.HTTP_400_BAD_REQUEST)

    if not isinstance(animal_weights, dict):
        return Response({
            'error': 'Вес при отбивке должен быть передан в формате "бирка: вес"'
        }, status=status.HTTP_400_BAD_REQUEST)

    try:
        otbivka_date_obj = datetime.strptime(otbivka_date, '%Y-%m-%d').date()
    except ValueError:
        return Response({
            'error': 'Некорректный формат даты отбивки'
        }, status=status.HTTP_400_BAD_REQUEST)

    target_place = None
    if place_id:
        try:
            target_place = Place.objects.get(pk=place_id)
        except Place.DoesNotExist:
            return Response({
                'error': 'Выбранная овчарня не найдена'
            }, status=status.HTTP_400_BAD_REQUEST)
    
    try:
        updated_count = 0
        moved_count = 0
        weight_records_count = 0
        errors = []
        successful_tags = []
        
        for tag_number in animal_tags:
            try:
                # Ищем животное во всех типах
                animal = find_animal_by_tag(tag_number)
                
                if not animal:
                    errors.append(f'Животное с биркой {tag_number} не найдено')
                    continue
                
                # Проверяем, что животное активно и без отбивки
                if animal.is_archived:
                    errors.append(f'Животное {tag_number} находится в архиве')
                    continue
                
                if animal.date_otbivka:
                    errors.append(f'У животного {tag_number} уже есть дата отбивки')
                    continue

                weight_serializer = None
                weight_value = animal_weights.get(str(tag_number))
                if weight_value not in (None, ''):
                    weight_serializer = WeightRecordSerializer(
                        data={
                            'tag_write': animal.tag.tag_number,
                            'weight': weight_value,
                            'weight_date': otbivka_date_obj,
                        },
                        context={'request': request},
                    )
                    if not weight_serializer.is_valid():
                        errors.append(f'Некорректный вес для животного {tag_number}: {weight_serializer.errors}')
                        continue
                
                # Устанавливаем дату отбивки. Статус после отбивки пользователь задает вручную.
                old_place = animal.place
                old_place_id = old_place.id if old_place else None
                animal.date_otbivka = otbivka_date_obj

                update_fields = ['date_otbivka']
                if target_place and old_place_id != target_place.id:
                    animal.place = target_place
                    update_fields.append('place')

                animal.save(update_fields=update_fields)

                if weight_serializer:
                    weight_serializer.save()
                    weight_records_count += 1

                if target_place and old_place_id != target_place.id:
                    PlaceMovement.objects.create(
                        tag=animal.tag,
                        old_place=old_place,
                        new_place=target_place,
                    )
                    moved_count += 1

                set_mothers_not_inseminated_after_child_update(animal)
                
                updated_count += 1
                successful_tags.append(animal.tag.tag_number)
                
            except Exception as e:
                errors.append(f'Ошибка обработки животного {tag_number}: {str(e)}')

        if updated_count and getattr(request, "user", None) and request.user.is_authenticated:
            try:
                from .models_user_log import UserActionLog

                details_parts = [
                    f"Ковровая отбивка: дата {otbivka_date_obj.strftime('%d.%m.%Y')}",
                    f"Животных обработано: {updated_count} из {len(animal_tags)}",
                    f"весов добавлено/обновлено: {weight_records_count}",
                    f"перемещено: {moved_count}",
                ]
                if target_place:
                    details_parts.append(f"место назначения: {target_place.sheepfold}")
                if successful_tags:
                    details_parts.append(f"бирки: {_short_log_values(successful_tags, limit=20)}")
                if errors:
                    details_parts.append(f"ошибки: {'; '.join(errors)}")

                UserActionLog.objects.create(
                    user=request.user,
                    action_type="Ковровая отбивка",
                    object_type="Отбивка",
                    object_id=_short_log_values(successful_tags)[:100],
                    description="; ".join(details_parts),
                    additional_data={
                        "method": request.method,
                        "path": request.path,
                        "status_code": 200,
                        "animal_tags": _unique_log_values(successful_tags),
                        "errors": errors,
                    },
                )
            except Exception as log_error:
                print(f'Ошибка логирования ковровой отбивки: {log_error}')
        
        return Response({
            'success': True,
            'updated_count': updated_count,
            'total_requested': len(animal_tags),
            'weight_records_count': weight_records_count,
            'moved_count': moved_count,
            'errors': errors
        })
        
    except Exception as e:
        return Response({
            'error': f'Ошибка при выполнении массовой отбивки: {str(e)}'
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['POST'])
@permission_classes([AllowAny])
def bulk_place_move(request):
    """
    Массовое перемещение животных между овчарнями/отсеками.
    Сначала возвращает предупреждения по активным группам, если нет подтверждения.
    """
    animals_data = request.data.get('animals') or []
    place_id = request.data.get('place_id')
    confirm_group_place_move = bool(request.data.get('confirm_group_place_move'))
    preview_only = bool(request.data.get('preview_only'))

    if not place_id:
        return Response({'error': 'Выберите место назначения'}, status=status.HTTP_400_BAD_REQUEST)

    if not isinstance(animals_data, list) or not animals_data:
        return Response({'error': 'Выберите животных для перемещения'}, status=status.HTTP_400_BAD_REQUEST)

    try:
        target_place = Place.objects.get(pk=place_id)
    except (TypeError, ValueError, Place.DoesNotExist):
        return Response({'error': 'Выбранная овчарня не найдена'}, status=status.HTTP_400_BAD_REQUEST)

    model_by_type = {
        'maker': Maker,
        'ram': Ram,
        'ewe': Ewe,
        'sheep': Sheep,
    }

    resolved_animals = []
    errors = []
    warnings = []
    seen_keys = set()

    for item in animals_data:
        animal_type = str(item.get('animal_type') or '').strip()
        tag_number = str(item.get('tag_number') or '').strip()
        key = (animal_type, tag_number.lower())
        if key in seen_keys:
            continue
        seen_keys.add(key)

        model = model_by_type.get(animal_type)
        if not model:
            errors.append(f'Неизвестный тип животного для бирки {tag_number or "-"}')
            continue

        try:
            animal = model.objects.select_related('tag', 'place').get(tag__tag_number=tag_number)
        except model.DoesNotExist:
            errors.append(f'Животное {tag_number or "-"} не найдено')
            continue

        if animal.is_archived:
            errors.append(f'Животное {tag_number} находится в архиве')
            continue

        if animal.place_id == target_place.id:
            warnings.append(f'Животное {tag_number} уже находится в месте «{target_place.sheepfold}»')
            continue

        group_warning = build_group_place_warning(animal, target_place)
        if group_warning and not confirm_group_place_move:
            warnings.append(group_warning)

        resolved_animals.append(animal)

    if errors:
        return Response({'error': '\n'.join(errors), 'errors': errors}, status=status.HTTP_400_BAD_REQUEST)

    if preview_only:
        return Response({
            'success': True,
            'preview': True,
            'movable_count': len(resolved_animals),
            'warnings': warnings,
        })

    if warnings and not confirm_group_place_move:
        return Response({
            'requires_confirmation': True,
            'warnings': warnings,
            'error': 'Есть предупреждения по перемещению животных',
        }, status=status.HTTP_400_BAD_REQUEST)

    moved_count = 0
    moved_tags = []
    with transaction.atomic():
        for animal in resolved_animals:
            if animal.place_id == target_place.id:
                continue

            old_place = animal.place
            animal.place = target_place
            animal.save(update_fields=['place'])
            PlaceMovement.objects.create(
                tag=animal.tag,
                old_place=old_place,
                new_place=target_place,
            )
            moved_count += 1
            moved_tags.append(animal.tag.tag_number if animal.tag else '-')

    if moved_count:
        try:
            from .models_user_log import UserActionLog
            from django.contrib.auth.models import AnonymousUser

            if not isinstance(request.user, AnonymousUser):
                UserActionLog.objects.create(
                    user=request.user,
                    action_type='Перемещение животных',
                    object_type='Перемещение',
                    object_id=_short_log_values(moved_tags)[:100],
                    description=(
                        f'Перемещено животных: {moved_count}; '
                        f'место: {target_place.sheepfold}; '
                        f'бирки: {_short_log_values(moved_tags, limit=20)}'
                    ),
                    additional_data={
                        "method": request.method,
                        "path": request.path,
                        "status_code": 200,
                        "animal_tags": _unique_log_values(moved_tags),
                    },
                )
        except Exception as log_error:
            print(f'Ошибка логирования перемещения животных: {log_error}')

    return Response({
        'success': True,
        'moved_count': moved_count,
        'warnings': warnings,
    })


@api_view(['POST'])
@permission_classes([AllowAny])
def bulk_vaccination(request):
    """
    API для массовой вакцинации животных.
    """
    vaccination_date = request.data.get('vaccination_date')
    veterinary_care_id = request.data.get('veterinary_care_id')
    care_name = (request.data.get('care_name') or '').strip()
    animal_tags = request.data.get('animal_tags', [])
    
    if not vaccination_date:
        return Response({
            'error': 'Необходимо указать дату вакцинации'
        }, status=status.HTTP_400_BAD_REQUEST)
    
    if not veterinary_care_id and not care_name:
        return Response({
            'error': 'Необходимо выбрать обработку для вакцинации'
        }, status=status.HTTP_400_BAD_REQUEST)
    
    if not animal_tags:
        return Response({
            'error': 'Необходимо выбрать животных'
        }, status=status.HTTP_400_BAD_REQUEST)

    try:
        vaccination_date_obj = datetime.strptime(vaccination_date, '%Y-%m-%d').date()
    except ValueError:
        return Response({
            'error': 'Некорректный формат даты вакцинации'
        }, status=status.HTTP_400_BAD_REQUEST)

    # Сохраняем "дату без времени" как полдень по МСК, чтобы избежать сдвигов даты при UTC-конвертации.
    vaccination_datetime = timezone.make_aware(
        datetime.combine(vaccination_date_obj, datetime.min.time().replace(hour=12))
    )
    
    try:
        # Ищем обработку (ветеринарную помощь) по id, либо по имени (обратная совместимость со старым фронтом)
        try:
            available_cares = VeterinaryCare.objects.available()
            if veterinary_care_id:
                veterinary_care = available_cares.get(id=veterinary_care_id)
            else:
                veterinary_care = available_cares.filter(care_name=care_name).order_by('id').first()
                if not veterinary_care:
                    raise VeterinaryCare.DoesNotExist
        except (TypeError, ValueError, VeterinaryCare.DoesNotExist):
            return Response({
                'error': 'Выбранная ветобработка не найдена или устарела'
            }, status=status.HTTP_400_BAD_REQUEST)

        duration_days = veterinary_care.default_duration_days
        
        updated_count = 0
        errors = []
        successful_tags = []
        
        for tag_number in animal_tags:
            try:
                # Ищем животное во всех типах
                animal = find_animal_by_tag(tag_number)
                
                if not animal:
                    errors.append(f'Животное с биркой {tag_number} не найдено')
                    continue
                
                # Получаем или создаем Tag объект
                tag_obj = animal.tag
                
                # Создаем запись о вакцинации
                veterinary_record = Veterinary.objects.create(
                    tag=tag_obj,
                    veterinary_care=veterinary_care,
                    date_of_care=vaccination_datetime,
                    duration_days=duration_days,
                    comments=f'Ковровая вакцинация от {vaccination_date_obj.strftime("%Y-%m-%d")}'
                )
                
                # Добавляем запись в историю ветеринарных обработок животного
                animal.veterinary_history.add(veterinary_record)
                
                updated_count += 1
                successful_tags.append(str(tag_number))
                
            except Exception as e:
                errors.append(f'Ошибка обработки животного {tag_number}: {str(e)}')

        if getattr(request, "user", None) and request.user.is_authenticated:
            from .models_user_log import UserActionLog

            object_id = _short_log_values(successful_tags)[:100]

            care_label = (
                veterinary_care.medication
                or f"{veterinary_care.care_type} - {veterinary_care.care_name}"
            )
            details_parts = [
                f"Ковровая ветобработка: {care_label}",
                f"Дата: {vaccination_date_obj.strftime('%d.%m.%Y')}",
                f"Срок: {'Бессрочно' if duration_days == 0 else f'{duration_days} дней'}",
                f"Животных обработано: {updated_count} из {len(animal_tags)}",
            ]
            if successful_tags:
                details_parts.append(f"Бирки: {_short_log_values(successful_tags, limit=20)}")
            if errors:
                details_parts.append(f"Ошибки: {'; '.join(errors)}")

            UserActionLog.objects.create(
                user=request.user,
                action_type="Ковровая ветобработка",
                object_type="Ветобработка",
                object_id=object_id,
                description="; ".join(details_parts),
                additional_data={
                    "method": request.method,
                    "path": request.path,
                    "status_code": 200,
                    "animal_tags": successful_tags,
                    "errors": errors,
                    "veterinary_care_id": veterinary_care.id,
                },
            )
        
        return Response({
            'success': True,
            'updated_count': updated_count,
            'total_requested': len(animal_tags),
            'errors': errors
        })
        
    except Exception as e:
        return Response({
            'error': f'Ошибка при выполнении массовой вакцинации: {str(e)}'
        }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

