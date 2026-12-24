from sqlalchemy import create_engine
from config import DATABASE_URL

engine = create_engine(
    DATABASE_URL,
    pool_pre_ping=True,
    pool_size=5,
    max_overflow=10,
    pool_recycle=1800
)


def test_connection():

    try:
        with engine.connect() as conn:

            result = conn.exec_driver_sql(
                "SELECT 1"
            )

            print(f"Connected to {engine.dialect.name}")

            return result.scalar()

    except Exception as e:

        raise RuntimeError(
            f"Database connection failed: {e}"
        )