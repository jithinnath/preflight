"""Prepare trusted repository context for Forge assignments and clarification replies."""

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from uuid import UUID

from a2a.server.agent_execution import RequestContext
from a2a.server.context import ServerCallContext
from a2a.types import SendMessageRequest, Task
from a2a.utils.errors import InternalError, InvalidParamsError, UnsupportedOperationError
from pydantic import BaseModel, ConfigDict, Field

from preflight.a2a.auth import authenticated_task_owner
from preflight.a2a.jira_authorization import (
    AuthorizedJiraContext,
    JiraAuthorizationError,
    JiraAuthorizationFailure,
    JiraContextAuthorizer,
)
from preflight.a2a.jira_credentials import take_jira_credentials
from preflight.a2a.jira_input import jira_assignment_issue_id
from preflight.jira_identity import is_jira_id
from preflight.persistence.workflow_store import WorkflowPersistenceError
from preflight.repository_config.models import RepositoryBinding
from preflight.repository_config.resolver import (
    RepositoryBindingMismatch,
    RepositoryCredentialError,
    RepositoryResolutionError,
    RepositoryResolver,
    RepositoryUnavailable,
    ResolvedRepository,
)
from preflight.workflow.models import ManagedRepositoryContext, Workflow
from preflight.workflow.store import TaskWorkflow, WorkflowNotFound, WorkflowStore


class ManagedRunContext(BaseModel):
    """Request-local repository credential and the binding eligible for persistence."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True, hide_input_in_errors=True)

    managed_context: ManagedRepositoryContext
    resolved_repository: ResolvedRepository = Field(repr=False, exclude=True)


_pending_runs: ContextVar[list["ManagedRequestContext"] | None] = ContextVar(
    "preflight_pending_managed_runs", default=None
)

_AUTHORIZED_TASK = "preflight.authorized_managed_task"
_AUTHORIZED_REPOSITORY = "preflight.authorized_managed_repository"


@dataclass(frozen=True)
class _AuthorizedTask:
    task_id: str
    workflow_id: UUID
    identity: ManagedRepositoryContext


def require_managed_task_access(context: ServerCallContext, task_id: str) -> _AuthorizedTask:
    authorization = context.state.get(_AUTHORIZED_TASK)
    if (
        not isinstance(authorization, _AuthorizedTask)
        or authorization.task_id != task_id
        or authorization.identity.repository.owner_id != authenticated_task_owner(context)
    ):
        raise _jira_unavailable()
    return authorization


@contextmanager
def managed_request_scope() -> Generator[None]:
    """Release queued credentials even when the SDK never calls execute."""
    pending: list[ManagedRequestContext] = []
    scope = _pending_runs.set(pending)
    try:
        yield
    finally:
        for request in pending:
            request.take_managed_run()
        pending.clear()
        _pending_runs.reset(scope)


class ManagedRequestContext(RequestContext):
    """Keep the request's mode after transferring its credential to the executor."""

    def __init__(
        self,
        context: ServerCallContext,
        params: SendMessageRequest,
        context_id: str | None,
        managed_run: ManagedRunContext | None,
        *,
        task: Task | None = None,
    ) -> None:
        super().__init__(
            call_context=context,
            request=params,
            context_id=context_id,
            task_id=task.id if task is not None else None,
            task=task,
        )
        self.is_managed = managed_run is not None
        self._managed_run = managed_run
        if managed_run is not None and (pending := _pending_runs.get()) is not None:
            pending.append(self)

    @property
    def managed_run(self) -> ManagedRunContext | None:
        return self._managed_run

    def take_managed_run(self) -> ManagedRunContext | None:
        run = self._managed_run
        self._managed_run = None
        return run


class ManagedAssignmentContext(ManagedRequestContext):
    """Trusted assignment preparation produced by the server's context builder."""

    def __init__(
        self,
        context: ServerCallContext,
        params: SendMessageRequest,
        context_id: str | None,
        managed_run: ManagedRunContext,
    ) -> None:
        super().__init__(context, params, context_id, managed_run)


class ManagedAssignmentPreparer:
    def __init__(self, authorizer: JiraContextAuthorizer, resolver: RepositoryResolver) -> None:
        self._authorizer = authorizer
        self._resolver = resolver

    async def prepare(
        self, context: ServerCallContext, params: SendMessageRequest, context_id: str | None
    ) -> ManagedAssignmentContext:
        with _jira_preparation():
            issue_id = jira_assignment_issue_id(params.message)
            if not is_jira_id(issue_id):
                raise InvalidParamsError(
                    message="A single valid Jira assignment issue ID is required."
                )
            authorized = await self._authorize(authenticated_task_owner(context), issue_id)
        run = await self._resolve(authorized)
        context.state[_AUTHORIZED_REPOSITORY] = run.managed_context.repository
        return ManagedAssignmentContext(context, params, context_id, run)

    async def authorize_task(
        self, context: ServerCallContext, task_id: str, store: WorkflowStore
    ) -> None:
        """Authorize an existing task before the SDK can read its state."""
        with _jira_preparation():
            try:
                owner = authenticated_task_owner(context)
                associated_workflow = await self._load_workflow(store, owner, task_id)
                if associated_workflow is None:
                    raise _jira_unavailable()
                association, workflow = associated_workflow
                saved = workflow.managed_context
                if (
                    saved is None
                    or workflow.owner_id != owner
                    or saved.repository.owner_id != owner
                ):
                    raise _jira_unavailable()
                await self._authorize(
                    owner, saved.jira_issue_id, project_id=saved.repository.jira_project_id
                )
            except Exception:
                # Denials, missing identities and failed lookups share one public response.
                authorization = None
            else:
                authorization = _AuthorizedTask(task_id, association.workflow_id, saved)
        if authorization is None:
            raise _jira_unavailable()
        await self._check_access(authorization.identity.repository)
        context.state[_AUTHORIZED_TASK] = authorization
        context.state[_AUTHORIZED_REPOSITORY] = authorization.identity.repository

    async def prepare_continuation(
        self, context: ServerCallContext, task_id: str, store: WorkflowStore
    ) -> tuple[TaskWorkflow, Workflow, ManagedRunContext]:
        authorization = require_managed_task_access(context, task_id)
        saved = authorization.identity
        owner = saved.repository.owner_id
        associated_workflow = await self._load_workflow(store, owner, task_id)
        if associated_workflow is None:
            raise _jira_unavailable()
        association, workflow = associated_workflow
        if (
            association.workflow_id != authorization.workflow_id
            or workflow.owner_id != owner
            or workflow.managed_context != saved
        ):
            raise _jira_unavailable()
        authorized = AuthorizedJiraContext(
            owner, saved.jira_issue_id, saved.repository.jira_project_id
        )
        return association, workflow, await self._resolve(authorized, binding=saved.repository)

    async def check_result_access(self, context: ServerCallContext) -> None:
        binding = context.state.get(_AUTHORIZED_REPOSITORY)
        if not isinstance(binding, RepositoryBinding):
            raise _jira_unavailable()
        await self._check_access(binding)

    async def _check_access(self, binding: RepositoryBinding) -> None:
        try:
            await self._resolver.check_access(binding)
        except Exception:
            error = _jira_unavailable()
        else:
            return
        raise error

    @staticmethod
    async def _load_workflow(
        store: WorkflowStore, owner: str, task_id: str
    ) -> tuple[TaskWorkflow, Workflow] | None:
        try:
            association = await store.find_task(owner, task_id)
            if association is not None:
                return association, await store.get(owner, association.workflow_id)
        except (WorkflowNotFound, WorkflowPersistenceError):
            # Persisted validation failures can contain protected workflow contents.
            pass
        return None

    async def _resolve(
        self, authorized: AuthorizedJiraContext, *, binding: RepositoryBinding | None = None
    ) -> ManagedRunContext:
        try:
            resolved = await self._resolver.resolve(
                authorized.owner_id, authorized.project_id, binding=binding
            )
        except (RepositoryUnavailable, RepositoryBindingMismatch, RepositoryCredentialError):
            error = _repository_unavailable()
        except RepositoryResolutionError:
            error = InternalError(
                message="Managed repository configuration could not be read.",
                data={"retryable": True},
            )
        except Exception:
            error = InternalError(message="Managed repository resolution failed.")
        else:
            try:
                if (resolved.binding.owner_id, resolved.binding.jira_project_id) != (
                    authorized.owner_id,
                    authorized.project_id,
                ) or (binding is not None and resolved.binding != binding):
                    raise _repository_unavailable()
                managed = ManagedRepositoryContext(
                    jira_issue_id=authorized.issue_id, repository=resolved.binding
                )
                return ManagedRunContext(managed_context=managed, resolved_repository=resolved)
            finally:
                del resolved
        # Raise outside the adapter's exception scope to avoid retaining its details.
        raise error

    async def _authorize(
        self, owner: str, issue_id: str, *, project_id: str | None = None
    ) -> AuthorizedJiraContext:
        try:
            authorized = await self._authorizer.authorize(issue_id)
        except JiraAuthorizationError as exc:
            match exc.failure:
                case JiraAuthorizationFailure.TRANSIENT:
                    error = InternalError(
                        message="Jira authorization is temporarily unavailable.",
                        data={"retryable": True},
                    )
                case JiraAuthorizationFailure.MALFORMED_RESPONSE:
                    error = InternalError(message="Jira authorization failed.")
                case JiraAuthorizationFailure.UNAVAILABLE | JiraAuthorizationFailure.DENIED:
                    error = _jira_unavailable()
        except Exception:
            error = InternalError(message="Jira authorization failed.")
        else:
            if (authorized.owner_id, authorized.issue_id) != (owner, issue_id):
                raise _jira_unavailable()
            if not is_jira_id(authorized.project_id):
                raise InternalError(message="Jira authorization failed.")
            if project_id is not None and authorized.project_id != project_id:
                raise _jira_unavailable()
            return authorized
        raise error


@contextmanager
def _jira_preparation() -> Generator[None]:
    try:
        yield
    finally:
        # Drop credentials before resolution even when no adapter consumed them.
        take_jira_credentials()


def _jira_unavailable() -> UnsupportedOperationError:
    return UnsupportedOperationError(message="Jira authorization is unavailable.")


def _repository_unavailable() -> UnsupportedOperationError:
    return UnsupportedOperationError(message="Managed repository configuration is unavailable.")
