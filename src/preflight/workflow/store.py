from copy import deepcopy
from threading import Lock
from typing import Protocol
from uuid import UUID

from preflight.workflow.models import Workflow, WorkflowEvent
from preflight.workflow.policy import ClarificationPolicy


class WorkflowNotFound(LookupError):
    """The workflow is absent or is outside the caller's ownership scope."""


class WorkflowVersionConflict(ValueError):
    """The caller's snapshot is stale."""


class WorkflowStore(Protocol):
    def create(self, owner_id: str, description: str, *, policy: ClarificationPolicy) -> Workflow:
        """Create a workflow at version zero for the given owner."""
        ...

    def get(self, owner_id: str, workflow_id: UUID) -> Workflow:
        """Read a detached snapshot by owner and ID."""
        ...

    def update(
        self, owner_id: str, workflow_id: UUID, *, expected_version: int, event: WorkflowEvent
    ) -> Workflow:
        """Compare the version and apply one event atomically, returning a detached snapshot."""
        ...


class InMemoryWorkflowStore:
    def __init__(self) -> None:
        self._workflows: dict[tuple[str, UUID], Workflow] = {}
        self._lock = Lock()

    def create(self, owner_id: str, description: str, *, policy: ClarificationPolicy) -> Workflow:
        workflow = Workflow.create(owner_id, description, policy=policy)
        with self._lock:
            self._workflows[owner_id, workflow.id] = workflow
            return deepcopy(workflow)

    def get(self, owner_id: str, workflow_id: UUID) -> Workflow:
        with self._lock:
            return deepcopy(self._get(owner_id, workflow_id))

    def update(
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
