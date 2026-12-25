import re

from django.conf import settings
from django.db.models import Exists, OuterRef
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views.decorators.http import require_safe

from begunici.app_types.inventory.catalog import DISCOUNTED_MEAT_CODE
from begunici.app_types.inventory.models import Product, ProductPhoto
from .models import CatalogPhoto, CatalogProduct


CATALOG_SECTIONS = {
    "meat": ("Мясная продукция", "Поможем выбрать отруб и подскажем, как его приготовить"),
    "offal": ("Субпродукты", "Для бульонов, паштетов и горячих блюд"),
}
PRODUCT_IMAGES = {
    "tenderloin": "cut.webp",
    "shoulder": "shoulder_blade.webp",
    "mince": "mincemeat.webp",
    "side": "side_of_lamb.webp",
    "rack": "rack_of_lamb.webp",
    "steak": "stake.webp",
}
# Additional cuts use the catalogue code, or the name for user-created UUID codes.
CUT_IMAGES = {
    "carcass": "carcass.webp",
    "half": "half.webp",
    "shank": "shank.webp",
    "leg": "leg.webp",
    "ribs": "ribs.webp",
}
CUTS_BY_NAME = {
    "туша ягненка": ("carcass-premium.webp", "Для запекания целиком на вертеле"),
    "полутуша ягненка": ("half-premium.webp", "Для разделки на порционные отрубы"),
    "бедро с голяшкой": ("leg-shank.webp", "Для томления с травами и чесноком"),
    "седло": ("saddle.webp", "Для запекания на кости"),
    "грудинка": ("breast.webp", "Для наваристых супов и рагу"),
    "пашина": ("flank.webp", "Для рулетов с начинкой или фарша"),
    "мясо взрослого барана": ("mutton.webp", "Для плова и долгого тушения в казане"),
}
PRODUCT_PACKAGING = {
    "tenderloin": "700 г",
    "mince": "500 г",
    "side": "1100–1300 г",
    "rack": "600–800 г за штуку",
    "steak": "170–220 г",
}
PRODUCT_DESCRIPTIONS = {
    "tenderloin": "Для быстрой обжарки на сковороде или гриле",
    "shoulder": "Для медленного запекания или тушения с овощами",
    "mince": "Для котлет, люля-кебаба и домашних начинок",
    "side": "Для запекания целым куском или рулетом",
    "rack": "Запекайте целиком или нарежьте на котлеты на кости",
    "steak": "Для быстрой обжарки на сковороде или гриле",
    "carcass": "Для разделки на отрубы или запекания на вертеле",
    "half": "Для разделки на порции и приготовления нескольких блюд",
    "shank": "Для долгого тушения с травами",
    "leg": "Для запекания целым куском",
    "ribs": "Для духовки или гриля",
    "lungs": "Отварите для начинки или потушите с овощами",
    "liver": "Для паштета или быстрой обжарки с луком",
    "kidneys": "Для тушения в соусе или начинки",
    "testes": "Для быстрой обжарки со специями",
    "head": "Для наваристого бульона и традиционных блюд",
    "heart": "Для долгого тушения с овощами",
    "tongue": "Для холодной закуски в отварном виде",
}
LAMB_NAME = re.compile(r"\bягн[её]н(?:ок|ка)\b|\bяген(?:ок|ка)\b", re.IGNORECASE)


def home(request):
    return render(request, "home.html")


def _display_name(product):
    name = (product.storefront_name or product.name).strip().rstrip(".")
    if product.category == "offal":
        return " ".join(LAMB_NAME.sub("", name).split()).strip(" ,–—-") or "Субпродукт"
    if product.storefront_name or "барана" in name.casefold():
        return name
    if LAMB_NAME.search(name):
        name = LAMB_NAME.sub("ягнёнка", name)
        return name if re.search(r"\bпремиум\b", name, re.IGNORECASE) else f"{name} премиум"
    return f"{name} ягнёнка"


def _cut_details(product):
    description = PRODUCT_DESCRIPTIONS.get(product.code, "")
    if product.category != "meat":
        return None, description
    image = PRODUCT_IMAGES.get(product.code) or CUT_IMAGES.get(product.code)
    if image:
        return image, description
    key = " ".join(product.name.casefold().replace("ё", "е").split()).rstrip(".")
    return CUTS_BY_NAME.get(key, (None, description))


def products(request, category="meat"):
    title, description = CATALOG_SECTIONS[category]
    cards = []
    if settings.APP_MODE == 'public':
        catalog = CatalogProduct.objects.filter(category=category).annotate(
            has_photo=Exists(CatalogPhoto.objects.filter(pk=OuterRef('photo_id'))),
        )
    else:
        catalog = Product.objects.filter(category=category).annotate(
            has_photo=Exists(ProductPhoto.objects.filter(product_id=OuterRef("pk"))),
        )
    for product in catalog.exclude(code=DISCOUNTED_MEAT_CODE):
        image, item_description = _cut_details(product)
        photo_url = None
        if product.has_photo:
            photo_url = reverse("public_site:product-photo", args=[product.pk, product.revision])
        cards.append({
            "product": product, "name": _display_name(product), "photo_url": photo_url,
            "image": f"storefront/images/{image}" if image else None,
            "thumbnail": f"storefront/images/small-{image}" if image else None,
            "packaging": PRODUCT_PACKAGING.get(product.code, "уточняйте"),
            "description": item_description,
        })

    # Keep the original featured cuts first and preserve catalogue order within each group.
    cards.sort(key=lambda c: not (c["photo_url"] or c["product"].code in PRODUCT_IMAGES))
    illustrated = [c for c in cards if c["photo_url"] or c["image"]]
    plain = [c for c in cards if not (c["photo_url"] or c["image"])]
    for index, card in enumerate(illustrated + plain, start=1):
        card["number"] = index
    return render(request, "products.html", {
        "title": title, "description": description,
        "illustrated": illustrated, "plain": plain,
    })


@require_safe
def product_photo(request, pk, revision):
    if settings.APP_MODE == 'public':
        product = get_object_or_404(CatalogProduct.objects.exclude(code=DISCOUNTED_MEAT_CODE).select_related('photo'),
                                   pk=pk, revision=revision, photo__isnull=False,
                                   category__in=CATALOG_SECTIONS)
        photo = product.photo
    else:
        photo = get_object_or_404(ProductPhoto.objects.exclude(product__code=DISCOUNTED_MEAT_CODE),
                                  product_id=pk, product__revision=revision,
                                  product__category__in=CATALOG_SECTIONS)
    from PIL import Image
    from .photographs import public_image
    try:
        response = HttpResponse(public_image(photo.content), content_type=photo.content_type)
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return HttpResponse(status=404)
    response["Cache-Control"] = "public, max-age=3600"
    response["X-Content-Type-Options"] = "nosniff"
    return response


def tribe(request):
    return render(request, "tribe.html")


def contacts(request):
    return render(request, "contacts.html")
