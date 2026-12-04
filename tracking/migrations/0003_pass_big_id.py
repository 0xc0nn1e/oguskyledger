from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('tracking', '0002_pass_idx_passes_last_seen')]

    operations = [
        migrations.AlterField(
            model_name='pass',
            name='pass_id',
            field=models.BigAutoField(primary_key=True, serialize=False),
        ),
    ]
