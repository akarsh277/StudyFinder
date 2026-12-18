import logging
import os
import time
from contextlib import contextmanager
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker, declarative_base
from config import DATABASE_URL

logger = logging.getLogger(__name__)

db_url = DATABASE_URL
if db_url.startswith("postgres://"):
    db_url = db_url.replace("postgres://", "postgresql+psycopg2://", 1)
elif db_url.startswith("postgresql://") and not db_url.startswith("postgresql+"):
    db_url = db_url.replace("postgresql://", "postgresql+psycopg2://", 1)

is_explicit_db_url = bool(os.getenv("DATABASE_URL"))
allow_sqlite_fallback = os.getenv("ALLOW_SQLITE_FALLBACK", "").lower() in ("1", "true", "yes")

engine_kwargs = {}
if db_url.startswith("sqlite"):
    engine_kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
else:
    engine_kwargs["pool_pre_ping"] = True
    engine_kwargs["pool_recycle"] = 300
    engine_kwargs["connect_args"] = {"connect_timeout": 15}

max_attempts = 5 if (is_explicit_db_url and not db_url.startswith("sqlite")) else 3
connected = False
last_error = None
for attempt in range(1, max_attempts + 1):
    try:
        test_engine = create_engine(db_url, **engine_kwargs)
        with test_engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        engine = test_engine
        logger.info("Connected to database successfully.")
        connected = True
        break
    except Exception as e:
        last_error = e
        logger.warning(f"Connection attempt {attempt}/{max_attempts} to DATABASE_URL failed: {e}")
        if attempt < max_attempts:
            backoff = min(2 ** (attempt - 1), 8) if max_attempts > 3 else 1
            time.sleep(backoff)

if not connected:
    if is_explicit_db_url and not db_url.startswith("sqlite") and not allow_sqlite_fallback:
        raise RuntimeError(
            f"Could not connect to configured DATABASE_URL after {max_attempts} attempts: {last_error}"
        )
    logger.warning("Could not connect to configured DATABASE_URL. Falling back to SQLite studyfind.db.")
    fallback_url = "sqlite:///studyfind.db"
    engine = create_engine(fallback_url, connect_args={"check_same_thread": False, "timeout": 30})
    @event.listens_for(engine, "connect")
    def set_sqlite_pragma(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.close()
elif db_url.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def set_sqlite_pragma(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.close()

# expire_on_commit=False allows accessing attributes after session closes
SessionLocal = sessionmaker(autocommit=False, autoflush=False, expire_on_commit=False, bind=engine)
Base = declarative_base()


def check_db_health() -> bool:
    """Verify database connectivity with a lightweight query."""
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True
    except Exception as e:
        logger.warning(f"Database health check failed: {e}")
        return False


@contextmanager
def get_db():
    """Provide a transactional scope around a series of operations."""
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception as e:
        session.rollback()
        logger.error(f"Database session error: {e}")
        raise
    finally:
        session.close()
