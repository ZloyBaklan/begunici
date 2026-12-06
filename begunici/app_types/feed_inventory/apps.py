from django.apps import AppConfig


class FeedInventoryConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "begunici.app_types.feed_inventory"
    verbose_name = "Корма и сено"

    def ready(self):
        from . import calendar_invalidation  # noqa: F401
