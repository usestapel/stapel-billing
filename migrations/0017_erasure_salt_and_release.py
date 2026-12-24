"""The salt of the erasure digests and the operator's releases.

Expand-only: two new tables, nothing on an existing one changes. The previous
release does not know them.
"""

import uuid

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('billing', '0016_payment_reference_claim'),
    ]

    operations = [
        migrations.CreateModel(
            name='ErasureSalt',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('salt', models.CharField(editable=False, max_length=64)),
            ],
            options={'db_table': 'billing_erasure_salt'},
        ),
        migrations.CreateModel(
            name='ErasureRelease',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('row_id', models.UUIDField(help_text='The Subscription or ProviderGrant row the erasure waited for')),
                ('object_digest', models.CharField(max_length=64)),
                ('action', models.CharField(default='release', max_length=16)),
                ('actor', models.CharField(help_text='Who decided: a user id, not an e-mail', max_length=255)),
                ('reason', models.TextField()),
                ('created_at', models.DateTimeField(auto_now_add=True)),
            ],
            options={
                'db_table': 'billing_erasure_release',
                'constraints': [models.UniqueConstraint(fields=('row_id', 'object_digest', 'action'), name='billing_erasure_release_unique')],
            },
        ),
    ]
