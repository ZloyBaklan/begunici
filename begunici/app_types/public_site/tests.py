from decimal import Decimal
from io import BytesIO

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from begunici.app_types.inventory.catalog_management import save_product
from begunici.app_types.inventory.models import Product
from .catalog_sync import capture_catalogue, publish, store_pending
from .models import CatalogProduct
from .photographs import public_image


@override_settings(DEBUG=False, APP_MODE="internal")
class StorefrontTests(TestCase):
    def setUp(self):
        self.editor = get_user_model().objects.create_user(username="admin", is_superuser=True)

    def test_public_pages_and_navigation(self):
        for page in ("home", "products", "offal", "tribe", "contacts"):
            url = reverse("public_site:" + page)
            response = self.client.get(url)
            self.assertContains(response, f'href="{url}" aria-current="page"', count=1)
            self.assertContains(response, "tel:+79313290208")
            self.assertContains(response, "mailto:aeg@pf60.ru")
            if page in ("home", "contacts"):
                self.assertContains(response, "map-widget/v1/")
                self.assertContains(response, "pt=29.186340%2C59.571908%2Cpm2rdm")
            if page == "home":
                self.assertNotContains(response, "Выбрать мясо")
                self.assertContains(response, "Мясная продукция<i")
            if page != "contacts":
                self.assertNotContains(response, ".</p>")

    def test_price_updates_from_editor_through_catalogue_publication(self):
        for category, page in (("meat", "products"), ("offal", "offal")):
            product = None
            for value, unit, expected in (
                (None, "kg", "Уточнить цену"),
                (Decimal("1350.50"), "kg", "1 350,50 ₽ / кг"),
                (Decimal("725.00"), "pcs", "725 ₽ / шт."),
                (Decimal("0"), "kg", "0 ₽ / кг"),
                (None, "pcs", "Уточнить цену"),
            ):
                product = save_product(self.editor, {
                    "revision": product.revision if product else None,
                    "category": category, "name": f"Тест {category}",
                    "unit": "kg_pcs", "unit_price": value, "price_unit": unit,
                }, pk=product.pk if product else None)
                manifest, _ = capture_catalogue()
                self.assertEqual(publish(manifest)["status"], "published")
                self.assertEqual(publish(manifest)["status"], "unchanged")
                for mode in ("internal", "public"):
                    with self.settings(APP_MODE=mode):
                        response = self.client.get(reverse("public_site:" + page))
                        self.assertEqual(response.status_code, 200)
                        item = response.content.decode().split(f"<h2>Тест {category}", 1)[1].split("</article>")[0]
                        self.assertIn(expected, " ".join(item.split()))
                        self.assertEqual("Уточнить цену" in item, value is None)

    def test_offal_names_and_images(self):
        product = Product.objects.create(code="custom-liver", category="offal", name="Печень ягнёнка",
                                         storefront_name="Фермерская печень ягненка.")
        for title, expected in [(product.storefront_name, "Фермерская печень"), ("", "Печень")]:
            product.storefront_name = title
            product.save()
            publish(capture_catalogue()[0])
            for mode in ("internal", "public"):
                with self.settings(APP_MODE=mode):
                    response = self.client.get(reverse("public_site:offal"))
                    self.assertContains(response, f"<h2>{expected}</h2>")
                    self.assertNotRegex(response.content.decode(), "ягн[её]нка")
                    self.assertNotContains(response, "item-photo")
        product.refresh_from_db()
        self.assertEqual(product.name, "Печень ягнёнка")

    def test_photo_replaces_illustration_in_both_modes(self):
        product = Product.objects.create(code="custom-saddle", category="meat", name="Седло")
        path = reverse("public_site:products")
        self.assertContains(self.client.get(path), "storefront/images/saddle.webp")
        data = BytesIO()
        Image.new("RGB", (4, 4), "red").save(data, format="PNG")
        photo = {"filename": "test.png", "content_type": "image/png", "content": data.getvalue()}
        product = save_product(self.editor, {
            "category": product.category, "name": product.name, "unit": "kg_pcs",
            "photo": photo, "revision": product.revision,
        }, pk=product.pk)
        manifest, photos = capture_catalogue()
        store_pending(next(iter(photos)), photo["content_type"], public_image(photo["content"]))
        self.assertEqual(publish(manifest)["status"], "published")
        for mode, model in (("internal", Product), ("public", CatalogProduct)):
            with self.settings(APP_MODE=mode):
                saved = model.objects.get(code=product.code)
                url = reverse("public_site:product-photo", args=[saved.pk, saved.revision])
                response = self.client.get(path)
                self.assertContains(response, url)
                self.assertNotContains(response, "storefront/images/saddle.webp")
                self.assertEqual(self.client.get(url).headers["Content-Type"], "image/png")
                stale = reverse("public_site:product-photo", args=[saved.pk, saved.revision + 1])
                self.assertEqual(self.client.get(stale).status_code, 404)

    @override_settings(APP_MODE="public")
    def test_empty_and_new_products_without_photographs(self):
        path = reverse("public_site:products")
        CatalogProduct.objects.all().delete()
        self.assertContains(self.client.get(path), "Уточним наличие и вес упаковки")
        CatalogProduct.objects.create(code="new-product", name="Новинка", category="meat",
                                      storefront_name="Новый отруб", position=0, price_unit="kg")
        response = self.client.get(path)
        self.assertContains(response, "<h2>Новый отруб</h2>")
        self.assertContains(response, "without-photo")
        self.assertNotContains(response, 'class="viewer"')
        self.assertContains(response, "Уточнить цену")

    def test_custom_cut_descriptions_survive_publication_and_display_name_changes(self):
        names = ("Туша ягненка", "Полутуша ягнёнка", "Бедро с голяшкой", "Седло",
                 "Грудинка", "Пашина", "Мясо взрослого барана")
        for index, name in enumerate(names):
            Product.objects.create(code=f"item-custom-{index}", name=name, category="meat",
                                   storefront_name=f"Витрина {index}")
        publish(capture_catalogue()[0])
        for mode in ("internal", "public"):
            with self.settings(APP_MODE=mode):
                response = self.client.get(reverse("public_site:products"))
                cards = [c for c in response.context["illustrated"] if c["name"].startswith("Витрина ")]
                self.assertEqual(len(cards), len(names))
                for card in cards:
                    self.assertTrue(card["image"])
                    self.assertTrue(card["description"])
                    self.assertFalse(card["description"].endswith("."))
                    self.assertContains(response, f'<p class="description">{card["description"]}</p>')
