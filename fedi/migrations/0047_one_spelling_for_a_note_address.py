from django.db import migrations

from fedi.utils import normalize_ap_id


def respell(apps, schema_editor):
    """File every activity under the normalized spelling of its note's address.

    The column was written as the peer minted the id, and every table joined to
    it (replies, peers' likes, our marks) was written normalized. NeoDB mints
    ids with a slash on the end, so none of its posts matched anything filed
    under them. Only the rows that differ are touched.
    """
    for model_name in ("FediRemoteActivity", "FediActivity"):
        model = apps.get_model("fedi", model_name)
        for row in model.objects.exclude(object_id="").only("id", "object_id").iterator():
            spelled = normalize_ap_id(row.object_id)
            if spelled != row.object_id:
                model.objects.filter(pk=row.pk).update(object_id=spelled)


class Migration(migrations.Migration):
    dependencies = [
        ("fedi", "0046_when_a_farewell_was_last_tried"),
    ]

    operations = [migrations.RunPython(respell, migrations.RunPython.noop)]
