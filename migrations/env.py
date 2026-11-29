from alembic import context

from app.core.config import Config
from app.platform.database.schema import metadata
from app.platform.database.store import create_engine

if context.is_offline_mode():
    context.configure(
        url=Config().database_url, target_metadata=metadata, literal_binds=True
    )
    with context.begin_transaction():
        context.run_migrations()
else:
    with create_engine(Config().database_url).connect() as connection:
        context.configure(connection=connection, target_metadata=metadata)
        with context.begin_transaction():
            context.run_migrations()
