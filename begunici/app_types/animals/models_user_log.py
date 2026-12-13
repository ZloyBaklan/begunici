from django.db import models
from django.contrib.auth.models import User
from django.utils import timezone
import pytz


class LogQuerySet(models.QuerySet):
    def bulk_create(self, objs, *args, **kwargs):
        # Django bypasses save() when writing several business events together.
        objs = list(objs)
        for event in objs:
            event._prepare_entry()
        return super().bulk_create(objs, *args, **kwargs)


class UserActionLog(models.Model):
    """
    Модель для логирования всех действий пользователей
    """
    user = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        verbose_name="Пользователь"
    )
    actor_id = models.BigIntegerField(null=True, editable=False)
    actor_name = models.CharField(max_length=150, null=True, editable=False)
    objects = LogQuerySet.as_manager()
    action_type = models.CharField(
        max_length=50,
        verbose_name="Тип действия"
    )
    object_type = models.CharField(
        max_length=50,
        verbose_name="Тип объекта",
        null=True,
        blank=True
    )
    object_id = models.CharField(
        max_length=100,
        verbose_name="ID объекта",
        null=True,
        blank=True
    )
    description = models.TextField(
        verbose_name="Описание действия"
    )
    timestamp = models.DateTimeField(
        default=timezone.now,
        verbose_name="Время действия"
    )
    ip_address = models.GenericIPAddressField(
        null=True,
        blank=True,
        verbose_name="IP адрес"
    )
    additional_data = models.JSONField(
        null=True,
        blank=True,
        verbose_name="Дополнительные данные"
    )

    class Meta:
        verbose_name = "Лог действий пользователя"
        verbose_name_plural = "Логи действий пользователей"
        ordering = ['-timestamp']

    def _prepare_entry(self):
        if not self._state.adding:
            return
        if self.user_id is not None:
            self.actor_id = self.user_id
            self.actor_name = self.user.get_username()
        # A pair of valid parent tags or a catalogue name can exceed the
        # legacy ID column. Keep the full identifier for display and search.
        limit = self._meta.get_field("object_id").max_length
        value = str(self.object_id or "")
        if len(value) > limit:
            self.additional_data = {**(self.additional_data or {}), "full_object_id": value}
            self.object_id = value[:limit - 1] + "…"

    def save(self, *args, **kwargs):
        self._prepare_entry()
        return super().save(*args, **kwargs)

    @property
    def author_label(self):
        # Imported legacy events may have only the original foreign key.
        return self.actor_name or (self.user.get_username() if self.user_id else "Удалённый пользователь")

    def __str__(self):
        moscow_tz = pytz.timezone('Europe/Moscow')
        moscow_time = self.timestamp.astimezone(moscow_tz)
        return f"{self.author_label} - {self.action_type} - {moscow_time.strftime('%d.%m.%Y %H:%M:%S')}"

    def get_moscow_time(self):
        """Возвращает время в московском часовом поясе"""
        moscow_tz = pytz.timezone('Europe/Moscow')
        return self.timestamp.astimezone(moscow_tz)
