from alembic import context
from sqlalchemy import create_engine

from nuruiq_engine.config import get_settings
from nuruiq_engine.models import Base

engine = create_engine(get_settings().database_url)
with engine.connect() as connection:
    context.configure(connection=connection, target_metadata=Base.metadata, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()
