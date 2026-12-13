import logging
import os
from pathlib import Path
from time import sleep

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import close_old_connections

from ...calendar_snapshots import refresh_calendar

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Refresh saved feed calendar figures for finished days."

    def add_arguments(self, parser):
        parser.add_argument("--watch", action="store_true", help="Refresh after midnight and poll for dated changes.")

    def handle(self, *args, **options):
        if settings.APP_MODE == "public":
            return
        if not options["watch"]:
            if refresh_calendar():
                self.stdout.write(self.style.SUCCESS("Feed calendar updated."))
            return
        while True:
            close_old_connections()
            marker = Path("/tmp/calendar.success") if os.getenv("SERVICE_PROBE") else None
            try:
                if refresh_calendar():
                    logger.info("Feed calendar snapshots updated")
                if marker:
                    marker.touch()
            except Exception:
                if marker:
                    marker.unlink(missing_ok=True)
                logger.error("Could not refresh feed calendar, retrying in 60 seconds")
            sleep(60)
