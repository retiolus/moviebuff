from django.db import migrations


def fill(apps, schema_editor):
    """Say where the reports kept before carry came from, and whether they went on.

    A report with a sender came from another server; one passed on was sent at
    filing by a member who asked for it, words and all.
    """
    FediReport = apps.get_model("fedi", "FediReport")
    FediReport.objects.exclude(sent_by="").update(origin="server")
    FediReport.objects.filter(forwarded=True).update(forward="sent", comment_shared=True)


def unfill(apps, schema_editor):
    """Say again which reports went on, in the one field that said it before."""
    FediReport = apps.get_model("fedi", "FediReport")
    FediReport.objects.filter(forward__in=["sent", "pending"]).update(forwarded=True)


class Migration(migrations.Migration):
    dependencies = [("fedi", "0071_reports_categories_copies")]

    operations = [migrations.RunPython(fill, unfill)]
