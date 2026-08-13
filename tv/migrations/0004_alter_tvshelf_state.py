from django.db import migrations, models


def wishlist_to_watchlist(apps, schema_editor):
    """Rename the shelf standing every member already holds it under.

    The catalogue used to store "wishlist", NeoDB's word; it stores "watchlist"
    now, the word a film uses, and the wire word is translated at the federation
    boundary instead. Existing rows carry the old spelling and are moved over.
    """
    TvShelf = apps.get_model("tv", "TvShelf")
    TvShelf.objects.filter(state="wishlist").update(state="watchlist")


def watchlist_to_wishlist(apps, schema_editor):
    TvShelf = apps.get_model("tv", "TvShelf")
    TvShelf.objects.filter(state="watchlist").update(state="wishlist")


class Migration(migrations.Migration):

    dependencies = [
        ('tv', '0003_tvshelf_activity_tvshelf_ap_object_id_and_more'),
    ]

    operations = [
        migrations.AlterField(
            model_name='tvshelf',
            name='state',
            field=models.CharField(choices=[('watchlist', 'Watchlist'), ('watching', 'Watching'), ('watched', 'Watched'), ('dropped', 'Dropped')], max_length=10),
        ),
        migrations.RunPython(wishlist_to_watchlist, watchlist_to_wishlist),
    ]
