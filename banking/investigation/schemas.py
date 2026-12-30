from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

Kind = Literal["PAYMENT_FAILED", "RECONCILIATION_MISMATCH"]
Outcome = Literal["FAILED_PAYMENT_CONFIRMED", "REPLICA_MISMATCH_PERSISTS",
                  "REPLICA_MATCHES_NOW", "EVIDENCE_CHANGED", "INSUFFICIENT_EVIDENCE"]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Payment(Strict):
    transaction_id: UUID
    account_id: UUID
    amount_minor: int = Field(strict=True, gt=0, le=1_000_000_000_000)
    currency: Literal["USD", "INR", "EUR"]
    status: Literal["pending", "settled", "failed", "reversed", "cancelled"]
    created_at: datetime
    updated_at: datetime
    version: int = Field(strict=True, ge=1)


class History(Strict):
    schema_version: Literal[1]
    transaction_id: UUID
    kind: Kind
    reason: Literal["FAILED_STATUS", "MISSING_TARGET", "TARGET_ONLY", "ROW_MISMATCH"]
    source: Payment | None
    target: Payment | None

    @model_validator(mode="after")
    def coherent(self):
        if any(row is not None and row.transaction_id != self.transaction_id
               for row in (self.source, self.target)):
            raise ValueError("Historical evidence transaction ID mismatch")
        if self.kind == "PAYMENT_FAILED":
            if not (self.source is not None and self.source == self.target
                    and self.source.status == "failed" and self.reason == "FAILED_STATUS"):
                raise ValueError("Invalid historical failed-payment evidence")
        else:
            expected = ("MISSING_TARGET" if self.target is None else
                        "TARGET_ONLY" if self.source is None else "ROW_MISMATCH")
            if self.source == self.target or self.reason != expected:
                raise ValueError("Invalid historical mismatch evidence")
        return self


class LiveEvidence(Strict):
    status: Literal["ok", "unavailable"]
    source: Payment | None
    target: Payment | None
    target_deleted: bool = False

    @model_validator(mode="after")
    def coherent(self):
        if self.status == "unavailable" and (self.source is not None or self.target is not None):
            raise ValueError("Unavailable evidence cannot supply partial records")
        if self.target_deleted and self.target is not None:
            raise ValueError("Deleted target cannot be an active row")
        return self


class Policy(Strict):
    policy_id: str
    version: int = Field(ge=1)
    topic: str
    approved: bool
    effective_from: date
    effective_to: date
    title: str
    text: str = Field(min_length=1, max_length=1800)

    @model_validator(mode="after")
    def date_range(self):
        if self.effective_from >= self.effective_to:
            raise ValueError("Invalid policy validity range")
        return self


class Citation(Strict):
    chunk_id: str
    policy_id: str
    version: int
    quote: str
    effective_from: date
    effective_to: date


class TraceSpan(Strict):
    node: Literal["intake", "read_evidence", "assess", "retrieve_policy", "grounded", "escalate", "report"]
    duration_ms: float = Field(ge=0, allow_inf_nan=False)
    result: Literal["ok"] = "ok"


class Report(Strict):
    request_key: str = Field(pattern=r"^[0-9a-f]{64}$")
    case_id: UUID
    transaction_id: UUID
    as_of: date
    kind: Kind
    outcome: Outcome
    recommendation: str
    human_review: Literal[True] = True
    historical: History
    live: LiveEvidence
    citations: list[Citation]
    evidence_refs: list[Literal["HISTORICAL_REQUEST", "LIVE_SOURCE", "LIVE_TARGET"]]
    retrieval_mode: str
    retrieved_chunk_ids: list[str]
    tool_events: list[str]
    graph_path: list[str]
    limitations: list[str]
    # Existing M3 case JSON need not be rewritten.
    trace: list[TraceSpan] = Field(default_factory=list)

    @model_validator(mode="after")
    def trace_matches_path(self):
        if self.trace and [s.node for s in self.trace] != self.graph_path:
            raise ValueError("Trace must follow the recorded graph path")
        return self
