"""Bounded LangGraph workflow: read-only tools, policy RAG, grounded review case."""
import hashlib
from time import perf_counter
from typing import TypedDict
from uuid import NAMESPACE_URL, UUID, uuid5

from langchain_core.tools import StructuredTool
from langgraph.graph import END, START, StateGraph

from banking.investigation.evidence import lookup
from banking.investigation.rag import eligible
from banking.investigation.schemas import Citation, History, LiveEvidence, Report
from banking.operations import canonical
from banking.investigation.telemetry import NODE_DURATION

RULES = {
    "FAILED_PAYMENT_CONFIRMED": ("failed_payment", "Refer the recorded failed payment to a payment operations analyst; independently verify ledger and settlement evidence."),
    "REPLICA_MISMATCH_PERSISTS": ("replica_mismatch", "Refer the observed source/replica discrepancy to data reconciliation; verify CDC lag before repair."),
    "REPLICA_MATCHES_NOW": ("replica_restored", "Preserve the historical mismatch and current matching evidence for review; do not infer customer or merchant settlement."),
    "EVIDENCE_CHANGED": ("evidence_changed", "Refer changed version or status evidence to a reviewer; the original observation may no longer apply."),
    "INSUFFICIENT_EVIDENCE": ("missing_evidence", "Escalate for authoritative evidence and applicable approved policy; do not infer financial outcome."),
}

QUERY = {
    "failed_payment": "failed unsuccessful payment status analyst review ledger merchant settlement evidence",
    "replica_mismatch": "analytical replica row missing or divergent operational source CDC lag data reconciliation",
    "replica_restored": "historically missing replica row corrected now matches unchanged source preserve recovery audit review",
    "evidence_changed": "new version changed transaction state differs from queued observation re-read evidence",
    "missing_evidence": "missing unavailable authoritative source records insufficient evidence human review",
}


def classify(history: History, live: LiveEvidence) -> str:
    if live.status != "ok" or (live.source is None and live.target is None):
        return "INSUFFICIENT_EVIDENCE"
    if history.kind == "PAYMENT_FAILED":
        if live.source == live.target == history.source and live.source is not None:
            return "FAILED_PAYMENT_CONFIRMED"
        return "EVIDENCE_CHANGED"
    if live.source is not None and live.source == live.target == history.source:
        return "REPLICA_MATCHES_NOW"
    if live.source == history.source and live.target == history.target:
        return "REPLICA_MISMATCH_PERSISTS"
    return "EVIDENCE_CHANGED"


class State(TypedDict, total=False):
    claimed: dict
    history: dict
    as_of: str
    current: dict
    outcome: str
    topic: str
    docs: list
    citations: list
    path: list
    tools: list
    report: dict
    trace: list


class Investigator:
    def __init__(self, index, read=lookup):
        self.index = index
        # Explicit, bounded tool calls; no model can select a write or arbitrary URL.
        def read_evidence(transaction_id: str) -> dict:
            """Read current source and analytical replica for one transaction."""
            return read(transaction_id)

        def find_policy(query: str, as_of: str) -> list[dict]:
            """Retrieve approved, date-effective fictional policy chunks."""
            return self.index.search(query,as_of)

        self.read_tool = StructuredTool.from_function(read_evidence)
        self.policy_tool = StructuredTool.from_function(find_policy)
        g = StateGraph(State)
        for name, fn in [("intake",self.intake),("read_evidence",self.read),("assess",self.assess),
                         ("retrieve_policy",self.retrieve),("grounded",self.grounded),
                         ("escalate",self.escalate),("report",self.report)]:
            g.add_node(name,self.instrument(name,fn))
        g.add_edge(START,"intake")
        g.add_edge("intake","read_evidence")
        g.add_edge("read_evidence","assess")
        g.add_edge("assess","retrieve_policy")
        g.add_conditional_edges("retrieve_policy",self.route,{"grounded":"grounded","escalate":"escalate"})
        g.add_edge("grounded","report")
        g.add_edge("escalate","report")
        g.add_edge("report",END)
        self.graph = g.compile()

    @staticmethod
    def instrument(name, fn):
        def invoke(state):
            started = perf_counter()
            try:
                update = fn(state)
            except Exception:
                NODE_DURATION.labels(name,"error").observe(perf_counter()-started)
                raise
            elapsed = perf_counter()-started
            NODE_DURATION.labels(name,"ok").observe(elapsed)
            trace = state.get("trace",[]) + [{"node":name,"duration_ms":round(elapsed*1000,3),"result":"ok"}]
            update["trace"] = trace
            if "report" in update:
                update["report"] = Report.model_validate(update["report"] | {"trace":trace}).model_dump(mode="json")
            return update
        return invoke

    def intake(self,s):
        raw=s["claimed"]
        h=History.model_validate(raw["evidence"])
        if (str(h.transaction_id)!=str(raw["transaction_id"]) or h.kind!=raw["kind"]
            or hashlib.sha256(canonical(raw["evidence"]).encode()).hexdigest()!=raw["request_key"]):
            raise ValueError("Queued evidence identity/key mismatch")
        return {"history":h.model_dump(mode="json"),"as_of":raw["queued_at"].date().isoformat(),
                "path":["intake"], "tools":[]}

    def read(self,s):
        current=LiveEvidence.model_validate(self.read_tool.invoke({"transaction_id":s["history"]["transaction_id"]}))
        identity=UUID(s["history"]["transaction_id"])
        if any(r is not None and r.transaction_id!=identity for r in (current.source,current.target)):
            raise ValueError("Live tool returned a different transaction")
        return {"current":current.model_dump(mode="json"),"path":s["path"]+["read_evidence"],
                "tools":s["tools"]+["read_evidence:"+current.status]}

    def assess(self,s):
        outcome=classify(History.model_validate(s["history"]),LiveEvidence.model_validate(s["current"]))
        return {"outcome":outcome,"topic":RULES[outcome][0],"path":s["path"]+["assess"]}

    def retrieve(self,s):
        docs=self.policy_tool.invoke({"query":QUERY[s["topic"]],"as_of":s["as_of"]})
        # Retrieval cannot authorize unknown, expired or modified policy content.
        verified=[d for d in docs if self.index.by_chunk.get(d["chunk_id"])==d and eligible(d,s["as_of"])]
        relevant=[d for d in verified if d["topic"]==s["topic"]]
        citations=[Citation(chunk_id=d["chunk_id"],policy_id=d["policy_id"],version=d["version"],
                   quote=d["text"],effective_from=d["effective_from"],effective_to=d["effective_to"]).model_dump(mode="json")
                   for d in relevant]
        return {"docs":verified,"citations":citations,"path":s["path"]+["retrieve_policy"],
                "tools":s["tools"]+["find_policy:ok"]}

    def route(self,s):
        return "grounded" if s["citations"] else "escalate"

    def grounded(self,s):
        return {"path":s["path"]+["grounded"]}

    def escalate(self,s):
        return {"outcome":"INSUFFICIENT_EVIDENCE","path":s["path"]+["escalate"]}

    def report(self,s):
        raw=s["claimed"]
        current=LiveEvidence.model_validate(s["current"])
        refs=["HISTORICAL_REQUEST"]
        if current.source is not None: refs.append("LIVE_SOURCE")
        if current.target is not None: refs.append("LIVE_TARGET")
        result=Report(request_key=raw["request_key"],case_id=uuid5(NAMESPACE_URL,"banking-case/"+raw["request_key"]),
            transaction_id=raw["transaction_id"],as_of=s["as_of"],kind=raw["kind"],outcome=s["outcome"],
            recommendation=RULES[s["outcome"]][1],historical=s["history"],live=s["current"],citations=s["citations"],
            evidence_refs=refs,retrieval_mode=self.index.encoder.name,retrieved_chunk_ids=[d["chunk_id"] for d in s["docs"]],
            tool_events=s["tools"],graph_path=s["path"]+["report"],
            limitations=["Synthetic records; separate source/replica reads are not an atomic distributed snapshot.",
                         "No ledger or actual payment execution is available. Human review is mandatory."]+
                         ([] if s["citations"] else ["No applicable approved policy was retrieved."]))
        return {"report":result.model_dump(mode="json")}

    def run(self,claimed):
        return self.graph.invoke({"claimed":claimed})["report"]
