from copy import deepcopy
from dataclasses import dataclass, replace
from threading import Lock
from typing import Protocol
from uuid import UUID

from preflight.workflow.models import ManagedRepositoryContext, Workflow, WorkflowEvent
from preflight.workflow.policy import ClarificationPolicy


class WorkflowNotFound(LookupError):
    """The workflow is absent or is outside the caller's ownership scope."""


class WorkflowVersionConflict(ValueError):
    """The caller's snapshot is stale."""


@dataclass(frozen=True)
class TaskIdentity:
    task_id: str
    context_id: str


@dataclass(frozen=True)
class TaskWorkflow:
    context_id: str
    workflow_id: UUID
    prompt_id: str = ""
    prompt_version: int = 0


class WorkflowStore(Protocol):
    async def create(
        self,
        owner_id: str,
        description: str,
        *,
        policy: ClarificationPolicy,
        task: TaskIdentity | None = None,
        managed_context: ManagedRepositoryContext | None = None,
    ) -> Workflow:
        """Create a workflow at version zero for the given owner."""
        ...

    async def get(self, owner_id: str, workflow_id: UUID) -> Workflow:
        """Read a detached snapshot by owner and ID."""
        ...

    async def update(
        self, owner_id: str, workflow_id: UUID, *, expected_version: int, event: WorkflowEvent
    ) -> Workflow:
        """Compare the version and apply one event atomically, returning a detached snapshot."""
        ...

    async def find_task(self, owner_id: str, task_id: str) -> TaskWorkflow | None: ...

    async def record_prompt(
        self, owner_id: str, task_id: str, prompt_id: str, version: int, *, retry: bool = False
    ) -> None: ...

    async def record_reply(self, owner_id: str, task_id: str, reply_id: str) -> bool: ...


class InMemoryWorkflowStore:
    def __init__(self) -> None:
        self._workflows: dict[tuple[str, UUID], Workflow] = {}
        self._bindings: dict[tuple[str, str], TaskWorkflow] = {}
        self._replies: set[tuple[str, str, str]] = set()
        self._lock = Lock()

    async def create(
        self,
        owner_id: str,
        description: str,
        *,
        policy: ClarificationPolicy,
        task: TaskIdentity | None = None,
        managed_context: ManagedRepositoryContext | None = None,
    ) -> Workflow:
        workflow = Workflow.create(
            owner_id, description, policy=policy, managed_context=managed_context
        )
        with self._lock:
            if task is not None:
                key = (owner_id, task.task_id)
                if key in self._bindings:
                    raise WorkflowVersionConflict("The task already has a workflow.")
                self._bindings[key] = TaskWorkflow(task.context_id, workflow.id)
            self._workflows[owner_id, workflow.id] = workflow
            return deepcopy(workflow)

    async def find_task(self, owner_id: str, task_id: str) -> TaskWorkflow | None:
        with self._lock:
            return self._bindings.get((owner_id, task_id))

    async def record_prompt(
        self, owner_id: str, task_id: str, prompt_id: str, version: int, *, retry: bool = False
    ) -> None:
        with self._lock:
            key = (owner_id, task_id)
            self._bindings[key] = replace(
                self._bindings[key], prompt_id=prompt_id, prompt_version=version
            )

    async def record_reply(self, owner_id: str, task_id: str, reply_id: str) -> bool:
        with self._lock:
            key = (owner_id, task_id, reply_id)
            if (owner_id, task_id) not in self._bindings or key in self._replies:
                return False
            self._replies.add(key)
            return True

    async def get(self, owner_id: str, workflow_id: UUID) -> Workflow:
        with self._lock:
            return deepcopy(self._get(owner_id, workflow_id))

    async def update(
        self, owner_id: str, workflow_id: UUID, *, expected_version: int, event: WorkflowEvent
    ) -> Workflow:
        with self._lock:
            current = self._get(owner_id, workflow_id)
            if current.version != expected_version:
                raise WorkflowVersionConflict("The workflow version has changed.")
            updated = current.apply(deepcopy(event))
            snapshot = deepcopy(updated)
            self._workflows[owner_id, workflow_id] = updated
            return snapshot

    def _get(self, owner_id: str, workflow_id: UUID) -> Workflow:
        try:
            return self._workflows[owner_id, workflow_id]
        except KeyError:
            raise WorkflowNotFound("Workflow not found.") from None
