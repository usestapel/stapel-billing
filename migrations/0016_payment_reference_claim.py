"""The reference claim (``PaymentReferenceClaim``): one holder per reference.

Expand-only: one new table, nothing on an existing one changes. The previous
release does not know the table and keeps inserting payments without a claim;
a claim it leaves behind when it ends a payment is collected by the next
payment that needs the reference.
"""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('billing', '0015_refund_submitted'),
    ]

    operations = [
        migrations.CreateModel(
            name='PaymentReferenceClaim',
            fields=[
                ('id', models.BigAutoField(primary_key=True, serialize=False)),
                ('reference_type', models.CharField(max_length=64)),
                ('reference_key', models.CharField(max_length=255)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('payment', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='reference_claims', to='billing.payment')),
            ],
            options={
                'db_table': 'billing_payment_reference_claim',
                'constraints': [models.UniqueConstraint(fields=('reference_type', 'reference_key'), name='billing_payment_reference_claim_unique')],
            },
        ),
    ]
