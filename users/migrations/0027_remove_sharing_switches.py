from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("users", "0026_release_alerts")]

    operations = [
        migrations.RemoveField(model_name="userprofile", name="fedi_rating_review"),
        migrations.RemoveField(model_name="userprofile", name="fedi_watched"),
        migrations.RemoveField(model_name="userprofile", name="fedi_watchlist"),
    ]
