import pytest

from preflight.persistence import load_database_url


@pytest.mark.parametrize("scheme", ["postgres", "postgresql", "postgresql+asyncpg"])
def test_normalizes_database_url_and_redacts_password(monkeypatch, scheme):
    monkeypatch.setenv(
        "DATABASE_URL", f"{scheme}://user:private%40value@[::1]:5432/app?ssl=require"
    )
    url = load_database_url()
    assert url.drivername == "postgresql+asyncpg"
    assert (url.host, url.port, url.database) == ("::1", 5432, "app")
    assert url.password == "private@value"
    assert "private" not in str(url) and "private" not in repr(url)


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "not-a-url/private-value",
        "sqlite:///:memory:",
        "postgresql://user:private-value@localhost:not-a-port/app",
        "postgresql://user:private-value@localhost:0/app",
        "postgresql://user:private-value@localhost",
        "postgresql://user:private-value@localhost/app#fragment",
        "postgresql://user:private-value@localhost/app?host=other",
        "postgresql://user:private-value@localhost/app?ssl=require&ssl=disable",
        "postgresql://user:private-value@localhost/app?ssl=unknown",
        "postgresql://user:private-value%@localhost/app",
    ],
)
def test_rejects_unsafe_database_url_without_echoing_value(monkeypatch, value):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    if value is not None:
        monkeypatch.setenv("DATABASE_URL", value)
    with pytest.raises(ValueError, match="DATABASE_URL") as error:
        load_database_url()
    assert "private-value" not in str(error.value)
