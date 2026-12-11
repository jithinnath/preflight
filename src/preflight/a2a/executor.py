import logging
from collections.abc import Awaitable, Callable

from a2a.helpers.proto_helpers import new_data_part
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.tasks import TaskUpdater
from a2a.types import Part, Role, Task, TaskState, TaskStatus
from a2a.utils.errors import InternalError

from preflight.a2a.card import INPUT_MODE, OUTPUT_MODE
from preflight.agent.models import AgentStatus
from preflight.models import AnalysisResult, Requirement

logger = logging.getLogger(__name__)


def _requirement(context: RequestContext) -> Requirement:
    message = context.message
    if (
        message is None
        or message.role != Role.ROLE_USER
        or any(
            not part.HasField("text") or part.media_type not in ("", INPUT_MODE)
            for part in message.parts
        )
    ):
        raise ValueError("Expected a plain-text user message")
    return Requirement(description=context.get_user_input())


def _task_updater(context: RequestContext, event_queue: EventQueue) -> TaskUpdater:
    task_id, context_id = context.task_id, context.context_id
    if not task_id or not context_id:
        raise InternalError()
    return TaskUpdater(event_queue, task_id, context_id)


class PreFlightAgentExecutor(AgentExecutor):
    def __init__(self, analyze: Callable[[Requirement], Awaitable[AnalysisResult]]) -> None:
        self._analyze = analyze

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        try:
            requirement = _requirement(context)
        except ValueError:
            requirement = None

        updater = _task_updater(context, event_queue)
        if context.current_task is None:
            await event_queue.enqueue_event(
                Task(
                    id=updater.task_id,
                    context_id=updater.context_id,
                    status=TaskStatus(state=TaskState.TASK_STATE_SUBMITTED),
                )
            )

        if requirement is None:
            await updater.reject(
                updater.new_agent_message(
                    parts=[Part(text="Send a non-blank plain-text requirement.")]
                )
            )
            return

        await updater.start_work()
        try:
            result = await self._analyze(requirement)
            part = new_data_part(result.model_dump(mode="json"), media_type=OUTPUT_MODE)
        except Exception:
            logger.warning("PreFlight requirement analysis failed")
            await updater.failed(
                updater.new_agent_message(parts=[Part(text="Requirement analysis failed.")])
            )
            return

        await updater.add_artifact(
            parts=[part],
            name="requirement-analysis",
            metadata={"provisional": result.investigation_status != AgentStatus.COMPLETED},
            last_chunk=True,
        )
        await updater.complete()

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        # The SDK cancels execute() after this hook publishes the terminal state.
        await _task_updater(context, event_queue).cancel()
