from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("feed_inventory", "0005_weekly_consumption")]
    operations = [
        migrations.CreateModel(name="FeedCalendarDay", fields=[
            ("day", models.DateField(primary_key=True, serialize=False)),
            ("barns", models.JSONField(default=list)),
        ]),
        migrations.CreateModel(name="FeedCalendarMonth", fields=[
            ("month", models.DateField(primary_key=True, serialize=False)),
            ("through", models.DateField()),
            ("recorded_days", models.PositiveSmallIntegerField(default=0)),
            ("rows", models.JSONField(default=list)),
        ]),
        migrations.CreateModel(name="FeedCalendarState", fields=[
            ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("dirty_from", models.DateField(null=True)),
            ("built_through", models.DateField(null=True)),
            ("revision", models.PositiveBigIntegerField(default=0)),
        ]),
    ]
