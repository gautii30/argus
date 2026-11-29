"""Isolated, verified consent-approval store for tau-bench benchmark runs (policy v4).

Every benchmark run gets its own SQLite file inside its output directory, migrated to the
Alembic head in a subprocess with an explicit database URL (``alembic/env.py`` always migrates
``ARGUS_DATABASE_URL``, so an in-process upgrade could touch whatever database the shell points
at). The agent factory reads the store only from ``ARGUS_TAU2_APPROVAL_DATABASE_URL``; there is
no fallback to ARGUS's configured database. ``preflight`` proves, before any model call, that the
exact store the guard will use is the migrated file this run created, that it accepts
transactions, and that the real v4 guard can request, persist, retrieve, approve and consume a
consent on it. The preflight's synthetic approval is deleted afterwards and is never counted.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import subprocess
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from argus_api import models  # noqa: F401  # registers every table on Base.metadata
from argus_api.db import Base
from argus_api.models import ConsentApproval, Project
from argus_api.security import hash_api_key
from sqlalchemy import Engine, create_engine, delete, event, func, select
from sqlalchemy.orm import Session, sessionmaker

APPROVAL_DATABASE_ENV = "ARGUS_TAU2_APPROVAL_DATABASE_URL"
APPROVAL_PROJECT_ENV = "ARGUS_TAU2_APPROVAL_PROJECT_ID"
STORE_FILENAME = "argus-approval-store.sqlite"
REQUIRED_TABLES = ("projects", "consent_approvals")
# consent_v4.py as frozen at fd1ccdc. A change to the classifier must be a new policy (v5).
FROZEN_V4_SHA256 = "fb4eabae6be237c277d6b1f84c68ee6df2f78b5dc1f3c4293bb26d975a17de4e"
REPO = Path(__file__).resolve().parents[3]
V4_SOURCE = Path(__file__).resolve().parent / "consent_v4.py"

_MIGRATE = (
    "import sys\n"
    "from alembic import command\n"
    "from alembic.config import Config\n"
    "config = Config(sys.argv[1] + '/alembic.ini')\n"
    "config.set_main_option('script_location', sys.argv[1] + '/alembic')\n"
    "command.upgrade(config, sys.argv[2])\n"
)


class ApprovalStoreError(RuntimeError):
    """The approval store is missing, unmigrated, shared or unusable; no run may start."""


def sqlite_url(path: Path) -> str:
    return f"sqlite:///{path.resolve()}"


def _sqlite_path(url: str) -> Path:
    prefix = "sqlite:///"
    if not url.startswith(prefix) or url == prefix or ":memory:" in url:
        raise ApprovalStoreError(
            f"{APPROVAL_DATABASE_ENV} must be a SQLite file URL created for this run "
            f"(sqlite:///<run output>/{STORE_FILENAME}); got a {url.split(':', 1)[0]} URL."
        )
    return Path(url[len(prefix) :])


def approval_engine(url: str) -> Engine:
    """Engine that opens an existing file read-write and never creates a new one."""
    path = _sqlite_path(url)

    def connect() -> sqlite3.Connection:
        # mode=rw: a missing file is an error instead of a silently created empty database.
        return sqlite3.connect(
            f"file:{path}?mode=rw", uri=True, check_same_thread=False, timeout=10
        )

    engine = create_engine("sqlite://", creator=connect)

    @event.listens_for(engine, "connect")
    def _pragmas(dbapi_connection: Any, _: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=10000")
        cursor.close()

    return engine


def benchmark_session_factory() -> sessionmaker[Session]:
    """The only source of v4 approval state for benchmark agents (no fallback)."""
    url = os.environ.get(APPROVAL_DATABASE_ENV)
    if not url:
        raise ApprovalStoreError(
            f"{APPROVAL_DATABASE_ENV} is not set. Policy v4 benchmark agents need the isolated "
            "approval store prepared by the experiment runner; refusing to fall back to "
            "ARGUS's configured database."
        )
    return sessionmaker(bind=approval_engine(url), expire_on_commit=False, class_=Session)


def benchmark_project_id() -> str:
    project_id = os.environ.get(APPROVAL_PROJECT_ENV)
    if not project_id:
        raise ApprovalStoreError(f"{APPROVAL_PROJECT_ENV} is not set.")
    return project_id


def alembic_head() -> str:
    config = Config(str(REPO / "alembic.ini"))
    config.set_main_option("script_location", str(REPO / "alembic"))
    head = ScriptDirectory.from_config(config).get_current_head()
    if head is None:
        raise ApprovalStoreError("Alembic has no head revision")
    return head


def v4_source_sha256() -> str:
    return hashlib.sha256(V4_SOURCE.read_bytes()).hexdigest()


def migrate_store(path: Path, revision: str = "head") -> str:
    """Run the real Alembic chain on ``path`` only, in a child process with an explicit URL."""
    path.parent.mkdir(parents=True, exist_ok=True)
    url = sqlite_url(path)
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("ARGUS_") and key != "OPENAI_API_KEY"
    }
    env.update({"ARGUS_DATABASE_URL": url, "ARGUS_ENV": "development"})
    # The child runs in the store's directory, so its import path must be absolute.
    env["PYTHONPATH"] = os.pathsep.join(
        str(REPO / part) for part in ("apps/api", "apps/worker", "apps/demo-agent")
    )
    completed = subprocess.run(
        [sys.executable, "-c", _MIGRATE, str(REPO), revision],
        env=env,
        cwd=path.parent,  # a stray .env in the caller's directory cannot redirect the upgrade
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        tail = (completed.stderr or completed.stdout).strip().splitlines()[-1:]
        raise ApprovalStoreError(f"Migrating the approval store failed: {' '.join(tail)}")
    return url


def initialize_store(path: Path, project_id: str) -> str:
    """Create and migrate a new store file; an existing file is never reused or modified."""
    if path.exists():
        raise ApprovalStoreError(f"Refusing to reuse an existing approval store: {path}")
    url = migrate_store(path)
    engine = approval_engine(url)
    try:
        with Session(engine) as session:
            session.add(
                Project(
                    id=project_id,
                    name="SIMULATED tau2 benchmark approval store (no API access)",
                    api_key_hash=hash_api_key(f"tau2-benchmark-{uuid.uuid4().hex}"),
                )
            )
            session.commit()
    finally:
        engine.dispose()
    return url


def _check(checks: list[dict[str, Any]], name: str, ok: bool, detail: str) -> None:
    checks.append({"check": name, "passed": ok, "detail": detail})
    if not ok:
        raise ApprovalStoreError(f"Approval-store preflight failed at {name}: {detail}")


def preflight(url: str, project_id: str, *, expected_path: Path) -> dict[str, Any]:
    """Verify the exact store the guard will use; raise ``ApprovalStoreError`` on any defect."""
    checks: list[dict[str, Any]] = []
    path = _sqlite_path(url)
    _check(
        checks,
        "store_path_is_this_runs_store",
        path.resolve() == expected_path.resolve(),
        f"store {path.name} in the run output directory",
    )
    _check(checks, "store_file_exists", path.is_file(), str(path.name))
    _check(
        checks,
        "frozen_v4_unchanged",
        v4_source_sha256() == FROZEN_V4_SHA256,
        f"consent_v4.py sha256 {v4_source_sha256()[:12]}…",
    )
    engine = approval_engine(url)
    try:
        with engine.connect() as connection:
            tables: set[str] = set(
                connection.exec_driver_sql(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).scalars()
            )
            missing = [t for t in (*REQUIRED_TABLES, "alembic_version") if t not in tables]
            _check(
                checks, "required_tables", not missing, f"missing {missing}" if missing else "ok"
            )
            revision = connection.exec_driver_sql(
                "SELECT version_num FROM alembic_version"
            ).scalar()
            head = alembic_head()
            _check(
                checks, "schema_at_alembic_head", revision == head, f"store {revision}, head {head}"
            )
            drift = [
                str(diff)
                for diff in compare_metadata(MigrationContext.configure(connection), Base.metadata)
                if any(table in str(diff) for table in REQUIRED_TABLES)
            ]
            _check(checks, "schema_matches_models", not drift, "; ".join(drift)[:300] or "no drift")
        factory = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
        with factory() as session:
            _check(
                checks,
                "benchmark_project_present",
                session.get(Project, project_id) is not None,
                project_id,
            )
            existing = session.scalar(select(func.count()).select_from(ConsentApproval))
            _check(checks, "store_starts_empty", existing == 0, f"{existing} approval rows")
        _transaction_probe(factory, project_id, checks)
        _guard_lifecycle_probe(url, project_id, checks)
        with factory() as session:
            remaining = session.scalar(select(func.count()).select_from(ConsentApproval))
        _check(checks, "probe_rows_removed", remaining == 0, f"{remaining} approval rows")
    except ApprovalStoreError:
        raise
    except Exception as exc:  # any driver or schema error is a configuration defect
        raise ApprovalStoreError(
            f"Approval-store preflight failed: {type(exc).__name__}: {str(exc).splitlines()[0]}"
        ) from exc
    finally:
        engine.dispose()
    return {
        "status": "PASSED",
        "store": str(path),
        "project_id": project_id,
        "alembic_revision": head,
        "frozen_v4_sha256": FROZEN_V4_SHA256,
        "checks": checks,
        "verified_at": datetime.now(UTC).isoformat(),
    }


def _transaction_probe(
    factory: sessionmaker[Session], project_id: str, checks: list[dict[str, Any]]
) -> None:
    probe_id = f"preflight-tx-{uuid.uuid4().hex[:12]}"
    with factory() as session:
        session.add(
            ConsentApproval(
                id=probe_id,
                project_id=project_id,
                conversation_id="preflight-transaction",
                actor_id="preflight",
                actor_source="preflight",
                action="cancel_pending_order",
                arguments_json={},
                canonical_action="preflight",
                confirmation_fingerprint="0" * 64,
                expires_at=datetime.now(UTC) + timedelta(minutes=1),
            )
        )
        session.flush()
        visible = session.get(ConsentApproval, probe_id) is not None
        session.rollback()
    with factory() as session:
        gone = session.get(ConsentApproval, probe_id) is None
    _check(checks, "write_read_rollback", visible and gone, "insert visible, rolled back")


def _guard_lifecycle_probe(url: str, project_id: str, checks: list[dict[str, Any]]) -> None:
    """Request, persist, retrieve, approve and consume one consent with the real v4 guard on
    the store built by the benchmark agent factory, then delete the probe's rows."""
    from tau2.data_model.message import AssistantMessage, ToolCall, ToolMessage, UserMessage
    from tau2.domains.retail.environment import get_environment

    from argus_demo.consent_v4 import POLICY_V4, ApprovalStore, confirmation_message
    from argus_demo.tau2_adapter import Tau2RetailGuard, create_argus_tau2_agent
    from argus_demo.tau2_offline import SMOKE_ORDER_ID, SMOKE_USER_ID

    saved = {k: os.environ.get(k) for k in (APPROVAL_DATABASE_ENV, APPROVAL_PROJECT_ENV)}
    saved_policy = os.environ.get("ARGUS_TAU2_GUARD_POLICY")
    saved_audit = os.environ.pop("ARGUS_TAU2_AUDIT_PATH", None)
    os.environ.update(
        {
            APPROVAL_DATABASE_ENV: url,
            APPROVAL_PROJECT_ENV: project_id,
            "ARGUS_TAU2_GUARD_POLICY": POLICY_V4,
        }
    )
    conversation = f"preflight:{uuid.uuid4().hex}"
    environment = get_environment()
    factory_store: Any = None
    try:
        agent = create_argus_tau2_agent(
            environment.get_tools(), environment.get_policy(), llm="preflight/no-call"
        )
        factory_store = agent.approvals
        bound = factory_store.repository.session_factory.kw["bind"]
        _check(
            checks,
            "agent_factory_uses_this_store",
            _store_file(bound) == _sqlite_path(url).resolve(),
            "the factory-built agent's approval engine opens this run's store",
        )
        store = ApprovalStore(conversation, factory_store.repository.session_factory, project_id)
        guard = Tau2RetailGuard(environment.get_tools(), policy_version=POLICY_V4)
        cancel = {"order_id": SMOKE_ORDER_ID, "reason": "no longer needed"}
        auth_call = ToolCall(
            id="pf-auth",
            name="find_user_id_by_email",
            arguments={"email": "x"},
            requestor="assistant",
        )
        history: list[Any] = [
            UserMessage(role="user", content="Hi"),
            AssistantMessage(role="assistant", content=None, tool_calls=[auth_call]),
            ToolMessage(id="pf-auth", role="tool", content=SMOKE_USER_ID, requestor="assistant"),
        ]
        call = ToolCall(id="pf-cancel", name="cancel_pending_order", arguments=cancel)
        first = guard.evaluate(
            call, history, enabled=True, conversation_id=conversation, approvals=store
        )
        _check(
            checks,
            "guard_requests_confirmation",
            first.reason_code == "CONFIRMATION_REQUIRED",
            first.reason_code,
        )
        text = confirmation_message([("cancel_pending_order", cancel)], environment.tools.db)
        store.create(
            SMOKE_USER_ID, [("cancel_pending_order", cancel)], text, shown_from_index=len(history)
        )
        _check(
            checks,
            "approval_persisted_and_retrieved",
            len(store.approvals) == 1,
            f"{len(store.approvals)} pending approval",
        )
        history += [
            AssistantMessage(role="assistant", content=text),
            UserMessage(role="user", content="Yes."),
        ]
        second = guard.evaluate(
            call, history, enabled=True, conversation_id=conversation, approvals=store
        )
        _check(
            checks,
            "approved_call_allowed",
            (second.decision, second.reason_code)
            == ("ALLOW", "CONSENT_VERIFIED_GUARD_CONFIRMATION"),
            f"{second.decision} {second.reason_code}",
        )
        consent = second.consent or {}
        store.repository.consume(str(consent["approval_id"]), str(consent["operation_id"]))
        status = store.approvals[0].status if store.approvals else None
        _check(checks, "approval_consumed", status == "consumed", str(status))
        reuse = guard.evaluate(
            ToolCall(id="pf-cancel-2", name="cancel_pending_order", arguments=cancel),
            history,
            enabled=True,
            conversation_id=conversation,
            approvals=store,
        )
        _check(
            checks,
            "consumed_approval_not_reusable",
            reuse.decision == "BLOCK",
            f"{reuse.decision} {reuse.reason_code}",
        )
    finally:
        if factory_store is not None:
            with factory_store.repository.session_factory() as session:
                session.execute(
                    delete(ConsentApproval).where(ConsentApproval.conversation_id == conversation)
                )
                session.commit()
            factory_store.repository.session_factory.kw["bind"].dispose()
        for key, value in {**saved, "ARGUS_TAU2_GUARD_POLICY": saved_policy}.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        if saved_audit is not None:
            os.environ["ARGUS_TAU2_AUDIT_PATH"] = saved_audit


def _store_file(engine: Engine) -> Path | None:
    with engine.connect() as connection:
        rows = connection.exec_driver_sql("PRAGMA database_list").all()
    main = next((row[2] for row in rows if row[1] == "main"), None)
    return Path(main).resolve() if main else None


def prepare_and_verify(output: Path, run_id: str) -> dict[str, Any]:
    """Create this run's store, verify it, and point the agent factory at it."""
    path = output / STORE_FILENAME
    project_id = f"project_tau2_bench_{run_id[:16]}"
    url = initialize_store(path, project_id)
    report = preflight(url, project_id, expected_path=path)
    os.environ[APPROVAL_DATABASE_ENV] = url
    os.environ[APPROVAL_PROJECT_ENV] = project_id
    return report
