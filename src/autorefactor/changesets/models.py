from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class ChangesetStatus(str, Enum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    DONE = "done"
    SKIPPED = "skipped"
    BLOCKED = "blocked"


class ChangesetTarget(BaseModel):
    repo: str
    path: str
    symbol: str | None = None
    unit_id: str | None = None
    analysis_start_line: int | None = None
    analysis_end_line: int | None = None


class Changeset(BaseModel):
    id: str
    title: str
    action: str
    brief: str
    rationale: str
    confidence: float = 0.5
    targets: list[ChangesetTarget] = Field(default_factory=list)
    depends_on: list[str] = Field(default_factory=list)
    parallel_group: str | None = None
    acceptance: str = "Build and tests still pass for touched packages."
    metrics_delta: dict[str, Any] = Field(default_factory=dict)
    status: ChangesetStatus = ChangesetStatus.PENDING
    evidence_refs: list[str] = Field(default_factory=list)
    notes: str = ""
    # UI decide-now / agent-execute-later: proceed | skip | blocked
    user_decision: str | None = None
    target_fingerprint: str | None = None
    finding_key: str = ""
    evidence_files: dict[str, str | None] = Field(default_factory=dict)
    test_inventory: dict[str, str] | None = None
    disposition: str | None = None
    review_evidence: list[str] = Field(default_factory=list)
    reopened: str | None = None


class QueueDecision(BaseModel):
    item_id: str
    finding_key: str
    disposition: str
    actor: str
    at: str
    reason: str = ""
    evidence: list[str] = Field(default_factory=list)
    files: dict[str, str | None] = Field(default_factory=dict)
    test_inventory: dict[str, str] | None = None
    legacy_fingerprint: str | None = None
    gate: str | None = None
    request: str | None = None


class NextChangesetResult(BaseModel):
    changeset: Changeset | None = None
    needs_confirmation: bool = False
    hitl_reason: str | None = None
    questions: list[str] = Field(default_factory=list)
    done: bool = False
