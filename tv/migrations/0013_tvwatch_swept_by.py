"""Record which mark swept a tick in, rather than inferring it from a date.

Written whole rather than generated: the mirror applies a migration within
seconds of it appearing.
"""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tv", "0012_tvwatchsession")]

    operations = [
        migrations.AddField(
            model_name="tvwatch",
            name="swept_by",
            field=models.ForeignKey(
                blank=True,
                editable=False,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="swept",
                to="tv.tvwatch",
            ),
        ),
    ]
