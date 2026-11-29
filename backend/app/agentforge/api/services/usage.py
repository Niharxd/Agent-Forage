"""PostgreSQL serialized usage checks and execution lifecycle accounting."""

import hashlib
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import case, func, select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.orm import Session

from agentforge.config.settings import Settings
from agentforge.domain.models import (
    CredentialRateLimit,
    ExecutionEvent,
    ExecutionUsage,
    User,
    WorkflowExecution,
    WorkflowPreparationRequest,
    Workspace,
)

WINDOW = timedelta(days=30)


class UsageLimitExceeded(Exception):
    def __init__(self, scope: str, limit: int) -> None:
        super().__init__("Execution usage limit reached.")
        self.scope = scope
        self.limit = limit


class DuplicateExecutionRequest(Exception):
    def __init__(self, execution_id: UUID) -> None:
        super().__init__("Idempotent execution request already exists.")
        self.execution_id = execution_id


class CredentialRateLimitExceeded(Exception):
    """Credential writes exceeded the PostgreSQL-backed per-actor throttle."""


class PreparationIdempotencyConflict(Exception):
    """A preparation key was reused for a different request payload."""


def idempotency_hash(key: str, workflow_id: UUID) -> str:
    return hashlib.sha256(f"{workflow_id}:{key}".encode("utf-8")).hexdigest()


def check_credential_rate_limit(
    session: Session, *, workspace_id: UUID, user_id: UUID | None, limit: int = 10
) -> None:
    """Allow at most ten credential mutations per actor per rolling minute."""
    if session is None:
        return
    actor_key = f"user:{user_id}" if user_id is not None else f"workspace:{workspace_id}"
    table = CredentialRateLimit.__table__
    now = func.now()
    cutoff = now - timedelta(seconds=60)
    expired = table.c.window_started_at < cutoff
    statement = (
        postgresql_insert(table)
        .values(actor_key=actor_key, window_started_at=now, request_count=1)
        .on_conflict_do_update(
            index_elements=[table.c.actor_key],
            set_={
                "window_started_at": case((expired, now), else_=table.c.window_started_at),
                "request_count": case((expired, 1), else_=table.c.request_count + 1),
            },
        )
        .returning(table.c.request_count)
    )
    count = session.scalar(statement) or 0
    session.commit()
    if count > limit:
        raise CredentialRateLimitExceeded


def _lock_quota_rows(session: Session, workspace_id: UUID, user_id: UUID | None) -> None:
    # Stable lock order serializes both workspace-wide and per-user requests.
    if user_id is not None:
        session.execute(select(User.id).where(User.id == user_id).with_for_update()).scalar_one()
    session.execute(
        select(Workspace.id).where(Workspace.id == workspace_id).with_for_update()
    ).scalar_one()


def record_attempt(
    session: Session,
    *,
    execution_id: UUID,
    workspace_id: UUID,
    user_id: UUID | None,
    settings: Settings,
    provider: str | None = None,
    idempotency_key_hash: str | None = None,
) -> ExecutionUsage | None:
    """Check 30-day limits and add one attempt in the caller's execution transaction."""
    if session is None:  # Only used by database-free API unit fixtures.
        return None
    _lock_quota_rows(session, workspace_id, user_id)
    if idempotency_key_hash is not None:
        previous = session.scalar(
            select(ExecutionUsage).where(
                ExecutionUsage.workspace_id == workspace_id,
                ExecutionUsage.idempotency_key_hash == idempotency_key_hash,
            )
        )
        if previous is not None:
            raise DuplicateExecutionRequest(previous.execution_id)
    since = datetime.now(UTC) - WINDOW
    workspace_count = (
        session.scalar(
            select(func.count())
            .select_from(ExecutionUsage)
            .where(ExecutionUsage.workspace_id == workspace_id, ExecutionUsage.created_at >= since)
        )
        or 0
    )
    if workspace_count >= settings.usage_workspace_execution_limit:
        raise UsageLimitExceeded("workspace", settings.usage_workspace_execution_limit)
    if user_id is not None:
        user_count = (
            session.scalar(
                select(func.count())
                .select_from(ExecutionUsage)
                .where(ExecutionUsage.user_id == user_id, ExecutionUsage.created_at >= since)
            )
            or 0
        )
        if user_count >= settings.usage_user_execution_limit:
            raise UsageLimitExceeded("user", settings.usage_user_execution_limit)
    usage = ExecutionUsage(
        execution_id=execution_id,
        workspace_id=workspace_id,
        user_id=user_id,
        state="attempted",
        provider=provider,
        idempotency_key_hash=idempotency_key_hash,
    )
    session.add(usage)
    return usage


def check_execution_quota(
    session: Session,
    *,
    workspace_id: UUID,
    user_id: UUID | None,
    settings: Settings,
    commit: bool = True,
) -> None:
    """Fast preflight before planning; record_attempt rechecks atomically at commit."""
    if session is None:
        return
    _lock_quota_rows(session, workspace_id, user_id)
    since = datetime.now(UTC) - WINDOW
    workspace_count = (
        session.scalar(
            select(func.count())
            .select_from(ExecutionUsage)
            .where(
                ExecutionUsage.workspace_id == workspace_id,
                ExecutionUsage.created_at >= since,
            )
        )
        or 0
    )
    if workspace_count >= settings.usage_workspace_execution_limit:
        session.rollback()
        raise UsageLimitExceeded("workspace", settings.usage_workspace_execution_limit)
    if user_id is not None:
        user_count = (
            session.scalar(
                select(func.count())
                .select_from(ExecutionUsage)
                .where(ExecutionUsage.user_id == user_id, ExecutionUsage.created_at >= since)
            )
            or 0
        )
        if user_count >= settings.usage_user_execution_limit:
            session.rollback()
            raise UsageLimitExceeded("user", settings.usage_user_execution_limit)
    if commit:
        session.commit()


def claim_preparation_request(
    session: Session,
    *,
    workspace_id: UUID,
    actor_id: UUID,
    key_hash: str,
    request_hash: str,
) -> WorkflowPreparationRequest | None:
    """Lock tenant quota rows and return an existing request or a pending claim."""
    _lock_quota_rows(session, workspace_id, actor_id)
    existing = session.scalar(
        select(WorkflowPreparationRequest).where(
            WorkflowPreparationRequest.workspace_id == workspace_id,
            WorkflowPreparationRequest.actor_id == actor_id,
            WorkflowPreparationRequest.idempotency_key_hash == key_hash,
        )
    )
    if existing is not None:
        if existing.request_hash != request_hash:
            session.rollback()
            raise PreparationIdempotencyConflict
        session.commit()
        return existing
    return WorkflowPreparationRequest(
        workspace_id=workspace_id,
        actor_id=actor_id,
        idempotency_key_hash=key_hash,
        request_hash=request_hash,
        workflow_id=UUID(int=0),
        execution_id=UUID(int=0),
    )


def reserve_start(
    session: Session,
    *,
    execution_id: UUID,
    workspace_id: UUID,
    user_id: UUID | None,
    settings: Settings,
) -> UUID | None:
    """Atomically mark an execution active after serialized concurrency checks."""
    if session is None:  # Only used by database-free API unit fixtures.
        return None
    _lock_quota_rows(session, workspace_id, user_id)
    usage = session.scalar(
        select(ExecutionUsage)
        .where(
            ExecutionUsage.execution_id == execution_id,
            ExecutionUsage.workspace_id == workspace_id,
        )
        .with_for_update()
    )
    if usage is None:
        # Legacy/operator records created before usage accounting remain startable.
        usage = ExecutionUsage(
            execution_id=execution_id, workspace_id=workspace_id, user_id=user_id, state="attempted"
        )
        session.add(usage)
        session.flush()
    if usage.state == "started":
        raise UsageLimitExceeded("already_started", 0)
    if usage.state in {"completed", "failed", "cancelled"}:
        return None
    active_workspace = (
        session.scalar(
            select(func.count())
            .select_from(ExecutionUsage)
            .where(ExecutionUsage.workspace_id == workspace_id, ExecutionUsage.state == "started")
        )
        or 0
    )
    if active_workspace >= settings.usage_workspace_concurrency_limit:
        raise UsageLimitExceeded(
            "workspace_concurrency", settings.usage_workspace_concurrency_limit
        )
    if user_id is not None:
        active_user = (
            session.scalar(
                select(func.count())
                .select_from(ExecutionUsage)
                .where(ExecutionUsage.user_id == user_id, ExecutionUsage.state == "started")
            )
            or 0
        )
        if active_user >= settings.usage_user_concurrency_limit:
            raise UsageLimitExceeded("user_concurrency", settings.usage_user_concurrency_limit)
    usage.state = "started"
    usage.started_at = datetime.now(UTC)
    usage.lease_id = uuid4()
    usage.lease_acquired_at = func.now()
    usage.lease_expires_at = func.now() + timedelta(seconds=settings.execution_lease_seconds)
    session.commit()
    return usage.lease_id


def finish_execution(session: Session, execution_id: UUID, state: str) -> None:
    """Release active concurrency on every observed terminal outcome."""
    if session is None:
        return
    usage = session.scalar(
        select(ExecutionUsage).where(ExecutionUsage.execution_id == execution_id).with_for_update()
    )
    if usage is not None and state in {
        "completed",
        "failed",
        "cancelled",
        "waiting_approval",
    }:
        terminal = {"completed", "failed", "cancelled"}
        if usage.state in terminal:
            session.rollback()
            return
        usage.state = state
        usage.lease_id = None
        usage.lease_acquired_at = None
        usage.lease_expires_at = None
        if state in terminal:
            usage.completed_at = datetime.now(UTC)
        execution = session.scalar(
            select(WorkflowExecution).where(WorkflowExecution.id == execution_id).with_for_update()
        )
        if execution is not None:
            execution.status = state
            execution.completed_at = usage.completed_at
        session.commit()


def recover_expired_execution(
    session: Session, *, execution_id: UUID, workspace_id: UUID, actor: str
) -> str:
    """Atomically fail an expired, nonterminal reservation; never infer success."""
    usage = session.scalar(
        select(ExecutionUsage)
        .where(
            ExecutionUsage.execution_id == execution_id,
            ExecutionUsage.workspace_id == workspace_id,
        )
        .with_for_update()
    )
    if usage is None:
        raise LookupError("execution usage missing")
    if usage.state in {"completed", "failed", "cancelled", "waiting_approval"}:
        session.rollback()
        return usage.state
    if usage.state != "started":
        session.rollback()
        return usage.state
    expired = session.scalar(
        select(ExecutionUsage.id).where(
            ExecutionUsage.id == usage.id, ExecutionUsage.lease_expires_at <= func.now()
        )
    )
    if expired is None:
        session.rollback()
        raise TimeoutError("execution lease has not expired")
    record = session.scalar(
        select(WorkflowExecution)
        .where(
            WorkflowExecution.id == execution_id,
            WorkflowExecution.workspace_id == workspace_id,
        )
        .with_for_update()
    )
    if record is None:
        session.rollback()
        raise LookupError("execution missing")
    terminal = record.status in {"succeeded", "completed", "failed", "cancelled"}
    previous = record.status
    now = datetime.now(UTC)
    if not terminal:
        record.status = "failed"
        record.terminal_reason = (
            "Execution lease expired; the final outcome is unknown and requires review."
        )
        record.completed_at = now
        sequence = (
            session.scalar(
                select(func.coalesce(func.max(ExecutionEvent.sequence_number), 0)).where(
                    ExecutionEvent.execution_id == execution_id
                )
            )
            or 0
        )
        session.add(
            ExecutionEvent(
                execution_id=execution_id,
                sequence_number=sequence + 1,
                event_type="execution_lease_recovered",
                actor=actor,
                from_status=previous,
                to_status="failed",
                reason=record.terminal_reason,
                details={"lease_id": str(usage.lease_id) if usage.lease_id else None},
            )
        )
        usage.state = "failed"
    else:
        usage.state = "completed" if record.status in {"succeeded", "completed"} else record.status
    usage.completed_at = now
    usage.lease_id = usage.lease_acquired_at = usage.lease_expires_at = None
    session.commit()
    return usage.state
