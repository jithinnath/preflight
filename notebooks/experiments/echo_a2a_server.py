import asyncio

import uvicorn
from fastapi import FastAPI

from a2a.server.routes.fastapi_routes import (
    add_a2a_routes_to_fastapi,
)
from a2a.server.routes.agent_card_routes import (
    create_agent_card_routes,
)
from a2a.server.routes.jsonrpc_routes import (
    create_jsonrpc_routes,
)
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.server.agent_execution import (
    AgentExecutor,
    RequestContext,
)
from a2a.server.events import EventQueue
from a2a.types import (
    AgentCard,
    AgentSkill,
    AgentCapabilities,
    AgentInterface,
    Part,
    Task,
    TaskStatus,
    TaskState,
)

from uuid import uuid4
from a2a.types import Message, Role


skill = AgentSkill(
    id="echo",
    name="Echo",
    description="Returns the message received from the client.",
    tags=["echo", "experiment"],
    examples=[
        "Hello PreFlight",
        "Echo this message",
    ],
    input_modes=["text/plain"],
    output_modes=["text/plain"],
)


agent_card = AgentCard(
    name="PreFlight Echo Agent",
    description="An experimental A2A agent for learning.",
    version="0.1.0",
    supported_interfaces=[
        AgentInterface(
            url="http://localhost:9999/",
            protocol_binding="JSONRPC",
            protocol_version="1.0",
        )
    ],
    capabilities=AgentCapabilities(
        streaming=True,
        push_notifications=False,
    ),
    default_input_modes=["text/plain"],
    default_output_modes=["text/plain"],
    skills=[skill],
)


class EchoAgentExecutor(AgentExecutor):

    async def execute(
        self,
        context: RequestContext,
        event_queue: EventQueue,
    ) -> None:

        user_input = context.get_user_input()
        task = context.current_task

        if task is None:
            task = Task(
                id=context.task_id,
                context_id=context.context_id,
                status=TaskStatus(
                    state=TaskState.TASK_STATE_SUBMITTED
                ),
            )

            await event_queue.enqueue_event(task)

            updater = TaskUpdater(
                event_queue,
                task.id,
                task.context_id,
            )

            await updater.start_work()

            clarification = Message(
                message_id=str(uuid4()),
                task_id=task.id,
                context_id=task.context_id,
                role=Role.ROLE_AGENT,
                parts=[
                    Part(text="Where should backups be stored?")
                ],
            )

            await updater.requires_input(
                message=clarification
            )

            return

        updater = TaskUpdater(
            event_queue,
            task.id,
            task.context_id,
        )

        await updater.start_work()

        await asyncio.sleep(5)

        await updater.add_artifact(
            parts=[
                Part(
                    text=f"Backup destination confirmed: {user_input}"
                )
            ],
            name="echo-result",
        )

        await updater.complete()    

    async def cancel(
        self,
        context: RequestContext,
        event_queue: EventQueue,
    ) -> None:

        updater = TaskUpdater(
            event_queue,
            context.task_id,
            context.context_id,
        )

        await updater.cancel()


task_store = InMemoryTaskStore()

executor = EchoAgentExecutor()

request_handler = DefaultRequestHandler(
    agent_executor=executor,
    task_store=task_store,
    agent_card=agent_card,
)


app = FastAPI(title="PreFlight Echo Agent")

add_a2a_routes_to_fastapi(
    app,
    agent_card_routes=create_agent_card_routes(agent_card),
    jsonrpc_routes=create_jsonrpc_routes(
        request_handler,
        rpc_url="/",
    ),
)


if __name__ == "__main__":
    uvicorn.run(
        app,
        host="127.0.0.1",
        port=9999,
    )