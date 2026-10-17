from django.db import migrations


class Migration(migrations.Migration):
    # After the lists app has copied every row out of these two tables.
    dependencies = [
        ("movies", "0031_a_film_in_each_language"),
        ("lists", "0002_carry_over_movie_lists"),
    ]

    operations = [
        migrations.DeleteModel(name="CustomWatchlistItem"),
        migrations.DeleteModel(name="CustomWatchlist"),
    ]
