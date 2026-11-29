"""Request models and status constants."""
from __future__ import annotations

import re
from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator

NAME_PATTERN = r"^[A-Za-z0-9 ._-]{1,80}$"

# Incident lifecycle
DETECTED = "detected"
AWAITING_APPROVAL = "awaiting_approval"
REMEDIATING = "remediating"
VERIFYING = "verifying"
RECOVERED = "recovered"
ESCALATED = "escalated"
DIAGNOSED = "diagnosed"
RESOLVED = "resolved"                    # diagnostics incident closed after Nagios reported OK
RESOLVED_MANUALLY = "resolved_manually"  # escalated incident fixed by a human
FALSE_ALARM = "false_alarm"              # service was healthy when the engine checked
REJECTED = "rejected"                    # operator declined a manual-approval incident

ACTIVE_STATUSES = (DETECTED, AWAITING_APPROVAL, REMEDIATING, VERIFYING)
OPEN_STATUSES = ACTIVE_STATUSES + (ESCALATED, DIAGNOSED)  # a new event for these is a duplicate
TERMINAL_STATUSES = (RECOVERED, RESOLVED, RESOLVED_MANUALLY, FALSE_ALARM, REJECTED)

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class EventIn(BaseModel):
    """A monitoring event. All fields are validated; none is ever executed."""

    host: str = Field(pattern=NAME_PATTERN)
    service: str = Field(pattern=NAME_PATTERN)
    state: Literal["OK", "WARNING", "CRITICAL", "UNKNOWN"]
    state_type: Literal["SOFT", "HARD"]
    attempt: int = Field(default=1, ge=0, le=100)
    output: str = Field(default="", max_length=500)
    last_state_change: Optional[int] = Field(default=None, ge=0)
    source: str = Field(default="nagios", pattern=r"^[a-z0-9_-]{1,20}$")

    @field_validator("output")
    @classmethod
    def _clean_output(cls, v: str) -> str:
        return _CONTROL.sub(" ", v)


class InjectionIn(BaseModel):
    host: str = Field(pattern=NAME_PATTERN)
    scenario: Literal["nginx_stop", "nginx_break", "disk_fill", "restore"]
