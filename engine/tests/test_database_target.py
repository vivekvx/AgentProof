import pytest
from conftest import require_test_database


@pytest.mark.parametrize(
    "target",
    [
        "postgresql://agentproof:synthetic@127.0.0.1:55432/agentproof",
        "postgresql://agentproof:synthetic@127.0.0.1:55432/postgres",
        "postgresql://agentproof:synthetic@127.0.0.1:55432/agentproof_backup_test",
        "postgresql://agentproof:synthetic@127.0.0.1:55432/",
        "not a connection string",
    ],
)
def test_non_test_target_fails_before_connection(monkeypatch, target):
    def unexpected_connection(*_args, **_kwargs):
        raise AssertionError("connected before validating target")

    monkeypatch.setattr("conftest.psycopg.connect", unexpected_connection)
    with pytest.raises(ValueError, match="TEST_DATABASE_URL|invalid"):
        require_test_database(target)


def test_fixture_checks_target_before_migration(monkeypatch):
    monkeypatch.setenv(
        "TEST_DATABASE_URL", "postgresql://agentproof:synthetic@localhost/agentproof"
    )

    def unexpected_migration(*_args, **_kwargs):
        raise AssertionError("migrated the non-test database")

    monkeypatch.setattr("conftest.migrate", unexpected_migration)
    from conftest import dsn

    with pytest.raises(ValueError, match="TEST_DATABASE_URL"):
        dsn.__wrapped__()
