from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from .vet_models import Place


class BarnLayoutTests(TestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_user("admin"))
        for section in range(1, 7):
            Place.objects.create(sheepfold=f"Овчарня 5 Отсек {section}")

    def request_body(self):
        return {
            "barn_number": 5, "parameters": {"length": 30, "doors_left": 0, "doors_right": 0},
            "composition": {}, "manual_composition": {}, "composition_mode": "manual",
            "layout": {"nurseries": [{"section": 3, "left": 1, "right": 5}], "allocations": [
                {"section": 1, "group": "barren_mothers", "heads": 4},
                {"section": 1, "group": "lambs_0_45", "heads": 5},
                {"section": 5, "group": "pregnant_mothers", "heads": 3},
                {"section": 5, "group": "lambs_0_45", "heads": 6},
            ]},
        }

    def test_manual_layout_and_access_from_both_sides_of_nursery_are_persisted(self):
        payload = self.request_body()
        response = self.client.post(reverse("veterinary:barn_calculator_save"), payload, content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content)
        saved = response.json()["result"]
        config = self.client.get(reverse("veterinary:barn_calculator_config")).json()
        self.assertEqual([item["barn_number"] for item in config["profiles"]], [1, 2, 3, 4, 5])
        self.assertEqual(config["profiles"][-1]["result"], saved)
        rooms = {room["number"]: room for room in saved["layout"]["rooms"]}
        self.assertEqual(rooms[3]["nursery"], {"section": 3, "left": 1, "right": 5, "heads": 11})
        self.assertEqual([group["key"] for group in rooms[1]["groups"]], ["barren_mothers", "lambs_0_45"])
        self.assertEqual([group["key"] for group in rooms[5]["groups"]], ["lambs_0_45", "pregnant_mothers"])
        checks = {row["key"]: row for row in saved["checks"]}
        self.assertEqual((checks["feeding_left"]["available"], checks["feeding_left"]["required"]), (20, 2.1))
        self.assertEqual((checks["nursery_3_feeding"]["available"], checks["nursery_3_feeding"]["required"]), (10, 1.65))

    def test_rejects_adult_placement_in_nursery(self):
        payload = self.request_body()
        payload["layout"]["allocations"][0]["section"] = 3
        response = self.client.post(reverse("veterinary:barn_calculator_calculate"), payload, content_type="application/json")
        self.assertEqual(response.status_code, 400, response.content)
