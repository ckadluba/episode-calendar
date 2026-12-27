"""Data-preserving checks for schema migrations."""

import importlib.util
import json
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

MIGRATION_PATH = (
    Path(__file__).resolve().parents[1]
    / "migrations/versions/20261227_10_rename_release_flag_to_paid.py"
)


def _load_migration():
    spec = importlib.util.spec_from_file_location("rename_release_flag_to_paid", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_rename_release_flag_to_paid_preserves_releases_and_settings() -> None:
    migration = _load_migration()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(
            sa.text(
                "CREATE TABLE episode_releases "
                "(id INTEGER PRIMARY KEY, preview BOOLEAN NOT NULL DEFAULT 0)"
            )
        )
        connection.execute(
            sa.text("CREATE TABLE user_settings (user_id TEXT PRIMARY KEY, data JSON NOT NULL)")
        )
        connection.execute(sa.text("INSERT INTO episode_releases (preview) VALUES (1), (0)"))
        insert_settings = sa.text(
            "INSERT INTO user_settings (user_id, data) VALUES (:user_id, :data)"
        ).bindparams(
            user_id="12345678123456781234567812345678",
            data=json.dumps(
                {
                    "series_selection": {"selected": ["s1"], "known": ["s1"]},
                    "preview_preferences": {"joyn": False, "rtlplus": True},
                    "seen_episode_ids": ["e1"],
                }
            ),
        )
        connection.execute(insert_settings)

        context = MigrationContext.configure(connection)
        with Operations.context(context):
            migration.upgrade()

        columns = {row["name"] for row in sa.inspect(connection).get_columns("episode_releases")}
        assert "paid" in columns and "preview" not in columns
        assert connection.execute(
            sa.text("SELECT paid FROM episode_releases ORDER BY id")
        ).scalars().all() == [True, False]
        data = json.loads(
            connection.execute(sa.text("SELECT data FROM user_settings")).scalar_one()
        )
        assert data == {
            "series_selection": {"selected": ["s1"], "known": ["s1"]},
            "paid_preferences": {"joyn": False, "rtlplus": True},
            "seen_episode_ids": ["e1"],
        }

        with Operations.context(context):
            migration.downgrade()

        columns = {row["name"] for row in sa.inspect(connection).get_columns("episode_releases")}
        assert "preview" in columns and "paid" not in columns
        assert connection.execute(
            sa.text("SELECT preview FROM episode_releases ORDER BY id")
        ).scalars().all() == [True, False]
        data = json.loads(
            connection.execute(sa.text("SELECT data FROM user_settings")).scalar_one()
        )
        assert data["preview_preferences"] == {"joyn": False, "rtlplus": True}
        assert "paid_preferences" not in data
