"""Payment.recipient_name and Payment.desk_ref: who was paid, through which
desk, frozen at creation; Payment.desk_changed_at and
PaymentRefund.desk_changed_at: evidence that a desk mismatch was seen and the
object has not been measured through its desk since; Payment.desk_notified_at:
the review-fact rate limit (all three nullable, no default needed).

Expand-only: two columns with a constant database default '' (no table
rewrite on PostgreSQL 11+), kept after the migration so the previous
release, which does not know the columns, can still insert rows during a
rolling deploy. Existing rows read as blank = not recorded; no backfill —
the configuration at upgrade time is not what those payments were made
under.
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('billing', '0011_reference_payments'),
    ]

    operations = [
        migrations.AddField(
            model_name='payment',
            name='recipient_name',
            field=models.CharField(blank=True, db_default='', default='', max_length=255),
        ),
        migrations.AddField(
            model_name='payment',
            name='desk_ref',
            field=models.CharField(blank=True, db_default='', default='', max_length=64),
        ),
        migrations.AddField(
            model_name='payment',
            name='desk_changed_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='payment',
            name='desk_notified_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='paymentrefund',
            name='desk_changed_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
