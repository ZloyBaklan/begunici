from pathlib import Path
from time import sleep
from django.core.management.base import BaseCommand
from django.db import close_old_connections
from begunici.app_types.public_site.catalog_sync import prune_pending


class Command(BaseCommand):
    help = "Remove expired unpublished photos and expired replay nonces."

    def add_arguments(self, parser):
        parser.add_argument("--watch", action="store_true")

    def handle(self, *args, **options):
        while True:
            if options["watch"]:
                close_old_connections()
            prune_pending()
            if not options["watch"]:
                return
            Path("/tmp/cleanup.success").touch()
            sleep(3600)
