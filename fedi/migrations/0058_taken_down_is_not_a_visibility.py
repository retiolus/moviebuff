from django.db import migrations


def say_who_it_was_for(apps, schema_editor):
    """Give a post taken down before visibilities existed the one it was published with.

    Its visibility was overwritten with ``deleted``, which ``deleted_at`` says on
    its own. Every post went out in public then, and who may be told that one is
    gone is whoever could read it.
    """
    activity = apps.get_model("fedi", "FediActivity")
    activity.objects.filter(visibility="deleted").update(visibility="public")


class Migration(migrations.Migration):
    dependencies = [("fedi", "0057_the_keys_peers_sign_with")]

    operations = [migrations.RunPython(say_who_it_was_for, migrations.RunPython.noop)]
