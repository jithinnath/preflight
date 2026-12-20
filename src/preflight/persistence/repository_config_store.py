from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from hashlib import sha256
from typing import cast
from uuid import UUID, uuid4

from asyncpg.exceptions import InterfaceError, PostgresError  # pyright: ignore[reportMissingTypeStubs]
from sqlalchemy import Row, and_, delete, exists, func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import undefer

from preflight.persistence.schema import (
    CredentialRow,
    InstallationRow,
    ProjectRow,
    RepositoryConnectionRow,
    RepositoryConsentRow,
)
from preflight.repository_config.models import (
    CONSENT_POLICY,
    Credential,
    CredentialAuthType,
    EncryptedSecret,
    Installation,
    InstallationStatus,
    Project,
    RepositoryBinding,
    RepositoryConnection,
    RepositoryConsent,
    RepositoryProvider,
)
from preflight.repository_config.store import (
    InstallationSuspended,
    ProjectRepositorySettings,
    RepositoryConfigurationConflict,
    RepositoryConfigurationNotFound,
    RepositoryConfigurationPersistenceError,
    RepositoryConfigurationSnapshot,
    RepositoryConsentRequired,
)

_CREDENTIAL_METADATA = (
    CredentialRow.owner_id,
    CredentialRow.credential_id,
    CredentialRow.provider,
    CredentialRow.auth_type,
    CredentialRow.key_version,
    CredentialRow.created_at,
    CredentialRow.updated_at,
)

_ACTIVE_CONSENT = and_(
    RepositoryConsentRow.owner_id == RepositoryConnectionRow.owner_id,
    RepositoryConsentRow.connection_id == RepositoryConnectionRow.connection_id,
    RepositoryConsentRow.revoked_at.is_(None),
)


def _active_repository(owner_id: str, jira_project_id: str):
    return (
        select(RepositoryConnectionRow)
        .join(InstallationRow, InstallationRow.owner_id == RepositoryConnectionRow.owner_id)
        .where(
            RepositoryConnectionRow.owner_id == owner_id,
            RepositoryConnectionRow.jira_project_id == jira_project_id,
            InstallationRow.status == InstallationStatus.ACTIVE.value,
        )
    )


class PostgresRepositoryConfigurationStore:
    """Manage configuration with the shared PostgreSQL engine and session factory."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def get_project_settings(
        self, owner_id: str, jira_project_id: str
    ) -> ProjectRepositorySettings:
        statement = (
            select(
                InstallationRow.status,
                ProjectRow.configuration_version,
                RepositoryConnectionRow,
                RepositoryConsentRow,
            )
            .select_from(InstallationRow)
            .outerjoin(
                ProjectRow,
                and_(
                    ProjectRow.owner_id == InstallationRow.owner_id,
                    ProjectRow.jira_project_id == jira_project_id,
                ),
            )
            .outerjoin(
                RepositoryConnectionRow,
                and_(
                    RepositoryConnectionRow.owner_id == ProjectRow.owner_id,
                    RepositoryConnectionRow.jira_project_id == ProjectRow.jira_project_id,
                ),
            )
            .outerjoin(RepositoryConsentRow, _ACTIVE_CONSENT)
            .where(InstallationRow.owner_id == owner_id)
        )
        async with self._transaction() as session:
            row = (await session.execute(statement)).one_or_none()
            if row is None:
                return ProjectRepositorySettings(
                    _revision(owner_id, jira_project_id, 0), None, None
                )
            status, version, raw_connection, consent = row
            connection = cast(RepositoryConnectionRow | None, raw_connection)
            if status != InstallationStatus.ACTIVE:
                raise InstallationSuspended("The installation is suspended.")
            binding = (
                RepositoryBinding.from_connection(_connection(connection))
                if connection is not None
                else None
            )
            return ProjectRepositorySettings(
                _revision(owner_id, jira_project_id, version or 0, connection),
                binding,
                _consent(consent),
            )

    async def save_project_repository(
        self,
        owner_id: str,
        jira_project_id: str,
        *,
        revision: str,
        repository_owner: str,
        repository_name: str,
        credential_id: UUID,
        secret: EncryptedSecret,
        administrator: str,
        accept_consent: bool,
    ) -> None:
        async with self._transaction() as session:
            project, current = await self._lock_project(
                session, owner_id, jira_project_id, revision=revision, provision=True
            )
            previous_credential = current.credential_id if current is not None else None
            same_repository = current is not None and (
                current.repository_owner.lower(),
                current.repository_name.lower(),
            ) == (repository_owner.lower(), repository_name.lower())
            if not same_repository and not accept_consent:
                raise RepositoryConsentRequired("Accept the consent policy for this repository.")

            session.add(
                CredentialRow(
                    owner_id=owner_id,
                    credential_id=credential_id,
                    provider=RepositoryProvider.GITHUB.value,
                    auth_type=CredentialAuthType.FINE_GRAINED_PAT.value,
                    encrypted_secret=secret.encrypted_secret,
                    nonce=secret.nonce,
                    key_version=secret.key_version,
                )
            )
            await session.flush()
            if current is not None and same_repository:
                # Keep the binding and existing grant intact for rotations.
                current.credential_id = credential_id
                current.updated_at = datetime.now(UTC)
                connection = current
            else:
                if current is not None:
                    # The deletion trigger retires the old grant and keeps its audit history.
                    await session.delete(current)
                    await session.flush()
                connection = RepositoryConnectionRow(
                    owner_id=owner_id,
                    connection_id=uuid4(),
                    jira_project_id=jira_project_id,
                    credential_id=credential_id,
                    provider=RepositoryProvider.GITHUB.value,
                    repository_owner=repository_owner,
                    repository_name=repository_name,
                )
                session.add(connection)
            await session.flush()
            if accept_consent:
                await self._grant(
                    session,
                    RepositoryBinding.from_connection(_connection(connection)),
                    administrator,
                )
            if previous_credential is not None:
                await self._delete_unused_credential(session, owner_id, previous_credential)
            self._advance(project)

    async def disconnect_project(
        self, owner_id: str, jira_project_id: str, *, revision: str, administrator: str
    ) -> None:
        async with self._transaction() as session:
            project, current = await self._lock_project(
                session, owner_id, jira_project_id, revision=revision
            )
            connection = _require(current, "Active repository connection")
            await session.execute(
                update(RepositoryConsentRow)
                .where(
                    RepositoryConsentRow.owner_id == owner_id,
                    RepositoryConsentRow.connection_id == connection.connection_id,
                    RepositoryConsentRow.revoked_at.is_(None),
                )
                .values(
                    revoked_at=func.statement_timestamp(),
                    revoked_by=administrator,
                    revocation_reason="disconnected",
                )
            )
            await session.delete(connection)
            await session.flush()
            await self._delete_unused_credential(session, owner_id, connection.credential_id)
            self._advance(project)

    @staticmethod
    async def _lock_project(
        session: AsyncSession,
        owner_id: str,
        jira_project_id: str,
        *,
        revision: str | None,
        provision: bool = False,
    ) -> tuple[ProjectRow, RepositoryConnectionRow | None]:
        # Use a consistent installation-first lock order for writes and suspension.
        if provision:
            await session.execute(
                pg_insert(InstallationRow)
                .values(owner_id=owner_id, status=InstallationStatus.ACTIVE.value)
                .on_conflict_do_nothing()
            )
        installation = _require(
            await session.get(InstallationRow, owner_id, with_for_update=True), "Installation"
        )
        if installation.status != InstallationStatus.ACTIVE:
            raise InstallationSuspended("The installation is suspended.")
        if provision:
            await session.execute(
                pg_insert(ProjectRow)
                .values(owner_id=owner_id, jira_project_id=jira_project_id)
                .on_conflict_do_nothing()
            )
        project = _require(
            await session.get(ProjectRow, (owner_id, jira_project_id), with_for_update=True),
            "Project",
        )
        connection = await session.scalar(
            _active_repository(owner_id, jira_project_id).with_for_update(
                of=RepositoryConnectionRow
            )
        )
        if revision is not None and revision != _revision(
            owner_id, jira_project_id, project.configuration_version, connection
        ):
            raise RepositoryConfigurationConflict("The project settings have changed.")
        return project, connection

    @staticmethod
    def _advance(project: ProjectRow) -> None:
        project.configuration_version += 1
        project.updated_at = datetime.now(UTC)

    @staticmethod
    async def _delete_unused_credential(
        session: AsyncSession, owner_id: str, credential_id: UUID
    ) -> None:
        await session.execute(
            delete(CredentialRow).where(
                CredentialRow.owner_id == owner_id,
                CredentialRow.credential_id == credential_id,
                ~exists().where(
                    RepositoryConnectionRow.owner_id == owner_id,
                    RepositoryConnectionRow.credential_id == credential_id,
                ),
            )
        )

    async def get_repository_access(
        self, owner_id: str, jira_project_id: str
    ) -> tuple[RepositoryBinding, RepositoryConsent | None]:
        statement = (
            _active_repository(owner_id, jira_project_id)
            .add_columns(RepositoryConsentRow)
            .outerjoin(RepositoryConsentRow, _ACTIVE_CONSENT)
        )
        async with self._transaction() as session:
            connection, consent = _require(
                (await session.execute(statement)).one_or_none(), "Active repository connection"
            )
            return RepositoryBinding.from_connection(_connection(connection)), _consent(consent)

    async def grant_repository_consent(
        self, binding: RepositoryBinding, *, administrator: str, revision: str | None = None
    ) -> RepositoryConsent:
        """Persist the delegation after the caller verifies Jira administrator authority."""
        async with self._transaction() as session:
            project, connection = await self._lock_project(
                session, binding.owner_id, binding.jira_project_id, revision=revision
            )
            self._check_consent_target(connection, binding)
            consent = await self._grant(session, binding, administrator)
            self._advance(project)
            return consent

    @staticmethod
    async def _grant(
        session: AsyncSession, binding: RepositoryBinding, administrator: str
    ) -> RepositoryConsent:
        existing = _consent(
            await session.scalar(
                select(RepositoryConsentRow).where(
                    RepositoryConsentRow.owner_id == binding.owner_id,
                    RepositoryConsentRow.connection_id == binding.connection_id,
                    RepositoryConsentRow.revoked_at.is_(None),
                )
            )
        )
        if existing is not None:
            if not existing.authorizes(binding):
                raise RepositoryConfigurationConflict("The repository delegation changed.")
            return existing
        row = await session.scalar(
            insert(RepositoryConsentRow)
            .values(
                **binding.model_dump(mode="python"),
                consent_id=uuid4(),
                policy=CONSENT_POLICY,
                granted_by=administrator,
            )
            .returning(RepositoryConsentRow)
        )
        return _require(_consent(row), "Repository consent")

    async def withdraw_repository_consent(
        self,
        binding: RepositoryBinding,
        *,
        consent_id: UUID,
        administrator: str,
        revision: str | None = None,
    ) -> RepositoryConsent:
        """Withdraw an exact grant without revoking a replacement confirmed in the meantime."""
        async with self._transaction() as session:
            project, connection = await self._lock_project(
                session, binding.owner_id, binding.jira_project_id, revision=revision
            )
            self._check_consent_target(connection, binding)
            row = await session.scalar(
                update(RepositoryConsentRow)
                .where(
                    RepositoryConsentRow.owner_id == binding.owner_id,
                    RepositoryConsentRow.connection_id == binding.connection_id,
                    RepositoryConsentRow.consent_id == consent_id,
                    RepositoryConsentRow.revoked_at.is_(None),
                )
                .values(
                    revoked_at=func.statement_timestamp(),
                    revoked_by=administrator,
                    revocation_reason="withdrawn",
                )
                .returning(RepositoryConsentRow)
            )
            self._advance(project)
            return _require(_consent(row), "Repository consent")

    @staticmethod
    def _check_consent_target(
        row: RepositoryConnectionRow | None, binding: RepositoryBinding
    ) -> None:
        if row is None or RepositoryBinding.from_connection(_connection(row)) != binding:
            raise RepositoryConfigurationNotFound("Active repository connection not found.")

    async def get_repository_configuration_snapshot(
        self, owner_id: str, jira_project_id: str
    ) -> RepositoryConfigurationSnapshot:
        statement = (
            select(InstallationRow, RepositoryConnectionRow, CredentialRow, RepositoryConsentRow)
            .select_from(InstallationRow)
            .join(ProjectRow, ProjectRow.owner_id == InstallationRow.owner_id)
            .join(
                RepositoryConnectionRow,
                and_(
                    RepositoryConnectionRow.owner_id == ProjectRow.owner_id,
                    RepositoryConnectionRow.jira_project_id == ProjectRow.jira_project_id,
                ),
            )
            .join(
                CredentialRow,
                and_(
                    CredentialRow.owner_id == RepositoryConnectionRow.owner_id,
                    CredentialRow.credential_id == RepositoryConnectionRow.credential_id,
                    CredentialRow.provider == RepositoryConnectionRow.provider,
                ),
            )
            .outerjoin(RepositoryConsentRow, _ACTIVE_CONSENT)
            .where(
                InstallationRow.owner_id == owner_id,
                InstallationRow.status == InstallationStatus.ACTIVE.value,
                ProjectRow.jira_project_id == jira_project_id,
            )
            .options(undefer(CredentialRow.encrypted_secret), undefer(CredentialRow.nonce))
        )
        try:
            async with self._transaction() as session:
                result = await session.execute(statement)
                installation, connection, credential, consent = _require(
                    result.one_or_none(), "Active repository configuration"
                )
                return RepositoryConfigurationSnapshot(
                    installation=_installation(installation),
                    connection=_connection(connection),
                    credential=Credential(
                        credential.owner_id,
                        credential.credential_id,
                        RepositoryProvider(credential.provider),
                        CredentialAuthType(credential.auth_type),
                        credential.key_version,
                        credential.created_at,
                        credential.updated_at,
                    ),
                    secret=EncryptedSecret(
                        credential.encrypted_secret, credential.nonce, credential.key_version
                    ),
                    consent=_consent(consent),
                )
        except ValueError:
            pass
        raise RepositoryConfigurationPersistenceError("Invalid stored repository configuration.")

    async def create_installation(
        self, owner_id: str, *, status: InstallationStatus = InstallationStatus.ACTIVE
    ) -> Installation:
        async with self._transaction() as session:
            row = (
                await session.scalars(
                    insert(InstallationRow)
                    .values(owner_id=owner_id, status=status.value)
                    .returning(InstallationRow)
                )
            ).one()
            return _installation(row)

    async def get_installation(self, owner_id: str) -> Installation:
        async with self._transaction() as session:
            row = _require(await session.get(InstallationRow, owner_id), "Installation")
            return _installation(row)

    async def update_installation_status(
        self, owner_id: str, *, status: InstallationStatus
    ) -> Installation:
        async with self._transaction() as session:
            row = await session.scalar(
                update(InstallationRow)
                .where(InstallationRow.owner_id == owner_id)
                .values(status=status.value, updated_at=func.statement_timestamp())
                .returning(InstallationRow)
            )
            return _installation(_require(row, "Installation"))

    async def register_project(self, owner_id: str, jira_project_id: str) -> Project:
        async with self._transaction() as session:
            row = (
                await session.scalars(
                    insert(ProjectRow)
                    .values(owner_id=owner_id, jira_project_id=jira_project_id)
                    .returning(ProjectRow)
                )
            ).one()
            return _project(row)

    async def get_project(self, owner_id: str, jira_project_id: str) -> Project:
        async with self._transaction() as session:
            row = _require(await session.get(ProjectRow, (owner_id, jira_project_id)), "Project")
            return _project(row)

    async def create_credential(
        self,
        owner_id: str,
        credential_id: UUID,
        *,
        provider: RepositoryProvider,
        auth_type: CredentialAuthType,
        secret: EncryptedSecret,
    ) -> Credential:
        async with self._transaction() as session:
            result = await session.execute(
                insert(CredentialRow)
                .values(
                    owner_id=owner_id,
                    credential_id=credential_id,
                    provider=provider.value,
                    auth_type=auth_type.value,
                    encrypted_secret=secret.encrypted_secret,
                    nonce=secret.nonce,
                    key_version=secret.key_version,
                )
                .returning(*_CREDENTIAL_METADATA)
            )
            return _credential(result.one())

    async def get_credential(self, owner_id: str, credential_id: UUID) -> Credential:
        async with self._transaction() as session:
            result = await session.execute(
                select(*_CREDENTIAL_METADATA).where(
                    CredentialRow.owner_id == owner_id, CredentialRow.credential_id == credential_id
                )
            )
            return _credential(_require(result.one_or_none(), "Credential"))

    async def get_credential_secret(self, owner_id: str, credential_id: UUID) -> EncryptedSecret:
        async with self._transaction() as session:
            result = await session.execute(
                select(
                    CredentialRow.encrypted_secret, CredentialRow.nonce, CredentialRow.key_version
                ).where(
                    CredentialRow.owner_id == owner_id, CredentialRow.credential_id == credential_id
                )
            )
            encrypted_secret, nonce, key_version = _require(result.one_or_none(), "Credential")
            return EncryptedSecret(encrypted_secret, nonce, key_version)

    async def replace_credential_secret(
        self, owner_id: str, credential_id: UUID, *, secret: EncryptedSecret
    ) -> Credential:
        async with self._transaction() as session:
            result = await session.execute(
                update(CredentialRow)
                .where(
                    CredentialRow.owner_id == owner_id, CredentialRow.credential_id == credential_id
                )
                .values(
                    encrypted_secret=secret.encrypted_secret,
                    nonce=secret.nonce,
                    key_version=secret.key_version,
                    updated_at=func.statement_timestamp(),
                )
                .returning(*_CREDENTIAL_METADATA)
            )
            return _credential(_require(result.one_or_none(), "Credential"))

    async def delete_credential(self, owner_id: str, credential_id: UUID) -> None:
        async with self._transaction() as session:
            deleted = await session.scalar(
                delete(CredentialRow)
                .where(
                    CredentialRow.owner_id == owner_id, CredentialRow.credential_id == credential_id
                )
                .returning(CredentialRow.credential_id)
            )
            _require(deleted, "Credential")

    async def create_repository_connection(
        self,
        owner_id: str,
        connection_id: UUID,
        *,
        jira_project_id: str,
        credential_id: UUID,
        provider: RepositoryProvider,
        repository_owner: str,
        repository_name: str,
    ) -> RepositoryConnection:
        async with self._transaction() as session:
            row = (
                await session.scalars(
                    insert(RepositoryConnectionRow)
                    .values(
                        owner_id=owner_id,
                        connection_id=connection_id,
                        jira_project_id=jira_project_id,
                        credential_id=credential_id,
                        provider=provider.value,
                        repository_owner=repository_owner,
                        repository_name=repository_name,
                    )
                    .returning(RepositoryConnectionRow)
                )
            ).one()
            return _connection(row)

    async def get_repository_connection(
        self, owner_id: str, connection_id: UUID
    ) -> RepositoryConnection:
        async with self._transaction() as session:
            row = await session.get(RepositoryConnectionRow, (owner_id, connection_id))
            return _connection(_require(row, "Repository connection"))

    async def get_repository_connection_for_project(
        self, owner_id: str, jira_project_id: str
    ) -> RepositoryConnection:
        async with self._transaction() as session:
            row = await session.scalar(
                select(RepositoryConnectionRow).where(
                    RepositoryConnectionRow.owner_id == owner_id,
                    RepositoryConnectionRow.jira_project_id == jira_project_id,
                )
            )
            return _connection(_require(row, "Repository connection"))

    async def update_repository_connection(
        self,
        owner_id: str,
        connection_id: UUID,
        *,
        jira_project_id: str,
        credential_id: UUID,
        provider: RepositoryProvider,
        repository_owner: str,
        repository_name: str,
    ) -> RepositoryConnection:
        async with self._transaction() as session:
            row = await session.scalar(
                update(RepositoryConnectionRow)
                .where(
                    RepositoryConnectionRow.owner_id == owner_id,
                    RepositoryConnectionRow.connection_id == connection_id,
                )
                .values(
                    jira_project_id=jira_project_id,
                    credential_id=credential_id,
                    provider=provider.value,
                    repository_owner=repository_owner,
                    repository_name=repository_name,
                    updated_at=func.statement_timestamp(),
                )
                .returning(RepositoryConnectionRow)
            )
            return _connection(_require(row, "Repository connection"))

    async def delete_repository_connection(self, owner_id: str, connection_id: UUID) -> None:
        async with self._transaction() as session:
            deleted = await session.scalar(
                delete(RepositoryConnectionRow)
                .where(
                    RepositoryConnectionRow.owner_id == owner_id,
                    RepositoryConnectionRow.connection_id == connection_id,
                )
                .returning(RepositoryConnectionRow.connection_id)
            )
            _require(deleted, "Repository connection")

    @asynccontextmanager
    async def _transaction(self) -> AsyncGenerator[AsyncSession]:
        error: Exception = RepositoryConfigurationPersistenceError(
            "Configuration database operation failed."
        )
        try:
            async with self._sessions.begin() as session:
                yield session
            return
        except IntegrityError as exc:
            sqlstate = getattr(exc.orig, "sqlstate", None)
            if sqlstate == "23505":
                error = RepositoryConfigurationConflict("Configuration record already exists.")
            elif sqlstate == "23503":
                error = RepositoryConfigurationConflict(
                    "Configuration reference constraint failed."
                )
        except (SQLAlchemyError, PostgresError, InterfaceError, OSError, UnicodeError):
            pass
        # Driver details may include parameters or the contents of a rejected row.
        raise error from None


def _require[T](value: T | None, record: str) -> T:
    if value is None:
        raise RepositoryConfigurationNotFound(f"{record} not found.")
    return value


def _revision(
    owner_id: str,
    jira_project_id: str,
    version: int,
    connection: RepositoryConnectionRow | None = None,
) -> str:
    digest = sha256(f"{owner_id}\x00{jira_project_id}\x00{version}".encode())
    if connection is not None:
        # Internal CRUD callers can change a connection without advancing the project version.
        for value in (
            str(connection.connection_id),
            str(connection.credential_id),
            connection.provider,
            connection.repository_owner,
            connection.repository_name,
            connection.updated_at.isoformat(),
        ):
            digest.update(b"\x00" + value.encode())
    return digest.hexdigest()


def _installation(row: InstallationRow) -> Installation:
    return Installation(
        row.owner_id, InstallationStatus(row.status), row.created_at, row.updated_at
    )


def _project(row: ProjectRow) -> Project:
    return Project(row.owner_id, row.jira_project_id, row.created_at, row.updated_at)


def _credential(row: Row[str, UUID, str, str, int, datetime, datetime]) -> Credential:
    owner_id, credential_id, provider, auth_type, key_version, created_at, updated_at = row
    return Credential(
        owner_id,
        credential_id,
        RepositoryProvider(provider),
        CredentialAuthType(auth_type),
        key_version,
        created_at,
        updated_at,
    )


def _connection(row: RepositoryConnectionRow) -> RepositoryConnection:
    return RepositoryConnection(
        row.owner_id,
        row.connection_id,
        row.jira_project_id,
        row.credential_id,
        RepositoryProvider(row.provider),
        row.repository_owner,
        row.repository_name,
        row.created_at,
        row.updated_at,
    )


def _consent(row: RepositoryConsentRow | None) -> RepositoryConsent | None:
    if row is None:
        return None
    return RepositoryConsent(
        row.consent_id,
        RepositoryBinding(
            owner_id=row.owner_id,
            jira_project_id=row.jira_project_id,
            connection_id=row.connection_id,
            provider=RepositoryProvider(row.provider),
            repository_owner=row.repository_owner,
            repository_name=row.repository_name,
        ),
        row.policy,
        row.granted_by,
        row.granted_at,
        row.revoked_at,
        row.revoked_by,
        row.revocation_reason,
    )
