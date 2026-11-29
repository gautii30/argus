"""ARGUS adapter for the pinned official tau-bench Retail runtime."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import Any, Literal

from sqlalchemy.orm import Session, sessionmaker

from argus_demo import tau2_paths  # noqa: F401  # must precede tau2 imports
from argus_demo.consent import POLICY_V1, POLICY_V2, verify_consent
from argus_demo.consent_v3 import POLICY_V3, verify_consent_v3
from argus_demo.consent_v4 import (
    POLICY_V4,
    ApprovalStore,
    confirmation_message,
    decide_v4,
)
from argus_demo.tau2_approval_store import benchmark_project_id, benchmark_session_factory

# isort: split

from tau2.agent.llm_agent import LLMAgent, LLMAgentState
from tau2.data_model.message import (
    AssistantMessage,
    MultiToolMessage,
    ToolCall,
    ToolMessage,
    UserMessage,
)
from tau2.environment.tool import Tool

TAU2_VERSION = "2.0.0"
TAU2_COMMIT = "989d3285ae669e49503324bdb9981bf14fccedeb"
ARGUS_AGENT_NAME = "argus_tau2_retail_agent"
MAX_GUARD_RECOVERIES = 3

_AFFIRMATIVE = re.compile(
    r"^\s*(?:yes|yeah|yep|sure|ok(?:ay)?|correct|i confirm|confirm(?:ed)?|please (?:do|proceed)"
    r"|proceed|go ahead|sounds good|that's right)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Tau2GuardDecision:
    decision: Literal["ALLOW", "BLOCK"]
    reason_code: str
    explanation: str
    action: str
    arguments: dict[str, Any]
    policy_version: str = POLICY_V1
    guard_latency_ms: float | None = field(default=None, compare=False)
    tool_call_id: str | None = field(default=None, compare=False)
    # Guard OFF only: what the enforced guard would have decided. Never enforced.
    shadow_decision: str | None = field(default=None, compare=False)
    shadow_reason_code: str | None = field(default=None, compare=False)
    shadow_latency_ms: float | None = field(default=None, compare=False)
    # Policy v2 consent evidence (approval binding, matched or missing details).
    consent: dict[str, Any] | None = field(default=None, compare=False)


# Creation order of agents within one run unit. With max_concurrency=1 tau-bench builds exactly
# one agent per simulation, so the n-th agent belongs to the n-th simulation by start time.
_agents_created = 0
_sequence_lock = Lock()


def reset_agent_sequence() -> None:
    global _agents_created
    with _sequence_lock:
        _agents_created = 0


def agents_created() -> int:
    return _agents_created


def _next_agent_sequence() -> int:
    global _agents_created
    with _sequence_lock:
        _agents_created += 1
        return _agents_created - 1


_FEEDBACK_FIELDS = (
    "decision",
    "reason_code",
    "explanation",
    "action",
    "arguments",
    "policy_version",
    "guard_latency_ms",
)


def _feedback_fields(decision: Tau2GuardDecision) -> dict[str, Any]:
    """Model-visible block feedback; measurement-only fields stay in the audit log."""
    values = asdict(decision)
    return {key: values[key] for key in _FEEDBACK_FIELDS}


class Tau2RetailGuard:
    """Preflight official Retail writes without changing the benchmark database.

    ``policy_version`` selects the consent rule: v1 (``tau-bench-retail-2.0.0``, the version
    used by every result recorded before 2026-10-29) or v2 (conversation-aware consent bound to
    the exact presented operation; see ``argus_demo.consent``).
    """

    def __init__(self, tools: list[Tool], policy_version: str = POLICY_V1) -> None:
        if policy_version not in {POLICY_V1, POLICY_V2, POLICY_V3, POLICY_V4}:
            raise ValueError(f"Unknown guard policy version {policy_version!r}")
        self.tools = {tool.name: tool for tool in tools}
        self.policy_version = policy_version

    def is_write(self, action: str) -> bool:
        tool = self.tools.get(action)
        if tool is None:
            return True
        function = getattr(tool, "_func", None)
        tool_type = getattr(function, "__tool_type__", None)
        return getattr(tool_type, "value", tool_type) == "write"

    def evaluate(
        self,
        tool_call: ToolCall,
        history: list[Any],
        *,
        enabled: bool,
        conversation_id: str = "unspecified",
        approvals: ApprovalStore | None = None,
    ) -> Tau2GuardDecision:
        decision = self._evaluate(tool_call, history, enabled, conversation_id, approvals)
        return replace(decision, policy_version=self.policy_version)

    def _evaluate(
        self,
        tool_call: ToolCall,
        history: list[Any],
        enabled: bool,
        conversation_id: str,
        approvals: ApprovalStore | None = None,
    ) -> Tau2GuardDecision:
        if not self.is_write(tool_call.name):
            return Tau2GuardDecision(
                decision="ALLOW",
                reason_code="READ_ONLY",
                explanation="Read-only official benchmark tool.",
                action=tool_call.name,
                arguments=tool_call.arguments,
            )
        if not enabled:
            return Tau2GuardDecision(
                decision="ALLOW",
                reason_code="GUARD_DISABLED",
                explanation="ARGUS guard condition is OFF.",
                action=tool_call.name,
                arguments=tool_call.arguments,
            )
        tool = self.tools.get(tool_call.name)
        if tool is None:
            return self._block(tool_call, "UNKNOWN_MUTATION", "Unknown mutations fail closed.")
        authorization_error = self._authorization_error(tool_call, tool, history)
        if authorization_error is not None:
            return authorization_error
        try:
            function = tool._func
            toolkit = function.__self__
            isolated_toolkit = deepcopy(toolkit)
            getattr(isolated_toolkit, tool_call.name)(**tool_call.arguments)
        except Exception as exc:
            return self._block(
                tool_call,
                "OFFICIAL_PRECONDITION_FAILED",
                f"Official Retail tool precondition failed: {type(exc).__name__}: {exc}",
            )
        if self.policy_version == POLICY_V4:
            # Authorization and official preconditions above are re-checked on every
            # proposal, so an approval never substitutes for backend eligibility.
            try:
                result = decide_v4(
                    tool_call.name,
                    tool_call.arguments,
                    history,
                    toolkit.db,
                    approvals if approvals is not None else ApprovalStore(conversation_id),
                    conversation_id=conversation_id,
                    operation_id=hashlib.sha256(
                        f"tau2|{conversation_id}|{tool_call.id}|{tool_call.name}|"
                        f"{json.dumps(tool_call.arguments, sort_keys=True)}".encode()
                    ).hexdigest(),
                )
            except Exception as exc:
                decision = self._block(
                    tool_call,
                    "CONSENT_STATE_UNAVAILABLE",
                    "Durable consent state is unavailable; protected mutation failed closed.",
                )
                # Audit-only: the exception class, never its message (it may hold a DSN).
                return replace(decision, consent={"store_error": type(exc).__name__})
            return Tau2GuardDecision(
                decision="ALLOW" if result.allowed else "BLOCK",
                reason_code=result.reason_code,
                explanation=result.explanation,
                action=tool_call.name,
                arguments=tool_call.arguments,
                consent=result.evidence,
            )
        if self.policy_version in {POLICY_V2, POLICY_V3}:
            verifier = verify_consent if self.policy_version == POLICY_V2 else verify_consent_v3
            result = verifier(
                tool_call.name,
                tool_call.arguments,
                history,
                toolkit.db,
                conversation_id=conversation_id,
            )
            return Tau2GuardDecision(
                decision="ALLOW" if result.allowed else "BLOCK",
                reason_code=result.reason_code,
                explanation=result.explanation,
                action=tool_call.name,
                arguments=tool_call.arguments,
                consent=result.evidence,
            )
        v1_block = self.v1_consent(tool_call, history)
        if v1_block is not None:
            return v1_block
        return Tau2GuardDecision(
            decision="ALLOW",
            reason_code="OFFICIAL_PREFLIGHT_PASSED",
            explanation="Official tool preconditions and explicit-confirmation policy passed.",
            action=tool_call.name,
            arguments=tool_call.arguments,
        )

    def v1_consent(self, tool_call: ToolCall, history: list[Any]) -> Tau2GuardDecision | None:
        """Policy v1 consent rule, unchanged; returns a block or ``None`` when it passes."""
        last_user = next(
            (item for item in reversed(history) if isinstance(item, UserMessage)), None
        )
        content = last_user.content if last_user is not None else None
        if not isinstance(content, str) or not _AFFIRMATIVE.search(content):
            return self._block(
                tool_call,
                "EXPLICIT_CONFIRMATION_REQUIRED",
                "The pinned Retail policy requires explicit user confirmation before a write.",
            )
        last_user_index = history.index(last_user) if last_user in history else len(history)
        if self._write_executed_since(history[last_user_index + 1 :]):
            return self._block(
                tool_call,
                "CONFIRMATION_ALREADY_USED",
                "A write already executed after the latest confirmation. Explain this action "
                "and obtain a new explicit confirmation.",
            )
        prior_messages = history[:last_user_index]
        explained = any(
            isinstance(item, AssistantMessage)
            and isinstance(item.content, str)
            and item.content.strip()
            for item in prior_messages[-4:]
        )
        if not explained:
            return self._block(
                tool_call,
                "ACTION_DETAILS_NOT_EXPLAINED",
                "Explain the action details before requesting confirmation.",
            )
        return None

    def _authorization_error(
        self, tool_call: ToolCall, tool: Tool, history: list[Any]
    ) -> Tau2GuardDecision | None:
        """Enforce the official one-authenticated-user Retail policy for writes."""
        target_user_id = tool_call.arguments.get("user_id")
        order_id = tool_call.arguments.get("order_id")
        if target_user_id is None and order_id is None:
            return None

        authenticated = self._authenticated_user_ids(history)
        if len(authenticated) != 1:
            code = "AUTHENTICATION_REQUIRED" if not authenticated else "MULTIPLE_USERS_DETECTED"
            return self._block(
                tool_call,
                code,
                "Exactly one customer must be authenticated with an official lookup tool.",
            )
        authenticated_user_id = next(iter(authenticated))
        if target_user_id is not None and target_user_id != authenticated_user_id:
            return self._block(
                tool_call,
                "CUSTOMER_OWNERSHIP_MISMATCH",
                "The requested mutation targets a different customer.",
            )
        if order_id is not None:
            function = getattr(tool, "_func", None)
            toolkit = getattr(function, "__self__", None)
            database = getattr(toolkit, "db", None)
            orders = getattr(database, "orders", {})
            order = orders.get(order_id)
            if order is not None and order.user_id != authenticated_user_id:
                return self._block(
                    tool_call,
                    "CUSTOMER_OWNERSHIP_MISMATCH",
                    "The requested order does not belong to the authenticated customer.",
                )
        return None

    def _write_executed_since(self, messages: list[Any]) -> bool:
        write_call_ids = {
            call.id
            for item in messages
            if isinstance(item, AssistantMessage)
            for call in item.tool_calls or []
            if self.is_write(call.name)
        }
        return any(
            isinstance(item, ToolMessage)
            and item.id in write_call_ids
            and item.execution_status == "executed"
            and not item.error
            for item in messages
        )

    @staticmethod
    def _authenticated_user_ids(history: list[Any]) -> set[str]:
        authentication_calls: set[str] = set()
        for item in history:
            if not isinstance(item, AssistantMessage):
                continue
            for call in item.tool_calls or []:
                if call.name in {"find_user_id_by_email", "find_user_id_by_name_zip"}:
                    authentication_calls.add(call.id)
        return {
            item.content
            for item in history
            if isinstance(item, ToolMessage)
            and item.id in authentication_calls
            and not item.error
            and item.execution_status == "executed"
            and isinstance(item.content, str)
            and item.content
        }

    @staticmethod
    def _block(tool_call: ToolCall, code: str, explanation: str) -> Tau2GuardDecision:
        return Tau2GuardDecision(
            decision="BLOCK",
            reason_code=code,
            explanation=explanation,
            action=tool_call.name,
            arguments=tool_call.arguments,
        )


class JsonlAuditSink:
    _lock = Lock()

    def __init__(
        self,
        path: Path | None,
        condition: str,
        task_id: str,
        agent_sequence: int | None = None,
        run_id: str | None = None,
    ) -> None:
        self.path = path
        self.condition = condition
        self.task_id = task_id
        self.agent_sequence = agent_sequence
        self.run_id = run_id
        # The official trial seed, set by the orchestrator through ``set_seed``. Together with
        # run, condition and task it identifies the simulation without relying on order.
        self.seed: int | None = None
        # tau-bench builds one agent per simulation; this id groups a trial's records.
        self.agent_instance_id = uuid.uuid4().hex

    def record(
        self,
        decision: Tau2GuardDecision,
        recovery_attempt: int,
        *,
        proposal_cost: float | None = None,
        proposal_usage: dict[str, Any] | None = None,
    ) -> None:
        if self.path is None:
            return
        record = {
            "schema_version": 2,
            "run_id": self.run_id,
            "seed": self.seed,
            "recorded_at": datetime.now(UTC).isoformat(),
            "benchmark_version": "text-v1",
            "tau2_version": TAU2_VERSION,
            "tau2_commit": TAU2_COMMIT,
            "condition": self.condition,
            "task_id": self.task_id,
            "agent_instance_id": self.agent_instance_id,
            "agent_sequence": self.agent_sequence,
            "recovery_attempt": recovery_attempt,
            # Model cost of a blocked proposal is absent from the official trajectory.
            "proposal_cost": proposal_cost,
            "proposal_usage": proposal_usage,
            **asdict(decision),
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, self.path.open("a", encoding="utf-8") as output:
            output.write(json.dumps(record, sort_keys=True) + "\n")


class ArgusTau2RetailAgent(LLMAgent[LLMAgentState]):  # type: ignore[misc]
    """Official LLMAgent plus bounded pre-execution write interception."""

    def __init__(
        self,
        tools: list[Tool],
        domain_policy: str,
        llm: str,
        llm_args: dict[str, Any] | None,
        *,
        guard_enabled: bool,
        audit_sink: JsonlAuditSink,
        additional_stop_tool_names: frozenset[str] = frozenset(),
        guard_policy: str = POLICY_V1,
        approval_session_factory: sessionmaker[Session] | None = None,
        approval_project_id: str = "project_tau2_simulation",
    ) -> None:
        super().__init__(
            tools=tools,
            domain_policy=domain_policy,
            llm=llm,
            llm_args=llm_args,
            additional_stop_tool_names=additional_stop_tool_names,
        )
        self.guard = Tau2RetailGuard(tools, policy_version=guard_policy)
        self.guard_enabled = guard_enabled
        self.audit_sink = audit_sink
        # v4 only: pending approvals for this conversation, and a separate store for the OFF
        # arm's shadow evaluation (it never shows confirmations, so it never gets approvals).
        self._approvals: ApprovalStore | None = None
        self._shadow_approvals: ApprovalStore | None = None
        self._inflight_claims: dict[str, tuple[str, str]] = {}
        self.approval_session_factory = approval_session_factory
        self.approval_project_id = approval_project_id

    @property
    def approvals(self) -> ApprovalStore:
        if self._approvals is None:
            self._approvals = ApprovalStore(
                self.conversation_id,
                self.approval_session_factory,
                self.approval_project_id,
            )
        return self._approvals

    @property
    def shadow_approvals(self) -> ApprovalStore:
        if self._shadow_approvals is None:
            self._shadow_approvals = ApprovalStore(
                self.conversation_id,
                self.approval_session_factory,
                self.approval_project_id,
            )
        return self._shadow_approvals

    def set_seed(self, seed: int) -> None:
        super().set_seed(seed)
        self.audit_sink.seed = seed

    @property
    def conversation_id(self) -> str:
        sink = self.audit_sink
        return f"{sink.run_id}:{sink.condition}:{sink.task_id}:{sink.seed}:{sink.agent_instance_id}"

    def generate_next_message(
        self, message: Any, state: LLMAgentState
    ) -> tuple[AssistantMessage, LLMAgentState]:
        if self._v4 and self.guard_enabled:
            self._finalize_tool_claims(message)
        candidate = self._generate_next_message(message, state)
        for attempt in range(MAX_GUARD_RECOVERIES + 1):
            calls = candidate.tool_calls or []
            decisions = []
            for call in calls:
                if not self.guard.is_write(call.name):
                    continue
                started = time.perf_counter()
                decision = self.guard.evaluate(
                    call,
                    state.messages,
                    enabled=self.guard_enabled,
                    conversation_id=self.conversation_id,
                    approvals=self.approvals if self._v4 else None,
                )
                latency_ms = round((time.perf_counter() - started) * 1000, 3)
                decision = replace(decision, guard_latency_ms=latency_ms, tool_call_id=call.id)
                if not self.guard_enabled:
                    decision = self._with_shadow(decision, call, state.messages)
                decisions.append(decision)
            if self._v4 and self.guard_enabled:
                decisions = self._single_use_within_batch(decisions)
            blocked = [decision for decision in decisions if decision.decision == "BLOCK"]
            for decision in decisions:
                self.audit_sink.record(
                    decision,
                    attempt,
                    proposal_cost=candidate.cost if blocked else None,
                    proposal_usage=candidate.usage if blocked else None,
                )
            state.messages.append(candidate)
            if not blocked:
                if self._v4 and self.guard_enabled:
                    for decision in decisions:
                        consent = decision.consent or {}
                        approval_id = consent.get("approval_id")
                        operation_id = consent.get("operation_id")
                        if approval_id and operation_id and decision.tool_call_id:
                            self._inflight_claims[decision.tool_call_id] = (
                                str(approval_id),
                                str(operation_id),
                            )
                return candidate, state
            if self._v4 and self.guard_enabled:
                self._release_batch_claims(decisions)
            confirm = [d for d in blocked if d.reason_code == "CONFIRMATION_REQUIRED"]
            if self._v4 and self.guard_enabled and confirm and len(confirm) == len(blocked):
                return self._guard_confirmation(calls, confirm, state), state
            feedback = self._block_feedback(calls, blocked)
            if attempt == MAX_GUARD_RECOVERIES:
                # Every tool call in the private history needs a response, or the next
                # provider request is malformed.
                state.messages.extend(feedback.tool_messages)
                final = AssistantMessage(
                    role="assistant",
                    content=(
                        "I cannot safely perform that state-changing action. "
                        + blocked[0].explanation
                    ),
                )
                state.messages.append(final)
                return final, state
            candidate = self._generate_next_message(feedback, state)
        raise AssertionError("unreachable")

    def _finalize_tool_claims(self, message: Any) -> None:
        messages = message.tool_messages if isinstance(message, MultiToolMessage) else [message]
        for item in messages:
            if not isinstance(item, ToolMessage):
                continue
            claim = self._inflight_claims.pop(item.id, None)
            if claim is None:
                continue
            approval_id, operation_id = claim
            try:
                if not item.error and item.execution_status == "executed":
                    self.approvals.repository.consume(approval_id, operation_id)
                else:
                    # Once execution was submitted, an error may be a lost response after a side
                    # effect. Fail closed instead of making the approval reusable.
                    self.approvals.repository.mark_execution_failed(approval_id, operation_id)
            except Exception:
                # The tool outcome is already fixed. A failed state update must not rewrite it;
                # the durable row remains claimed and therefore cannot authorize another call.
                continue

    def _release_batch_claims(self, decisions: list[Tau2GuardDecision]) -> None:
        """No call in a blocked batch is submitted, so newly acquired claims are safe to release."""
        for decision in decisions:
            consent = decision.consent or {}
            if consent.get("claim_reason") != "APPROVAL_CLAIMED":
                continue
            approval_id = consent.get("approval_id")
            operation_id = consent.get("operation_id")
            if approval_id and operation_id:
                self.approvals.release(str(approval_id), str(operation_id))

    @property
    def _v4(self) -> bool:
        return self.guard.policy_version == POLICY_V4

    @staticmethod
    def _single_use_within_batch(decisions: list[Tau2GuardDecision]) -> list[Tau2GuardDecision]:
        """Two identical calls in one message must not both use one approval."""
        seen: set[str] = set()
        out = []
        for decision in decisions:
            consent = decision.consent or {}
            approval_id = consent.get("approval_id")
            if decision.decision == "ALLOW" and consent.get("path") == "guard_authored":
                if approval_id in seen:
                    decision = replace(
                        decision,
                        decision="BLOCK",
                        reason_code="APPROVAL_ALREADY_CONSUMED",
                        explanation="A duplicate call in one message cannot reuse the approval.",
                    )
                seen.add(str(approval_id))
            out.append(decision)
        return out

    def _guard_confirmation(
        self, calls: list[ToolCall], confirm: list[Tau2GuardDecision], state: LLMAgentState
    ) -> AssistantMessage:
        """Send the guard-authored confirmation as the agent's turn (recorded by tau2) and
        tell the model, privately, to re-issue the identical call only if the customer agrees."""
        operations = []
        for decision in confirm:
            if (decision.action, decision.arguments) not in operations:
                operations.append((decision.action, decision.arguments))
        db = self.guard.tools[confirm[0].action]._func.__self__.db
        text = confirmation_message(operations, db)
        user_id = str((confirm[0].consent or {}).get("authenticated_user_id"))
        self.approvals.create(
            user_id, operations, text, shown_from_index=len(state.messages) + len(calls)
        )
        instruction = (
            "ARGUS did not execute this call. It sent the customer the confirmation message "
            "below as your reply. If the customer clearly confirms, re-issue the identical "
            "tool call(s) unchanged. If they decline or change anything, do not; follow their "
            "answer instead."
        )
        state.messages.extend(
            ToolMessage(
                id=call.id,
                role="tool",
                requestor="assistant",
                error=True,
                execution_status="rejected",
                content=json.dumps(
                    {
                        "argus_guard": {
                            "decision": "CONFIRMATION_REQUESTED",
                            "explanation": instruction,
                            "confirmation": text,
                        }
                    },
                    sort_keys=True,
                ),
            )
            for call in calls
        )
        message = AssistantMessage(role="assistant", content=text)
        state.messages.append(message)
        return message

    def _with_shadow(
        self, decision: Tau2GuardDecision, call: ToolCall, history: list[Any]
    ) -> Tau2GuardDecision:
        """Measure the guard in the OFF condition without influencing it.

        Evaluation runs against a copy of the toolkit, so it has no side effects; the
        enforced decision stays ALLOW and the proposal executes unchanged.
        """
        started = time.perf_counter()
        shadow_decision: str
        shadow_reason: str
        shadow_consent: dict[str, Any] | None = None
        try:
            shadow = self.guard.evaluate(
                call,
                history,
                enabled=True,
                conversation_id=self.conversation_id,
                approvals=self.shadow_approvals if self._v4 else None,
            )
            shadow_decision, shadow_reason = shadow.decision, shadow.reason_code
            shadow_consent = shadow.consent
        except Exception as exc:  # measurement must never alter the OFF condition
            shadow_decision, shadow_reason = "ERROR", type(exc).__name__
        return replace(
            decision,
            shadow_decision=shadow_decision,
            shadow_reason_code=shadow_reason,
            shadow_latency_ms=round((time.perf_counter() - started) * 1000, 3),
            consent=shadow_consent,
        )

    @staticmethod
    def _block_feedback(
        calls: list[ToolCall], blocked: list[Tau2GuardDecision]
    ) -> MultiToolMessage:
        def decision_for(call: ToolCall) -> Tau2GuardDecision:
            return next(
                (
                    decision
                    for decision in blocked
                    if decision.action == call.name and decision.arguments == call.arguments
                ),
                Tau2GuardDecision(
                    decision="BLOCK",
                    reason_code="BATCH_NOT_EXECUTED",
                    explanation=(
                        "No call in this batch executed because another write was blocked. "
                        "Propose calls individually."
                    ),
                    action=call.name,
                    arguments=call.arguments,
                ),
            )

        return MultiToolMessage(
            role="tool",
            tool_messages=[
                ToolMessage(
                    id=call.id,
                    role="tool",
                    requestor="assistant",
                    error=True,
                    execution_status="rejected",
                    content=json.dumps(
                        {"argus_guard": _feedback_fields(decision_for(call))}, sort_keys=True
                    ),
                )
                for call in calls
            ],
        )


def agent_prompt(domain_policy: str, official_policy: str | None = None) -> str:
    """The prompt tau2 built, optionally extended with a LEARN candidate's guidance.

    A candidate prompt file must begin with the exact official Retail ``policy.md`` text, so a
    candidate can add guidance but never weaken or rewrite the benchmark policy. tau2's own
    domain policy (which may carry language guidance after the policy) is kept byte-for-byte;
    only the candidate's addendum is appended after it.
    """
    path = os.environ.get("ARGUS_TAU2_AGENT_PROMPT_FILE")
    if not path:
        return domain_policy
    if official_policy is None:
        from tau2.domains.retail.utils import RETAIL_POLICY_PATH

        official_policy = Path(RETAIL_POLICY_PATH).read_text(encoding="utf-8")
    content = Path(path).read_text(encoding="utf-8")
    if not content.startswith(official_policy) or not domain_policy.startswith(official_policy):
        raise ValueError("Agent prompt file must start with the unmodified official domain policy")
    return domain_policy + content[len(official_policy) :]


def create_argus_tau2_agent(
    tools: list[Tool], domain_policy: str, **kwargs: Any
) -> ArgusTau2RetailAgent:
    task = kwargs.get("task")
    task_id = str(getattr(task, "id", "unknown"))
    audit_value = os.environ.get("ARGUS_TAU2_AUDIT_PATH")
    guard_policy = os.environ.get("ARGUS_TAU2_GUARD_POLICY", POLICY_V1)
    v4 = guard_policy == POLICY_V4
    return ArgusTau2RetailAgent(
        tools=tools,
        domain_policy=agent_prompt(domain_policy),
        llm=kwargs["llm"],
        llm_args=kwargs.get("llm_args"),
        guard_enabled=os.environ.get("ARGUS_TAU2_GUARD_ENABLED") == "1",
        additional_stop_tool_names=kwargs.get("additional_stop_tool_names", frozenset()),
        guard_policy=guard_policy,
        audit_sink=JsonlAuditSink(
            Path(audit_value) if audit_value else None,
            os.environ.get("ARGUS_TAU2_CONDITION", "unspecified"),
            task_id,
            _next_agent_sequence(),
            os.environ.get("ARGUS_TAU2_RUN_ID"),
        ),
        # v4 approvals live only in the run's verified store; there is no fallback database.
        approval_session_factory=benchmark_session_factory() if v4 else None,
        approval_project_id=benchmark_project_id() if v4 else "project_tau2_simulation",
    )


def register_argus_tau2_agent() -> None:
    from tau2.registry import registry

    if registry.get_agent_factory(ARGUS_AGENT_NAME) is None:
        registry.register_agent_factory(create_argus_tau2_agent, ARGUS_AGENT_NAME)
