import json
import re
from hashlib import sha256

from django.contrib import messages
from django.contrib.auth.models import AnonymousUser
from django.db import transaction
from django.http import JsonResponse

from .log_utils import (
    resolve_log_action,
    resolve_log_object_id,
    resolve_log_object_type,
)
from .models_user_log import UserActionLog
from .operation_errors import internal_error


class UserActionLogMiddleware:
    """Middleware for user activity logging."""

    MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
    IGNORED_PREFIXES = ("/static/", "/admin/", "/login/")
    TECHNICAL_PATH_PARTS = (
        "/backup/check-auto/",
        "/api/archive/act-preview/",
        "/api/check-kinship/",
        "/veterinary/api/barn-calculator/calculate/",
        "/api/health/",
        "/scanner/read/api/",
        "/favicon.ico",
        "/robots.txt",
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        # The middleware is the last component before the view. Keep the
        # database write and its audit event in one transaction. File I/O,
        # background jobs and operations with their own audit stay outside.
        if (
            request.method in self.MUTATING_METHODS
            and request.path.startswith(("/animals/", "/veterinary/"))
            and not request.path.startswith(("/animals/api/backup/", "/animals/treatment/"))
            and self._should_log_request(request)
        ):
            with transaction.atomic():
                response = self.get_response(request)
                if response.status_code >= 500:
                    # Django converts view exceptions into responses.
                    transaction.set_rollback(True)
                else:
                    try:
                        return self.process_response(request, response)
                    except Exception as exc:
                        transaction.set_rollback(True)
                        detail = internal_error(exc, __name__)
                        # Do not let a queued success message outlive rollback.
                        list(messages.get_messages(request))
                        detail["error"] = "Изменения не сохранены. Журнал временно недоступен."
                        return JsonResponse(detail, status=503)
        else:
            response = self.get_response(request)

        if self._should_log_request(request) and (request.method != "GET" or self._is_xml(response)):
            # Never turn an already committed operation (e.g. creating a
            # backup file) into an apparent failure. Report separately.
            try:
                with transaction.atomic():
                    return self.process_response(request, response)
            except Exception as exc:
                detail = internal_error(exc, __name__)
                response["X-Audit-Error"] = detail["event_id"]
        return response

    @staticmethod
    def _status(request, response):
        if response.status_code < 400 and (
            getattr(request, "_stock_audit_error", None)
            or getattr(request, "_one_c_audit_error", False)
            or getattr(request, "_shift_audit_id", False) is None
        ):
            return 400
        return response.status_code

    def process_response(self, request, response):
        if not self._should_log_request(request):
            return response

        if request.method == "GET" and not self._is_xml(response):
            return response

        status = self._status(request, response)
        if status < 400 and self._is_successfully_logged_elsewhere(request):
            return response

        action = self.determine_action(request, response=response)
        if not action:
            return response

        details = self.get_request_details(request, response, action)

        action_max_len = UserActionLog._meta.get_field("action_type").max_length or 50
        object_type_max_len = (
            UserActionLog._meta.get_field("object_type").max_length or 50
        )
        object_id_max_len = UserActionLog._meta.get_field("object_id").max_length or 100

        metadata = {
            "method": request.method,
            "path": request.path,
            "status_code": status,
            "http_status_code": response.status_code,
        }
        if request.path.startswith("/animals/1c/") and self._is_xml(response):
            metadata["bytes"] = len(response.content)
            metadata["xml_sha256"] = sha256(response.content).hexdigest()
        if getattr(request, "_one_c_issued", None) and status < 400:
            metadata["edition"] = request._one_c_issued

        UserActionLog.objects.create(
            user=request.user,
            action_type=self._truncate(action, action_max_len),
            object_type=self._truncate(self.get_object_type(request), object_type_max_len),
            object_id=self._truncate(self.get_object_id(request, response), object_id_max_len),
            description=details,
            additional_data=metadata,
        )

        return response

    def _should_log_request(self, request):
        if isinstance(request.user, AnonymousUser):
            return False

        if request.path.startswith(self.IGNORED_PREFIXES):
            return False

        if any(part in request.path for part in self.TECHNICAL_PATH_PARTS):
            return False

        if self._is_non_audit_request(request):
            return False

        method = request.method.upper()
        if method not in self.MUTATING_METHODS and not self._is_action_get_request(
            request
        ):
            return False

        if self._is_handled_elsewhere(request):
            return False

        return True

    def _is_non_audit_request(self, request):
        """Do not log read-only helper requests in the user audit trail."""
        path = request.path

        readonly_path_parts = (
            "/animals/api/selection/active/",
            "/export-excel/",
            "/export-detail-excel/",
            "/api/kinship-pairs/export-excel/",
            "/api/import/",
            "/api/archive/act/",
            "/api/acts/",
            "/veterinary/api/export-cares/",
            "/scanner/export/",
        )
        if any(part in path for part in readonly_path_parts):
            # Import confirm is a mutating action, but it writes its own business log.
            if "/api/import/" in path and path.rstrip("/").endswith("/confirm"):
                return False
            return True

        return False

    def _is_action_get_request(self, request):
        return request.method == "GET" and request.path.startswith("/animals/1c/")

    @staticmethod
    def _is_xml(response):
        return (
            response.status_code == 200 and not response.streaming
            and response.get("Content-Type", "").split(";")[0] == "application/xml"
            and response.get("Content-Disposition", "").startswith("attachment;")
        )

    def _is_handled_elsewhere(self, request):
        method = request.method.upper()
        path = request.path

        # Scales API logs successful data changes with business-level details.
        if method == "POST" and path.rstrip("/") in {
            "/api/scales/v1/bindings",
            "/api/scales/v1/weights",
            "/api/scales/v1/movements",
        }:
            return True

        # Animal card updates are logged in serializers with field-level details.
        if (
            method == "PATCH"
            and "/animals/" in path
            and any(animal_type in path for animal_type in ["/maker/", "/ram/", "/ewe/", "/sheep/"])
        ):
            return True

        # Match only actions with an explicit business log. The common
        # /veterinary/ prefix also covers tags, movements and the calculator.
        if path.startswith("/veterinary/api/"):
            resource = path.removeprefix("/veterinary/api/").partition("/")[0]
            if method in {"POST", "PUT", "PATCH"} and resource in {"status", "place", "care"}:
                return True
            if method == "POST" and resource in {"veterinary", "weight-record"}:
                return True

        # Calendar notes create/update are logged in serializers.
        if method in {"POST", "PUT", "PATCH"} and "/animals/notes/" in path:
            return True

        # Animal create endpoints are logged in serializers.
        if (
            method == "POST"
            and path.rstrip("/")
            in {
                "/animals/maker",
                "/animals/ram",
                "/animals/ewe",
                "/animals/sheep",
            }
        ):
            return True

        # Animal restore endpoints are logged in viewsets.
        if method == "POST" and "/animals/" in path and "/restore/" in path:
            return True

        # Sheep body condition records are logged with business-level details.
        if method == "POST" and "/animals/sheep/" in path and "/body_condition/" in path:
            return True

        # Conversions are logged with business-level details.
        if (
            method == "POST"
            and "/animals/" in path
            and any(
                conversion_path in path
                for conversion_path in ["/to_maker/", "/to_sheep/", "/to_ewe/", "/to_ram/"]
            )
        ):
            return True

        # Animal delete endpoints are logged in viewsets.
        if (
            method == "DELETE"
            and "/animals/" in path
            and any(animal_type in path for animal_type in ["/maker/", "/ram/", "/ewe/", "/sheep/"])
        ):
            return True

        # Lambing mass/create-complete actions are already logged explicitly.
        if (
            method == "POST"
            and "/animals/" in path
            and any(
                lambing_path in path
                for lambing_path in ["/bulk-create-lambings/", "/complete/", "/complete-with-children/"]
            )
        ):
            return True

        # Import confirmations and bulk operations have explicit logs when data changes.
        if method == "POST" and "/animals/api/import/" in path:
            return True

        if method == "POST" and any(
            bulk_path in path
            for bulk_path in [
                "/animals/api/bulk-place-move/",
                "/animals/api/bulk-otbivka/",
                "/animals/api/bulk-vaccination/",
            ]
        ):
            return True

        return False

    def _is_successfully_logged_elsewhere(self, request):
        method = request.method.upper()
        path = request.path

        if getattr(request, "_stock_audit_error", None):
            return False

        if getattr(request, "_inventory_logged", False) or getattr(request, "_clinical_logged", False):
            return True

        if method == "POST" and path.startswith(("/inventory/feeds/", "/inventory/vet/")):
            return True

        if method == "POST" and path.rstrip("/") == "/veterinary/api/barn-calculator/save":
            return True

        if method == "POST" and "/animals/lambing-group/" in path:
            if path.rstrip("/") == "/animals/lambing-group":
                return True
            if any(
                group_action in path
                for group_action in ["/remove-father/", "/add-mothers/", "/remove-mothers/", "/set-father/"]
            ):
                return True

        if method == "POST" and "/animals/lambing/" in path:
            return any(
                lambing_path in path
                for lambing_path in [
                    "/complete/",
                    "/complete-with-children/",
                    "/complete-early-failure/",
                ]
            )

        if method == "POST" and "/animals/api/bulk-vaccination/" in path:
            return True

        if method in {"POST", "DELETE"} and "/animals/api/tags/" in path:
            return True

        if method == "POST" and path.rstrip("/") == "/animals/api/dashboard-plan-parameters":
            return True

        return False

    @staticmethod
    def _truncate(value, max_length):
        if value is None:
            return value
        value_str = str(value)
        if not max_length:
            return value_str
        return value_str[:max_length]

    def determine_action(self, request, response):
        if request.path.startswith("/animals/1c/"):
            if self._is_xml(response):
                return "Выгрузка XML 1С"
            if self._status(request, response) < 400:
                if getattr(request, "_one_c_checked", False):
                    return "Проверка документа 1С"
                if getattr(request, "_one_c_issued", None):
                    return "Подготовка XML 1С"
            name = getattr(getattr(request, "resolver_match", None), "url_name", None)
            label = {
                "create": "Открытие черновика 1С",
                "document": "Сохранение документа 1С",
                "revise": "Новая редакция документа 1С",
                "adjust": "Корректировка документа 1С",
                "review-adjustment": "Сверка корректировки 1С",
                "confirm-posting": "Отметка о проведении в 1С",
            }.get(name, "Запрос к разделу 1С")
            return f"Ошибка: {label}" if self._status(request, response) >= 400 else label

        params = {}
        if (
            "/animals/journals/shift-transfer/" in request.path
            and request.method.upper() == "POST"
        ):
            params["action"] = request.POST.get("action")

        if request.path.startswith(("/inventory/feeds/", "/inventory/vet/")):
            params["action"] = request.POST.get("action")

        return resolve_log_action(
            request.method,
            request.path,
            params=params,
            status_code=self._status(request, response),
        )

    def get_object_type(self, request):
        if request.path.startswith("/animals/1c/"):
            return "Документ 1С"
        return resolve_log_object_type(request.method, request.path)

    def get_object_id(self, request, response):
        if getattr(request, "_shift_audit_id", None):
            return request._shift_audit_id
        if request.path.startswith("/animals/1c/"):
            target = re.match(r"^/animals/1c/documents/([0-9]+)/", response.get("Location", ""))
            if target:
                return target.group(1)
        return resolve_log_object_id(request.method, request.path)

    def get_request_details(self, request, response, action):
        details = {
            "action": action,
            "method": request.method,
            "path": request.path,
            "status_code": self._status(request, response),
        }

        if request.path.startswith("/animals/1c/"):
            # Preserve the resolved label in the admin panel and never store
            # form inputs, XML, query strings or download filenames.
            details = {"action": action}
            if self._is_xml(response):
                details["type"] = f"{len(response.content)} байт"
            elif getattr(request, "_one_c_issued", None) and self._status(request, response) < 400:
                details["type"] = f"редакция {request._one_c_issued}"
            return json.dumps(details, ensure_ascii=False)

        stock_request = request.path.startswith(("/inventory/", "/catalog/meat/", "/catalog/feeds/",
                                                  "/catalog/vet/", "/veterinary/cares/norms/"))
        if stock_request:
            error = getattr(request, "_stock_audit_error", None)
            if not error and response.status_code >= 400 and not response.streaming:
                try:
                    error = json.loads(response.content).get("error")
                except (ValueError, AttributeError):
                    pass
            if error:
                details["error"] = str(error)
            if request.POST.get("action") in {
                "confirm", "edit", "cancel", "reverse", "adjust", "recalculate", "exclude",
            }:
                details["params"] = {"action": request.POST["action"]}

        if "/animals/journals/shift-transfer/" in request.path and request.method.upper() == "POST":
            post_action = request.POST.get("action")
            if post_action in {"create", "update"}:
                details["journal_action"] = post_action

        return json.dumps(details, ensure_ascii=False, default=str)

