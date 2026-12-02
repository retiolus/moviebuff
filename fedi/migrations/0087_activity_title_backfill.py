from django.db import migrations

BATCH = 500


def _number(extension):
    if not isinstance(extension, dict):
        return None
    try:
        return int(extension.get("tmdb_id"))
    except (TypeError, ValueError):
        return None


def file_under_titles(apps, schema_editor):
    """File each of our notes under the film or series its catalogue extension names, then every
    answer under what it answers."""
    FediActivity = apps.get_model("fedi", "FediActivity")
    numbered = {"tmdb_id__isnull": False}
    movies = dict(
        apps.get_model("movies", "Movie").objects.filter(**numbered).values_list("tmdb_id", "pk")
    )
    shows = dict(
        apps.get_model("tv", "TvShow").objects.filter(**numbered).values_list("tmdb_id", "pk")
    )
    notes = FediActivity.objects.filter(payload__object__type="Note").only("pk", "payload")
    filed = []
    for note in notes.iterator(chunk_size=BATCH):
        obj = note.payload.get("object") or {}
        show = shows.get(_number(obj.get("tv")))
        movie = None if show else movies.get(_number(obj.get("movie")))
        if movie or show:
            note.movie_id, note.show_id = movie, show
            filed.append(note)
        if len(filed) >= BATCH:
            FediActivity.objects.bulk_update(filed, ["movie", "show"])
            filed = []
    FediActivity.objects.bulk_update(filed, ["movie", "show"])
    _answers_take_the_title(apps)


def _answers_take_the_title(apps):
    """File each answer held here, of ours or a peer's, under the title of the post it answers."""
    models = [apps.get_model("fedi", name) for name in ("FediActivity", "FediRemoteActivity")]
    posts = {"type__in": ("Create", "Update")}
    titles = {}
    for model in models:
        filed = model.objects.filter(**posts).exclude(movie=None, show=None)
        for note_id, movie, show in filed.values_list("object_id", "movie_id", "show_id"):
            titles.setdefault(note_id, (movie, show))
    for model in models:
        answers = model.objects.filter(**posts, movie=None, show=None).exclude(answers="")
        filed = []
        for answer in answers.only("pk", "answers").iterator(chunk_size=BATCH):
            title = titles.get(answer.answers)
            if title:
                answer.movie_id, answer.show_id = title
                filed.append(answer)
            if len(filed) >= BATCH:
                model.objects.bulk_update(filed, ["movie", "show"])
                filed = []
        model.objects.bulk_update(filed, ["movie", "show"])


class Migration(migrations.Migration):

    dependencies = [
        ("fedi", "0086_activity_title"),
    ]

    operations = [
        migrations.RunPython(file_under_titles, migrations.RunPython.noop),
    ]
