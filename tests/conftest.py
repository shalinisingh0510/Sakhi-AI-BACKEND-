import os
from uuid import uuid4
import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
import pytest

# Never run against a configured application database, even during collection.
dsn = os.environ.get("SAKHI_TEST_DATABASE_URL", "")
params = conninfo_to_dict(dsn)
if (not dsn.startswith("postgresql://") or params.get("host") != "127.0.0.1"
        or params.get("dbname") != "sakhi_test"
        or set(params) - {"host", "port", "user", "password", "dbname"}):
    raise pytest.UsageError("Set SAKHI_TEST_DATABASE_URL to a local 127.0.0.1/sakhi_test PostgreSQL instance with CREATEDB")
params["hostaddr"] = "127.0.0.1"
name = "sakhi_test_" + uuid4().hex
TEST_DB_URL = dsn.rsplit("/", 1)[0] + "/" + name
os.environ.update(SAKHI_DATABASE_URL=TEST_DB_URL, PGHOSTADDR="127.0.0.1",
                  SAKHI_AI_PROVIDER_NAME="rule-based", SAKHI_EMAIL_BACKEND="console")
from psycopg_pool import ConnectionPool
from app.core.middleware import enable_rate_limiting
from app.db.session import init_db, get_engine
from app.db.base import Base
import app.models

enable_rate_limiting(False)

def pytest_sessionstart(session):
    with psycopg.connect(**params, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    init_db(TEST_DB_URL)
    tables = [t for t in Base.metadata.sorted_tables if t.name != "document_chunks"]
    Base.metadata.create_all(get_engine(), tables=tables)

def pytest_sessionfinish(session, exitstatus):
    with psycopg.connect(**params, autocommit=True) as conn:
        conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))

@pytest.fixture(scope="session")
def db_pool_session():
    pool = ConnectionPool(TEST_DB_URL, kwargs={"connect_timeout": 10, "autocommit": True}, check=ConnectionPool.check_connection)
    # Ensure SQLAlchemy also points to the same test DB
    init_db(TEST_DB_URL)
    yield pool
    pool.close()

@pytest.fixture(autouse=True)
def clean_db(db_pool_session):
    with db_pool_session.connection() as conn:
        assert conn.info.dbname == name
        with conn.cursor() as cur:
            cur.execute("""
                SELECT table_name 
                FROM information_schema.tables 
                WHERE table_schema = 'public' 
                AND table_type = 'BASE TABLE'
                AND table_name != 'alembic_version';
            """)
            tables = [row[0] for row in cur.fetchall()]
            if tables:
                # Truncate all tables
                identifiers = sql.SQL(", ").join(map(sql.Identifier, tables))
                cur.execute(sql.SQL("TRUNCATE TABLE {} CASCADE").format(identifiers))

@pytest.fixture
def test_db_url():
    return TEST_DB_URL

import pytest_asyncio

@pytest.fixture
def db():
    from app.db.session import get_session_factory
    with get_session_factory()() as session:
        yield session

@pytest.fixture
def db_session(db):
    return db

@pytest_asyncio.fixture
async def async_client():
    from app.main import app
    from httpx import AsyncClient, ASGITransport
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client

@pytest.fixture
def client_token_factory():
    from app.main import app
    def issue(user):
        return {"access_token": app.state.auth_service._create_session(user).access_token}
    return issue

@pytest.fixture
def admin_token_headers(client_token_factory):
    from app.main import app
    user = app.state.auth_store.create_user(name="Admin", email="admin@test.com", password="testpass123", role="admin")
    return {"Authorization": "Bearer " + client_token_factory(user)["access_token"]}
