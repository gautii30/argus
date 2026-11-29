from pathlib import Path

from alembic.config import Config
from sqlalchemy import inspect

from alembic import command
from argus_api.config import get_settings
from argus_api.db import engine

ROOT = Path(__file__).resolve().parents[3]


def upgrade_to_head() -> None:
    """Apply Alembic migrations; refuse schemas that were created without them."""
    tables = set(inspect(engine).get_table_names())
    if "projects" in tables and "alembic_version" not in tables:
        raise RuntimeError(
            f"{get_settings().database_url} was created without migrations. Move that database "
            "aside (it holds only demo fixtures) and rerun."
        )
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "alembic"))
    command.upgrade(config, "head")
