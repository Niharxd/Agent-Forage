"""Workspace usage and provider credential management APIs."""

from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from agentforge.api.auth import validate_browser_origin
from agentforge.api.dependencies import (
    WorkflowAccess,
    require_workflow_access,
    require_workflow_management_access,
)
from agentforge.api.services.credentials import (
    CredentialConfigurationError,
    encrypt_credential,
)
from agentforge.api.services.usage import (
    CredentialRateLimitExceeded,
    check_credential_rate_limit,
)
from agentforge.config.settings import Settings
from agentforge.database.dependencies import get_db_session
from agentforge.domain.models import ExecutionUsage, ProviderCredential

router = APIRouter(tags=["usage and provider settings"])
SUPPORTED_PROVIDERS = {"openai"}


class CredentialInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    credential: SecretStr = Field(min_length=1, max_length=4096)


class CredentialStatus(BaseModel):
    provider: str
    configured: bool
    created_at: datetime | None = None
    updated_at: datetime | None = None


class UsageResponse(BaseModel):
    period_days: int = 30
    user_executions: int
    workspace_executions: int
    user_limit: int
    workspace_limit: int
    user_remaining: int
    workspace_remaining: int
    user_active: int
    workspace_active: int
    user_concurrency_limit: int
    workspace_concurrency_limit: int


@router.get("/usage", response_model=UsageResponse)
def get_usage(
    request: Request,
    session: Annotated[Session, Depends(get_db_session)],
    access: Annotated[WorkflowAccess, Depends(require_workflow_access)],
) -> UsageResponse:
    """Return 30-day usage for the authenticated workspace and user."""
    settings: Settings = request.app.state.settings
    since = datetime.now(UTC) - timedelta(days=30)
    workspace_count = (
        session.scalar(
            select(func.count())
            .select_from(ExecutionUsage)
            .where(
                ExecutionUsage.workspace_id == access.workspace_id,
                ExecutionUsage.created_at >= since,
            )
        )
        or 0
    )
    workspace_active = (
        session.scalar(
            select(func.count())
            .select_from(ExecutionUsage)
            .where(
                ExecutionUsage.workspace_id == access.workspace_id,
                ExecutionUsage.state == "started",
            )
        )
        or 0
    )
    user_count = 0
    user_active = 0
    if access.user_id is not None:
        user_count = (
            session.scalar(
                select(func.count())
                .select_from(ExecutionUsage)
                .where(ExecutionUsage.user_id == access.user_id, ExecutionUsage.created_at >= since)
            )
            or 0
        )
        user_active = (
            session.scalar(
                select(func.count())
                .select_from(ExecutionUsage)
                .where(ExecutionUsage.user_id == access.user_id, ExecutionUsage.state == "started")
            )
            or 0
        )
    return UsageResponse(
        user_executions=user_count,
        workspace_executions=workspace_count,
        user_limit=settings.usage_user_execution_limit,
        workspace_limit=settings.usage_workspace_execution_limit,
        user_remaining=max(0, settings.usage_user_execution_limit - user_count),
        workspace_remaining=max(0, settings.usage_workspace_execution_limit - workspace_count),
        user_active=user_active,
        workspace_active=workspace_active,
        user_concurrency_limit=settings.usage_user_concurrency_limit,
        workspace_concurrency_limit=settings.usage_workspace_concurrency_limit,
    )


@router.get("/provider-credentials", response_model=list[CredentialStatus])
def credential_status(
    session: Annotated[Session, Depends(get_db_session)],
    access: Annotated[WorkflowAccess, Depends(require_workflow_access)],
) -> list[CredentialStatus]:
    """List configured provider names and timestamps, never secret material."""
    rows = session.scalars(
        select(ProviderCredential).where(ProviderCredential.workspace_id == access.workspace_id)
    ).all()
    stored = {row.provider: row for row in rows}
    return [
        CredentialStatus(
            provider=name,
            configured=name in stored,
            created_at=stored[name].created_at if name in stored else None,
            updated_at=stored[name].updated_at if name in stored else None,
        )
        for name in sorted(SUPPORTED_PROVIDERS)
    ]


@router.put("/provider-credentials/{provider}", response_model=CredentialStatus)
def set_credential(
    provider: str,
    body: CredentialInput,
    request: Request,
    session: Annotated[Session, Depends(get_db_session)],
    access: Annotated[WorkflowAccess, Depends(require_workflow_management_access)],
) -> CredentialStatus:
    """Create or replace an encrypted provider credential for this workspace."""
    validate_browser_origin(request)
    if provider not in SUPPORTED_PROVIDERS:
        raise HTTPException(status_code=404, detail="Provider is not supported.")
    try:
        check_credential_rate_limit(
            session,
            workspace_id=access.workspace_id,
            user_id=access.user_id,
        )
    except CredentialRateLimitExceeded as exc:
        raise HTTPException(
            status_code=429,
            detail="Credential update rate limit reached. Try again later.",
            headers={"Retry-After": "60"},
        ) from exc
    try:
        nonce, ciphertext = encrypt_credential(
            request, access.workspace_id, provider, body.credential.get_secret_value()
        )
    except CredentialConfigurationError as exc:
        raise HTTPException(
            status_code=503, detail="Credential encryption is unavailable."
        ) from exc
    row = session.scalar(
        select(ProviderCredential).where(
            ProviderCredential.workspace_id == access.workspace_id,
            ProviderCredential.provider == provider,
        )
    )
    now = datetime.now(UTC)
    if row is None:
        row = ProviderCredential(
            workspace_id=access.workspace_id,
            provider=provider,
            nonce=nonce,
            ciphertext=ciphertext,
        )
        session.add(row)
    else:
        row.nonce, row.ciphertext, row.updated_at = nonce, ciphertext, now
    try:
        session.commit()
        session.refresh(row)
    except SQLAlchemyError as exc:
        session.rollback()
        raise HTTPException(status_code=503, detail="Credential could not be saved.") from exc
    return CredentialStatus(
        provider=provider, configured=True, created_at=row.created_at, updated_at=row.updated_at
    )


@router.delete("/provider-credentials/{provider}", status_code=204)
def delete_credential(
    provider: str,
    request: Request,
    session: Annotated[Session, Depends(get_db_session)],
    access: Annotated[WorkflowAccess, Depends(require_workflow_management_access)],
) -> None:
    """Delete the current workspace's stored provider credential."""
    validate_browser_origin(request)
    if provider not in SUPPORTED_PROVIDERS:
        raise HTTPException(status_code=404, detail="Provider is not supported.")
    try:
        check_credential_rate_limit(
            session,
            workspace_id=access.workspace_id,
            user_id=access.user_id,
        )
    except CredentialRateLimitExceeded as exc:
        raise HTTPException(
            status_code=429,
            detail="Credential update rate limit reached. Try again later.",
            headers={"Retry-After": "60"},
        ) from exc
    row = session.scalar(
        select(ProviderCredential).where(
            ProviderCredential.workspace_id == access.workspace_id,
            ProviderCredential.provider == provider,
        )
    )
    if row is not None:
        session.delete(row)
        session.commit()
