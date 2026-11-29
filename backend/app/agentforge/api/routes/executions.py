"""Workflow execution lifecycle endpoints."""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from sqlalchemy.orm import Session

from agentforge.api.dependencies import (
    WorkflowAccess,
    get_workflow_engine,
    get_workflow_orchestrator,
    require_approval_access,
    require_workflow_access,
    require_workflow_management_access,
)
from agentforge.api.responses import execution_response
from agentforge.api.schemas import (
    ExecutionApprovalResponse,
    ExecutionListResponse,
    ExecutionResponse,
    PageLimit,
    WorkflowApprovalListResponse,
    WorkflowApprovalResponse,
)
from agentforge.api.services.executions import (
    ApprovalDecisionConflictError,
    ExecutionPersistenceError,
    ExecutionRepository,
)
from agentforge.api.services.usage import (
    DuplicateExecutionRequest,
    UsageLimitExceeded,
    finish_execution,
    idempotency_hash,
    recover_expired_execution,
    reserve_start,
)
from agentforge.api.services.workflows import get_workflow
from agentforge.database.dependencies import get_db_session
from agentforge.domain.workflows.models import WorkflowStatus
from agentforge.domain.workflows.validation import WorkflowValidationError
from agentforge.workflow.engine import (
    ExecutionNotFoundError,
    InvalidExecutionStateError,
    WorkflowEngine,
)
from agentforge.workflow.orchestrator import WorkflowOrchestrator

router = APIRouter(tags=["executions"])


@router.post("/executions/{execution_id}/recover-expired")
def recover_execution_reservation(
    execution_id: UUID,
    request: Request,
    session: Annotated[Session, Depends(get_db_session)],
    access: Annotated[WorkflowAccess, Depends(require_workflow_management_access)],
) -> dict[str, str]:
    """Conservatively recover a stale lease after confirming it is not process-local active."""
    engine: WorkflowEngine = request.app.state.workflow_engine
    try:
        engine.get_execution(execution_id)
    except ExecutionNotFoundError:
        pass
    else:
        raise HTTPException(status_code=409, detail="Execution is still present in this process.")
    try:
        state = recover_expired_execution(
            session,
            execution_id=execution_id,
            workspace_id=access.workspace_id,
            actor=f"user:{access.user_id}" if access.user_id else "operator",
        )
    except TimeoutError as exc:
        raise HTTPException(status_code=409, detail="Execution lease has not expired.") from exc
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="Execution reservation not found.") from exc
    return {"state": state}


@router.post(
    "/workflows/{workflow_id}/executions",
    response_model=ExecutionResponse,
    status_code=201,
)
def create_execution(
    request: Request,
    workflow_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    engine: Annotated[WorkflowEngine, Depends(get_workflow_engine)],
    access: Annotated[WorkflowAccess, Depends(require_workflow_access)],
    idempotency_key: Annotated[
        str | None, Header(alias="Idempotency-Key", min_length=8, max_length=128)
    ] = None,
) -> ExecutionResponse:
    """Create a validated pending execution; no agent or tool runs until start."""
    workflow = get_workflow(session, workflow_id, workspace_id=access.workspace_id)
    if workflow is None:
        raise HTTPException(status_code=404, detail="Workflow not found.")
    if workflow.status == "archived":
        raise HTTPException(
            status_code=409,
            detail="Archived workflows cannot be executed. Restore the workflow first.",
        )
    try:
        repository = ExecutionRepository(session)
        key_hash = idempotency_hash(idempotency_key, workflow.id) if idempotency_key else None
        snapshot = engine.create_execution(
            workflow.workflow_definition,
            on_update=lambda value: _persist_new_execution(
                session,
                repository,
                value,
                workflow,
                access,
                request.app.state.settings,
                key_hash,
            ),
        )
    except DuplicateExecutionRequest as exc:
        try:
            previous, definition = ExecutionRepository(session).get_execution_details(
                exc.execution_id, workspace_id=access.workspace_id
            )
        except ExecutionNotFoundError as missing:
            raise HTTPException(
                status_code=503, detail="Idempotent execution could not be loaded."
            ) from missing
        return execution_response(previous, definition)
    except UsageLimitExceeded as exc:
        raise HTTPException(
            status_code=429,
            detail={
                "error": {
                    "code": "usage_limit_reached",
                    "message": "Execution quota reached.",
                    "details": [{"scope": exc.scope, "limit": exc.limit}],
                }
            },
            headers={"Retry-After": "60"},
        ) from exc
    except WorkflowValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "error": {
                    "code": "workflow_validation_error",
                    "message": "The workflow definition is invalid.",
                    "details": [
                        {"code": issue.code, "location": list(issue.location)}
                        for issue in exc.issues
                    ],
                }
            },
        ) from exc
    return execution_response(snapshot)


def _persist_new_execution(
    session, repository, snapshot, workflow, access, settings, key_hash: str | None
) -> None:
    repository.create_execution(
        snapshot,
        workflow_id=workflow.id,
        workflow_version=workflow.version,
        definition=workflow.workflow_definition,
        workspace_id=access.workspace_id,
        created_by_user_id=access.user_id,
        actor_user_id=access.user_id,
        usage_settings=settings,
        usage_provider="mock",
        usage_user_id=None if access.operator else access.user_id,
        idempotency_key_hash=key_hash,
    )


@router.post("/executions/{execution_id}/start", response_model=ExecutionResponse)
def start_execution(
    execution_id: UUID,
    request: Request,
    session: Annotated[Session, Depends(get_db_session)],
    orchestrator: Annotated[WorkflowOrchestrator, Depends(get_workflow_orchestrator)],
    access: Annotated[WorkflowAccess, Depends(require_workflow_access)],
) -> ExecutionResponse:
    """Synchronously run a pending execution through the existing workflow engine."""
    repository = ExecutionRepository(session)
    try:
        repository.get_execution(execution_id, workspace_id=access.workspace_id)
    except ExecutionNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Execution not found.") from exc
    try:
        reserve_start(
            session,
            execution_id=execution_id,
            workspace_id=access.workspace_id,
            user_id=None if access.operator else access.user_id,
            settings=request.app.state.settings,
        )
    except UsageLimitExceeded as exc:
        status = 409 if exc.scope == "already_started" else 429
        raise HTTPException(
            status_code=status,
            detail={
                "error": {
                    "code": "concurrency_limit_reached"
                    if status == 429
                    else "execution_already_started",
                    "message": f"Execution cannot start under the current quota ({exc.scope}).",
                }
            },
            headers={"Retry-After": "60"} if status == 429 else None,
        ) from exc
    try:
        with orchestrator.engine.use_approval_repository(
            repository,
            workspace_id=access.workspace_id,
        ):
            execution = orchestrator.start(
                execution_id,
                on_update=lambda snapshot: repository.synchronize_execution(
                    snapshot,
                    workspace_id=access.workspace_id,
                    actor_user_id=access.user_id,
                ),
            )
    except ExecutionNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Execution not found.") from exc
    except InvalidExecutionStateError as exc:
        finish_execution(session, execution_id, "failed")
        raise HTTPException(
            status_code=409,
            detail="Execution cannot be started from its current state.",
        ) from exc
    except Exception:
        finish_execution(session, execution_id, "failed")
        raise
    finish_execution(session, execution_id, execution.status.value)
    return execution_response(execution)


@router.get(
    "/executions/{execution_id}/approvals",
    response_model=list[ExecutionApprovalResponse],
)
def list_execution_approvals(
    execution_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    access: Annotated[WorkflowAccess, Depends(require_workflow_access)],
) -> list[ExecutionApprovalResponse]:
    """List approval status and safe action descriptions for one execution."""
    repository = ExecutionRepository(session)
    try:
        repository.get_execution(execution_id, workspace_id=access.workspace_id)
    except ExecutionNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Execution not found.") from exc
    return [
        ExecutionApprovalResponse(
            approval_id=row.id,
            execution_id=row.execution_id,
            task_id=row.execution_step.task_id if row.execution_step else None,
            tool_id=row.tool_id,
            action_description=row.action_description,
            status=row.status,
            requested_at=row.requested_at,
            expires_at=row.expires_at,
            reviewed_at=row.reviewed_at,
        )
        for row in repository.get_approval_requests(
            execution_id=execution_id,
            workspace_id=access.workspace_id,
        )
    ]


@router.get("/approvals", response_model=WorkflowApprovalListResponse)
def list_pending_approvals(
    session: Annotated[Session, Depends(get_db_session)],
    access: Annotated[WorkflowAccess, Depends(require_workflow_access)],
    limit: PageLimit = Query(default=10),
    offset: Annotated[int, Query(ge=0)] = 0,
) -> WorkflowApprovalListResponse:
    """List pending approval summaries from the authenticated workspace only."""
    records, total = ExecutionRepository(session).list_pending_approvals(
        limit=limit,
        offset=offset,
        workspace_id=access.workspace_id,
    )
    return WorkflowApprovalListResponse(
        items=[
            WorkflowApprovalResponse(
                approval_id=approval.id,
                execution_id=approval.execution_id,
                workflow_name=workflow_name,
                task_id=task_id,
                tool_id=approval.tool_id,
                action_description=approval.action_description,
                status=approval.status,
                requested_at=approval.requested_at,
                expires_at=approval.expires_at,
            )
            for approval, workflow_name, task_id in records
        ],
        total=total,
        limit=limit,
        offset=offset,
    )


def _review_approval(
    execution_id: UUID,
    approval_id: UUID,
    approved: bool,
    session: Session,
    engine: WorkflowEngine,
    access: WorkflowAccess,
    settings,
) -> ExecutionResponse:
    repository = ExecutionRepository(session)
    try:
        repository.get_execution(execution_id, workspace_id=access.workspace_id)
    except ExecutionNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Execution not found.") from exc
    approval = repository.get_approval_for_execution(
        approval_id,
        execution_id=execution_id,
        workspace_id=access.workspace_id,
    )
    if approval is None:
        raise HTTPException(status_code=404, detail="Approval not found.")
    if approval.status != "pending":
        raise HTTPException(status_code=409, detail="Approval is no longer pending.")
    if approval.expires_at <= datetime.now(UTC):
        repository.expire_approval_request(
            approval_id,
            execution_id=execution_id,
            workspace_id=access.workspace_id,
        )
        raise HTTPException(status_code=409, detail="Approval has expired.")
    if approved:
        try:
            reserve_start(
                session,
                execution_id=execution_id,
                workspace_id=access.workspace_id,
                user_id=None if access.operator else access.user_id,
                settings=settings,
            )
        except UsageLimitExceeded as exc:
            raise HTTPException(
                status_code=429,
                detail={
                    "error": {
                        "code": "concurrency_limit_reached",
                        "message": f"Execution concurrency limit reached ({exc.scope}).",
                    }
                },
                headers={"Retry-After": "60"},
            ) from exc
    try:
        with engine.use_approval_repository(repository, workspace_id=access.workspace_id):
            result = engine.approve(
                execution_id,
                approved=approved,
                task_id=approval.execution_step.task_id if approval.execution_step else None,
                on_update=lambda snapshot: repository.synchronize_execution(
                    snapshot,
                    workspace_id=access.workspace_id,
                    actor_user_id=access.user_id,
                ),
            )
    except ExecutionNotFoundError as exc:
        raise HTTPException(status_code=409, detail="Execution cannot resume.") from exc
    except InvalidExecutionStateError as exc:
        raise HTTPException(status_code=409, detail="Approval cannot be applied now.") from exc
    except ApprovalDecisionConflictError as exc:
        raise HTTPException(status_code=409, detail="Approval is no longer pending.") from exc
    except ExecutionPersistenceError as exc:
        raise HTTPException(status_code=503, detail="Approval could not be persisted.") from exc
    finish_execution(session, execution_id, result.status.value)
    return execution_response(result)


@router.post(
    "/executions/{execution_id}/approvals/{approval_id}/approve", response_model=ExecutionResponse
)
def approve_execution_approval(
    execution_id: UUID,
    approval_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    engine: Annotated[WorkflowEngine, Depends(get_workflow_engine)],
    access: Annotated[WorkflowAccess, Depends(require_approval_access)],
    request: Request,
) -> ExecutionResponse:
    """Approve a persisted pending action and resume its execution."""
    return _review_approval(
        execution_id, approval_id, True, session, engine, access, request.app.state.settings
    )


@router.post(
    "/executions/{execution_id}/approvals/{approval_id}/reject", response_model=ExecutionResponse
)
def reject_execution_approval(
    execution_id: UUID,
    approval_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    engine: Annotated[WorkflowEngine, Depends(get_workflow_engine)],
    access: Annotated[WorkflowAccess, Depends(require_approval_access)],
    request: Request,
) -> ExecutionResponse:
    """Reject a persisted pending action and fail the waiting task safely."""
    return _review_approval(
        execution_id, approval_id, False, session, engine, access, request.app.state.settings
    )


@router.get("/executions", response_model=ExecutionListResponse)
def get_executions(
    session: Annotated[Session, Depends(get_db_session)],
    access: Annotated[WorkflowAccess, Depends(require_workflow_access)],
    limit: PageLimit = Query(default=50),
    offset: Annotated[int, Query(ge=0)] = 0,
    status: WorkflowStatus | None = None,
    search: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
    workflow_id: UUID | None = None,
) -> ExecutionListResponse:
    """List persisted executions with database-backed pagination and filters."""
    snapshots, total = ExecutionRepository(session).list_executions(
        limit=limit,
        offset=offset,
        status=status,
        search=search,
        workflow_id=workflow_id,
        workspace_id=access.workspace_id,
    )
    return ExecutionListResponse(
        items=[execution_response(item) for item in snapshots],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/executions/{execution_id}", response_model=ExecutionResponse)
def get_execution(
    execution_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    access: Annotated[WorkflowAccess, Depends(require_workflow_access)],
) -> ExecutionResponse:
    """Reconstruct persisted execution details and its safe plan projection."""
    try:
        snapshot, workflow_definition = ExecutionRepository(session).get_execution_details(
            execution_id,
            workspace_id=access.workspace_id,
        )
    except ExecutionNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Execution not found.") from exc
    return execution_response(snapshot, workflow_definition)


@router.post("/executions/{execution_id}/cancel", response_model=ExecutionResponse)
def cancel_execution(
    execution_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    orchestrator: Annotated[WorkflowOrchestrator, Depends(get_workflow_orchestrator)],
    access: Annotated[WorkflowAccess, Depends(require_workflow_access)],
) -> ExecutionResponse:
    """Cancel pending work or request cooperative cancellation of running work."""
    repository = ExecutionRepository(session)
    try:
        repository.get_execution(execution_id, workspace_id=access.workspace_id)
    except ExecutionNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Execution not found.") from exc
    try:
        with orchestrator.engine.use_approval_repository(
            repository,
            workspace_id=access.workspace_id,
        ):
            snapshot = orchestrator.cancel(
                execution_id,
                on_update=lambda value: repository.synchronize_execution(
                    value,
                    workspace_id=access.workspace_id,
                    actor_user_id=access.user_id,
                ),
            )
    except ExecutionNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Execution not found.") from exc
    except InvalidExecutionStateError as exc:
        raise HTTPException(
            status_code=409,
            detail="Execution cannot be cancelled from its current state.",
        ) from exc
    finish_execution(session, execution_id, snapshot.status.value)
    return execution_response(snapshot)
