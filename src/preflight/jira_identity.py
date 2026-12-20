"""Validation for canonical numeric Jira identifiers."""

import re
from typing import TypeGuard

_ID = re.compile(r"[1-9][0-9]{0,19}")


def is_jira_id(value: object) -> TypeGuard[str]:
    return isinstance(value, str) and _ID.fullmatch(value) is not None
