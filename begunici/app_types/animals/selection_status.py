"""Read-only validation of the current selection before opening the archive dialog."""
import json
from collections import defaultdict

from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_POST

from .views import COMMON_ANIMAL_TYPE_MAP


MAX_BATCH = 250
MAX_BYTES = 128 * 1024


@never_cache
@require_POST
@login_required
@csrf_protect
def active_selection(request):
    """Return only membership in the existing authenticated common list, in input order."""
    invalid = JsonResponse({"error": "Проверьте размер и состав списка животных."}, status=400)
    if request.content_type != "application/json":
        return invalid
    try:
        if int(request.META.get("CONTENT_LENGTH") or "0") > MAX_BYTES:
            return invalid
        raw = request.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            return invalid
        payload = json.loads(raw.decode("utf-8"))
        if not isinstance(payload, dict) or set(payload) != {"items"}:
            return invalid
        items = payload["items"]
        if not isinstance(items, list) or not 1 <= len(items) <= MAX_BATCH:
            return invalid
        groups = defaultdict(set)
        for item in items:
            if not isinstance(item, dict) or set(item) != {"animalType", "tagNumber"}:
                return invalid
            kind, number = item["animalType"], item["tagNumber"]
            if (not isinstance(kind, str) or kind not in COMMON_ANIMAL_TYPE_MAP
                    or not isinstance(number, str) or not number.strip() or len(number) > 100 or "\x00" in number):
                return invalid
            number.encode("utf-8")  # Reject lone surrogate escapes before querying PostgreSQL.
            groups[kind].add(number)
    except (ValueError, RecursionError):
        return invalid

    active = {}
    for kind, numbers in groups.items():
        model, _ = COMMON_ANIMAL_TYPE_MAP[kind]
        active[kind] = set(model.objects.filter(
            is_archived=False, tag__tag_number__in=numbers,
        ).order_by().values_list("tag__tag_number", flat=True))
    return JsonResponse({"active": [item["tagNumber"] in active[item["animalType"]] for item in items]})
