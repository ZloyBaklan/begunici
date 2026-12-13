from datetime import datetime

import pytz
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import render

from .log_utils import TAG_LINK_OBJECT_TYPES, normalize_log_for_display
from .models_user_log import UserActionLog
from .operation_errors import internal_error


def _has_admin_panel_access(user):
    return user.groups.filter(name__in=["Admin", "Main"]).exists()


def _hide_technical_and_duplicate_logs(logs):
    def metadata_path(lookup, value):
        # Missing JSON keys yield SQL NULL; guard them before negating filters.
        return Q(additional_data__isnull=False) & Q(additional_data__has_key="path") & Q(**{f"additional_data__{lookup}": value})

    hidden_readonly_logs = (
        Q(action_type__icontains="Предпросмотр акта")
        | Q(description__icontains="/animals/api/archive/act-preview/")
        | metadata_path("path", "/animals/api/archive/act-preview/")
        | Q(action_type__icontains="Экспорт")
        | Q(action_type__icontains="Скачивание акта")
        | Q(description__icontains="/export-excel/")
        | Q(description__icontains="/export-detail-excel/")
        | Q(description__icontains="/api/kinship-pairs/export-excel/")
        | Q(description__icontains="/api/archive/act/")
        | Q(description__icontains="/api/acts/")
        | Q(description__icontains="/scanner/export/")
        | Q(description__icontains="/veterinary/api/export-cares/")
        | metadata_path("path__icontains", "/export-excel/")
        | metadata_path("path__icontains", "/export-detail-excel/")
        | metadata_path("path__icontains", "/api/kinship-pairs/export-excel/")
        | metadata_path("path__icontains", "/api/archive/act/")
        | metadata_path("path__icontains", "/api/acts/")
        | metadata_path("path__icontains", "/scanner/export/")
        | metadata_path("path__icontains", "/veterinary/api/export-cares/")
        | Q(action_type__iexact="Проверка родства")
        | Q(description__icontains="/animals/api/check-kinship/")
        | metadata_path("path", "/animals/api/check-kinship/")
    )
    raw_request_noise = Q(action_type__icontains=" запрос к ") & (
        Q(description__icontains="/animals/api/import/")
        | Q(description__icontains="/animals/api/bulk-place-move/")
        | Q(description__icontains="/animals/api/bulk-otbivka/")
        | Q(description__icontains="/animals/api/bulk-vaccination/")
        | Q(description__icontains="/to_ewe/")
        | Q(description__icontains="/to_ram/")
        | Q(description__icontains="/to_maker/")
        | Q(description__icontains="/to_sheep/")
        | metadata_path("path__icontains", "/animals/api/import/")
        | metadata_path("path__icontains", "/animals/api/bulk-place-move/")
        | metadata_path("path__icontains", "/animals/api/bulk-otbivka/")
        | metadata_path("path__icontains", "/animals/api/bulk-vaccination/")
        | metadata_path("path__icontains", "/to_ewe/")
        | metadata_path("path__icontains", "/to_ram/")
        | metadata_path("path__icontains", "/to_maker/")
        | metadata_path("path__icontains", "/to_sheep/")
    )
    successful_middleware_duplicates = Q(additional_data__isnull=False) & Q(additional_data__has_keys=["path", "status_code"]) & Q(additional_data__status_code__lt=400) & (
        metadata_path("path", "/animals/lambing-group/")
        | metadata_path("path__regex", r"^/animals/lambing-group/[0-9]+/remove-father/$")
        | metadata_path("path__regex", r"^/animals/lambing/[0-9]+/(complete|complete-with-children|complete-early-failure)/$")
        | metadata_path("path__regex", r"^/animals/api/tags/")
    )
    stock_notification_noise = Q(
        object_type="Склад ветпрепаратов", action_type="Расход требует сверки",
    )
    return logs.exclude(hidden_readonly_logs | raw_request_noise | successful_middleware_duplicates | stock_notification_noise)


def _find_animal_link_by_tag(tag):
    if not tag:
        return None

    from begunici.app_types.animals.models import Ewe, Maker, Ram, Sheep

    animal_types = [
        (Maker, "maker", "Баран-Производитель"),
        (Ram, "ram", "Баранчик"),
        (Ewe, "ewe", "Ярка"),
        (Sheep, "sheep", "Овцематка"),
    ]
    for model_class, url_type, russian_name in animal_types:
        try:
            if model_class.objects.filter(tag__tag_number__iexact=tag).exists():
                return {
                    "tag": tag,
                    "url_type": url_type,
                    "russian_name": russian_name,
                }
        except Exception:
            continue
    return None


def _build_animal_link_info(object_id):
    tags = [tag.strip() for tag in str(object_id or "").split(",") if tag.strip()]
    if not tags:
        return None

    if len(tags) == 1:
        tag_info = _find_animal_link_by_tag(tags[0])
        if not tag_info:
            return None
        return {
            "url_type": tag_info["url_type"],
            "russian_name": tag_info["russian_name"],
        }

    link_items = []
    for tag in tags:
        tag_info = _find_animal_link_by_tag(tag)
        link_items.append(tag_info or {"tag": tag, "url_type": None})
    return {"pair_tags": link_items}


@login_required
def admin_panel(request):
    """Панель администратора для просмотра логов действий."""
    if not _has_admin_panel_access(request.user):
        return render(
            request,
            "error.html",
            {"error_message": "У вас нет прав доступа к панели администратора"},
        )

    return render(request, "admin_panel.html")


@login_required
def admin_logs_api(request):
    """API для получения логов действий пользователей."""
    try:
        if not _has_admin_panel_access(request.user):
            return JsonResponse({"error": "Нет прав доступа"}, status=403)

        page = int(request.GET.get("page", 1))
        search = request.GET.get("search", "")
        user_filter = request.GET.get("user", "")
        date_filter = request.GET.get("date", "")

        logs = UserActionLog.objects.select_related("user").order_by("-timestamp")
        logs = _hide_technical_and_duplicate_logs(logs)

        if search:
            logs = logs.filter(
                Q(action_type__icontains=search)
                | Q(object_type__icontains=search)
                | Q(object_id__icontains=search)
                | Q(additional_data__full_object_id__icontains=search)
                | Q(additional_data__parent_tags__icontains=search)
                | Q(description__icontains=search)
            )

        if user_filter:
            logs = logs.filter(Q(actor_name__icontains=user_filter) | Q(user__username__icontains=user_filter))

        if date_filter:
            try:
                filter_date = datetime.strptime(date_filter, "%Y-%m-%d").date()
                logs = logs.filter(timestamp__date=filter_date)
            except ValueError:
                pass

        paginator = Paginator(logs, 50)
        page_obj = paginator.get_page(page)

        moscow_tz = pytz.timezone("Europe/Moscow")
        logs_data = []

        for log in page_obj:
            moscow_time = log.timestamp.astimezone(moscow_tz)
            display_data = normalize_log_for_display(log)

            display_action = display_data["action"]
            display_object_type = display_data["object_type"]
            metadata = log.additional_data if isinstance(log.additional_data, dict) else {}
            display_object_id = metadata.get("full_object_id") or display_data["object_id"]
            details_text = display_data["details"]

            animal_link_info = None
            should_build_animal_link = (
                display_object_id
                and display_object_type in TAG_LINK_OBJECT_TYPES
                and (display_object_type != "Окот" or ", " in display_object_id)
            )
            if should_build_animal_link:
                animal_link_info = _build_animal_link_info(display_object_id)

            logs_data.append(
                {
                    "id": log.id,
                    "user": log.author_label,
                    "actor_id": log.actor_id or log.user_id,
                    "action": display_action,
                    "object_type": display_object_type,
                    "object_id": display_object_id,
                    "details": details_text,
                    "timestamp": moscow_time.strftime("%d.%m.%Y %H:%M:%S"),
                    "animal_link_info": animal_link_info,
                }
            )

        return JsonResponse(
            {
                "logs": logs_data,
                "has_next": page_obj.has_next(),
                "has_previous": page_obj.has_previous(),
                "current_page": page,
                "total_pages": paginator.num_pages,
                "total_count": paginator.count,
            }
        )
    except Exception as e:
        return JsonResponse(internal_error(e, __name__), status=500)

