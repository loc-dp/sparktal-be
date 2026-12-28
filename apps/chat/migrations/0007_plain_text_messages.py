import re

from django.db import migrations
from django.db.models import Q

BATCH = 500
FIELDS = ("body", "quote_source", "quote_text")
# All that `nh3` writes for a text. One pass, so what was typed as `&lt;` does not become `<`.
ENTITY = re.compile("&(?:amp|lt|gt|nbsp);")
CHARACTERS = {"&amp;": "&", "&lt;": "<", "&gt;": ">", "&nbsp;": "\u00a0"}


def entities_to_text(apps, schema_editor) -> None:
    """Messages were stored with the entities `nh3` writes, and shown with them. They are plain
    text now. Only people's messages went through it. In one transaction: a second pass over the
    same row would turn back what its author typed."""
    database = schema_editor.connection.alias
    Message = apps.get_model("chat", "Message")
    holding = Q()
    for field in FIELDS:
        holding |= Q(**{f"{field}__contains": "&"})
    rows = Message.objects.using(database).filter(holding, kind="user").only("pk", *FIELDS)

    changed = []
    for message in rows.order_by("pk").iterator(chunk_size=BATCH):
        before = [getattr(message, field) for field in FIELDS]
        after = [ENTITY.sub(lambda found: CHARACTERS[found[0]], text) for text in before]
        if after == before:
            continue
        for field, text in zip(FIELDS, after, strict=True):
            setattr(message, field, text)
        changed.append(message)
        if len(changed) == BATCH:
            Message.objects.using(database).bulk_update(changed, FIELDS)
            changed = []
    if changed:
        Message.objects.using(database).bulk_update(changed, FIELDS)


class Migration(migrations.Migration):
    dependencies = [
        ("chat", "0006_channel_last_message_index"),
    ]

    operations = [
        migrations.RunPython(entities_to_text, migrations.RunPython.noop),
    ]
