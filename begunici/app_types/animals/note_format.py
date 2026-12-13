"""Resolve animal references once per result page. Never parse authored HTML."""
import re
from django.db.models.functions import Upper
from django.urls import reverse, NoReverseMatch
from django.utils.html import format_html, format_html_join

LIMIT = 10000
TOKEN = re.compile(r"\b[А-Яа-яA-Za-z0-9]{2,10}\b")
ROUTES = {t: "animals:" + t.lower() + "-detail" for t in ("Maker", "Ram", "Ewe", "Sheep")}


def prepare(notes):
    from .models import Maker
    from begunici.app_types.veterinary.vet_models import Tag, Status
    notes = [note for note in notes if not hasattr(note, "_segments")]
    if not notes:
        return
    words = {w for note in notes for w in TOKEN.findall(note.text[:LIMIT])
             if len(w) <= 5 or any(c.isdigit() or c.isupper() for c in w)}
    tags = {}
    # Use bounded batches even on old pages with unusually many distinct tokens.
    terms = sorted(words | {w.upper() for w in words})
    for i in range(0, len(terms), 4000):
        for tag in Tag.objects.annotate(key=Upper("tag_number")).filter(key__in=terms[i:i+4000]).order_by("pk"):
            if tag.animal_type in ROUTES:
                tags.setdefault(tag.tag_number.upper(), tag)
    ids = [tag.pk for tag in tags.values() if tag.animal_type == "Maker"]
    names = dict(Maker.objects.filter(tag_id__in=ids).values_list("tag_id", "name"))
    colors = {name.casefold(): color if re.fullmatch(r"#[a-fA-F0-9]{6}", color or "") else "#000000"
              for name, color in Status.objects.values_list("status_type", "color") if name}
    choices = sorted(colors, key=len, reverse=True)
    pattern = re.compile(r"\b(?:" + "|".join(map(re.escape, choices)) +
                         r"|[А-Яа-яA-Za-z0-9]{2,10})\b", re.I) if choices else TOKEN
    for note in notes:
        parts = []
        last = 0
        for match in pattern.finditer(note.text[:LIMIT]):
            word = match.group()
            tag = tags.get(word.upper())
            segment = {}
            if tag:
                try:
                    segment["url"] = reverse(ROUTES[tag.animal_type], kwargs={"tag_number": tag.tag_number})
                    if names.get(tag.pk):
                        word = f"{names[tag.pk]}({word})"
                except NoReverseMatch:
                    pass
            elif word.casefold() in colors:
                segment["color"] = colors[word.casefold()]
            if segment:
                parts.extend([{"text": note.text[last:match.start()]}, {"text": word, **segment}])
                last = match.end()
        parts.append({"text": note.text[last:]})
        note._segments = parts


def parts(note):
    prepare([note])
    return note._segments


def render(note):
    def fragment(item):
        if "url" in item:
            return format_html('<a href="{}" class="fw-bold text-primary">{}</a>', item["url"], item["text"])
        if "color" in item:
            return format_html('<span style="border:1px solid {};padding:2px 4px;border-radius:3px;font-weight:bold;background:{}1a">{}</span>',
                               item["color"], item["color"], item["text"])
        return item["text"]
    return format_html_join("", "{}", ((fragment(item),) for item in parts(note)))
