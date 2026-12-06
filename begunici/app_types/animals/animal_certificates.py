from pathlib import Path

from django.contrib.auth.decorators import login_required
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

from .models import Ewe, Maker, Ram, Sheep


CERTIFICATES_DIR = Path(__file__).with_name("animals_docs")
ANIMAL_MODELS = {"ewe": Ewe, "maker": Maker, "ram": Ram, "sheep": Sheep}


def find_animal_certificate(animal):
    tag = getattr(animal.tag, "tag_number", None)
    parts = [(value or "").strip() for value in (tag, animal.rshn_tag)]
    if any(not value or any(char in '/\\:\x00' for char in value) for value in parts):
        return None

    filename = f"{parts[0]}_{parts[1]}.pdf"
    try:
        exact = CERTIFICATES_DIR / filename
        if exact.is_file():
            return None if exact.is_symlink() else exact
        matches = [
            path for path in CERTIFICATES_DIR.iterdir()
            if path.name.casefold() == filename.casefold() and not path.is_symlink() and path.is_file()
        ]
    except OSError:
        return None
    return matches[0] if len(matches) == 1 else None


@login_required
@require_safe
@never_cache
def animal_certificate_download(request, animal_type, tag_number):
    model = ANIMAL_MODELS.get(animal_type)
    if model is None:
        raise Http404
    animal = get_object_or_404(model.objects.select_related("tag"), tag__tag_number=tag_number)
    path = find_animal_certificate(animal)
    if path is None:
        raise Http404
    try:
        document = path.open("rb")
    except OSError as exc:
        raise Http404 from exc
    return FileResponse(document, as_attachment=True, filename=path.name, content_type="application/pdf")
