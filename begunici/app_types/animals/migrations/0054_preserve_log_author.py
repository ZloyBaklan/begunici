from django.conf import settings
from django.db import migrations, models


def snapshot_existing_authors(apps, schema_editor):
    db = schema_editor.connection.alias
    user = apps.get_model(settings.AUTH_USER_MODEL)
    usernames = user.objects.using(db).filter(pk=models.OuterRef("user_id")).values("username")
    apps.get_model("animals", "UserActionLog").objects.using(db).filter(
        user_id__isnull=False,
    ).update(actor_id=models.F("user_id"), actor_name=models.Subquery(usernames))


def require_original_users(apps, schema_editor):
    db = schema_editor.connection.alias
    logs = apps.get_model("animals", "UserActionLog").objects.using(db)
    if logs.filter(user_id__isnull=True).exists():
        raise RuntimeError(
            "В журнале есть записи без учётной записи автора. "
            "Для отката используйте проверенную копию базы до обновления."
        )


class Migration(migrations.Migration):
    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("animals", "0053_retire_daily_transfer_numbers"),
    ]

    operations = [
        migrations.AlterField(
            model_name="useractionlog", name="user",
            field=models.ForeignKey(
                to=settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
                verbose_name="Пользователь",
            ),
        ),
        migrations.AddField(
            model_name="useractionlog", name="actor_id",
            field=models.BigIntegerField(null=True, editable=False),
        ),
        migrations.AddField(
            model_name="useractionlog", name="actor_name",
            field=models.CharField(max_length=150, null=True, editable=False),
        ),
        migrations.RunPython(snapshot_existing_authors, require_original_users),
    ]
