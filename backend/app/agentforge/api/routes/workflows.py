"""Workflow definition validation and persistence endpoints."""

import hashlib
import json
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from agentforge.agents.openai_planner import OpenAIPlannerAgent
from agentforge.api.dependencies import (
    WorkflowAccess,
    get_workflow_engine,
    require_workflow_access,
    require_workflow_management_access,
)
from agentforge.api.responses import execution_response
from agentforge.api.schemas import (
    PageLimit,
    WorkflowCreateRequest,
    WorkflowListResponse,
    WorkflowMetadataUpdateRequest,
    WorkflowPrepareRequest,
    WorkflowPrepareResponse,
    WorkflowResponse,
    WorkflowValidationIssueResponse,
    WorkflowValidationResponse,
)
from agentforge.api.services.credentials import CredentialConfigurationError, decrypt_credential
from agentforge.api.services.executions import ExecutionRepository
from agentforge.api.services.usage import (
    PreparationIdempotencyConflict,
    UsageLimitExceeded,
    check_execution_quota,
    claim_preparation_request,
)
from agentforge.api.services.workflows import (
    WorkflowVersionConflict,
    create_planned_workflow_execution,
    create_workflow,
    get_workflow,
    list_workflows,
    set_workflow_archived,
    update_workflow_metadata,
    validate_request_schema,
)
from agentforge.database.dependencies import get_db_session
from agentforge.domain.models import ProviderCredential
from agentforge.domain.workflows.models import WorkflowDefinition, WorkflowExecutionSnapshot
from agentforge.domain.workflows.validation import WorkflowValidationError
from agentforge.providers.openai import OpenAIChatCompletionsProvider
from agentforge.workflow.engine import WorkflowEngine
from agentforge.workflow.orchestrator import WorkflowOrchestrationError, WorkflowOrchestrator

router = APIRouter(prefix="/workflows", tags=["workflows"])

_SAFE_ISSUE_MESSAGES = {
    "circular_dependency": "Workflow dependencies must form a directed acyclic graph.",
    "duplicate_dependency": "A task lists the same dependency more than once.",
    "duplicate_task_id": "Task identifiers must be unique.",
    "maximum_task_limit": "The workflow exceeds the configured task limit.",
    "missing_dependency": "A task references an unknown dependency.",
    "self_dependency": "A task cannot depend on itself.",
    "task_input_limit": "A task input exceeds the configured size limit.",
    "unsafe_tool_request": "A tool request is invalid or not permitted for its agent.",
}


def _validation_issues(
    error: WorkflowValidationError,
) -> list[WorkflowValidationIssueResponse]:
    return [
        WorkflowValidationIssueResponse(
            code=issue.code,
            message=_SAFE_ISSUE_MESSAGES.get(
                issue.code,
                "The workflow definition does not satisfy a validation rule.",
            ),
            location=list(issue.location),
        )
        for issue in error.issues
    ]


@router.post("/validate", response_model=WorkflowValidationResponse)
def validate_workflow(
    body: WorkflowCreateRequest,
    engine: Annotated[WorkflowEngine, Depends(get_workflow_engine)],
    _access: Annotated[WorkflowAccess, Depends(require_workflow_access)],
) -> WorkflowValidationResponse:
    """Validate a workflow and all declared tool permissions without storing it."""
    definition = validate_request_schema(body)
    try:
        validated = engine.validate_definition(definition)
    except WorkflowValidationError as exc:
        return WorkflowValidationResponse(valid=False, issues=_validation_issues(exc))
    return WorkflowValidationResponse(valid=True, workflow=validated)


@router.post(
    "/prepare",
    response_model=WorkflowPrepareResponse,
    status_code=201,
)
def prepare_workflow(
    body: WorkflowPrepareRequest,
    request: Request,
    session: Annotated[Session, Depends(get_db_session)],
    engine: Annotated[WorkflowEngine, Depends(get_workflow_engine)],
    access: Annotated[WorkflowAccess, Depends(require_workflow_access)],
    idempotency_key: Annotated[
        str | None, Header(alias="Idempotency-Key", min_length=8, max_length=128)
    ] = None,
) -> WorkflowPrepareResponse:
    """Plan a task, persist its validated workflow, and leave it pending for review."""
    # A workspace key is resolved only inside this request and is never attached to
    # workflow data, execution records, or a global provider instance.
    orchestrator = WorkflowOrchestrator(engine=engine)
    preparation_claim = None
    if idempotency_key is not None and session is not None:
        actor_id = access.user_id or UUID(int=0)
        key_hash = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()
        request_hash = hashlib.sha256(
            json.dumps(
                {"task_description": body.task_description},
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()
        try:
            preparation_claim = claim_preparation_request(
                session,
                workspace_id=access.workspace_id,
                actor_id=actor_id,
                key_hash=key_hash,
                request_hash=request_hash,
            )
        except PreparationIdempotencyConflict as exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": {
                        "code": "idempotency_key_conflict",
                        "message": "Idempotency-Key was already used with a different request.",
                        "details": [],
                    }
                },
            ) from exc
        if preparation_claim is not None and preparation_claim.id is not None:
            workflow = get_workflow(
                session, preparation_claim.workflow_id, workspace_id=access.workspace_id
            )
            try:
                snapshot, definition = ExecutionRepository(session).get_execution_details(
                    preparation_claim.execution_id, workspace_id=access.workspace_id
                )
            except Exception as exc:
                session.rollback()
                raise HTTPException(status_code=404, detail="Prepared result not found.") from exc
            if workflow is None:
                raise HTTPException(status_code=404, detail="Prepared workflow not found.")
            return WorkflowPrepareResponse(
                workflow=workflow, execution=execution_response(snapshot, definition)
            )
    credential = (
        session.scalar(
            select(ProviderCredential).where(
                ProviderCredential.workspace_id == access.workspace_id,
                ProviderCredential.provider == "openai",
            )
        )
        if session is not None
        else None
    )
    if credential is not None:
        try:
            key = decrypt_credential(
                request, access.workspace_id, "openai", credential.nonce, credential.ciphertext
            )
        except CredentialConfigurationError as exc:
            raise HTTPException(
                status_code=503, detail="Provider credentials are unavailable."
            ) from exc
        from pydantic import SecretStr

        planner = OpenAIPlannerAgent(
            OpenAIChatCompletionsProvider(
                api_key=SecretStr(key),
                model=request.app.state.settings.openai_model,
                timeout_seconds=request.app.state.settings.openai_timeout_seconds,
            )
        )
        orchestrator = WorkflowOrchestrator(engine=engine, planner=planner)

    persisted_workflow: WorkflowResponse | None = None

    def persist_prepared(
        definition: WorkflowDefinition,
        snapshot: WorkflowExecutionSnapshot,
    ) -> None:
        nonlocal persisted_workflow
        persisted_workflow = create_planned_workflow_execution(
            session,
            definition,
            snapshot,
            original_task=body.task_description,
            workspace_id=access.workspace_id,
            user_id=access.user_id,
            usage_settings=request.app.state.settings,
            usage_provider=(
                "openai"
                if credential is not None or request.app.state.settings.provider_mode == "openai"
                else "mock"
            ),
            usage_user_id=None if access.operator else access.user_id,
            preparation_request=preparation_claim,
        )

    try:
        check_execution_quota(
            session,
            workspace_id=access.workspace_id,
            user_id=None if access.operator else access.user_id,
            settings=request.app.state.settings,
            commit=preparation_claim is None,
        )
        prepared = orchestrator.prepare(
            body.task_description,
            on_prepared=persist_prepared,
        )
    except (WorkflowOrchestrationError, WorkflowValidationError) as exc:
        if session is not None:
            session.rollback()
        raise HTTPException(
            status_code=502,
            detail="The Planner could not prepare a valid workflow.",
        ) from exc
    except UsageLimitExceeded as exc:
        if session is not None:
            session.rollback()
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
    except WorkflowVersionConflict as exc:
        if session is not None:
            session.rollback()
        raise HTTPException(
            status_code=409,
            detail={
                "error": {
                    "code": "workflow_version_conflict",
                    "message": "A workflow version could not be created.",
                    "details": [],
                }
            },
        ) from exc

    if persisted_workflow is None:
        raise RuntimeError("The prepared workflow was not persisted.")
    return WorkflowPrepareResponse(
        workflow=persisted_workflow,
        execution=execution_response(prepared.execution, prepared.workflow),
    )


@router.post("", response_model=WorkflowResponse, status_code=201)
def create_workflow_definition(
    body: WorkflowCreateRequest,
    session: Annotated[Session, Depends(get_db_session)],
    engine: Annotated[WorkflowEngine, Depends(get_workflow_engine)],
    access: Annotated[WorkflowAccess, Depends(require_workflow_access)],
) -> WorkflowResponse:
    """Validate and persist a new version of a workflow definition."""
    definition = validate_request_schema(body)
    try:
        validated = engine.validate_definition(definition)
        if access.user_id is None:
            raise RuntimeError("Workflow access has no persisted user identity.")
        return create_workflow(
            session,
            validated,
            workspace_id=access.workspace_id,
            user_id=access.user_id,
        )
    except WorkflowValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "error": {
                    "code": "workflow_validation_error",
                    "message": "The workflow definition is invalid.",
                    "details": [issue.model_dump(mode="json") for issue in _validation_issues(exc)],
                }
            },
        ) from exc
    except WorkflowVersionConflict as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "error": {
                    "code": "workflow_version_conflict",
                    "message": "A workflow version could not be created.",
                    "details": [],
                }
            },
        ) from exc


@router.get("", response_model=WorkflowListResponse)
def get_workflows(
    session: Annotated[Session, Depends(get_db_session)],
    access: Annotated[WorkflowAccess, Depends(require_workflow_access)],
    limit: PageLimit = Query(default=50),
    offset: Annotated[int, Query(ge=0)] = 0,
    sort: Literal["name", "updated"] = Query(default="name"),
    search: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
    status: Literal["active", "archived", "all"] = Query(default="active"),
) -> WorkflowListResponse:
    """List persisted workflow definitions with pagination."""
    items, total = list_workflows(
        session,
        limit=limit,
        offset=offset,
        workspace_id=access.workspace_id,
        sort=sort,
        search=search,
        status=status,
    )
    return WorkflowListResponse(items=items, total=total, limit=limit, offset=offset)


@router.patch("/{workflow_id}", response_model=WorkflowResponse)
def edit_workflow_metadata(
    workflow_id: UUID,
    body: WorkflowMetadataUpdateRequest,
    session: Annotated[Session, Depends(get_db_session)],
    access: Annotated[WorkflowAccess, Depends(require_workflow_management_access)],
) -> WorkflowResponse:
    """Update a workflow's name or description without changing its definition."""
    try:
        response = update_workflow_metadata(
            session,
            workflow_id,
            workspace_id=access.workspace_id,
            user_id=access.user_id,
            changes=body,
        )
    except WorkflowVersionConflict as exc:
        raise HTTPException(
            status_code=409,
            detail="Another workflow version already uses that name.",
        ) from exc
    if response is None:
        raise HTTPException(status_code=404, detail="Workflow not found.")
    return response


@router.post("/{workflow_id}/archive", response_model=WorkflowResponse)
def archive_workflow(
    workflow_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    access: Annotated[WorkflowAccess, Depends(require_workflow_management_access)],
) -> WorkflowResponse:
    """Soft archive a workflow while retaining all definitions and execution history."""
    response = set_workflow_archived(
        session,
        workflow_id,
        workspace_id=access.workspace_id,
        user_id=access.user_id,
        archived=True,
    )
    if response is None:
        raise HTTPException(status_code=404, detail="Workflow not found.")
    return response


@router.post("/{workflow_id}/restore", response_model=WorkflowResponse)
def restore_workflow(
    workflow_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    access: Annotated[WorkflowAccess, Depends(require_workflow_management_access)],
) -> WorkflowResponse:
    """Restore an archived workflow in the authorized workspace."""
    response = set_workflow_archived(
        session,
        workflow_id,
        workspace_id=access.workspace_id,
        user_id=access.user_id,
        archived=False,
    )
    if response is None:
        raise HTTPException(status_code=404, detail="Workflow not found.")
    return response


@router.get("/{workflow_id}", response_model=WorkflowResponse)
def get_workflow_definition(
    workflow_id: UUID,
    session: Annotated[Session, Depends(get_db_session)],
    access: Annotated[WorkflowAccess, Depends(require_workflow_access)],
) -> WorkflowResponse:
    """Retrieve a workflow definition by its persistent identifier."""
    response = get_workflow(session, workflow_id, workspace_id=access.workspace_id)
    if response is None:
        raise HTTPException(status_code=404, detail="Workflow not found.")
    return response
