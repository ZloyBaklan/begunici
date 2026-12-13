import json
import uuid
import re
from urllib.parse import urlencode, urlsplit
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import Q, Count
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST
from rest_framework.exceptions import ValidationError as APIValidationError
from begunici.app_types.veterinary.vet_models import Place, Status
from begunici.app_types.animals.models import ARCHIVE_STATUS_NAMES, ARCHIVE_DEATH_REASONS, SheepBodyConditionRecord
from begunici.app_types.animals.age_utils import animal_age_reference_date, format_age, preload_archive_age_dates
from begunici.app_types.animals.status_logic import get_animal_status_validation_error
from begunici.app_types.vet_inventory.services import stock_rows
from begunici.app_types.vet_inventory.catalog_edits import document_lines
from .models import Episode
from .permissions import access_required, can_admit, can_manage
from . import services


def context(request, **kwargs):
    return {"clinical_can_manage": can_manage(request.user), "clinical_can_admit": can_admit(request.user), "today": timezone.localdate(), **kwargs}


def safe_return_url(value, default=None):
    default = default or reverse("clinical:journal")
    if not isinstance(value, str) or len(value) > 2000 or re.search(r"[\\\x00-\x20]", value):
        return default
    try:
        url = urlsplit(value)
    except ValueError:
        return default
    root = reverse("clinical:journal")
    if url.scheme or url.netloc or not re.fullmatch(re.escape(root) + r"(?:[0-9]+/)?", url.path):
        return default
    return url.path + ("?" + url.query if url.query else "")


def episode_url(pk, return_url=""):
    url = reverse("clinical:detail", args=[pk])
    return url + ("?" + urlencode({"return_url": safe_return_url(return_url)}) if return_url else "")


def animal_map(tag_ids):
    result = {}
    for model in services.ANIMALS:
        result.update({a.tag_id: a for a in model.objects.filter(tag_id__in=tag_ids).select_related("tag", "place", "animal_status")})
    preload_archive_age_dates(result.values())
    return result


def episode_age_date(episode, animal):
    reference = episode.closed_on
    if animal and animal.is_archived:
        archive_date = animal_age_reference_date(animal)
        if archive_date:
            return min(reference, archive_date) if reference else archive_date
        return reference
    return reference or timezone.localdate()


def episode_snapshot(episode, animal):
    snapshot = dict(episode.snapshot) if episode.closed_on or not animal else services.animal_snapshot(animal)
    reference = episode_age_date(episode, animal)
    snapshot["age"] = format_age(snapshot.get("birth_date"), reference) if reference is not None else None
    return snapshot


def journal_entries(request):
    archive = request.GET.get("archive") == "1"
    q = request.GET.get("q", "").strip()[:200]
    episodes = Episode.objects.filter(closed_on__isnull=not archive).select_related("tag", "expense_document", "closed_by").prefetch_related("events__doses")
    if q:
        episodes = episodes.filter(Q(tag__tag_number__icontains=q) | Q(diagnosis__icontains=q) | Q(snapshot__tag__icontains=q) | Q(tag__maker__rshn_tag__icontains=q) | Q(tag__ram__rshn_tag__icontains=q) | Q(tag__ewe__rshn_tag__icontains=q) | Q(tag__sheep__rshn_tag__icontains=q))
    if request.GET.get("pending") == "1":
        episodes = episodes.filter(expense_document__state="draft")
    filters = {"q": q}
    if archive:
        filters["archive"] = "1"
    if request.GET.get("pending") == "1":
        filters["pending"] = "1"
    return episodes, archive, q, filters


@require_GET
@access_required
def journal(request):
    episodes, archive, q, filters = journal_entries(request)
    page = Paginator(episodes, 10).get_page(request.GET.get("page"))
    journal_url = reverse("clinical:journal") + "?" + urlencode({**filters, "page": page.number})
    page_links = []
    for number in page.paginator.get_elided_page_range(page.number, on_each_side=2, on_ends=1):
        page_links.append({"number": number, "url": "?" + urlencode({**filters, "page": number}) if isinstance(number, int) else ""})
    animals = animal_map([e.tag_id for e in page])
    histories = dict(Episode.objects.filter(tag_id__in=animals).values("tag_id").annotate(n=Count("pk")).values_list("tag_id", "n"))
    for index, episode in enumerate(page, start=page.start_index()):
        episode.row_number = index
        episode.animal = animals.get(episode.tag_id)
        episode.display_snapshot = episode_snapshot(episode, episode.animal)
        episode.previous_count = histories.get(episode.tag_id, 1) - 1
        episode.recent_events = [event for event in episode.events.all() if event.kind == "care"][-3:]
    return render(request, "clinical/journal.html", context(request, episodes=page, archive=archive, q=q, pending=request.GET.get("pending") == "1",
        journal_url=journal_url, page_links=page_links,
        export_url=reverse("clinical:export") + "?" + urlencode(filters),
        previous_url="?" + urlencode({**filters, "page": page.previous_page_number()}) if page.has_previous() else "",
        next_url="?" + urlencode({**filters, "page": page.next_page_number()}) if page.has_next() else "",
        reset_url="?" + urlencode({"archive": "1" if archive else "0"})))


def initial_diagnosis(episode):
    intakes = sorted((event for event in episode.events.all() if event.kind == "intake"),
                     key=lambda event: (event.created_at, event.pk))
    for event in intakes:
        for side in ("before", "after"):
            details = event.details if isinstance(event.details, dict) else {}
            state = details.get(side)
            value = state.get("diagnosis") if isinstance(state, dict) else None
            if isinstance(value, str) and value.strip():
                return value.strip()
    return episode.diagnosis or "-"


def treatment_history(episode):
    entries = []
    for event in episode.events.all():
        if event.kind != "care":
            continue
        entry = f"{event.date:%d.%m.%Y}: {event.note}"
        doses = [f"{dose.name}: {services.number(dose.quantity)} {dose.unit}" for dose in event.doses.all()]
        if doses:
            entry += "\nПрепараты / материалы: " + "; ".join(doses)
        entries.append(entry)
    return "\n\n".join(entries) or "-"


def history_chunks(text):
    # Excel truncates strings past 32767 characters; use continuation rows instead.
    start = 0
    while start < len(text):
        end = min(start + 32767, len(text))
        if end < len(text):
            boundary = text.rfind("\n", start, end)
            if boundary > start:
                end = boundary + 1
        yield text[start:end]
        start = end


@require_GET
@access_required
def export_excel(request):
    from begunici.app_types.animals.age_utils import age_months_for_export
    from begunici.app_types.animals.views import _build_excel_response

    episodes, archive, _, _ = journal_entries(request)
    episodes = list(episodes)
    animals = animal_map([episode.tag_id for episode in episodes if episode.tag_id])
    rows = []
    for index, episode in enumerate(episodes, 1):
        animal = animals.get(episode.tag_id)
        snapshot = episode_snapshot(episode, animal)
        birth_date = snapshot.get("birth_date")
        label = snapshot.get("label") or services.LABELS.get(snapshot.get("type"), "-")
        treatment_place = (snapshot.get("discharge_place") or snapshot.get("place")) if archive else (
            str(animal.place or "") if animal else snapshot.get("place"))
        outcome = f"{episode.outcome or '-'}\n{episode.closed_on:%d.%m.%Y}" if episode.closed_on else "На лечении"
        age_date = episode_age_date(episode, animal)
        common = [
            index, episode.admitted_on, label, episode.tag_number,
            age_months_for_export(birth_date, age_date) if age_date is not None else "-",
            episode.origin or "-", treatment_place or "-", episode.admitted_on,
            initial_diagnosis(episode), (episode.diagnosis or "-") if episode.closed_on else "-",
        ]
        for history in history_chunks(treatment_history(episode)):
            rows.append(common + [history, outcome])
    return _build_excel_response(
        filename_prefix="treatment_archive" if archive else "treatment_journal",
        sheet_title="Лечебный архив" if archive else "Журнал лечения",
        headers=["№", "Дата поступления", "Тип животного", "Бирка", "Возраст (мес)",
                 "Овчарня (откуда поступило)", "Овчарня (в процессе лечения)", "Дата заболевания",
                 "Диагноз болезни (первоначальный)", "Диагноз болезни (заключительный)",
                 "Исследования, признаки, лечение и рекомендации", "Исход и дата выписки"],
        rows=rows, text_columns={3, 4, 6, 7, 9, 10, 11, 12}, wrap_columns={6, 7, 9, 10, 11, 12},
    )


@require_GET
@access_required
def detail(request, pk):
    episode = get_object_or_404(Episode.objects.select_related("tag", "closed_by", "expense_document").prefetch_related("events__doses", "events__created_by"), pk=pk)
    animal = animal_map([episode.tag_id]).get(episode.tag_id)
    statuses = []
    if animal:
        statuses = [s for s in Status.objects.order_by("status_type") if not get_animal_status_validation_error(s, animal.get_animal_type(), allow_archive=True)]
    previous = Episode.objects.filter(tag_id=episode.tag_id).exclude(pk=pk) if episode.tag_id else Episode.objects.none()
    condition = SheepBodyConditionRecord.objects.filter(tag_id=episode.tag_id).first() if animal else None
    default_journal = reverse("clinical:journal") + ("?archive=1" if episode.closed_on else "")
    journal_url = safe_return_url(request.GET.get("return_url"), default_journal)
    if urlsplit(journal_url).path != reverse("clinical:journal"):
        journal_url = default_journal
    confirmed_expense = episode.expense_confirmed
    if expense_document := episode.expense_document:
        if version := expense_document.versions.first():
            confirmed_expense = document_lines(expense_document, version)
    return render(request, "clinical/detail.html", context(request, episode=episode, animal=animal, snapshot=episode_snapshot(episode, animal), totals=services.totals(episode), previous=previous, statuses=statuses, places=Place.objects.order_by("sheepfold"), death_reasons=ARCHIVE_DEATH_REASONS, archive_statuses=list(ARCHIVE_STATUS_NAMES), products=stock_rows() if can_manage(request.user) and not episode.closed_on else [], condition_choices=SheepBodyConditionRecord.CONDITION_CHOICES, latest_condition=condition.condition_index if condition else None,
        journal_url=journal_url, detail_url=episode_url(pk, journal_url), display_events=list(episode.events.all()),
        confirmed_expense=confirmed_expense))


@require_GET
@access_required
def care(request):
    raw_ids = request.GET.get("episodes", "").split(",")
    try:
        ids = sorted({int(pk) for pk in raw_ids if pk})
    except ValueError:
        ids = []
    episodes = list(Episode.objects.filter(pk__in=ids, closed_on__isnull=True).select_related("tag"))
    if len(ids) != len(episodes) or not 1 <= len(ids) <= 200:
        return render(request, "clinical/error.html", context(request, error="Выберите от 1 до 200 животных в действующем журнале."), status=400)
    return render(request, "clinical/care.html", context(request, episodes=episodes, products=stock_rows() if can_manage(request.user) else [], form_token=str(uuid.uuid4()), return_url=safe_return_url(request.GET.get("return_url"))))


@require_POST
@access_required
def command(request, action, pk=None):
    try:
        data = json.loads(request.body)
        if not isinstance(data, dict):
            raise ValueError
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({"error": "Некорректная форма запроса."}, status=400)
    try:
        if action == "care":
            services.add_care(request.user, data.get("episodes"), data.get("date"), data.get("note"), data.get("lines", []), data.get("mode"), data.get("token"))
            url = safe_return_url(data.get("return_url"))
        elif action == "intake":
            services.update_intake(request.user, pk, data.get("revision"), data.get("diagnosis"), data.get("admitted_on"), data.get("place"), data.get("confirm_group_move") is True)
            url = episode_url(pk, data.get("return_url"))
        elif action == "close":
            if data.get("confirm_expense") is not True:
                raise ValidationError("Подтвердите проверку фактического расхода препаратов.")
            services.close_episode(request.user, pk, data.get("revision"), data.get("outcome"), data.get("closed_on"), data.get("lines", []), data.get("reason"), data.get("status_id"), data.get("confirm_status") is True, data.get("archive"))
            url = episode_url(pk, data.get("return_url"))
        elif action == "reconcile":
            services.reconcile(request.user, pk)
            url = episode_url(pk, data.get("return_url"))
        else:
            return JsonResponse({"error": "Неизвестное действие."}, status=404)
    except ValidationError as exc:
        return JsonResponse({"error": "; ".join(exc.messages)}, status=400)
    except APIValidationError as exc:
        return JsonResponse({"error": exc.detail}, status=400)
    except Episode.DoesNotExist:
        return JsonResponse({"error": "Запись журнала не найдена."}, status=404)
    request._clinical_logged = True
    return JsonResponse({"url": url})
