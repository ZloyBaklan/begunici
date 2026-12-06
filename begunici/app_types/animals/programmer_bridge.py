import re
from datetime import timedelta
from uuid import UUID, uuid4

from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from .models import ProgrammerBridgeJob, ProgrammerBridgeSession, ScannerAgent, ScannerReadJob
from .scanner_workstations import READY_FOR, _agent, _body, _can_use_scanner, _digest, _error


PORT = re.compile(r"COM[1-9][0-9]{0,3}\Z")
DEVICE_SESSION = re.compile(r"[a-f0-9]{32}\Z")
IN_PROGRESS = (ScannerReadJob.State.WAITING, ScannerReadJob.State.READING)
LEASE = timedelta(seconds=28)
SAVED_RESULT = timedelta(minutes=2)


def _browser(request):
    return _digest(request.session.session_key or "")


def _port(value):
    return isinstance(value, str) and PORT.fullmatch(value)


def _uuid(value):
    try:
        return UUID(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _byte(value):
    return type(value) is int and 0 <= value <= 255


def parse_command(data):
    group, command, args = data.get("group"), data.get("command"), data.get("parameters")
    if not (_byte(group) and _byte(command) and isinstance(args, list) and all(map(_byte, args))):
        return None
    key = group, command
    allowed = (
        (key in ((1, 2), (1, 11)) and not args)
        or (key == (1, 3) and args == [20])
        or (key == (1, 4) and len(args) == 1 and args[0] in (0, 1, 2))
        or (key == (3, 1) and len(args) == 5 and 5 <= args[0] <= 8)
        or (key == (3, 2) and len(args) == 1 and args[0] in (0, 1, 4, 5, 6, 7, 8, 14, 15))
        or (key == (3, 6) and args in ([0], [2]))
    )
    return {"group": group, "command": command, "parameters": args} if allowed else None


def _live(now):
    return ScannerAgent.objects.filter(programmer_seen__gt=now - READY_FOR, owner__is_active=True)


def _active_job(agent, now):
    return ProgrammerBridgeJob.objects.filter(agent=agent, state__in=IN_PROGRESS, expires_at__gt=now).exists()


def _enqueue(agent, browser, action, payload, now, batch, connection=None):
    ProgrammerBridgeJob.objects.create(
        id=uuid4(), batch=batch, browser=browser, agent=agent, connection=connection,
        action=action, state=ScannerReadJob.State.WAITING, payload=payload,
        expires_at=now + timedelta(seconds=20 if action == "ports" else 8),
    )


def _accepted(batch):
    return JsonResponse({"status_url": reverse("programmer_bridge_status", args=[batch])}, status=202)


@login_required
@require_POST
@never_cache
def programmer_bridge_start(request, action):
    if not _can_use_scanner(request.user):
        return _error("Нет прав доступа к программатору.", 403)
    body = _body(request)
    now, batch, browser = timezone.now(), uuid4(), _browser(request)
    ProgrammerBridgeJob.objects.filter(expires_at__lte=now - SAVED_RESULT).delete()

    if action == "ports":
        port = body.get("port", "")
        if port and not _port(port):
            return _error("Укажите корректный COM-порт.", 400)
        request.session.pop("programmer_discovery", None)
        with transaction.atomic():
            agents = list(_live(now).select_for_update().order_by("pk")[:12])
            if not agents:
                return _error("Программатор не найден. Проверьте USB-подключение.", 409)
            for agent in agents:
                if _active_job(agent, now) or ProgrammerBridgeSession.objects.filter(agent=agent, expires_at__gt=now).exists():
                    return _error("Программатор уже работает. Дождитесь окончания операции.", 409)
            for agent in agents:
                _enqueue(agent, browser, action, {"port": port}, now, batch)
        return _accepted(batch)

    if action == "open":
        port = body.get("port")
        discovery = request.session.get("programmer_discovery", {})
        agent_id = discovery.get("ports", {}).get(port) if _port(port) else None
        if not agent_id or discovery.get("until", 0) <= now.timestamp():
            return _error("Сначала найдите программатор заново через автоопределение.", 409)
        with transaction.atomic():
            agent = _live(now).select_for_update().filter(pk=agent_id).first()
            if not agent or _active_job(agent, now):
                return _error("Связь с программатором потеряна или он уже работает.", 409)
            if ProgrammerBridgeSession.objects.filter(agent=agent, expires_at__gt=now).exists():
                return _error("Программатор уже работает в другой вкладке.", 409)
            ProgrammerBridgeSession.objects.filter(agent=agent).delete()
            conn = ProgrammerBridgeSession.objects.create(id=uuid4(), agent=agent, browser=browser, expires_at=now + LEASE)
            _enqueue(agent, browser, action, {"port": port}, now, batch, conn)
        return _accepted(batch)

    if action not in ("command", "close"):
        return _error("Неизвестная команда программатора.", 404)
    conn_id = _uuid(body.get("session"))
    if not conn_id:
        return _error("Сеанс программатора завершён.", 409)
    with transaction.atomic():
        agent = _live(now).select_for_update().filter(programmerbridgesession__id=conn_id).first()
        if not agent:
            return _error("Сеанс программатора завершён. Повторите подключение.", 409)
        conn = ProgrammerBridgeSession.objects.select_for_update().filter(
            pk=conn_id, browser=browser, expires_at__gt=now,
        ).exclude(device_session="").first()
        if not conn or _active_job(agent, now):
            return _error("Сеанс недоступен или ещё выполняется команда.", 409)

        payload = {"device_session": conn.device_session}
        if action == "command":
            parsed = parse_command(body)
            if not parsed:
                return _error("Недопустимая команда программатора.", 400)
            if (parsed["group"], parsed["command"]) == (3, 1):
                block, *octets = parsed["parameters"]
                word = int.from_bytes(bytes(octets), "little")
                plan = conn.write_plan
                if not plan or plan["until"] <= now.timestamp() or word not in plan["words"][block - 5]:
                    return _error("Запись не подтверждена в архиве для этой метки.", 403)
                payload["uid"] = plan["uid"]
            payload.update(parsed)
        conn.expires_at = now + LEASE
        conn.save(update_fields=["expires_at"])
        _enqueue(agent, browser, action, payload, now, batch, conn)
    return _accepted(batch)


def authorize_bridge_write(request, connection, uid, previous, replacement):
    now = timezone.now()
    return ProgrammerBridgeSession.objects.filter(
        pk=_uuid(connection), browser=_browser(request), expires_at__gt=now,
    ).exclude(device_session="").update(write_plan={
        "uid": uid, "words": list(map(list, zip(previous, replacement))), "until": (now + timedelta(minutes=2)).timestamp(),
    })


@login_required
@require_GET
@never_cache
def programmer_bridge_status(request, batch):
    if not _can_use_scanner(request.user):
        return _error("Нет прав доступа к программатору.", 403)
    jobs = list(ProgrammerBridgeJob.objects.filter(batch=batch, browser=_browser(request)))
    now = timezone.now()
    if not jobs or all(job.expires_at <= now for job in jobs):
        return _error("Программатор не ответил. Проверьте подключение и повторите.", 409)
    if any(job.state in IN_PROGRESS and job.expires_at > now for job in jobs):
        return JsonResponse({"pending": True}, status=202)
    if any(job.state in IN_PROGRESS for job in jobs):
        return _error("Не удалось проверить подключение программатора. Повторите автоопределение.", 409)
    if jobs[0].action != "ports":
        return JsonResponse(jobs[0].result["body"], status=jobs[0].result["status"])
    if any(job.state == ScannerReadJob.State.FAILED for job in jobs):
        return _error("Не удалось подтвердить COM-порты. Проверьте подключение и повторите.", 409)
    ports = {}
    for job in jobs:
        for port in job.result["body"]["ports"]:
            if port in ports:
                return _error("Одинаковые COM-порты найдены на разных ноутбуках. Оставьте подключённым один программатор.", 409)
            ports[port] = str(job.agent_id)
    if len(set(ports.values())) > 1:
        return _error("Программаторы подключены к разным ноутбукам. Оставьте подключённым один.", 409)
    request.session["programmer_discovery"] = {"ports": ports, "until": (now + timedelta(minutes=30)).timestamp()}
    return JsonResponse({"ports": sorted(ports)})


@csrf_exempt
@require_POST
@never_cache
def programmer_v1_poll(request):
    agent = _agent(request)
    if not agent:
        return _error("Служба не авторизована.", 401)
    available = _body(request).get("available")
    if type(available) is not bool:
        return _error("Не передано состояние COM-портов.", 400)
    now = timezone.now()
    if available or agent.programmer_seen is not None:
        ScannerAgent.objects.filter(pk=agent.pk).update(programmer_seen=now if available else None)
    if not available:
        return HttpResponse(status=204)
    with transaction.atomic():
        job = ProgrammerBridgeJob.objects.select_for_update().filter(
            agent=agent, state=ScannerReadJob.State.WAITING, expires_at__gt=now,
        ).first()
        if not job:
            return HttpResponse(status=204)
        job.state = ScannerReadJob.State.READING
        job.save(update_fields=["state"])
    return JsonResponse({"id": str(job.pk), "action": job.action, "payload": job.payload})


def _result(action, status, data):
    if type(status) is not int or not isinstance(data, dict):
        return None
    if status in (400, 404, 409, 502):
        return {"error": str(data.get("error") or "Программатор не подтвердил команду.")[:300]}
    if status != 200:
        return None
    if action == "ports":
        values = data.get("ports")
        if isinstance(values, list) and len(values) <= 24 and all(map(_port, values)):
            return {"ports": sorted(set(values))}
    elif action == "open":
        session = data.get("device_session")
        if isinstance(session, str) and DEVICE_SESSION.fullmatch(session):
            return {"device_session": session}
    elif action == "command":
        value, raw = data.get("status"), data.get("data")
        if _byte(value) and isinstance(raw, list) and len(raw) <= 60 and all(map(_byte, raw)):
            return {"status": value, "data": raw}
    elif action == "close" and data.get("ok") is True:
        return {"ok": True}
    return None


@csrf_exempt
@require_POST
@never_cache
def programmer_v1_finish(request, job_id):
    agent = _agent(request)
    if not agent:
        return _error("Служба не авторизована.", 401)
    data = _body(request)
    now = timezone.now()
    with transaction.atomic():
        job = ProgrammerBridgeJob.objects.select_for_update().filter(pk=job_id, agent=agent, expires_at__gt=now).first()
        if not job or job.state == ScannerReadJob.State.WAITING:
            return _error("Команда больше не активна.", 409)
        if job.state in (ScannerReadJob.State.DONE, ScannerReadJob.State.FAILED):
            return HttpResponse(status=204)
        status = data.get("status")
        result = _result(job.action, status, data.get("body"))
        if result is None:
            return _error("Некорректный результат команды.", 400)
        job.state = ScannerReadJob.State.DONE if status == 200 else ScannerReadJob.State.FAILED
        if job.action == "open" and status == 200:
            updated = ProgrammerBridgeSession.objects.filter(pk=job.connection_id, expires_at__gt=now).update(
                device_session=result["device_session"], expires_at=now + LEASE,
            )
            if not updated:
                return _error("Сеанс программатора истёк.", 409)
            result = {"session": str(job.connection_id)}
        elif job.action == "close" or job.action == "open":
            ProgrammerBridgeSession.objects.filter(pk=job.connection_id).update(expires_at=now)
        job.result = {"status": status, "body": result}
        job.expires_at = now + SAVED_RESULT
        job.save(update_fields=["state", "result", "expires_at"])
    return HttpResponse(status=204)
