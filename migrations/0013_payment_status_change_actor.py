"""PaymentStatusChange.actor and .note: who resolved a review and why
(``payments.resolve_review``).

Expand-only: two columns with a constant database default '' (no table
rewrite on PostgreSQL 11+), kept after the migration so the previous
release, which does not know the columns, can still insert history rows
during a rolling deploy. Existing rows read as blank = written by the
provider or by billing.
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('billing', '0012_payment_recipient_snapshot'),
    ]

    operations = [
        migrations.AddField(
            model_name='paymentstatuschange',
            name='actor',
            field=models.CharField(blank=True, db_default='', default='', max_length=64),
        ),
        migrations.AddField(
            model_name='paymentstatuschange',
            name='note',
            field=models.CharField(blank=True, db_default='', default='', max_length=255),
        ),
    ]
