from datetime import date, datetime
from decimal import Decimal
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from begunici.app_types.animals.models import Maker, Ram
from begunici.app_types.animals.views import _build_dashboard_plan_payload
from begunici.app_types.veterinary.vet_models import Place, PlaceMovement, Tag, WeightRecord

from . import barn_forecast, barns
from .calendar_snapshots import refresh_calendar
from .dashboard_summary import consumption_totals, historical_summary
from .models import BarnFeedDocument, FeedAudit, FeedCalendarDay, FeedCalendarMonth, FeedNorm, FeedProduct


class FeedCalendarTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser("admin")
        self.client.force_login(self.admin)
        self.hay = FeedProduct.objects.get(name="Сено")
        self.norm = FeedNorm.objects.get(product=self.hay, group="makers")
        self.norm.per_head = 3
        self.norm.save()
        FeedNorm.objects.filter(group="makers").exclude(product=self.hay).update(per_head=0)
        self.place1 = Place.objects.create(sheepfold="Овчарня 1 Отсек 1")
        self.place2 = Place.objects.create(sheepfold="Овчарня 2 Отсек 1")
        self.maker = Maker.objects.create(tag=Tag.objects.create(tag_number="FC01", animal_type="Maker"),
            birth_date=date(2025, 1, 1), place=self.place1, is_manual_dorper=True, dorper_percentage=100)

    def transfer(self, day):
        Maker.objects.filter(pk=self.maker.pk).update(place=self.place2)
        PlaceMovement.objects.create(tag=self.maker.tag, old_place=self.place1, new_place=self.place2,
                                     created_at=timezone.make_aware(datetime(2026, 12, day, 12)))

    def delivery(self, barn, day, amount):
        barns.move(self.admin, barn, "delivery", day,
                   [{"product": self.hay.pk, "amount": str(amount), "packages": "0"}], "Тест", uuid4())

    def test_historical_plan_and_estimate_use_rate_changes_inside_the_month(self):
        with patch("django.utils.timezone.localdate", return_value=date(2026, 12, 2)):
            self.delivery(1, "2026-09-01", 1000)
            self.norm.per_head = 5
            self.norm.save()
            FeedAudit.objects.create(action="Изменены нормы потребления", created_by=self.admin,
                created_at=timezone.make_aware(datetime(2026, 9, 15, 15)),
                data={"changes": [{"product": self.hay.pk, "group": "makers", "before": "3", "after": "5"}]})
            products, fact = historical_summary(date(2026, 9, 1))
            plan = next(row for row in products if row["id"] == self.hay.pk)
            self.assertEqual((plan["daily"], plan["monthly"]), (5, 120))
            self.assertEqual(fact["monthly"][self.hay.pk], 120)
            later = barn_forecast.ration_timeline(1, date(2026, 9, 21), date(2026, 9, 22))
            self.assertEqual(later[date(2026, 9, 21)][self.hay.pk, "makers"], 5)
            self.assertTrue(refresh_calendar())
            saved = FeedCalendarMonth.objects.get(month=date(2026, 9, 1))
            self.assertEqual(next(row for row in saved.rows if row["name"] == "Сено")["plan"], "120")
            response = self.client.get("/", {"feed_plan_month": "2026-09"})
            self.assertContains(response, "История · Сентябрь 2026")
            self.assertContains(response, "В среднем за день")
            self.norm.per_head = 6
            self.norm.save()
            FeedAudit.objects.create(action="Изменены нормы потребления", created_by=self.admin,
                created_at=timezone.make_aware(datetime(2026, 9, 20, 15)),
                data={"changes": [{"product": self.hay.pk, "group": "makers", "before": "5", "after": "6"}]})
            self.assertTrue(refresh_calendar())
            saved.refresh_from_db()
            self.assertEqual(next(row for row in saved.rows if row["name"] == "Сено")["plan"], "130")

    def test_historical_plan_without_delivery_does_not_invent_zero_actual(self):
        _, result = historical_summary(date(2026, 8, 1))
        self.assertFalse(result["has_daily"])
        self.assertFalse(result["has_monthly"])
        current = consumption_totals(date(2026, 12, 2))
        self.assertFalse(current["has_monthly"])

    def test_map_counts_transfer_on_following_day_and_flags_low_stock(self):
        with patch("django.utils.timezone.localdate", return_value=date(2026, 12, 2)):
            self.delivery(1, "2026-12-01", 7)
            self.delivery(2, "2026-12-01", 100)
            self.transfer(2)
            payload = self.client.get(reverse("feed_inventory:barn-data")).json()
        rows = [next(row for row in barn["rows"] if row["id"] == self.hay.pk) for barn in payload["barns"][:2]]
        self.assertEqual([row["weekly_norm"] for row in rows], ["9", "0"])
        self.assertEqual([row["weekly_actual_use"] for row in rows], ["6", "0"])
        self.assertEqual([row["daily_norm"] for row in rows], ["3", "0"])
        self.assertEqual([row["low_balance"] for row in rows], [True, False])
        self.assertEqual([barn["heads"] for barn in payload["barns"][:2]], [0, 1])
        with patch("django.utils.timezone.localdate", return_value=date(2026, 12, 3)):
            payload = self.client.get(reverse("feed_inventory:barn-data")).json()
        rows = [next(row for row in barn["rows"] if row["id"] == self.hay.pk) for barn in payload["barns"][:2]]
        self.assertEqual([row["daily_norm"] for row in rows], ["0", "3"])
        self.assertEqual([row["weekly_norm"] for row in rows], ["9", "3"])
        self.assertEqual([row["weekly_actual_use"] for row in rows], ["6", "3"])

    def test_calendar_replays_backdated_deliveries_and_changes_coverage(self):
        with patch("django.utils.timezone.localdate", return_value=date(2026, 12, 4)):
            self.delivery(1, "2026-12-01", 5)
            self.delivery(2, "2026-12-01", 100)
            self.transfer(2)
            self.assertTrue(refresh_calendar())
            query = {"feed_plan_month": "2026-12", "feed_calendar_day": "2026-12-02"}
            short = self.client.get("/", query)
            self.assertContains(short, "Расход за 02.12.2026")
            self.assertContains(short, 'data-feed-coverage="short"', count=1)
            self.assertContains(short, "<td>3</td><td>2</td><td>1</td>", html=False)
            self.delivery(1, "2026-12-01", 6)
            stale = self.client.get("/", query)
            self.assertContains(stale, "Пересчёт в очереди")
            self.assertContains(stale, 'data-feed-coverage="short"')
            self.assertTrue(refresh_calendar())
            adjusted = self.client.get("/", query)
            self.assertNotContains(adjusted, 'data-feed-coverage="short"')
            self.assertContains(adjusted, "<td>3</td><td>3</td><td>0</td>", html=False)
            covered = self.client.get("/", {"feed_plan_month": "2026-12", "feed_calendar_day": "2026-12-03"})
            self.assertContains(covered, 'data-feed-coverage="covered"', count=1)
            self.assertContains(covered, "<td>3</td><td>3</td><td>0</td>", html=False)
            future = self.client.get("/", {"feed_plan_month": "2026-12", "feed_calendar_day": "2026-12-05"})
            self.assertNotContains(future, "Расход за 05.12.2026")

    def test_calendar_treats_no_ledger_as_unknown_and_uses_reconciliation_as_average(self):
        with patch("django.utils.timezone.localdate", return_value=date(2026, 12, 8)):
            self.delivery(1, "2026-12-01", 50)
            # A genuinely saved day with a plan, but no dated deliveries yet.
            self.assertTrue(refresh_calendar(date(2026, 12, 1)))
            response = self.client.get("/", {"feed_plan_month": "2026-11", "feed_calendar_day": "2026-11-30"})
            self.assertContains(response, "Расход за 30.11.2026")
            self.assertNotContains(response, 'data-feed-coverage="short"')
            self.assertContains(response, "<td>3</td><td>—</td><td>—</td>", html=False)
            BarnFeedDocument.objects.create(barn=1, kind="week", date=date(2026, 12, 6), created_by=self.admin,
                payload={"start": "2026-12-01", "lines": [{"product": self.hay.pk, "amount": "12", "closing": "38"}]})
            self.assertTrue(refresh_calendar())
            response = self.client.get(reverse("feed_inventory:calendar-day"), {"day": "2026-12-02"})
            self.assertContains(response, "Средний расход за подтверждённый период")
            self.assertContains(response, "<td>3</td><td>2</td><td>1</td>", html=False)

    def test_calendar_reads_saved_rows_only_and_finishes_the_day_after_midnight(self):
        with patch("django.utils.timezone.localdate", return_value=date(2026, 12, 4)):
            self.delivery(1, "2026-12-01", 50)
            self.assertTrue(refresh_calendar())
            self.assertFalse(FeedCalendarDay.objects.filter(pk=date(2026, 12, 4)).exists())
            with patch("begunici.app_types.feed_inventory.calendar_snapshots.build_snapshots", side_effect=AssertionError):
                daily = self.client.get(reverse("feed_inventory:calendar-day"), {"day": "2026-12-02"})
                self.assertContains(daily, "<td>3</td><td>3</td><td>0</td>", html=False)
                current = self.client.get(reverse("feed_inventory:calendar-day"), {"day": "2026-12-04"})
                self.assertContains(current, "Итог за сегодня появится после окончания дня.")
                self.assertContains(self.client.get("/"), "Месяц кормового плана")
            self.assertFalse(refresh_calendar())
        with patch("django.utils.timezone.localdate", return_value=date(2026, 12, 5)):
            self.assertTrue(refresh_calendar())
            self.assertTrue(FeedCalendarDay.objects.filter(pk=date(2026, 12, 4)).exists())
            summary = FeedCalendarMonth.objects.get(pk=date(2026, 12, 1))
            self.assertEqual((summary.through, summary.recorded_days), (date(2026, 12, 4), 4))
            hay = next(row for row in summary.rows if row["name"] == "Сено")
            self.assertEqual((hay["plan"], hay["actual_daily"]), ("12", "3"))

    def test_dashboard_actual_is_cumulative_through_each_selected_month(self):
        for label, birth, weight in [("JAN", date(2026, 1, 10), 2), ("FEB", date(2026, 2, 10), 6),
                                     ("DEC", date(2025, 12, 12), 8), ("NOV", date(2026, 11, 12), 10)]:
            tag = Tag.objects.create(tag_number=label, animal_type="Ram")
            Ram.objects.create(tag=tag, birth_date=birth)
            WeightRecord.objects.create(tag=tag, weight=weight, weight_date=birth)
        with patch("django.utils.timezone.localdate", return_value=date(2026, 12, 2)):
            year = _build_dashboard_plan_payload(2026)
            february = _build_dashboard_plan_payload(2026, 2)
            january = _build_dashboard_plan_payload(2026, 1)

        def birth_weight(data):
            return next(row for row in data["parameters"] if row["key"] == "ram_birth_weight")

        self.assertEqual(birth_weight(year)["actual_display"], "6")
        self.assertEqual(year["period_label"], "Фактически накопительно с 01.01.2026 по 02.12.2026")
        self.assertEqual(february["previous_period_label"], "Январь 2026")
        self.assertEqual(birth_weight(february)["previous_actual_display"], "2")
        self.assertEqual(birth_weight(february)["actual_display"], "4")
        self.assertEqual(birth_weight(february)["actual_trend"], "up")
        self.assertTrue(birth_weight(february)["previous_actual_class"].startswith("plan-actual-"))
        self.assertTrue(birth_weight(february)["actual_class"].startswith("plan-actual-"))
        self.assertEqual(january["previous_period_label"], "Декабрь 2025")
        self.assertEqual(birth_weight(january)["previous_actual_display"], "8")

    def test_historical_feed_export_uses_calendar_ledger_and_a4(self):
        with patch("django.utils.timezone.localdate", return_value=date(2026, 12, 5)):
            self.delivery(1, "2026-11-01", 100)
            self.norm.per_head = 5
            self.norm.save()
            FeedAudit.objects.create(action="Изменены нормы потребления", created_by=self.admin,
                created_at=timezone.make_aware(datetime(2026, 11, 15, 15)),
                data={"changes": [{"product": self.hay.pk, "group": "makers", "before": "3", "after": "5"}]})
            self.assertTrue(refresh_calendar())
            historic = self.client.get("/", {"feed_plan_month": "2026-11"})
            self.assertContains(historic, 'id="feed-norms-content" hidden')
            self.assertContains(historic, 'data-feed-rate-from="2026-11-16"')
            self.assertNotContains(historic, "Редактировать потребление")
            self.assertContains(historic, 'plan.xlsx?month=2026-11')
            response = self.client.get(reverse("feed_inventory:export"), {"month": "2026-11"})
            monthly = self.client.get(reverse("feed_inventory:export"))
            yearly = self.client.get(reverse("feed_inventory:export"), {"period": "yearly"})
        for result in (response, monthly, yearly):
            self.assertEqual(result.status_code, 200)
            book = load_workbook(BytesIO(result.content))
            for sheet in book:
                self.assertEqual(str(sheet.page_setup.paperSize), sheet.PAPERSIZE_A4)
                self.assertEqual(sheet.page_setup.fitToWidth, 1)
                self.assertTrue(sheet.sheet_properties.pageSetUpPr.fitToPage)
                self.assertTrue(sheet.print_area)
        archive = load_workbook(BytesIO(response.content), data_only=True)
        self.assertEqual(archive.sheetnames, ["Сводка расхода", "Расход по дням", "Нормы по датам"])
        hay = next(row for row in archive["Сводка расхода"].values if row[0] == "Сено")
        self.assertEqual(hay[2:4], (120, 100))
        dates = [row for row in archive["Расход по дням"].values if row[2] == "Сено" and row[1] == 1]
        self.assertEqual([row[4] for row in dates if row[0].day in (15, 16)], [3, 5])
        self.assertEqual(archive["Расход по дням"].print_title_rows, "$2:$4")
        self.assertEqual(archive["Расход по дням"]["A5"].number_format, "dd.mm.yyyy")
        self.assertEqual(archive["Нормы по датам"]["B5"].number_format, "dd.mm.yyyy")
