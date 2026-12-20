import asyncio
import logging
from base64 import b64encode
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from json import dumps
from traceback import format_exception
from uuid import uuid4

import pytest
from sqlalchemy import delete, event, insert, inspect, text, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from preflight.persistence import PostgresRepositoryConfigurationStore, create_session_factory
from preflight.persistence.schema import (
    CredentialRow,
    InstallationRow,
    ProjectRow,
    RepositoryConnectionRow,
)
from preflight.repository_config.encryption import (
    CredentialAuthenticationError,
    CredentialContext,
    CredentialEncryptionService,
    CredentialPlaintext,
    EnvironmentCredentialKeyProvider,
)
from preflight.repository_config.models import (
    CredentialAuthType,
    EncryptedSecret,
    InstallationStatus,
    RepositoryProvider,
)
from preflight.repository_config.resolver import (
    RepositoryBindingMismatch,
    RepositoryCredentialError,
    RepositoryResolver,
    RepositoryUnavailable,
)
from preflight.repository_config.store import (
    RepositoryConfigurationConflict,
    RepositoryConfigurationNotFound,
    RepositoryConfigurationPersistenceError,
    RepositoryConfigurationStore,
)

pytestmark = pytest.mark.anyio

GITHUB = RepositoryProvider.GITHUB
PAT = CredentialAuthType.FINE_GRAINED_PAT
SECRET = EncryptedSecret(b"test ciphertext marker", b"test nonce marker", 1)
REPLACEMENT = EncryptedSecret(b"replacement ciphertext marker", b"replacement nonce marker", 2)
TEST_KEYS = {str(version): b64encode(bytes([version]) * 32).decode() for version in (1, 2)}


@pytest.fixture
def store(engine) -> RepositoryConfigurationStore:
    return PostgresRepositoryConfigurationStore(create_session_factory(engine))


async def credential(store, owner_id, credential_id=None, secret=SECRET):
    return await store.create_credential(
        owner_id, credential_id or uuid4(), provider=GITHUB, auth_type=PAT, secret=secret
    )


def repository(credential_id, project_id="10001"):
    return {
        "jira_project_id": project_id,
        "credential_id": credential_id,
        "provider": GITHUB,
        "repository_owner": "octo-team",
        "repository_name": "octo-repo",
    }


def service(active_version):
    return CredentialEncryptionService(
        EnvironmentCredentialKeyProvider(
            {
                "PREFLIGHT_CREDENTIAL_KEYS": dumps(TEST_KEYS),
                "PREFLIGHT_CREDENTIAL_ACTIVE_KEY_VERSION": str(active_version),
            }
        )
    )


async def test_encrypted_credential_round_trip(engine, store, tenant, caplog):
    caplog.set_level(logging.DEBUG, logger="sqlalchemy.engine")
    plaintext = "synthetic credential for PostgreSQL"
    context = CredentialContext(tenant, uuid4(), GITHUB, PAT)
    encrypted = service(1).encrypt(CredentialPlaintext(plaintext), context)
    await credential(store, tenant, context.credential_id, encrypted)

    reader = PostgresRepositoryConfigurationStore(create_session_factory(engine))
    metadata = await reader.get_credential(tenant, context.credential_id)
    stored = await reader.get_credential_secret(tenant, context.credential_id)
    persisted_context = CredentialContext(
        metadata.owner_id, metadata.credential_id, metadata.provider, metadata.auth_type
    )
    assert stored == encrypted and metadata.key_version == 1
    assert plaintext.encode() not in stored.encrypted_secret
    current = service(2)
    assert current.decrypt(stored, persisted_context).reveal() == plaintext

    other_owner = f"other-{uuid4()}"
    await store.create_installation(other_owner)
    await credential(store, other_owner, context.credential_id, encrypted)
    substituted = await reader.get_credential_secret(other_owner, context.credential_id)
    with pytest.raises(CredentialAuthenticationError):
        current.decrypt(substituted, replace(persisted_context, owner_id=other_owner))

    replacement = current.encrypt(CredentialPlaintext(plaintext), persisted_context)
    updated = await store.replace_credential_secret(
        tenant, context.credential_id, secret=replacement
    )
    assert updated.key_version == 2
    stored = await reader.get_credential_secret(tenant, context.credential_id)
    assert stored == replacement
    assert current.decrypt(stored, persisted_context).reveal() == plaintext
    assert plaintext not in caplog.text
    assert all(key not in caplog.text for key in TEST_KEYS.values())


@pytest.fixture
async def tenant(store):
    owner_id = f"tenant-{uuid4()}"
    await store.create_installation(owner_id)
    await store.register_project(owner_id, "10001")
    return owner_id


async def test_schema_matches_phase_two(engine):
    async with engine.connect() as connection:

        def describe(conn):
            schema = inspect(conn)
            tables = {}
            for table in ("installations", "projects", "credentials", "repository_connections"):
                columns = schema.get_columns(table)
                assert all(not column["nullable"] for column in columns)
                for column in columns:
                    if column["name"] in ("created_at", "updated_at"):
                        assert column["type"].timezone
                        assert column["default"] == "statement_timestamp()"
                tables[table] = (
                    {column["name"]: str(column["type"]) for column in columns},
                    schema.get_pk_constraint(table)["constrained_columns"],
                )
            return tables

        tables = await connection.run_sync(describe)

    timestamps = {"created_at": "TIMESTAMP", "updated_at": "TIMESTAMP"}
    assert tables == {
        "installations": (
            {"owner_id": "TEXT", "status": "TEXT", **timestamps},
            ["owner_id"],
        ),
        "projects": (
            {
                "owner_id": "TEXT",
                "jira_project_id": "TEXT",
                "configuration_version": "BIGINT",
                **timestamps,
            },
            ["owner_id", "jira_project_id"],
        ),
        "credentials": (
            {
                "owner_id": "TEXT",
                "credential_id": "UUID",
                "provider": "TEXT",
                "auth_type": "TEXT",
                "encrypted_secret": "BYTEA",
                "nonce": "BYTEA",
                "key_version": "INTEGER",
                **timestamps,
            },
            ["owner_id", "credential_id"],
        ),
        "repository_connections": (
            {
                "owner_id": "TEXT",
                "connection_id": "UUID",
                "jira_project_id": "TEXT",
                "credential_id": "UUID",
                "provider": "TEXT",
                "repository_owner": "TEXT",
                "repository_name": "TEXT",
                **timestamps,
            },
            ["owner_id", "connection_id"],
        ),
    }


async def test_round_trip_and_credential_reuse(engine, store, caplog):
    caplog.set_level(logging.DEBUG, logger="sqlalchemy.engine")
    owner_id = f"round-trip-{uuid4()}"
    installation = await store.create_installation(owner_id)
    assert installation.status is InstallationStatus.ACTIVE
    assert (await store.get_installation(owner_id)) == installation
    suspended = await store.update_installation_status(
        owner_id, status=InstallationStatus.SUSPENDED
    )
    assert suspended.status is InstallationStatus.SUSPENDED
    assert suspended.created_at == installation.created_at < suspended.updated_at
    assert (await store.get_installation(owner_id)) == suspended

    project = await store.register_project(owner_id, "10001")
    other_project = await store.register_project(owner_id, "10002")
    await store.register_project(owner_id, "10003")
    assert (await store.get_project(owner_id, "10001")) == project
    metadata = await credential(store, owner_id)
    assert metadata.provider is GITHUB and metadata.auth_type is PAT
    assert metadata.key_version == SECRET.key_version
    assert await store.get_credential(owner_id, metadata.credential_id) == metadata
    assert await store.get_credential_secret(owner_id, metadata.credential_id) == SECRET
    assert SECRET.encrypted_secret.decode() not in repr(metadata)
    assert SECRET.nonce.decode() not in repr(metadata)

    first = await store.create_repository_connection(
        owner_id, uuid4(), **repository(metadata.credential_id, project.jira_project_id)
    )
    second = await store.create_repository_connection(
        owner_id, uuid4(), **repository(metadata.credential_id, other_project.jira_project_id)
    )
    recreated = PostgresRepositoryConfigurationStore(create_session_factory(engine))
    assert await recreated.get_repository_connection(owner_id, first.connection_id) == first
    assert await recreated.get_repository_connection_for_project(owner_id, "10002") == second
    with pytest.raises(RepositoryConfigurationConflict, match="already exists"):
        await store.create_repository_connection(
            owner_id, uuid4(), **repository(metadata.credential_id)
        )
    with pytest.raises(RepositoryConfigurationConflict, match="reference"):
        await store.delete_credential(owner_id, metadata.credential_id)

    updated_metadata = await store.replace_credential_secret(
        owner_id, metadata.credential_id, secret=REPLACEMENT
    )
    assert updated_metadata == replace(
        metadata, key_version=2, updated_at=updated_metadata.updated_at
    )
    assert updated_metadata.updated_at > metadata.updated_at
    assert await recreated.get_credential_secret(owner_id, metadata.credential_id) == REPLACEMENT
    assert await recreated.get_repository_connection(owner_id, first.connection_id) == first

    new_credential = await credential(store, owner_id)
    new_repository = repository(new_credential.credential_id, "10003") | {
        "repository_name": "new-repo"
    }
    updated = await store.update_repository_connection(
        owner_id, first.connection_id, **new_repository
    )
    assert updated.jira_project_id == "10003"
    assert updated.repository_name == "new-repo"
    assert updated.credential_id == new_credential.credential_id
    assert updated.created_at == first.created_at < updated.updated_at
    assert await recreated.get_repository_connection_for_project(owner_id, "10003") == updated
    with pytest.raises(RepositoryConfigurationNotFound):
        await store.get_repository_connection_for_project(owner_id, "10001")

    with pytest.raises(RepositoryConfigurationConflict, match="reference"):
        await store.delete_credential(owner_id, metadata.credential_id)
    await store.delete_repository_connection(owner_id, second.connection_id)
    await store.delete_credential(owner_id, metadata.credential_id)
    with pytest.raises(RepositoryConfigurationNotFound):
        await store.get_credential(owner_id, metadata.credential_id)
    with pytest.raises(RepositoryConfigurationNotFound):
        await store.get_repository_connection(owner_id, second.connection_id)
    for secret in (SECRET, REPLACEMENT):
        for value in (secret.encrypted_secret, secret.nonce):
            assert value.decode() not in caplog.text


async def test_credential_metadata_queries_omit_secret_columns(engine, store, tenant):
    statements = []

    def observe_sql(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", observe_sql)
    metadata = await credential(store, tenant)
    await store.get_credential(tenant, metadata.credential_id)
    await store.replace_credential_secret(tenant, metadata.credential_id, secret=REPLACEMENT)

    creation, lookup, replacement = [
        statement for statement in statements if "credentials" in statement
    ]
    for projection in (creation.split("RETURNING")[1], lookup, replacement.split("RETURNING")[1]):
        assert "encrypted_secret" not in projection
        assert "nonce" not in projection


async def test_tenant_scoped_reads_and_writes(store, tenant):
    other = f"other-{uuid4()}"
    missing_owner = f"missing-{uuid4()}"
    await store.create_installation(other, status=InstallationStatus.SUSPENDED)
    metadata = await credential(store, tenant)
    connection = await store.create_repository_connection(
        tenant, uuid4(), **repository(metadata.credential_id)
    )
    for operation, args, kwargs in (
        (store.get_installation, (missing_owner,), {}),
        (store.update_installation_status, (missing_owner,), {"status": InstallationStatus.ACTIVE}),
        (store.get_project, (other, "10001"), {}),
        (store.get_credential, (other, metadata.credential_id), {}),
        (store.get_credential_secret, (other, metadata.credential_id), {}),
        (store.replace_credential_secret, (other, metadata.credential_id), {"secret": REPLACEMENT}),
        (store.delete_credential, (other, metadata.credential_id), {}),
        (store.get_repository_connection, (other, connection.connection_id), {}),
        (store.get_repository_connection_for_project, (other, "10001"), {}),
        (
            store.update_repository_connection,
            (other, connection.connection_id),
            repository(metadata.credential_id),
        ),
        (store.delete_repository_connection, (other, connection.connection_id), {}),
    ):
        with pytest.raises(RepositoryConfigurationNotFound):
            await operation(*args, **kwargs)

    # Jira project IDs and UUIDs can be identical across owners.
    await store.register_project(other, "10001")
    await credential(store, other, metadata.credential_id, REPLACEMENT)
    other_connection = await store.create_repository_connection(
        other,
        connection.connection_id,
        **(repository(metadata.credential_id) | {"repository_name": "other"}),
    )
    assert await store.get_repository_connection_for_project(tenant, "10001") == connection
    assert await store.get_repository_connection_for_project(other, "10001") == other_connection
    assert await store.get_credential_secret(tenant, metadata.credential_id) == SECRET
    assert await store.get_credential_secret(other, metadata.credential_id) == REPLACEMENT
    await store.delete_repository_connection(other, connection.connection_id)
    await store.delete_credential(other, metadata.credential_id)
    assert await store.get_repository_connection(tenant, connection.connection_id) == connection
    assert await store.get_credential(tenant, metadata.credential_id) == metadata


@pytest.mark.parametrize("foreign_reference", ["project", "credential"])
async def test_composite_foreign_keys_reject_cross_tenant_references(
    store, tenant, foreign_reference
):
    other = f"foreign-{uuid4()}"
    await store.create_installation(other)
    await store.register_project(other, "10002")
    own_credential = await credential(store, tenant)
    foreign_credential = await credential(store, other)
    fields = (
        repository(own_credential.credential_id, "10002")
        if foreign_reference == "project"
        else repository(foreign_credential.credential_id)
    )
    with pytest.raises(RepositoryConfigurationConflict, match="reference"):
        await store.create_repository_connection(tenant, uuid4(), **fields)
    connection = await store.create_repository_connection(
        tenant, uuid4(), **repository(own_credential.credential_id)
    )
    with pytest.raises(RepositoryConfigurationConflict, match="reference"):
        await store.update_repository_connection(tenant, connection.connection_id, **fields)
    assert await store.get_repository_connection(tenant, connection.connection_id) == connection


async def test_installation_foreign_keys_and_duplicate_keys(store, tenant):
    with pytest.raises(RepositoryConfigurationConflict, match="reference"):
        await store.register_project("absent", "10001")
    with pytest.raises(RepositoryConfigurationConflict, match="reference"):
        await credential(store, "absent")
    with pytest.raises(RepositoryConfigurationConflict, match="already exists"):
        await store.create_installation(tenant)
    with pytest.raises(RepositoryConfigurationConflict, match="already exists"):
        await store.register_project(tenant, "10001")
    initial = await credential(store, tenant)
    with pytest.raises(RepositoryConfigurationConflict, match="already exists"):
        await credential(store, tenant, initial.credential_id, REPLACEMENT)
    assert await store.get_credential_secret(tenant, initial.credential_id) == SECRET


@pytest.mark.parametrize(
    ("row", "field", "value", "constraint"),
    [
        (InstallationRow, "owner_id", "", "ck_installations_owner"),
        (InstallationRow, "status", "disabled", "ck_installations_status"),
        (ProjectRow, "jira_project_id", "\t", "ck_projects_jira_project"),
        (CredentialRow, "provider", "gitlab", "ck_credentials_provider"),
        (CredentialRow, "auth_type", "classic_pat", "ck_credentials_auth_type"),
        (CredentialRow, "encrypted_secret", b"", "ck_credentials_secret"),
        (CredentialRow, "nonce", b"", "ck_credentials_nonce"),
        (CredentialRow, "key_version", 0, "ck_credentials_key_version"),
        (RepositoryConnectionRow, "provider", "gitlab", "ck_repository_connections_provider"),
        (RepositoryConnectionRow, "repository_name", "", "ck_repository_connections_repo_name"),
        (RepositoryConnectionRow, "repository_owner", " ", "ck_repository_connections_repo_owner"),
    ],
)
async def test_database_check_constraints(engine, store, tenant, row, field, value, constraint):
    metadata = await credential(store, tenant)
    values = {
        InstallationRow: {"owner_id": f"new-{uuid4()}", "status": "active"},
        ProjectRow: {"owner_id": tenant, "jira_project_id": "10002"},
        CredentialRow: {
            "owner_id": tenant,
            "credential_id": uuid4(),
            "provider": "github",
            "auth_type": "fine_grained_pat",
            "encrypted_secret": b"ciphertext",
            "nonce": b"nonce",
            "key_version": 1,
        },
        RepositoryConnectionRow: {
            "owner_id": tenant,
            "connection_id": uuid4(),
            **repository(metadata.credential_id),
        },
    }
    with pytest.raises(IntegrityError, match=constraint):
        async with engine.begin() as connection:
            await connection.execute(insert(row).values(values[row] | {field: value}))


async def test_provider_mismatch_is_rejected_by_the_foreign_key(engine, store, tenant):
    metadata = await credential(store, tenant)
    # Temporarily relax the single-provider check to exercise the FK independently.
    # The failed transaction also rolls back the DDL.
    with pytest.raises(IntegrityError, match="fk_repository_connections_credential"):
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "ALTER TABLE repository_connections "
                    "DROP CONSTRAINT ck_repository_connections_provider"
                )
            )
            await connection.execute(
                insert(RepositoryConnectionRow).values(
                    owner_id=tenant,
                    connection_id=uuid4(),
                    **(repository(metadata.credential_id) | {"provider": "gitlab"}),
                )
            )
    with pytest.raises(IntegrityError, match="ck_repository_connections_provider"):
        async with engine.begin() as connection:
            await connection.execute(
                insert(RepositoryConnectionRow).values(
                    owner_id=tenant,
                    connection_id=uuid4(),
                    **(repository(metadata.credential_id) | {"provider": "gitlab"}),
                )
            )


async def test_concurrent_connections_for_one_project_have_one_winner(engine, store, tenant):
    metadata = await credential(store, tenant)
    first_id, second_id = uuid4(), uuid4()
    fields = repository(metadata.credential_id)
    competing = asyncio.Event()

    def observe_insert(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO repository_connections"):
            competing.set()

    async def compete():
        with pytest.raises(RepositoryConfigurationConflict, match="already exists"):
            await store.create_repository_connection(tenant, second_id, **fields)

    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks, engine.begin() as first:
        await first.execute(
            insert(RepositoryConnectionRow).values(
                owner_id=tenant, connection_id=first_id, **fields
            )
        )
        event.listen(engine.sync_engine, "before_cursor_execute", observe_insert)
        tasks.create_task(compete())
        await competing.wait()

    saved = await store.get_repository_connection_for_project(tenant, "10001")
    assert saved.connection_id == first_id
    with pytest.raises(RepositoryConfigurationNotFound):
        await store.get_repository_connection(tenant, second_id)


async def test_concurrent_credential_delete_and_connection_creation(engine, store, tenant):
    metadata = await credential(store, tenant)
    connecting = asyncio.Event()

    def observe_insert(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("INSERT INTO repository_connections"):
            connecting.set()

    async def connect():
        with pytest.raises(RepositoryConfigurationConflict, match="reference"):
            await store.create_repository_connection(
                tenant, uuid4(), **repository(metadata.credential_id)
            )

    event.listen(engine.sync_engine, "before_cursor_execute", observe_insert)
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks, engine.begin() as first:
        await first.execute(
            delete(CredentialRow).where(
                CredentialRow.owner_id == tenant,
                CredentialRow.credential_id == metadata.credential_id,
            )
        )
        tasks.create_task(connect())
        await connecting.wait()
    with pytest.raises(RepositoryConfigurationNotFound):
        await store.get_repository_connection_for_project(tenant, "10001")


async def test_replacement_rolls_back_after_database_write(engine, store, tenant, caplog):
    metadata = await credential(store, tenant)
    detail = REPLACEMENT.encrypted_secret.decode()

    def fail_after_write(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("UPDATE credentials"):
            raise SQLAlchemyError(detail)

    event.listen(engine.sync_engine, "after_cursor_execute", fail_after_write)
    with pytest.raises(
        RepositoryConfigurationPersistenceError, match="database operation failed"
    ) as error:
        await store.replace_credential_secret(tenant, metadata.credential_id, secret=REPLACEMENT)
    event.remove(engine.sync_engine, "after_cursor_execute", fail_after_write)

    assert detail not in str(error.value)
    assert detail not in caplog.text
    assert detail not in "".join(format_exception(error.value))
    assert await store.get_credential(tenant, metadata.credential_id) == metadata
    assert await store.get_credential_secret(tenant, metadata.credential_id) == SECRET
    assert (
        await store.replace_credential_secret(tenant, metadata.credential_id, secret=REPLACEMENT)
    ).key_version == REPLACEMENT.key_version


async def create_managed_repository(
    store, owner, project_id, token, *, connection_id=None, credential_id=None
):
    context = CredentialContext(owner, credential_id or uuid4(), GITHUB, PAT)
    secret = service(1).encrypt(CredentialPlaintext(token), context)
    await credential(store, owner, context.credential_id, secret)
    return await store.create_repository_connection(
        owner, connection_id or uuid4(), **repository(context.credential_id, project_id)
    )


async def test_resolver_scopes_overlapping_tenants_and_distinct_projects(store, tenant):
    other = f"other-{uuid4()}"
    await store.create_installation(other)
    await store.register_project(other, "10001")
    await store.register_project(tenant, "10002")
    first = await create_managed_repository(store, tenant, "10001", "synthetic-first")
    second = await create_managed_repository(store, tenant, "10002", "synthetic-second")
    await create_managed_repository(
        store,
        other,
        "10001",
        "synthetic-other",
        connection_id=first.connection_id,
        credential_id=first.credential_id,
    )
    resolver = RepositoryResolver(store, service(2))
    bound = await resolver.resolve(tenant, "10001")
    assert bound.credential.reveal() == "synthetic-first"
    assert bound.binding.repository_owner == first.repository_owner
    assert bound.binding.repository_name == first.repository_name
    assert bound.binding.connection_id == first.connection_id
    next_project = await resolver.resolve(tenant, "10002")
    assert next_project.binding.connection_id == second.connection_id
    assert next_project.credential.reveal() == "synthetic-second"
    assert (await resolver.resolve(other, "10001")).credential.reveal() == "synthetic-other"
    with pytest.raises(RepositoryBindingMismatch):
        await resolver.resolve(other, "10001", binding=bound.binding)
    with pytest.raises(RepositoryUnavailable):
        await resolver.resolve(other, "10002")


async def test_resolver_requires_active_complete_configuration(store, tenant):
    resolver = RepositoryResolver(store, service(1))
    for owner, project in ((f"missing-{uuid4()}", "10001"), (tenant, "10002"), (tenant, "10001")):
        with pytest.raises(RepositoryUnavailable):
            await resolver.resolve(owner, project)

    await create_managed_repository(store, tenant, "10001", "synthetic-active")
    bound = (await resolver.resolve(tenant, "10001")).binding
    await store.update_installation_status(tenant, status=InstallationStatus.SUSPENDED)
    for binding in (None, bound):
        with pytest.raises(RepositoryUnavailable):
            await resolver.resolve(tenant, "10001", binding=binding)


async def test_resolver_rejects_ciphertext_copied_from_another_tenant(store, tenant):
    other = f"other-{uuid4()}"
    await store.create_installation(other)
    await store.register_project(other, "10001")
    first = await create_managed_repository(store, tenant, "10001", "synthetic-first")
    secret = await store.get_credential_secret(tenant, first.credential_id)
    await credential(store, other, first.credential_id, secret)
    await store.create_repository_connection(
        other, first.connection_id, **repository(first.credential_id)
    )
    with pytest.raises(RepositoryCredentialError, match="could not be decrypted"):
        await RepositoryResolver(store, service(1)).resolve(other, "10001")


async def test_resolver_rejects_repository_changes_and_connection_recreation(store, tenant):
    original = await create_managed_repository(store, tenant, "10001", "synthetic-original")
    resolver = RepositoryResolver(store, service(1))
    bound = (await resolver.resolve(tenant, "10001")).binding
    await store.update_repository_connection(
        tenant,
        original.connection_id,
        **(repository(original.credential_id) | {"repository_name": "other-repo"}),
    )
    with pytest.raises(RepositoryBindingMismatch):
        await resolver.resolve(tenant, "10001", binding=bound)

    await store.delete_repository_connection(tenant, original.connection_id)
    with pytest.raises(RepositoryUnavailable):
        await resolver.resolve(tenant, "10001", binding=bound)

    await store.create_repository_connection(tenant, uuid4(), **repository(original.credential_id))
    with pytest.raises(RepositoryBindingMismatch):
        await resolver.resolve(tenant, "10001", binding=bound)


@contextmanager
def observe_configuration_reads(engine) -> Iterator[list[str]]:
    statements: list[str] = []

    def observe_sql(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("SELECT"):
            statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", observe_sql)
    try:
        yield statements
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", observe_sql)


@pytest.mark.parametrize("replace_credential_id", [False, True])
async def test_resolver_reads_consistent_credential_during_replacement(
    engine, store, tenant, replace_credential_id
):
    original = await create_managed_repository(store, tenant, "10001", "synthetic-before")
    resolver = RepositoryResolver(store, service(2))
    bound = (await resolver.resolve(tenant, "10001")).binding
    next_id = uuid4() if replace_credential_id else original.credential_id
    context = CredentialContext(tenant, next_id, GITHUB, PAT)
    secret = service(2).encrypt(CredentialPlaintext("synthetic-after"), context)
    new_values = {
        "encrypted_secret": secret.encrypted_secret,
        "nonce": secret.nonce,
        "key_version": secret.key_version,
    }
    old_credential = (
        CredentialRow.owner_id == tenant,
        CredentialRow.credential_id == original.credential_id,
    )

    async with asyncio.timeout(5), engine.begin() as writer:
        if replace_credential_id:
            await writer.execute(
                insert(CredentialRow).values(
                    owner_id=tenant,
                    credential_id=next_id,
                    provider=GITHUB,
                    auth_type=PAT,
                    **new_values,
                )
            )
            await writer.execute(
                update(RepositoryConnectionRow)
                .where(
                    RepositoryConnectionRow.owner_id == tenant,
                    RepositoryConnectionRow.connection_id == original.connection_id,
                )
                .values(credential_id=next_id)
            )
            await writer.execute(delete(CredentialRow).where(*old_credential))
        else:
            await writer.execute(update(CredentialRow).where(*old_credential).values(**new_values))

        with observe_configuration_reads(engine) as reads:
            during_write = await resolver.resolve(tenant, "10001", binding=bound)
        assert len(reads) == 1
        assert during_write.credential.reveal() == "synthetic-before"

    after_commit = await resolver.resolve(tenant, "10001", binding=bound)
    assert after_commit.credential.reveal() == "synthetic-after"
    assert after_commit.binding == bound
