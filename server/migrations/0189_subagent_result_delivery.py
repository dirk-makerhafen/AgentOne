from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('server', '0188_add_scope_local_only_policy'),
    ]

    operations = [
        migrations.AlterField(
            model_name='message',
            name='message_type',
            field=models.CharField(choices=[('default', 'Default'), ('user_chat', 'User Chat'), ('assistant_message', 'Assistant Message'), ('tool_response', 'Tool Response'), ('system_notice', 'System Notice'), ('compaction', 'Compaction'), ('reflection', 'Reflection'), ('info', 'Info'), ('bootstrap', 'Bootstrap'), ('subagent_result', 'Subagent Result')], db_index=True, default='default', max_length=61),
        ),
        migrations.RemoveField(
            model_name='settingsmodel',
            name='subagentResultDelivery',
        ),
    ]
