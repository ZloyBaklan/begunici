import logging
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
            try:
                if refresh_calendar():
                    logger.info("Feed calendar snapshots updated")
            except Exception:
                logger.exception("Could not refresh feed calendar; will retry")
            sleep(60)
