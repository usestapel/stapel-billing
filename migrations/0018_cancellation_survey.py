"""The cancellation survey (``CancellationSurvey``).

Expand-only: one new table, nothing on an existing one changes. The previous
release does not know the table and leaves it empty.
"""

import django.db.models.deletion
import uuid
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('billing', '0017_erasure_salt_and_release'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='CancellationSurvey',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('plan', models.CharField(help_text='Plan slug of the subscription when it was cancelled.', max_length=16)),
                ('reason', models.CharField(help_text='Reason code from CANCEL_SURVEY_REASONS.', max_length=64)),
                ('comment', models.TextField(blank=True, default='')),
                ('idempotency_key', models.CharField(blank=True, default='', help_text="The client's key for this cancel, if it sent one.", max_length=255)),
                ('cancelled_at', models.DateTimeField(help_text='When the cancellation was requested.')),
                ('user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='cancellation_surveys', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'db_table': 'billing_cancellation_survey',
                'indexes': [models.Index(fields=['user', '-cancelled_at'], name='billing_can_user_id_0f5bc8_idx')],
            },
        ),
    ]
