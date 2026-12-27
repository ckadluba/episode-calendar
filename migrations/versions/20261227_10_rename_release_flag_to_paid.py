"""Rename the release flag and preferences to paid."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261227_10"
down_revision: str | None = "20261121_09"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_user_settings = sa.table(
    "user_settings",
    sa.column("user_id", sa.Uuid()),
    sa.column("data", sa.JSON()),
)


def _rename_setting_key(old_key: str, new_key: str) -> None:
    bind = op.get_bind()
    rows = bind.execute(sa.select(_user_settings.c.user_id, _user_settings.c.data)).all()
    for user_id, data in rows:
        if not isinstance(data, dict) or old_key not in data:
            continue
        updated = {key: value for key, value in data.items() if key != old_key}
        updated.setdefault(new_key, data[old_key])
        bind.execute(
            sa.update(_user_settings)
            .where(_user_settings.c.user_id == user_id)
            .values(data=updated)
        )


def upgrade() -> None:
    op.alter_column("episode_releases", "preview", new_column_name="paid")
    _rename_setting_key("preview_preferences", "paid_preferences")


def downgrade() -> None:
    _rename_setting_key("paid_preferences", "preview_preferences")
    op.alter_column("episode_releases", "paid", new_column_name="preview")
