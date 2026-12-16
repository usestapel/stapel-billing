"""The polling tail and its evidence (``payments.poll_payments``).

Payment.poll_tail_at / .poll_gave_up_at and PaymentRefund.next_check_at /
.poll_gave_up_at. Expand-only: four nullable columns, no default, no index
(no table rewrite, no lock beyond the catalogue update). The previous release
does not know them and keeps inserting rows with NULL there; a refund with a
NULL schedule is polled by its age, as before.
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('billing', '0013_payment_status_change_actor'),
    ]

    operations = [
        migrations.AddField(
            model_name='payment',
            name='poll_tail_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='payment',
            name='poll_gave_up_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='paymentrefund',
            name='next_check_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='paymentrefund',
            name='poll_gave_up_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
