from django.db import migrations

TABLE = "token_blacklist_outstandingtoken"


def _replace_user_constraint(schema_editor, on_delete):
    connection = schema_editor.connection
    if connection.vendor != "postgresql":
        return
    with connection.cursor() as cursor:
        constraints = connection.introspection.get_constraints(cursor, TABLE)
    name = next(
        name for name, info in constraints.items()
        if info["foreign_key"] and info["columns"] == ["user_id"]
    )
    quote = schema_editor.quote_name
    schema_editor.execute(
        f"ALTER TABLE {quote(TABLE)} DROP CONSTRAINT {quote(name)}, "
        f"ADD CONSTRAINT {quote(name)} FOREIGN KEY (user_id) "
        f"REFERENCES accounts_app_customuser (id) {on_delete} DEFERRABLE INITIALLY DEFERRED"
    )


def detach_on_delete(apps, schema_editor):
    _replace_user_constraint(schema_editor, "ON DELETE SET NULL")


def restore_default(apps, schema_editor):
    _replace_user_constraint(schema_editor, "")


class Migration(migrations.Migration):
    """
    Django sets the user of a token to NULL itself when an account is deleted. An older image
    does not know the token table, so after a rollback deleting accounts would fail on the
    foreign key. The database therefore does the same on its own.
    """

    dependencies = [
        ("accounts_app", "0002_customuser_is_demo"),
        ("token_blacklist", "0013_alter_blacklistedtoken_options_and_more"),
    ]

    operations = [migrations.RunPython(detach_on_delete, restore_default)]
