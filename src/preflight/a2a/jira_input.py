from a2a.types import Message, Role
from google.protobuf.struct_pb2 import Value


def jira_work_item(data: Value) -> dict[str, str]:
    # Jira sends plain strings at these paths. Other protobuf kinds expose empty
    # values through these accessors, so malformed and unknown fields stay out.
    invocation = data.struct_value.fields
    issue = invocation.get("issue", Value()).struct_value.fields
    fields = issue.get("fields", Value()).struct_value.fields
    work_item = {
        "id": issue.get("id", Value()).string_value,
        "key": fields.get("key", Value()).string_value,
        "summary": fields.get("summary", Value()).string_value,
        "description": fields.get("description", Value()).string_value,
    }
    context = {key: value for key, value in work_item.items() if value.strip()}
    invocation_type = invocation.get("invocationType", Value()).string_value
    if context and invocation_type.strip():
        context["invocationType"] = invocation_type
    return context


def jira_assignment_issue_id(message: Message | None) -> str | None:
    """Return the candidate ID, or an empty string for invalid assignment identity."""
    if message is None or message.task_id or message.role != Role.ROLE_USER:
        return None

    data_parts = [
        part.data
        for part in message.parts
        if part.WhichOneof("content") == "data" and part.media_type in ("", "application/json")
    ]
    assignments = [
        data
        for data in data_parts
        if data.struct_value.fields.get("invocationType", Value()).string_value
        == "ISSUE_ASSIGNMENT"
    ]
    if not assignments:
        return None
    if (
        len(assignments) != 1
        or sum("issue" in data.struct_value.fields for data in data_parts) != 1
    ):
        return ""
    return jira_work_item(assignments[0]).get("id", "")
