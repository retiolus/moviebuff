"""Record whether a standing was counted or typed.

Nothing derived a standing before this, so every row already in the table was set
by hand and the default is right for all of them.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tv", "0010_tv_watchlist_and_progress")]

    operations = [
        migrations.AddField(
            model_name="tvprogress",
            name="derived",
            field=models.BooleanField(default=False),
        ),
    ]
