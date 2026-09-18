"""Fix tag field to contain only catalogue entry for NeoDB compatibility.

Commit a7b9f99 added hashtags to the tag field, which caused NeoDB peers
(like eggplant.place) to fail to recognise notes as film/TV marks.

NeoDB expects a single catalogue tag (Movie/TVShow/TVSeason/TVEpisode) per
note. When multiple tags are present, NeoDB may drop the post whole.

This migration cleans up existing activities by:
1. Keeping only the first catalogue-type tag (Movie, TVShow, TVSeason, TVEpisode)
2. Removing hashtag entries from the tag field
3. Preserving the tag field as a list with a single catalogue entry

Hashtags remain in the note's content as HTML links, so they are still
accessible. This restores the behaviour before a7b9f99.

The migration uses bulk_update for efficiency and processes in batches
to avoid memory issues on large instances.
"""

from django.db import migrations

CATALOGUE_TYPES = frozenset({"Movie", "TVShow", "TVSeason", "TVEpisode"})
BATCH_SIZE = 500


def _clean_payload(payload):
    """Clean the tag field in a payload to contain only catalogue entry.
    
    Returns the cleaned payload or None if no cleaning was needed.
    """
    obj = payload.get("object")
    if not isinstance(obj, dict):
        return None  # No cleaning needed

    tags = obj.get("tag")
    if not isinstance(tags, list):
        # If tag is a single dict, it's already fine (NeoDB format)
        if isinstance(tags, dict) and tags.get("type") in CATALOGUE_TYPES:
            return None
        return None

    # Find the first catalogue tag
    first_catalogue_tag = None
    for tag in tags:
        if isinstance(tag, dict) and tag.get("type") in CATALOGUE_TYPES:
            first_catalogue_tag = tag
            break

    if first_catalogue_tag is None:
        # No catalogue tag found, nothing to clean
        return None

    # Check if there are non-catalogue tags (hashtags)
    has_hashtags = any(
        isinstance(tag, dict) and tag.get("type") == "Hashtag"
        for tag in tags
    )
    
    if not has_hashtags and len(tags) == 1:
        # Already clean, nothing to do
        return None

    # Build new payload with cleaned tag
    new_obj = {**obj, "tag": [first_catalogue_tag]}
    return {**payload, "object": new_obj}


def clean_neodb_tags(apps, schema_editor):
    """Clean tag field for all FediActivity objects in batches."""
    for model_name in ("FediActivity", "FediRemoteActivity"):
        model = apps.get_model("fedi", model_name)
        
        batch = []
        
        # Get all rows with tag field that might need cleaning
        for row in model.objects.filter(
            payload__object__tag__isnull=False
        ).iterator(chunk_size=BATCH_SIZE):
            if not row.payload:
                continue
                
            cleaned = _clean_payload(row.payload)
            if cleaned is not None:
                batch.append((row, cleaned))
                
            if len(batch) >= BATCH_SIZE:
                # Update batch
                for row, cleaned_payload in batch:
                    row.payload = cleaned_payload
                model.objects.bulk_update(
                    [r for r, _ in batch], 
                    ["payload"],
                    batch_size=BATCH_SIZE
                )
                batch.clear()
        
        # Update remaining rows in final batch
        if batch:
            for row, cleaned_payload in batch:
                row.payload = cleaned_payload
            model.objects.bulk_update(
                [r for r, _ in batch], 
                ["payload"],
                batch_size=BATCH_SIZE
            )


def noop_reverse(apps, schema_editor):
    """Reverse is a no-op since we're only cleaning data, not changing schema."""
    pass


class Migration(migrations.Migration):
    dependencies = [("fedi", "0046_when_a_farewell_was_last_tried")]

    operations = [
        migrations.RunPython(clean_neodb_tags, noop_reverse),
    ]
