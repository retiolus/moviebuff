from django.db import migrations
from django.db.models import F, Value
from django.db.models.functions import Replace

# A browser submits a textarea's line breaks as CRLF and the forms keep them as LF:
# a row holding CRLF never compares equal to the same text posted again, so saving
# it unchanged would move its clock and publish it again. Rewritten in place: what
# the list says is the same (its post carries LF), so neither its clock nor its
# post moves.
TYPED = (("List", "description"), ("ListEntry", "note"))


def one_line_break(apps, schema_editor):
    for model_name, field in TYPED:
        model = apps.get_model("lists", model_name)
        as_lf = Replace(Replace(F(field), Value("\r\n"), Value("\n")), Value("\r"), Value("\n"))
        model.objects.filter(**{f"{field}__contains": "\r"}).update(**{field: as_lf})


class Migration(migrations.Migration):
    dependencies = [
        ("lists", "0004_a_description_has_a_limit"),
    ]

    operations = [
        migrations.RunPython(one_line_break, migrations.RunPython.noop),
    ]
