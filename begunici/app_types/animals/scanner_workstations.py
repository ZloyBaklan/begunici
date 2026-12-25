import hashlib
import json
import re
import secrets
from datetime import timedelta
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.db import transaction
from django.http import HttpResponse, JsonResponse, StreamingHttpResponse
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from .models import ScannerAgent, ScannerReadJob
from .scanner_service import MAX_HISTORY_RECORDS, ScannerHistoryRecord, build_scanner_rows
from .utils_permissions import can_access_admin_panel


SCANNER_SESSION_KEY = "scanner_last_rows"
JOB_SESSION_KEY = "scanner_read_job"
INSTALL_SALT = "scanner-agent-install-v1"
INSTALL_SECONDS = 24 * 60 * 60
READY_FOR = timedelta(seconds=12)
READ_FOR = timedelta(seconds=90)
RESULT_FOR = timedelta(minutes=3)
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}\Z")
CHIP_RE = re.compile(r"[0-9]{15}\Z")


def _error(message, status):
    return JsonResponse({"error": message}, status=status)


def _digest(token):
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def _body(request):
    if request.content_type != "application/json" or len(request.body) > 384_000:
        return {}
    try:
        data = json.loads(request.body)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _can_use_scanner(user):
    return user.is_active and can_access_admin_panel(user)


def _agent(request):
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not TOKEN_RE.fullmatch(token):
        return None
    agent = ScannerAgent.objects.select_related("owner").filter(token_digest=_digest(token)).first()
    return agent if agent and _can_use_scanner(agent.owner) else None


def _origin(value):
    try:
        url = urlsplit(value)
        if (url.scheme not in ("http", "https") or not url.hostname or url.port == 0
                or not re.fullmatch(r"(?:[a-zA-Z0-9._-]+|\[[0-9a-fA-F:]+\])(?::[0-9]+)?", url.netloc)
                or url.path not in ("", "/") or url.query or url.fragment):
            return None
    except ValueError:
        return None
    return f"{url.scheme}://{url.netloc.lower()}"


def _installer_servers(request):
    primary = request.build_absolute_uri("/").rstrip("/")
    configured = list(filter(None, map(_origin, settings.SCANNER_SERVER_URLS)))
    # A TLS proxy may forward plain HTTP. Use the browser's origin only for
    # the current host or an explicitly trusted address, never an arbitrary URL.
    browser = _origin(request.headers.get("Referer", ""))
    if browser and browser.startswith("https://"):
        outside, inside = urlsplit(browser), urlsplit(primary)
        same_host = outside.hostname == inside.hostname and (
            outside.port == inside.port or request.headers.get("Sec-Fetch-Site") == "same-origin"
        )
        if same_host or browser in configured or browser in settings.CSRF_TRUSTED_ORIGINS:
            primary = browser
    return list(dict.fromkeys([primary, *configured]))[:3]


def _instance_id():
    # Public installation identifier, not an access token. A private IP can
    # point at a different machine when a laptop moves to another network.
    return signing.Signer(salt="scanner-instance-v1").signature("instance")


@csrf_exempt
@require_POST
@never_cache
def scanner_agent_instance(request):
    return JsonResponse({"instance": _instance_id()})


@login_required
@require_GET
@never_cache
def scanner_agent_install(request):
    if not _can_use_scanner(request.user):
        return _error("Нет прав доступа к сканеру.", 403)
    template = settings.BASE_DIR / "hardware_windows" / "dist" / "BeguniciHardware.exe"
    if not template.is_file():
        return _error("Установщик ещё не опубликован на сервере.", 503)
    install = signing.dumps({"agent": uuid4().hex, "owner": request.user.pk}, salt=INSTALL_SALT)
    servers = _installer_servers(request)
    config = json.dumps({"server": servers[0], "alternates": servers[1:],
                         "instance": _instance_id(), "install": install}).encode("utf-8")
    tail = config + len(config).to_bytes(4, "little") + b"BGNSET01"

    def installer_bytes():
        with template.open("rb") as source:
            yield from iter(lambda: source.read(64 * 1024), b"")
        yield tail

    response = StreamingHttpResponse(installer_bytes(), content_type="application/vnd.microsoft.portable-executable")
    response["Content-Disposition"] = 'attachment; filename="BeguniciHardwareSetup.exe"'
    response["Content-Length"] = str(template.stat().st_size + len(tail))
    response["X-Content-Type-Options"] = "nosniff"
    return response


@csrf_exempt
@require_POST
@never_cache
def scanner_agent_register(request):
    install = _body(request).get("install")
    if not isinstance(install, str) or len(install) > 750:
        return _error("Скачайте установщик заново.", 400)
    try:
        payload = signing.loads(install, salt=INSTALL_SALT, max_age=INSTALL_SECONDS)
        agent_id = UUID(payload["agent"])
        owner = get_user_model().objects.filter(pk=payload["owner"]).first()
    except signing.SignatureExpired:
        return _error("Срок установки истёк. Скачайте новый файл.", 403)
    except (signing.BadSignature, KeyError, TypeError, ValueError):
        return _error("Установщик недействителен. Скачайте новый файл.", 403)
    if not owner or not _can_use_scanner(owner):
        return _error("Нет прав доступа к сканеру.", 403)
    token = secrets.token_urlsafe(32)
    _, created = ScannerAgent.objects.get_or_create(
        pk=agent_id, defaults={"owner": owner, "token_digest": _digest(token)},
    )
    if not created:
        return _error("Установщик уже использован. Скачайте новый файл.", 409)
    return JsonResponse({"token": token}, status=201)


@login_required
@require_POST
@never_cache
def scanner_read_api(request):
    if not _can_use_scanner(request.user):
        return _error("Нет прав доступа к сканеру.", 403)
    now = timezone.now()
    ready = list(ScannerAgent.objects.filter(
        scanner_connected=True, last_seen__gt=now - READY_FOR,
        owner__is_active=True, owner__groups__name__in=("Admin", "Main"),
    ).order_by("pk").distinct()[:2])
    if not ready:
        return _error("Сканер не найден. Подключите его по USB.", 409)
    if len(ready) > 1:
        return _error("Обнаружено несколько подключений сканера. Если вы только что его переставили, подождите несколько секунд и повторите.", 409)

    request_id = uuid4()
    with transaction.atomic():
        fields = {"request_id": request_id, "agent": ready[0], "state": ScannerReadJob.State.WAITING,
                  "expires_at": now + READ_FOR, "result": {}}
        job, created = ScannerReadJob.objects.select_for_update().get_or_create(pk=1, defaults=fields)
        if not created:
            busy = job.state == ScannerReadJob.State.READING or (
                job.state == ScannerReadJob.State.WAITING and job.agent_id == ready[0].pk
            )
            if busy and job.expires_at > now:
                return _error("Чтение уже выполняется. Дождитесь окончания и повторите.", 409)
            for name, value in fields.items():
                setattr(job, name, value)
            job.save(update_fields=list(fields))

    request.session[JOB_SESSION_KEY] = str(request_id)
    request.session.pop(SCANNER_SESSION_KEY, None)
    return JsonResponse({"status_url": reverse("scanner_read_status", args=[request_id])}, status=202)


@login_required
@require_GET
@never_cache
def scanner_read_status(request, request_id):
    if not _can_use_scanner(request.user):
        return _error("Нет прав доступа к сканеру.", 403)
    if request.session.get(JOB_SESSION_KEY) != str(request_id):
        return _error("Запрос чтения не найден.", 404)
    job = ScannerReadJob.objects.select_related("agent").filter(request_id=request_id).first()
    now = timezone.now()
    if not job or job.expires_at <= now:
        return _error("Сканер не успел ответить. Проверьте подключение и повторите чтение.", 409)
    if job.state == ScannerReadJob.State.WAITING and (
        not job.agent.scanner_connected or job.agent.last_seen is None or job.agent.last_seen <= now - READY_FOR
    ):
        return _error("Сканер отключился. Проверьте USB-подключение и повторите чтение.", 409)
    if job.state in (ScannerReadJob.State.WAITING, ScannerReadJob.State.READING):
        return JsonResponse({"pending": True}, status=202)
    if job.state == ScannerReadJob.State.FAILED:
        return _error(job.result["error"], 400)

    records = [ScannerHistoryRecord(**row) for row in job.result["records"]]
    rows, warnings = build_scanner_rows(records)
    request.session[SCANNER_SESSION_KEY] = rows
    return JsonResponse({"count": len(rows), "results": rows, "warnings": job.result["warnings"] + warnings})


@csrf_exempt
@require_POST
@never_cache
def scanner_agent_poll(request):
    agent = _agent(request)
    if not agent:
        return _error("Помощник сканера не авторизован.", 401)
    connected = _body(request).get("connected")
    if type(connected) is not bool:
        return _error("Не передано состояние USB.", 400)
    now = timezone.now()
    ScannerAgent.objects.filter(pk=agent.pk).update(last_seen=now, scanner_connected=connected)
    if connected:
        # Claim only this agent's job; a second instance cannot read it again.
        jobs = ScannerReadJob.objects.filter(agent=agent, state=ScannerReadJob.State.WAITING, expires_at__gt=now)
        with transaction.atomic():
            job = jobs.select_for_update().first()
            if job:
                job.state = ScannerReadJob.State.READING
                job.save(update_fields=["state"])
                return JsonResponse({"request_id": str(job.request_id)})
    return HttpResponse(status=204)


def _read_result(data):
    error = data.get("error")
    if isinstance(error, str) and error.strip():
        return ScannerReadJob.State.FAILED, {"error": error[:400]}
    records, warnings = data.get("records"), data.get("warnings", [])
    if not isinstance(records, list) or not isinstance(warnings, list):
        return None
    if len(records) > MAX_HISTORY_RECORDS or len(warnings) > MAX_HISTORY_RECORDS:
        return None
    valid_records = []
    for row in records:
        if not isinstance(row, dict):
            return None
        index, chip, timestamp = row.get("index"), row.get("chip"), row.get("scanner_timestamp")
        if (type(index) is not int or not 0 <= index < MAX_HISTORY_RECORDS or
                not isinstance(chip, str) or not CHIP_RE.fullmatch(chip) or
                not isinstance(timestamp, str) or len(timestamp) > 32):
            return None
        valid_records.append({"index": index, "chip": chip, "scanner_timestamp": timestamp})
    if not all(isinstance(item, str) for item in warnings):
        return None
    return ScannerReadJob.State.DONE, {"records": valid_records, "warnings": [item[:400] for item in warnings]}


@csrf_exempt
@require_POST
@never_cache
def scanner_agent_finish(request, request_id):
    agent = _agent(request)
    if not agent:
        return _error("Помощник сканера не авторизован.", 401)
    parsed = _read_result(_body(request))
    if parsed is None:
        return _error("Некорректный результат чтения сканера.", 400)

    now = timezone.now()
    jobs = ScannerReadJob.objects.filter(agent=agent, request_id=request_id, expires_at__gt=now)
    state, result = parsed
    if not jobs.filter(state=ScannerReadJob.State.READING).update(state=state, result=result, expires_at=now + RESULT_FOR):
        if not jobs.filter(state=state, result=result).exists():
            return _error("Запрос чтения больше не активен.", 409)
    return HttpResponse(status=204)
