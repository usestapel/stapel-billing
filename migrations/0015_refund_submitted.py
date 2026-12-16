"""Whether a refund was ever sent (``PaymentRefund.submitted``).

Expand-only: one nullable column, no default, no index (no table rewrite, no
lock beyond the catalogue update). Existing rows and rows the previous
release inserts read NULL, which billing takes as "sent": only a row this
release wrote as unsent can be failed by the rejection of its first send.
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('billing', '0014_poll_tail'),
    ]

    operations = [
        migrations.AddField(
            model_name='paymentrefund',
            name='submitted',
            field=models.BooleanField(blank=True, null=True),
        ),
    ]
