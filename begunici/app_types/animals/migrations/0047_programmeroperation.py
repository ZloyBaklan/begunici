from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("animals", "0046_improving_breed_percentage"),
    ]

    operations = [
        migrations.CreateModel(
            name="ProgrammerOperation",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("action", models.CharField(choices=[("format", "Форматирование"), ("write", "Запись")], max_length=8)),
                ("outcome", models.CharField(
                    choices=[
                        ("pending", "Результат не получен"),
                        ("completed", "Подтверждена"),
                        ("unchanged", "Прежние данные сохранены"),
                        ("uncertain", "Результат не подтверждён"),
                    ],
                    default="pending",
                    max_length=10,
                )),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("finished_at", models.DateTimeField(blank=True, null=True)),
                ("operator", models.CharField(max_length=150)),
                ("chip_uid", models.PositiveBigIntegerField()),
                ("code_before", models.CharField(blank=True, max_length=15)),
                ("rshn_before", models.CharField(blank=True, max_length=11)),
                ("code_after", models.CharField(blank=True, max_length=15)),
                ("rshn_after", models.CharField(blank=True, max_length=11)),
                ("words_before", models.JSONField()),
            ],
            options={"ordering": ["-created_at", "-pk"]},
        ),
    ]
