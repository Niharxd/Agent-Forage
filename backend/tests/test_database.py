import base64
import hashlib
import os
import secrets
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import agentforge.api.dependencies as api_dependencies
import pytest
from agentforge.api.services.executions import (
    ExecutionAlreadyExistsError,
    ExecutionPersistenceError,
    ExecutionRepository,
)
from agentforge.api.services.usage import (
    UsageLimitExceeded,
    finish_execution,
    recover_expired_execution,
    reserve_start,
)
from agentforge.api.services.workflows import (
    create_planned_workflow_execution,
    create_workflow,
    get_workflow,
    list_workflows,
)
from agentforge.api.user_auth import USER_SESSION_COOKIE, hash_password
from agentforge.config.settings import Settings
from agentforge.database.dependencies import get_db_session
from agentforge.database.engine import create_database_engine
from agentforge.domain.agents.contracts import AgentCapability, AgentRole
from agentforge.domain.models import (
    ApprovalRequest,
    Base,
    ExecutionEvent,
    ExecutionStep,
    ExecutionUsage,
    PlatformAdminAudit,
    ProviderCredential,
    ToolExecutionRecord,
    User,
    UserSession,
    Workflow,
    WorkflowExecution,
    Workspace,
    WorkspaceMembership,
)
from agentforge.domain.workflows.models import (
    TaskStatus,
    WorkflowDefinition,
    WorkflowEventType,
    WorkflowExecutionSnapshot,
    WorkflowStatus,
    WorkflowTask,
    WorkflowToolRequest,
)
from agentforge.main import create_app
from agentforge.tools import (
    ToolDefinition,
    ToolExecutor,
    ToolRegistry,
)
from agentforge.workflow import ExecutionNotFoundError, WorkflowEngine
from agentforge.workflow.orchestrator import WorkflowOrchestrator
from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from fastapi import Depends, HTTPException, Request
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

BACKEND_ROOT = Path(__file__).resolve().parents[1]
TEST_DATABASE_NAME = "agentforge_test"
TEST_DATABASE_URL = "postgresql+psycopg://agentforge@localhost/agentforge_test"


def _alembic_config(connection: object | None = None) -> Config:
    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    if connection is not None:
        config.attributes["connection"] = connection
    return config


@pytest.fixture(scope="session")
def migrated_database() -> Iterator[Engine]:
    settings = Settings()
    database_url = os.environ.get("TEST_DATABASE_URL", settings.test_database_url)
    test_url = make_url(database_url)
    application_url = make_url(settings.database_url)
    if (
        test_url.database != TEST_DATABASE_NAME
        or test_url.host not in {None, "localhost", "127.0.0.1", "::1"}
        or test_url == application_url
    ):
        pytest.fail(
            "Database integration tests require a local TEST_DATABASE_URL "
            f"whose database is named {TEST_DATABASE_NAME!r} and differs from DATABASE_URL."
        )

    engine = create_database_engine(database_url)
    try:
        with engine.begin() as connection:
            Base.metadata.drop_all(connection)
            connection.execute(text("DROP TABLE IF EXISTS alembic_version"))
            connection.execute(
                text("DROP FUNCTION IF EXISTS public.prevent_execution_event_mutation()")
            )
            connection.execute(
                text("DROP FUNCTION IF EXISTS public.prevent_platform_admin_audit_mutation()")
            )

        with engine.connect() as connection:
            command.upgrade(_alembic_config(connection), "head")

        yield engine
    finally:
        try:
            with engine.begin() as connection:
                Base.metadata.drop_all(connection)
                connection.execute(text("DROP TABLE IF EXISTS alembic_version"))
                connection.execute(
                    text("DROP FUNCTION IF EXISTS public.prevent_execution_event_mutation()")
                )
                connection.execute(
                    text("DROP FUNCTION IF EXISTS public.prevent_platform_admin_audit_mutation()")
                )
        finally:
            engine.dispose()


@pytest.fixture
def db_session(migrated_database: Engine) -> Iterator[Session]:
    with Session(migrated_database) as session:
        yield session
        session.rollback()


def _legacy_workspace(session: Session) -> Workspace:
    workspace = session.scalar(select(Workspace).where(Workspace.slug == "legacy-operator"))
    if workspace is None:
        raise AssertionError("The migration did not create the legacy workspace.")
    return workspace


def test_legacy_workspace_is_created_for_existing_operator_compatibility(
    db_session: Session,
) -> None:
    legacy = _legacy_workspace(db_session)
    owner = db_session.get(User, legacy.owner_id)

    assert owner is not None
    assert owner.account_status == "active"
    assert legacy.name == "Legacy Operator Workspace"
    membership = db_session.scalar(
        select(WorkspaceMembership).where(
            WorkspaceMembership.workspace_id == legacy.id,
            WorkspaceMembership.user_id == owner.id,
        )
    )
    assert membership is not None
    assert membership.role == "owner"


def test_postgres_workflow_lookup_and_listing_are_workspace_isolated(
    db_session: Session,
) -> None:
    user_a = User(
        email=f"user-a-{uuid4().hex}@example.com",
        password_hash=hash_password("StrongPassword123"),
        account_status="active",
    )
    workspace_a = Workspace(
        name="Workspace A",
        slug=f"personal-{uuid4().hex}",
        owner=user_a,
        status="active",
    )
    membership_a = WorkspaceMembership(workspace=workspace_a, user=user_a, role="owner")

    user_b = User(
        email=f"user-b-{uuid4().hex}@example.com",
        password_hash=hash_password("StrongPassword123"),
        account_status="active",
    )
    workspace_b = Workspace(
        name="Workspace B",
        slug=f"personal-{uuid4().hex}",
        owner=user_b,
        status="active",
    )
    membership_b = WorkspaceMembership(workspace=workspace_b, user=user_b, role="owner")
    db_session.add_all([membership_a, membership_b])
    db_session.commit()

    definition_a = WorkflowDefinition(
        name=f"workspace-a-{uuid4().hex}",
        description="A workflow owned by workspace A.",
        tasks=[
            WorkflowTask(
                task_id="analyze-a",
                agent_type=AgentRole.ANALYST,
                input_data={"scope": "a"},
            )
        ],
    )
    created_a = create_workflow(
        db_session,
        definition_a,
        workspace_id=workspace_a.id,
        user_id=user_a.id,
    )

    own = get_workflow(
        db_session,
        created_a.id,
        workspace_id=workspace_a.id,
    )
    assert own is not None
    assert own.id == created_a.id

    cross_workspace = get_workflow(
        db_session,
        created_a.id,
        workspace_id=workspace_b.id,
    )
    assert cross_workspace is None

    items_b, total_b = list_workflows(
        db_session,
        limit=50,
        offset=0,
        workspace_id=workspace_b.id,
    )
    assert total_b == 0
    assert items_b == []

    items_a, total_a = list_workflows(
        db_session,
        limit=50,
        offset=0,
        workspace_id=workspace_a.id,
    )
    assert total_a == 1
    assert [item.id for item in items_a] == [created_a.id]


def test_postgres_api_cross_workspace_workflow_access_is_denied(
    migrated_database: Engine,
) -> None:
    password = "StrongPassword123"
    settings = Settings(
        _env_file=None,
        app_env="test",
        cors_origins=["http://localhost:5173"],
        api_access_token=SecretStr("operator-secret"),
        session_signing_secret=SecretStr("s" * 40),
    )

    def db_session_override() -> Iterator[Session]:
        with Session(migrated_database) as session:
            yield session

    application = create_app(settings)
    application.dependency_overrides[get_db_session] = db_session_override

    email_a = f"user-a-{uuid4().hex}@example.com"
    email_b = f"user-b-{uuid4().hex}@example.com"

    with TestClient(application) as registration_client:
        for email in (email_a, email_b):
            registered = registration_client.post(
                "/api/v1/auth/register",
                json={"email": email, "password": password},
                headers={"Origin": "http://localhost:5173"},
            )
            assert registered.status_code == 201

    with TestClient(application) as client_a, TestClient(application) as client_b:
        login_a = client_a.post(
            "/api/v1/auth/login",
            json={"email": email_a, "password": password},
            headers={"Origin": "http://localhost:5173"},
        )
        login_b = client_b.post(
            "/api/v1/auth/login",
            json={"email": email_b, "password": password},
            headers={"Origin": "http://localhost:5173"},
        )
        assert login_a.status_code == 200
        assert login_b.status_code == 200

        payload = {
            "name": f"cross-workspace-{uuid4().hex}",
            "description": "Owned by user A.",
            "tasks": [{"task_id": "analyze", "agent_type": "analyst"}],
        }
        payload["workspace_id"] = str(uuid4())
        payload["created_by_user_id"] = str(uuid4())

        forged_create = client_a.post(
            "/api/v1/workflows",
            json=payload,
            headers={"Origin": "http://localhost:5173"},
        )
        assert forged_create.status_code == 422

        payload.pop("workspace_id")
        payload.pop("created_by_user_id")
        created = client_a.post(
            "/api/v1/workflows",
            json=payload,
            headers={"Origin": "http://localhost:5173"},
        )
        assert created.status_code == 201
        workflow_id = created.json()["id"]

        own = client_a.get(f"/api/v1/workflows/{workflow_id}")
        assert own.status_code == 200

        cross = client_b.get(f"/api/v1/workflows/{workflow_id}")
        assert cross.status_code == 404

        cross_execution = client_b.post(
            f"/api/v1/workflows/{workflow_id}/executions",
        )
        assert cross_execution.status_code == 404

        listing = client_b.get("/api/v1/workflows")
        assert listing.status_code == 200
        assert workflow_id not in {item["id"] for item in listing.json()["items"]}

        own_with_invalid_bearer = client_a.get(
            f"/api/v1/workflows/{workflow_id}",
            headers={"Authorization": "Bearer invalid-token"},
        )
        assert own_with_invalid_bearer.status_code == 200

        operator_with_public_cookie = client_a.get(
            f"/api/v1/workflows/{workflow_id}",
            headers={"Authorization": "Bearer operator-secret"},
        )
        assert operator_with_public_cookie.status_code == 404

    with TestClient(application) as unauthenticated:
        assert unauthenticated.get(f"/api/v1/workflows/{workflow_id}").status_code == 401
        unauthenticated.cookies.set(USER_SESSION_COOKIE, "forged.invalid.cookie")
        assert unauthenticated.get(f"/api/v1/workflows/{workflow_id}").status_code == 401


def test_postgres_workflow_management_preserves_history_and_enforces_workspace_boundaries(
    migrated_database: Engine,
) -> None:
    password = "StrongPassword123"
    settings = Settings(
        _env_file=None,
        app_env="test",
        cors_origins=["http://localhost:5173"],
        api_access_token=SecretStr("operator-secret"),
        session_signing_secret=SecretStr("s" * 40),
    )

    def db_session_override() -> Iterator[Session]:
        with Session(migrated_database) as session:
            yield session

    application = create_app(settings)
    application.dependency_overrides[get_db_session] = db_session_override
    email_a = f"workflow-owner-{uuid4().hex}@example.com"
    email_b = f"workflow-other-{uuid4().hex}@example.com"

    with TestClient(application) as registration_client:
        for email in (email_a, email_b):
            registered = registration_client.post(
                "/api/v1/auth/register",
                json={"email": email, "password": password},
                headers={"Origin": "http://localhost:5173"},
            )
            assert registered.status_code == 201

    with TestClient(application) as client_a, TestClient(application) as client_b:
        for client, email in ((client_a, email_a), (client_b, email_b)):
            login = client.post(
                "/api/v1/auth/login",
                json={"email": email, "password": password},
                headers={"Origin": "http://localhost:5173"},
            )
            assert login.status_code == 200

        payload = {
            "name": f"management-{uuid4().hex}",
            "description": "Original workflow summary.",
            "tasks": [
                {
                    "task_id": "analyze",
                    "agent_type": "analyst",
                    "description": "Review the source material.",
                }
            ],
        }
        created = client_a.post("/api/v1/workflows", json=payload)
        assert created.status_code == 201, created.text
        workflow = created.json()
        workflow_id = workflow["id"]
        original_definition = workflow["workflow_definition"]

        execution = client_a.post(f"/api/v1/workflows/{workflow_id}/executions")
        assert execution.status_code == 201, execution.text

        forged_update = client_a.patch(
            f"/api/v1/workflows/{workflow_id}",
            json={
                "name": "Forged workflow",
                "workspace_id": str(uuid4()),
                "created_by_user_id": str(uuid4()),
                "workflow_definition": {"tasks": []},
            },
        )
        assert forged_update.status_code == 422

        updated = client_a.patch(
            f"/api/v1/workflows/{workflow_id}",
            json={"name": "Updated workflow", "description": "Updated searchable description."},
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["name"] == "Updated workflow"
        assert updated.json()["workflow_definition"] == original_definition
        assert updated.json()["execution_count"] == 1
        assert updated.json()["status"] == "active"

        searched = client_a.get(
            "/api/v1/workflows",
            params={"search": "SEARCHABLE DESCRIPTION", "status": "active", "sort": "updated"},
        )
        assert searched.status_code == 200
        assert [item["id"] for item in searched.json()["items"]] == [workflow_id]

        archived = client_a.post(f"/api/v1/workflows/{workflow_id}/archive")
        assert archived.status_code == 200
        assert archived.json()["status"] == "archived"
        assert archived.json()["archived_at"] is not None
        assert archived.json()["workflow_definition"] == original_definition
        assert archived.json()["execution_count"] == 1
        active_list = client_a.get("/api/v1/workflows")
        assert workflow_id not in {item["id"] for item in active_list.json()["items"]}
        archived_list = client_a.get("/api/v1/workflows", params={"status": "archived"})
        assert [item["id"] for item in archived_list.json()["items"]] == [workflow_id]
        assert client_a.post(f"/api/v1/workflows/{workflow_id}/executions").status_code == 409
        assert (
            client_a.get(f"/api/v1/executions/{execution.json()['execution_id']}").status_code
            == 200
        )
        history = client_a.get("/api/v1/executions", params={"workflow_id": workflow_id})
        assert history.status_code == 200
        assert history.json()["total"] == 1

        assert client_b.get(f"/api/v1/workflows/{workflow_id}").status_code == 404
        assert (
            client_b.patch(
                f"/api/v1/workflows/{workflow_id}",
                json={"name": "Cross-workspace update"},
            ).status_code
            == 404
        )
        assert client_b.post(f"/api/v1/workflows/{workflow_id}/archive").status_code == 404
        assert client_b.post(f"/api/v1/workflows/{workflow_id}/restore").status_code == 404
        assert (
            client_b.get(
                "/api/v1/executions",
                params={"workflow_id": workflow_id},
            ).json()["total"]
            == 0
        )

        with Session(migrated_database) as session:
            workflow_workspace_id = session.scalar(
                select(Workflow.workspace_id).where(Workflow.id == UUID(workflow_id))
            )
            owner_id = session.scalar(
                select(Workspace.owner_id).where(Workspace.id == workflow_workspace_id)
            )
            membership = session.scalar(
                select(WorkspaceMembership).where(
                    WorkspaceMembership.user_id == owner_id,
                    WorkspaceMembership.workspace_id == workflow_workspace_id,
                )
            )
            assert membership is not None
            membership.role = "member"
            session.commit()

        assert (
            client_a.patch(
                f"/api/v1/workflows/{workflow_id}",
                json={"description": "Member cannot edit"},
            ).status_code
            == 403
        )
        assert client_a.post(f"/api/v1/workflows/{workflow_id}/archive").status_code == 403
        assert client_a.post(f"/api/v1/workflows/{workflow_id}/restore").status_code == 403


def test_postgres_operator_can_manage_legacy_workflows(migrated_database: Engine) -> None:
    settings = Settings(
        _env_file=None,
        app_env="test",
        api_access_token=SecretStr("operator-secret"),
        session_signing_secret=SecretStr("s" * 40),
    )

    def db_session_override() -> Iterator[Session]:
        with Session(migrated_database) as session:
            yield session

    application = create_app(settings)
    application.dependency_overrides[get_db_session] = db_session_override
    with TestClient(application) as operator:
        headers = {"Authorization": "Bearer operator-secret"}
        created = operator.post(
            "/api/v1/workflows",
            headers=headers,
            json={
                "name": f"operator-workflow-{uuid4().hex}",
                "tasks": [{"task_id": "analyze", "agent_type": "analyst"}],
            },
        )
        assert created.status_code == 201, created.text
        workflow_id = created.json()["id"]
        assert (
            operator.patch(
                f"/api/v1/workflows/{workflow_id}",
                headers=headers,
                json={"description": "Managed by the operator."},
            ).status_code
            == 200
        )
        assert (
            operator.post(f"/api/v1/workflows/{workflow_id}/archive", headers=headers).json()[
                "status"
            ]
            == "archived"
        )
        assert (
            operator.post(f"/api/v1/workflows/{workflow_id}/restore", headers=headers).json()[
                "status"
            ]
            == "active"
        )


def test_postgres_api_execution_and_approval_access_is_workspace_scoped(
    migrated_database: Engine,
) -> None:
    password = "StrongPassword123"
    origin = "http://localhost:5173"
    token = "execution-isolation-operator-token"
    settings = Settings(
        _env_file=None,
        app_env="test",
        cors_origins=[origin],
        api_access_token=SecretStr(token),
        session_signing_secret=SecretStr("i" * 40),
        test_database_url=TEST_DATABASE_URL,
    )
    application = create_app(settings)

    def db_session_override() -> Iterator[Session]:
        with Session(migrated_database) as session:
            yield session

    application.dependency_overrides[get_db_session] = db_session_override
    executed_actions: list[object] = []

    def guarded_handler(payload: object) -> dict[str, bool]:
        executed_actions.append(payload)
        return {"ok": True}

    registry = ToolRegistry(
        [
            ToolDefinition(
                tool_id="workspace_guarded",
                name="workspace_guarded",
                description="An approval-gated test action.",
                required_capabilities={AgentCapability.ANALYZE_SUPPLIED_DATA},
                requires_approval=True,
                handler=guarded_handler,
            )
        ]
    )
    email_a = f"execution-a-{uuid4().hex}@example.com"
    email_b = f"execution-b-{uuid4().hex}@example.com"

    with TestClient(application) as registration_client:
        registration_a = registration_client.post(
            "/api/v1/auth/register",
            json={"email": email_a, "password": password},
            headers={"Origin": origin},
        )
        registration_b = registration_client.post(
            "/api/v1/auth/register",
            json={"email": email_b, "password": password},
            headers={"Origin": origin},
        )
    assert registration_a.status_code == 201
    assert registration_b.status_code == 201

    with TestClient(application) as client_a, TestClient(application) as client_b:
        login_a = client_a.post(
            "/api/v1/auth/login",
            json={"email": email_a, "password": password},
            headers={"Origin": origin},
        )
        login_b = client_b.post(
            "/api/v1/auth/login",
            json={"email": email_b, "password": password},
            headers={"Origin": origin},
        )
        assert login_a.status_code == 200
        assert login_b.status_code == 200
        application.state.workflow_engine = WorkflowEngine(
            tool_executor=ToolExecutor(registry),
            settings=settings,
        )

        workflow_a = client_a.post(
            "/api/v1/workflows",
            json={
                "name": f"approval-workflow-{uuid4().hex}",
                "tasks": [
                    {
                        "task_id": "guarded",
                        "agent_type": "analyst",
                        "tool_request": {
                            "tool_id": "workspace_guarded",
                            "arguments": {"message": "must not run before approval"},
                        },
                    }
                ],
            },
        )
        workflow_b = client_b.post(
            "/api/v1/workflows",
            json={
                "name": f"private-workflow-{uuid4().hex}",
                "tasks": [
                    {
                        "task_id": "guarded",
                        "agent_type": "analyst",
                        "tool_request": {
                            "tool_id": "workspace_guarded",
                            "arguments": {"message": "workspace B action"},
                        },
                    }
                ],
            },
        )
        assert workflow_a.status_code == 201, workflow_a.text
        assert workflow_b.status_code == 201, workflow_b.text

        execution_a = client_a.post(f"/api/v1/workflows/{workflow_a.json()['id']}/executions")
        execution_b = client_b.post(f"/api/v1/workflows/{workflow_b.json()['id']}/executions")
        assert execution_a.status_code == 201, execution_a.text
        assert execution_b.status_code == 201, execution_b.text
        execution_a_id = execution_a.json()["execution_id"]
        execution_b_id = execution_b.json()["execution_id"]

        started_a = client_a.post(f"/api/v1/executions/{execution_a_id}/start")
        started_b = client_b.post(f"/api/v1/executions/{execution_b_id}/start")
        assert started_a.status_code == 200, started_a.text
        assert started_b.status_code == 200, started_b.text
        assert started_a.json()["status"] == WorkflowStatus.WAITING_APPROVAL.value
        assert started_b.json()["status"] == WorkflowStatus.WAITING_APPROVAL.value
        approval_list = client_a.get(f"/api/v1/executions/{execution_a_id}/approvals")
        approval_list_b = client_b.get(f"/api/v1/executions/{execution_b_id}/approvals")
        assert approval_list.status_code == 200
        assert approval_list_b.status_code == 200
        approval_id = approval_list.json()[0]["approval_id"]
        approval_b_id = approval_list_b.json()[0]["approval_id"]
        dashboard_approvals_a = client_a.get(
            "/api/v1/approvals",
            params={"limit": 100, "workspace_id": registration_b.json()["workspace_id"]},
        )
        dashboard_approvals_b = client_b.get(
            "/api/v1/approvals",
            params={"limit": 100, "workspace_id": registration_a.json()["workspace_id"]},
        )
        assert dashboard_approvals_a.status_code == 200
        assert dashboard_approvals_b.status_code == 200
        assert dashboard_approvals_a.json()["total"] == 1
        assert dashboard_approvals_b.json()["total"] == 1
        assert [item["approval_id"] for item in dashboard_approvals_a.json()["items"]] == [
            approval_id
        ]
        assert [item["approval_id"] for item in dashboard_approvals_b.json()["items"]] == [
            approval_b_id
        ]
        assert (
            dashboard_approvals_a.json()["items"][0]["workflow_name"] == workflow_a.json()["name"]
        )
        assert (
            dashboard_approvals_b.json()["items"][0]["workflow_name"] == workflow_b.json()["name"]
        )
        with Session(migrated_database) as session:
            initial_event_counts = {
                execution_a_id: session.scalar(
                    select(func.count())
                    .select_from(ExecutionEvent)
                    .where(ExecutionEvent.execution_id == UUID(execution_a_id))
                ),
                execution_b_id: session.scalar(
                    select(func.count())
                    .select_from(ExecutionEvent)
                    .where(ExecutionEvent.execution_id == UUID(execution_b_id))
                ),
            }

        assert client_b.get(f"/api/v1/executions/{execution_a_id}").status_code == 404
        assert client_a.get(f"/api/v1/executions/{execution_b_id}").status_code == 404
        assert client_b.get(f"/api/v1/executions/{execution_a_id}/approvals").status_code == 404
        assert client_a.get(f"/api/v1/executions/{execution_b_id}/approvals").status_code == 404
        assert client_b.post(f"/api/v1/executions/{execution_a_id}/start").status_code == 404
        assert client_b.post(f"/api/v1/executions/{execution_a_id}/cancel").status_code == 404
        assert client_a.post(f"/api/v1/executions/{execution_b_id}/cancel").status_code == 404
        assert (
            client_b.post(
                f"/api/v1/executions/{execution_a_id}/approvals/{approval_id}/approve"
            ).status_code
            == 404
        )
        assert (
            client_b.post(
                f"/api/v1/executions/{execution_a_id}/approvals/{approval_id}/reject"
            ).status_code
            == 404
        )
        assert (
            client_a.post(
                f"/api/v1/executions/{execution_b_id}/approvals/{approval_id}/approve"
            ).status_code
            == 404
        )
        assert (
            client_a.post(
                f"/api/v1/executions/{execution_a_id}/approvals/{approval_b_id}/approve"
            ).status_code
            == 404
        )
        assert (
            client_b.post(
                f"/api/v1/executions/{execution_b_id}/approvals/{approval_id}/approve"
            ).status_code
            == 404
        )

        list_a = client_a.get(
            "/api/v1/executions",
            params={
                "workspace_id": registration_b.json()["workspace_id"],
                "user_id": registration_b.json()["user"]["id"],
            },
        )
        list_b = client_b.get(
            "/api/v1/executions",
            params={
                "workspace_id": registration_a.json()["workspace_id"],
                "user_id": registration_a.json()["user"]["id"],
            },
        )
        assert list_a.status_code == 200
        assert list_b.status_code == 200
        assert {item["execution_id"] for item in list_a.json()["items"]} == {execution_a_id}
        assert {item["execution_id"] for item in list_b.json()["items"]} == {execution_b_id}

        with Session(migrated_database) as session:
            persisted_execution_a = session.get(WorkflowExecution, UUID(execution_a_id))
            persisted_execution_b = session.get(WorkflowExecution, UUID(execution_b_id))
            persisted_approval = session.get(ApprovalRequest, UUID(approval_id))
            latest_event = session.scalar(
                select(ExecutionEvent)
                .where(ExecutionEvent.execution_id == UUID(execution_a_id))
                .order_by(ExecutionEvent.sequence_number.desc())
                .limit(1)
            )
            assert persisted_execution_a is not None
            assert persisted_execution_b is not None
            assert persisted_approval is not None
            assert latest_event is not None
            assert persisted_execution_a.workspace_id == UUID(registration_a.json()["workspace_id"])
            assert persisted_execution_b.workspace_id == UUID(registration_b.json()["workspace_id"])
            assert persisted_execution_a.workflow_id == UUID(workflow_a.json()["id"])
            assert persisted_execution_b.workflow_id == UUID(workflow_b.json()["id"])
            assert persisted_execution_a.status == WorkflowStatus.WAITING_APPROVAL.value
            assert persisted_execution_a.created_by_user_id == UUID(
                registration_a.json()["user"]["id"]
            )
            assert persisted_execution_a.started_by_user_id == UUID(
                registration_a.json()["user"]["id"]
            )
            assert latest_event.actor == f"user:{registration_a.json()['user']['id']}"
            assert persisted_execution_b.status == WorkflowStatus.WAITING_APPROVAL.value
            assert persisted_approval.status == "pending"
            persisted_approval_b = session.get(ApprovalRequest, UUID(approval_b_id))
            assert persisted_approval_b is not None
            assert persisted_approval_b.status == "pending"
            for execution_id, event_count in initial_event_counts.items():
                assert (
                    session.scalar(
                        select(func.count())
                        .select_from(ExecutionEvent)
                        .where(ExecutionEvent.execution_id == UUID(execution_id))
                    )
                    == event_count
                )
            assert executed_actions == []

        member_id = UUID(registration_a.json()["user"]["id"])
        workspace_a_id = UUID(registration_a.json()["workspace_id"])
        with Session(migrated_database) as session:
            membership = session.scalar(
                select(WorkspaceMembership).where(
                    WorkspaceMembership.user_id == member_id,
                    WorkspaceMembership.workspace_id == workspace_a_id,
                )
            )
            assert membership is not None
            membership.role = "member"
            session.commit()

        assert client_a.get("/api/v1/auth/user-session").json()["workspace_role"] == "member"
        assert (
            client_a.post(
                f"/api/v1/executions/{execution_a_id}/approvals/{approval_id}/approve"
            ).status_code
            == 403
        )
        assert (
            client_a.post(
                f"/api/v1/executions/{execution_a_id}/approvals/{approval_id}/reject"
            ).status_code
            == 403
        )
        with Session(migrated_database) as session:
            persisted_execution_a = session.get(WorkflowExecution, UUID(execution_a_id))
            persisted_approval = session.get(ApprovalRequest, UUID(approval_id))
            assert persisted_execution_a is not None
            assert persisted_approval is not None
            assert persisted_execution_a.status == WorkflowStatus.WAITING_APPROVAL.value
            assert persisted_approval.status == "pending"
            assert executed_actions == []

            membership = session.scalar(
                select(WorkspaceMembership).where(
                    WorkspaceMembership.user_id == member_id,
                    WorkspaceMembership.workspace_id == workspace_a_id,
                )
            )
            assert membership is not None
            membership.role = "admin"
            session.commit()

        session_cookie = client_a.cookies.get(USER_SESSION_COOKIE)
        assert session_cookie is not None
        decision_url = f"/api/v1/executions/{execution_a_id}/approvals/{approval_id}"
        decision_url_b = f"/api/v1/executions/{execution_b_id}/approvals/{approval_b_id}"
        with ThreadPoolExecutor(max_workers=3) as pool:
            concurrent_results = list(
                pool.map(
                    lambda args: args[0].post(args[1]),
                    [
                        (client_a, f"{decision_url}/approve"),
                        (client_a, f"{decision_url}/reject"),
                        (client_b, f"{decision_url_b}/approve"),
                    ],
                )
            )

        assert sorted(response.status_code for response in concurrent_results) == [200, 200, 409], [
            (response.status_code, response.text) for response in concurrent_results
        ]
        winning_response = next(
            response
            for response in concurrent_results
            if response.status_code == 200 and f"/{execution_a_id}/" in response.request.url.path
        )
        expected_status = (
            "approved" if winning_response.request.url.path.endswith("/approve") else "rejected"
        )
        expected_actions = [{"message": "workspace B action"}]
        if expected_status == "approved":
            expected_actions.append({"message": "must not run before approval"})
        assert sorted(action["message"] for action in executed_actions) == sorted(
            action["message"] for action in expected_actions
        )

    with Session(migrated_database) as session:
        persisted_execution_a = session.get(WorkflowExecution, UUID(execution_a_id))
        persisted_execution_b = session.get(WorkflowExecution, UUID(execution_b_id))
        persisted_approval = session.get(ApprovalRequest, UUID(approval_id))
        latest_event = session.scalar(
            select(ExecutionEvent)
            .where(ExecutionEvent.execution_id == UUID(execution_a_id))
            .order_by(ExecutionEvent.sequence_number.desc())
            .limit(1)
        )
        assert persisted_execution_a is not None
        assert persisted_execution_b is not None
        assert persisted_approval is not None
        assert latest_event is not None
        assert persisted_execution_a.status == (
            WorkflowStatus.COMPLETED.value
            if expected_status == "approved"
            else WorkflowStatus.FAILED.value
        )
        assert persisted_execution_b.status == WorkflowStatus.COMPLETED.value
        assert persisted_approval.status == expected_status
        assert latest_event.actor == f"user:{registration_a.json()['user']['id']}"
        persisted_approval_b = session.get(ApprovalRequest, UUID(approval_b_id))
        assert persisted_approval_b is not None
        assert persisted_approval_b.status == "approved"


def test_inactive_workspace_membership_is_rejected(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = User(
        email=f"suspended-{uuid4().hex}@example.com",
        password_hash=hash_password("StrongPassword123"),
        account_status="active",
    )
    workspace = Workspace(
        name="Suspended Workspace",
        slug=f"personal-{uuid4().hex}",
        owner=user,
        status="suspended",
    )
    membership = WorkspaceMembership(workspace=workspace, user=user, role="owner")
    db_session.add(membership)
    db_session.commit()

    monkeypatch.setattr(api_dependencies, "get_authenticated_user", lambda _request, _session: user)
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [],
            "query_string": b"",
            "server": ("testserver", 80),
            "client": ("testclient", 123),
            "scheme": "http",
        }
    )

    with pytest.raises(HTTPException) as exc:
        api_dependencies.require_workflow_access(request, db_session)
    assert exc.value.status_code == 403


def test_settings_select_test_database_and_reject_non_postgresql_urls() -> None:
    settings = Settings(
        _env_file=None,
        app_env="test",
        database_url="postgresql+psycopg://localhost/agentforge",
        test_database_url="postgresql+psycopg://localhost/agentforge_test",
    )

    assert settings.runtime_database_url == settings.test_database_url
    with pytest.raises(ValueError):
        Settings(_env_file=None, database_url="sqlite:///local.db")


def test_settings_load_database_urls_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    application_url = "postgresql+psycopg://localhost/agentforge"
    test_url = "postgresql+psycopg://localhost/agentforge_test"
    monkeypatch.setenv("DATABASE_URL", application_url)
    monkeypatch.setenv("TEST_DATABASE_URL", test_url)
    monkeypatch.setenv("APP_ENV", "test")

    settings = Settings(_env_file=None)

    assert settings.database_url == application_url
    assert settings.test_database_url == test_url
    assert settings.runtime_database_url == test_url


def test_model_relationships_persist_and_timestamp_fields_are_populated(
    db_session: Session,
) -> None:
    legacy_workspace = _legacy_workspace(db_session)
    workflow = Workflow(
        name="research",
        workflow_definition={"schema_version": 1, "steps": []},
        version=1,
        workspace=legacy_workspace,
        created_by=legacy_workspace.owner,
        updated_by=legacy_workspace.owner,
    )
    execution = WorkflowExecution(
        original_task="Research a topic",
        status="submitted",
        workflow=workflow,
        workspace=legacy_workspace,
        created_by=legacy_workspace.owner,
    )
    step = ExecutionStep(
        task_id="research-1",
        agent_type="researcher",
        status="pending",
        execution=execution,
    )
    approval = ApprovalRequest(
        execution=execution,
        execution_step=step,
        action_description="Send a report",
        action_digest="a" * 64,
        safe_arguments={"recipient": "redacted@example.invalid"},
        status="pending",
    )
    tool_record = ToolExecutionRecord(
        execution=execution,
        execution_step=step,
        tool_name="report_sender",
        status="requested",
    )
    event = ExecutionEvent(
        execution=execution,
        event_type="execution_submitted",
        to_status="submitted",
    )
    db_session.add(execution)
    db_session.flush()

    assert execution.id is not None
    assert step.execution is execution
    assert approval.execution is execution
    assert tool_record.execution_step is step
    assert event.execution is execution
    assert workflow.created_at is not None
    assert workflow.updated_at is not None
    assert execution.created_at is not None
    assert db_session.scalar(select(Workflow).where(Workflow.id == workflow.id)) is workflow


def test_planner_created_workflow_and_pending_execution_persist_together(
    db_session: Session,
) -> None:
    workflow_name = f"planner-proposed-{uuid4().hex}"
    definition = WorkflowDefinition.model_validate(
        {
            "name": workflow_name,
            "description": "Inspect the supplied task.",
            "tasks": [
                {
                    "task_id": "draft-1",
                    "agent_type": "analyst",
                    "description": "Inspect supplied information.",
                }
            ],
        }
    )
    pending = WorkflowEngine().create_execution(definition)

    original_task = "x" * 10_000
    saved_workflow = create_planned_workflow_execution(
        db_session,
        definition,
        pending,
        original_task=original_task,
    )
    saved_execution, saved_definition = ExecutionRepository(db_session).get_execution_details(
        pending.execution_id
    )

    assert saved_workflow.version == 1
    assert saved_execution.status == WorkflowStatus.PENDING
    assert saved_execution.execution_order == []
    assert saved_definition == definition
    saved_execution_record = db_session.get(WorkflowExecution, pending.execution_id)
    assert saved_execution_record is not None
    assert saved_execution_record.original_task == original_task

    with pytest.raises(ExecutionAlreadyExistsError):
        create_planned_workflow_execution(
            db_session,
            definition,
            pending,
            original_task=original_task,
        )
    assert (
        db_session.scalar(
            select(func.count()).select_from(Workflow).where(Workflow.name == workflow_name)
        )
        == 1
    )


def test_planned_workflow_commit_failure_rolls_back_before_engine_registration(
    migrated_database: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    task_description = f"Commit-failure regression {uuid4().hex}"
    engine = WorkflowEngine()
    orchestrator = WorkflowOrchestrator(engine=engine)
    execution_ids = []

    with Session(migrated_database) as session:
        workflow_count_before = session.scalar(
            select(func.count())
            .select_from(Workflow)
            .where(Workflow.name == "planner-proposed workflow")
        )

        def fail_commit() -> None:
            raise RuntimeError("controlled commit failure")

        monkeypatch.setattr(session, "commit", fail_commit)

        def persist_prepared(definition, snapshot) -> None:
            execution_ids.append(snapshot.execution_id)
            create_planned_workflow_execution(
                session,
                definition,
                snapshot,
                original_task=task_description,
            )

        with pytest.raises(ExecutionPersistenceError):
            orchestrator.prepare(task_description, on_prepared=persist_prepared)

    assert len(execution_ids) == 1
    with pytest.raises(ExecutionNotFoundError):
        engine.get_execution(execution_ids[0])

    with Session(migrated_database) as session:
        assert (
            session.scalar(
                select(func.count())
                .select_from(Workflow)
                .where(Workflow.name == "planner-proposed workflow")
            )
            == workflow_count_before
        )
        assert session.get(WorkflowExecution, execution_ids[0]) is None
        assert (
            session.scalar(
                select(func.count())
                .select_from(ExecutionStep)
                .where(ExecutionStep.execution_id == execution_ids[0])
            )
            == 0
        )
        assert (
            session.scalar(
                select(func.count())
                .select_from(ExecutionEvent)
                .where(ExecutionEvent.execution_id == execution_ids[0])
            )
            == 0
        )


def test_prepare_route_survives_postcommit_refresh_failure_and_registers_execution(
    migrated_database: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(
        _env_file=None,
        app_env="test",
        test_database_url=TEST_DATABASE_URL,
    )
    application = create_app(settings)
    with Session(migrated_database) as legacy_session:
        legacy = _legacy_workspace(legacy_session)
    application.dependency_overrides[api_dependencies.require_workflow_access] = lambda: (
        api_dependencies.WorkflowAccess(
            workspace_id=legacy.id,
            user_id=legacy.owner_id,
            role="owner",
            operator=True,
        )
    )
    original_commit = Session.commit
    original_refresh = Session.refresh

    def track_commit(session: Session) -> None:
        original_commit(session)
        session.info["committed_for_test"] = True

    def fail_postcommit_refresh(session: Session, instance: object, *args, **kwargs) -> None:
        if session.info.get("committed_for_test"):
            raise RuntimeError("simulated post-commit refresh failure")
        original_refresh(session, instance, *args, **kwargs)

    monkeypatch.setattr(Session, "commit", track_commit)
    monkeypatch.setattr(Session, "refresh", fail_postcommit_refresh)

    task_description = f"Integration route regression {uuid4().hex}"
    with TestClient(application, raise_server_exceptions=False) as client:
        prepared_response = client.post(
            "/api/v1/workflows/prepare",
            json={"task_description": task_description},
        )

        assert prepared_response.status_code == 201
        prepared = prepared_response.json()
        execution_id = UUID(prepared["execution"]["execution_id"])
        assert prepared["execution"]["status"] == WorkflowStatus.PENDING.value
        assert prepared["execution"]["execution_order"] == []

        pending_response = client.get(f"/api/v1/executions/{execution_id}")
        assert pending_response.status_code == 200
        assert pending_response.json()["status"] == WorkflowStatus.PENDING.value

        started_response = client.post(f"/api/v1/executions/{execution_id}/start")
        assert started_response.status_code == 200
        assert started_response.json()["status"] == WorkflowStatus.COMPLETED.value
        assert started_response.json()["execution_order"]

    with Session(migrated_database) as session:
        execution_record = session.get(WorkflowExecution, execution_id)
        assert execution_record is not None
        assert execution_record.original_task == task_description


def test_user_email_and_workflow_version_are_unique(db_session: Session) -> None:
    db_session.add(User(email="  OPERATOR@EXAMPLE.INVALID "))
    db_session.flush()
    user = db_session.scalar(select(User).where(User.email == "operator@example.invalid"))
    assert user is not None
    assert user.account_status == "pending"

    db_session.add(User(email="operator@example.invalid"))
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()

    legacy_workspace = _legacy_workspace(db_session)
    db_session.add(
        Workflow(
            name="unique-workflow",
            workflow_definition={},
            version=1,
            workspace=legacy_workspace,
        )
    )
    db_session.flush()
    db_session.add(
        Workflow(
            name="unique-workflow",
            workflow_definition={},
            version=1,
            workspace=legacy_workspace,
        )
    )
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()


def test_workspace_membership_and_user_models(db_session: Session) -> None:
    owner = User(
        email="  Owner@Example.Invalid ",
        password_hash="not-a-plaintext-password",
        account_status="active",
    )
    db_session.add(owner)
    db_session.flush()

    assert owner.email == "owner@example.invalid"
    workspace = Workspace(name="Private Workspace", slug="private-workspace", owner=owner)
    db_session.add(workspace)
    db_session.flush()

    membership = WorkspaceMembership(
        workspace=workspace,
        user=owner,
        role="owner",
    )
    db_session.add(membership)
    db_session.flush()

    assert membership.workspace_id == workspace.id
    assert membership.user_id == owner.id


def test_workspace_membership_constraints(db_session: Session) -> None:
    owner = User(email="membership-owner@example.invalid", account_status="active")
    member = User(email="membership-member@example.invalid", account_status="active")
    workspace = Workspace(name="Membership Test", slug="membership-test", owner=owner)
    db_session.add_all([owner, member, workspace])
    db_session.flush()

    db_session.add(WorkspaceMembership(workspace=workspace, user=member, role="owner"))
    db_session.flush()
    db_session.add(WorkspaceMembership(workspace=workspace, user=member, role="member"))
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()

    invalid_owner = User(email="invalid-role-owner@example.invalid", account_status="active")
    invalid_member = User(email="invalid-role-member@example.invalid", account_status="active")
    workspace = Workspace(
        name="Invalid Role",
        slug="invalid-role",
        owner=invalid_owner,
    )
    db_session.add_all([invalid_owner, invalid_member, workspace])
    db_session.flush()
    db_session.add(
        WorkspaceMembership(
            workspace=workspace,
            user=invalid_member,
            role="superuser",
        )
    )
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()


def test_workflow_names_are_unique_only_within_a_workspace(db_session: Session) -> None:
    owner = User(email="workspace-owner@example.invalid", account_status="active")
    db_session.add(owner)
    db_session.flush()
    workspace_a = Workspace(name="Workspace A", slug="workspace-a", owner=owner)
    workspace_b = Workspace(name="Workspace B", slug="workspace-b", owner=owner)
    db_session.add_all([workspace_a, workspace_b])
    db_session.flush()

    db_session.add(
        Workflow(
            name="shared-name",
            workflow_definition={},
            version=1,
            workspace=workspace_a,
            created_by=owner,
            updated_by=owner,
        )
    )
    db_session.flush()
    db_session.add(
        Workflow(
            name="shared-name",
            workflow_definition={},
            version=1,
            workspace=workspace_b,
            created_by=owner,
            updated_by=owner,
        )
    )
    db_session.flush()

    db_session.add(
        Workflow(
            name="shared-name",
            workflow_definition={},
            version=1,
            workspace=workspace_a,
            created_by=owner,
            updated_by=owner,
        )
    )
    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()


def test_execution_inherits_and_preserves_workspace_ownership(db_session: Session) -> None:
    owner = User(email="execution-owner@example.invalid", account_status="active")
    db_session.add(owner)
    db_session.flush()
    workspace = Workspace(name="Execution Workspace", slug="execution-workspace", owner=owner)
    db_session.add(workspace)
    db_session.flush()
    workflow = Workflow(
        name="owned-workflow",
        workflow_definition={},
        version=1,
        workspace=workspace,
        created_by=owner,
        updated_by=owner,
    )
    db_session.add(workflow)
    db_session.flush()
    execution = WorkflowExecution(
        workflow=workflow,
        workspace=workspace,
        created_by=owner,
        original_task="Owned task",
        status="pending",
    )
    db_session.add(execution)
    db_session.flush()

    assert execution.workspace_id == workflow.workspace_id
    assert execution.created_by_user_id == owner.id


def test_invalid_execution_reference_is_rejected_by_foreign_key(
    db_session: Session,
) -> None:
    db_session.add(
        ExecutionStep(
            execution_id=uuid4(),
            task_id="orphaned-step",
            agent_type="analyst",
        )
    )

    with pytest.raises(IntegrityError):
        db_session.flush()
    db_session.rollback()


def test_transaction_rollback_removes_uncommitted_record(
    db_session: Session,
    migrated_database: Engine,
) -> None:
    user = User(email="rollback@example.invalid")
    db_session.add(user)
    db_session.flush()
    user_id = user.id
    db_session.rollback()

    with Session(migrated_database) as verification_session:
        assert verification_session.get(User, user_id) is None


def test_execution_events_cannot_be_updated_or_deleted(db_session: Session) -> None:
    legacy_workspace = _legacy_workspace(db_session)
    event = ExecutionEvent(
        execution=WorkflowExecution(
            original_task="Audit this",
            status="submitted",
            workspace=legacy_workspace,
        ),
        event_type="execution_submitted",
        to_status="submitted",
    )
    db_session.add(event)
    db_session.flush()
    event_id = event.id
    db_session.commit()

    with pytest.raises(DBAPIError):
        db_session.execute(
            update(ExecutionEvent).where(ExecutionEvent.id == event_id).values(reason="modified")
        )
    db_session.rollback()

    with pytest.raises(DBAPIError):
        db_session.execute(delete(ExecutionEvent).where(ExecutionEvent.id == event_id))
    db_session.rollback()


def test_fastapi_session_dependency_closes_request_session(
    migrated_database: Engine,
) -> None:
    settings = Settings(
        _env_file=None,
        app_env="test",
        test_database_url=os.environ.get(
            "TEST_DATABASE_URL",
            Settings(_env_file=None).test_database_url,
        ),
    )
    application = create_app(settings)
    observed_sessions: list[Session] = []

    @application.get("/database-check")
    def database_check(session: Session = Depends(get_db_session)) -> dict[str, int]:
        observed_sessions.append(session)
        return {"result": session.scalar(text("SELECT 1"))}

    with TestClient(application) as client:
        response = client.get("/database-check")
        engine = application.state.engine
        assert engine.pool.checkedout() == 0

    assert response.status_code == 200
    assert response.json() == {"result": 1}
    assert len(observed_sessions) == 1
    assert observed_sessions[0].get_transaction() is None
    assert engine.pool.checkedout() == 0


def test_workflow_api_persists_versioned_definitions(migrated_database: Engine) -> None:
    settings = Settings(app_env="test")
    application = create_app(settings)
    with Session(migrated_database) as legacy_session:
        legacy = _legacy_workspace(legacy_session)
    application.dependency_overrides[api_dependencies.require_workflow_access] = lambda: (
        api_dependencies.WorkflowAccess(
            workspace_id=legacy.id,
            user_id=legacy.owner_id,
            role="owner",
            operator=True,
        )
    )
    workflow_name = f"api-persistence-{uuid4().hex}"
    payload = {
        "name": workflow_name,
        "description": "Persisted by the workflow API.",
        "tasks": [{"task_id": "analyze", "agent_type": "analyst"}],
    }

    with TestClient(application) as client:
        first = client.post("/api/v1/workflows", json=payload)
        second = client.post("/api/v1/workflows", json=payload)
        listed = client.get("/api/v1/workflows", params={"limit": 100})

    assert first.status_code == 201
    assert second.status_code == 201
    assert first.json()["version"] == 1
    assert second.json()["version"] == 2
    assert any(item["name"] == workflow_name for item in listed.json()["items"])
    with Session(migrated_database) as session:
        records = session.scalars(select(Workflow).where(Workflow.name == workflow_name)).all()
        assert sorted(record.version for record in records) == [1, 2]


def test_public_session_survives_real_application_recreation(
    migrated_database: Engine,
) -> None:
    password = "StrongPassword123"
    with Session(migrated_database) as session:
        user = User(
            email=f"restart-{uuid4().hex}@example.com",
            password_hash=hash_password(password),
            account_status="active",
        )
        session.add(user)
        session.commit()
        email = user.email

    settings = Settings(
        _env_file=None,
        app_env="test",
        cors_origins=["http://localhost:5173"],
        api_access_token=SecretStr("operator-secret"),
        session_signing_secret=SecretStr("s" * 40),
    )

    def db_session_override() -> Iterator[Session]:
        with Session(migrated_database) as session:
            yield session

    app_before_restart = create_app(settings)
    app_before_restart.dependency_overrides[get_db_session] = db_session_override
    with TestClient(app_before_restart) as client:
        login = client.post(
            "/api/v1/auth/login",
            json={"email": email, "password": password},
            headers={"Origin": "http://localhost:5173"},
        )
        assert login.status_code == 200
        cookie = client.cookies.get(USER_SESSION_COOKIE)
        assert cookie

    app_after_restart = create_app(settings)
    app_after_restart.dependency_overrides[get_db_session] = db_session_override
    with TestClient(app_after_restart) as client:
        client.cookies.set(USER_SESSION_COOKIE, cookie)
        status = client.get("/api/v1/auth/user-session")
        assert status.status_code == 200
        assert status.json()["email"] == email

        logout = client.delete(
            "/api/v1/auth/logout",
            headers={"Origin": "http://localhost:5173"},
        )
        assert logout.status_code == 204
        client.cookies.set(USER_SESSION_COOKIE, cookie)
        assert client.get("/api/v1/auth/user-session").status_code == 401


def test_persistent_user_session_database_lifecycle(migrated_database: Engine) -> None:
    with Session(migrated_database) as session:
        user = User(
            email=f"session-{uuid4().hex}@example.com",
            password_hash="not-used",
            account_status="active",
        )
        session.add(user)
        session.flush()
        opaque_id = secrets.token_urlsafe(32)
        record = UserSession(
            user_id=user.id,
            session_hash=hashlib.sha256(opaque_id.encode("ascii")).hexdigest(),
            expires_at=datetime.now(UTC) + timedelta(minutes=30),
        )
        session.add(record)
        session.commit()
        record_id = record.id

    with Session(migrated_database) as session:
        stored = session.get(UserSession, record_id)
        assert stored is not None
        assert stored.user_id is not None
        assert stored.revoked_at is None
        stored.revoked_at = datetime.now(UTC)
        session.commit()

    with Session(migrated_database) as session:
        stored = session.get(UserSession, record_id)
        assert stored is not None
        assert stored.revoked_at is not None


def test_migration_metadata_matches_current_schema_and_supports_rollback(
    migrated_database: Engine,
) -> None:
    config = _alembic_config()
    assert ScriptDirectory.from_config(config).get_current_head() is not None

    with migrated_database.connect() as connection:
        command.check(_alembic_config(connection))
        current_revision = MigrationContext.configure(connection).get_current_revision()
    assert current_revision == ScriptDirectory.from_config(config).get_current_head()

    with migrated_database.connect() as connection:
        command.downgrade(_alembic_config(connection), "base")
        assert MigrationContext.configure(connection).get_current_revision() is None
        command.upgrade(_alembic_config(connection), "head")
        connection.commit()


def test_upgrade_backfills_existing_workflow_and_execution_to_legacy_workspace(
    migrated_database: Engine,
) -> None:
    with migrated_database.begin() as connection:
        command.downgrade(_alembic_config(connection), "7f2c9b1e4a6d")

    workflow_id = uuid4()
    execution_id = uuid4()
    with migrated_database.begin() as connection:
        connection.execute(
            text(
                """
                INSERT INTO workflows (
                    id, name, workflow_definition, version,
                    created_at, updated_at
                )
                VALUES (
                    :workflow_id,
                    'existing-legacy-workflow',
                    '{}'::jsonb,
                    1,
                    now(),
                    now()
                )
                """
            ),
            {"workflow_id": workflow_id},
        )
        connection.execute(
            text(
                """
                INSERT INTO workflow_executions (
                    id, workflow_id, original_task, status, created_at
                )
                VALUES (
                    :execution_id,
                    :workflow_id,
                    'Existing legacy execution',
                    'pending',
                    now()
                )
                """
            ),
            {"execution_id": execution_id, "workflow_id": workflow_id},
        )

    with migrated_database.begin() as connection:
        command.upgrade(_alembic_config(connection), "head")

    with Session(migrated_database) as session:
        legacy = _legacy_workspace(session)
        workflow = session.get(Workflow, workflow_id)
        execution = session.get(WorkflowExecution, execution_id)
        assert workflow is not None
        assert execution is not None
        assert workflow.workspace_id == legacy.id
        assert workflow.created_by_user_id == legacy.owner_id
        assert workflow.updated_by_user_id == legacy.owner_id
        assert execution.workspace_id == legacy.id
        assert execution.workflow_id == workflow.id
        assert execution.created_by_user_id == legacy.owner_id


def _create_persisted_execution(
    session: Session,
    *,
    definition: WorkflowDefinition,
    engine: WorkflowEngine | None = None,
) -> tuple[Workflow, WorkflowEngine, ExecutionRepository, WorkflowExecutionSnapshot]:
    legacy_workspace = _legacy_workspace(session)
    workflow = Workflow(
        name=f"execution-test-{uuid4().hex}",
        description="A persisted workflow.",
        workflow_definition=definition.model_dump(mode="json"),
        version=1,
        workspace=legacy_workspace,
        created_by=legacy_workspace.owner,
        updated_by=legacy_workspace.owner,
    )
    session.add(workflow)
    session.commit()
    workflow_engine = engine or WorkflowEngine()
    repository = ExecutionRepository(session)
    snapshot = workflow_engine.create_execution(
        definition,
        on_update=lambda value: repository.create_execution(
            value,
            workflow_id=workflow.id,
            workflow_version=workflow.version,
            definition=definition,
        ),
    )
    return workflow, workflow_engine, repository, snapshot


def _one_task_definition(*, dependent: bool = False) -> WorkflowDefinition:
    tasks = [{"task_id": "first", "agent_type": "analyst"}]
    if dependent:
        tasks.append(
            {
                "task_id": "blocked",
                "agent_type": "analyst",
                "dependency_ids": ["first"],
            }
        )
    return WorkflowDefinition(name="execution persistence", tasks=tasks)


def test_execution_create_persists_reference_tasks_and_ordered_created_event(
    db_session: Session,
) -> None:
    workflow, _, _, snapshot = _create_persisted_execution(
        db_session,
        definition=_one_task_definition(),
    )
    record = db_session.get(WorkflowExecution, snapshot.execution_id)
    steps = db_session.scalars(
        select(ExecutionStep).where(ExecutionStep.execution_id == snapshot.execution_id)
    ).all()
    events = db_session.scalars(
        select(ExecutionEvent)
        .where(ExecutionEvent.execution_id == snapshot.execution_id)
        .order_by(ExecutionEvent.sequence_number)
    ).all()

    assert record is not None
    assert record.workflow_id == workflow.id
    assert record.plan_version == workflow.version
    assert record.status == WorkflowStatus.PENDING.value
    assert record.created_at.tzinfo is not None
    assert record.started_at is None and record.completed_at is None
    assert len(steps) == 1
    assert steps[0].task_id == "first"
    assert steps[0].status == TaskStatus.PENDING.value
    assert steps[0].output_data["status"] == TaskStatus.PENDING.value
    assert [(event.sequence_number, event.event_type) for event in events] == [
        (1, WorkflowEventType.WORKFLOW_CREATED.value)
    ]


def test_completed_execution_reconstructs_results_timestamps_and_event_order(
    migrated_database: Engine,
) -> None:
    definition = _one_task_definition()
    with Session(migrated_database) as session:
        _, engine, repository, pending = _create_persisted_execution(
            session,
            definition=definition,
        )
        completed = engine.run(
            pending.execution_id,
            on_update=repository.synchronize_execution,
        )
        repository.synchronize_execution(completed.snapshot())

    with Session(migrated_database) as session:
        reconstructed = ExecutionRepository(session).get_execution(pending.execution_id)

    assert reconstructed.status == WorkflowStatus.COMPLETED
    assert reconstructed.started_at is not None and reconstructed.completed_at is not None
    assert reconstructed.task_results["first"].status == TaskStatus.COMPLETED
    assert reconstructed.task_results["first"].agent_result is not None
    assert reconstructed.task_results["first"].started_at is not None
    assert reconstructed.task_results["first"].completed_at is not None
    assert reconstructed.execution_order == ["first"]
    assert [event.event_type for event in reconstructed.events] == [
        WorkflowEventType.WORKFLOW_CREATED,
        WorkflowEventType.WORKFLOW_STARTED,
        WorkflowEventType.TASK_STARTED,
        WorkflowEventType.TASK_COMPLETED,
        WorkflowEventType.WORKFLOW_COMPLETED,
    ]
    assert [event.timestamp for event in reconstructed.events] == sorted(
        event.timestamp for event in reconstructed.events
    )

    with Session(migrated_database) as session:
        persisted_event_count = session.scalar(
            select(func.count())
            .select_from(ExecutionEvent)
            .where(ExecutionEvent.execution_id == pending.execution_id)
        )
    assert persisted_event_count == len(reconstructed.events)


def test_execution_list_filters_search_and_pagination_use_postgresql(
    migrated_database: Engine,
) -> None:
    with Session(migrated_database) as session:
        first_workflow, first_engine, first_repository, first_pending = _create_persisted_execution(
            session, definition=_one_task_definition()
        )
        first_workflow.name = "Dashboard Search Alpha"
        session.commit()
        first_engine.run(
            first_pending.execution_id,
            on_update=first_repository.synchronize_execution,
        )

        second_workflow, _, _, second_pending = _create_persisted_execution(
            session,
            definition=_one_task_definition(),
        )
        second_workflow.name = "Dashboard Search Beta"
        session.commit()

    with Session(migrated_database) as session:
        repository = ExecutionRepository(session)
        completed, completed_total = repository.list_executions(
            limit=10,
            offset=0,
            status=WorkflowStatus.COMPLETED,
            search="Dashboard Search",
        )
        by_workflow, workflow_total = repository.list_executions(
            limit=10,
            offset=0,
            search="dashboard search beta",
        )
        by_id, id_total = repository.list_executions(
            limit=10,
            offset=0,
            search=str(first_pending.execution_id)[:12],
        )
        all_records, all_total = repository.list_executions(
            limit=10,
            offset=0,
            search="Dashboard Search",
        )
        page, page_total = repository.list_executions(
            limit=1,
            offset=1,
            search="Dashboard Search",
        )

    assert completed_total == 1
    assert [execution.execution_id for execution in completed] == [first_pending.execution_id]
    assert workflow_total == 1
    assert [execution.execution_id for execution in by_workflow] == [second_pending.execution_id]
    assert id_total == 1
    assert [execution.execution_id for execution in by_id] == [first_pending.execution_id]
    assert all_total == 2
    assert page_total == 2
    assert len(page) == 1
    assert page[0].execution_id == all_records[1].execution_id


def test_execution_search_treats_like_wildcards_as_literals(migrated_database: Engine) -> None:
    prefix = f"literal-search-{uuid4().hex}-"
    workflow_names = [
        f"{prefix}percent%token",
        f"{prefix}percentXtoken",
        f"{prefix}under_score",
        f"{prefix}underXscore",
        f"{prefix}slash\\token",
        f"{prefix}slash/token",
    ]

    with Session(migrated_database) as session:
        expected_ids = {}
        for name in workflow_names:
            workflow, _, _, snapshot = _create_persisted_execution(
                session,
                definition=_one_task_definition(),
            )
            workflow.name = name
            expected_ids[name] = snapshot.execution_id
        session.commit()

    with Session(migrated_database) as session:
        repository = ExecutionRepository(session)
        searches = {
            f"{prefix}percent%token": expected_ids[workflow_names[0]],
            f"{prefix}under_score": expected_ids[workflow_names[2]],
            f"{prefix}slash\\token": expected_ids[workflow_names[4]],
        }
        for query, expected_id in searches.items():
            matches, total = repository.list_executions(
                limit=10,
                offset=0,
                search=query,
            )
            assert total == 1
            assert [execution.execution_id for execution in matches] == [expected_id]


def test_failed_and_blocked_task_states_reconstruct_from_database(
    migrated_database: Engine,
) -> None:
    definition = _one_task_definition(dependent=True)
    limited_engine = WorkflowEngine(
        settings=Settings(_env_file=None, workflow_max_task_input_bytes=2)
    )
    with Session(migrated_database) as session:
        _, engine, repository, pending = _create_persisted_execution(
            session,
            definition=definition,
            engine=limited_engine,
        )
        engine.run(pending.execution_id, on_update=repository.synchronize_execution)

    with Session(migrated_database) as session:
        reconstructed = ExecutionRepository(session).get_execution(pending.execution_id)

    assert reconstructed.status == WorkflowStatus.FAILED
    assert reconstructed.task_results["first"].status == TaskStatus.FAILED
    assert reconstructed.task_results["first"].error is not None
    assert reconstructed.task_results["blocked"].status == TaskStatus.BLOCKED
    assert reconstructed.task_results["blocked"].error is not None
    assert WorkflowEventType.TASK_FAILED in [event.event_type for event in reconstructed.events]
    assert WorkflowEventType.TASK_BLOCKED in [event.event_type for event in reconstructed.events]
    with Session(migrated_database) as session:
        failure_event = session.scalar(
            select(ExecutionEvent).where(
                ExecutionEvent.execution_id == pending.execution_id,
                ExecutionEvent.event_type == WorkflowEventType.TASK_FAILED.value,
            )
        )
    assert failure_event is not None
    assert "error" not in failure_event.details


def test_pending_cancellation_persists_skips_and_terminal_state(
    migrated_database: Engine,
) -> None:
    with Session(migrated_database) as session:
        _, engine, repository, pending = _create_persisted_execution(
            session,
            definition=_one_task_definition(dependent=True),
        )
        engine.cancel(pending.execution_id, on_update=repository.synchronize_execution)

    with Session(migrated_database) as session:
        reconstructed = ExecutionRepository(session).get_execution(pending.execution_id)

    assert reconstructed.status == WorkflowStatus.CANCELLED
    assert reconstructed.completed_at is not None
    assert all(
        result.status == TaskStatus.SKIPPED for result in reconstructed.task_results.values()
    )
    assert reconstructed.events[-1].event_type == WorkflowEventType.WORKFLOW_CANCELLED


def test_initial_execution_transaction_rolls_back_all_rows_on_commit_failure(
    migrated_database: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    definition = _one_task_definition()
    with Session(migrated_database) as session:
        legacy_workspace = _legacy_workspace(session)
        workflow = Workflow(
            name=f"rollback-{uuid4().hex}",
            workflow_definition=definition.model_dump(mode="json"),
            version=1,
            workspace=legacy_workspace,
        )
        session.add(workflow)
        session.commit()
        execution_id = uuid4()
        snapshot = WorkflowEngine().create_execution(definition, execution_id=execution_id)
        repository = ExecutionRepository(session)

        def fail_commit() -> None:
            raise RuntimeError("controlled commit failure")

        monkeypatch.setattr(session, "commit", fail_commit)
        with pytest.raises(ExecutionPersistenceError):
            repository.create_execution(
                snapshot,
                workflow_id=workflow.id,
                workflow_version=workflow.version,
                definition=definition,
            )

    with Session(migrated_database) as session:
        assert session.get(WorkflowExecution, execution_id) is None
        assert (
            session.scalar(
                select(func.count())
                .select_from(ExecutionStep)
                .where(ExecutionStep.execution_id == execution_id)
            )
            == 0
        )
        assert (
            session.scalar(
                select(func.count())
                .select_from(ExecutionEvent)
                .where(ExecutionEvent.execution_id == execution_id)
            )
            == 0
        )


def test_event_failure_does_not_report_durable_success_or_leave_partial_state(
    migrated_database: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with Session(migrated_database) as session:
        _, engine, repository, pending = _create_persisted_execution(
            session,
            definition=_one_task_definition(),
        )
        insert_events = repository._insert_events

        def fail_on_task_completion(
            events,
            *,
            start_sequence: int = 1,
            actor: str = "system",
        ) -> None:
            if any(event.event_type == WorkflowEventType.TASK_COMPLETED for event in events):
                raise RuntimeError("controlled event insert failure")
            insert_events(events, start_sequence=start_sequence, actor=actor)

        monkeypatch.setattr(repository, "_insert_events", fail_on_task_completion)
        with pytest.raises(ExecutionPersistenceError):
            engine.run(pending.execution_id, on_update=repository.synchronize_execution)

    with Session(migrated_database) as session:
        durable = ExecutionRepository(session).get_execution(pending.execution_id)

    assert durable.status == WorkflowStatus.RUNNING
    assert durable.task_results["first"].status == TaskStatus.RUNNING
    assert WorkflowEventType.TASK_COMPLETED not in [event.event_type for event in durable.events]


def test_terminal_persistence_failure_does_not_report_durable_completion(
    migrated_database: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with Session(migrated_database) as session:
        _, engine, repository, pending = _create_persisted_execution(
            session,
            definition=_one_task_definition(),
        )
        insert_events = repository._insert_events

        def fail_on_workflow_completion(
            events,
            *,
            start_sequence: int = 1,
            actor: str = "system",
        ) -> None:
            if any(event.event_type == WorkflowEventType.WORKFLOW_COMPLETED for event in events):
                raise RuntimeError("controlled terminal event insert failure")
            insert_events(events, start_sequence=start_sequence, actor=actor)

        monkeypatch.setattr(repository, "_insert_events", fail_on_workflow_completion)
        with pytest.raises(ExecutionPersistenceError):
            engine.run(pending.execution_id, on_update=repository.synchronize_execution)

    with Session(migrated_database) as session:
        durable = ExecutionRepository(session).get_execution(pending.execution_id)

    assert durable.status == WorkflowStatus.RUNNING
    assert durable.task_results["first"].status == TaskStatus.COMPLETED
    assert durable.completed_at is None
    assert WorkflowEventType.WORKFLOW_COMPLETED not in [
        event.event_type for event in durable.events
    ]


def test_duplicate_execution_creation_is_rejected_without_duplicate_events(
    migrated_database: Engine,
) -> None:
    definition = _one_task_definition()
    with Session(migrated_database) as session:
        workflow, _, repository, snapshot = _create_persisted_execution(
            session,
            definition=definition,
        )
        with pytest.raises(ExecutionAlreadyExistsError):
            repository.create_execution(
                snapshot,
                workflow_id=workflow.id,
                workflow_version=workflow.version,
                definition=definition,
            )

    with Session(migrated_database) as session:
        reconstructed = ExecutionRepository(session).get_execution(snapshot.execution_id)

    assert len(reconstructed.events) == 1


def test_missing_persisted_execution_raises_not_found(
    migrated_database: Engine,
) -> None:
    with Session(migrated_database) as session:
        with pytest.raises(ExecutionNotFoundError):
            ExecutionRepository(session).get_execution(uuid4())


def test_persisted_execution_api_survives_engine_history_replacement(
    migrated_database: Engine,
) -> None:
    settings = Settings(_env_file=None, app_env="test")
    application = create_app(settings)
    with Session(migrated_database) as legacy_session:
        legacy = _legacy_workspace(legacy_session)
    application.dependency_overrides[api_dependencies.require_workflow_access] = lambda: (
        api_dependencies.WorkflowAccess(
            workspace_id=legacy.id,
            user_id=legacy.owner_id,
            role="owner",
            operator=True,
        )
    )
    payload = {
        "name": f"api-execution-{uuid4().hex}",
        "description": "Persisted API execution.",
        "tasks": [
            {
                "task_id": "gather",
                "agent_type": "analyst",
                "input_data": {"private_marker": "do-not-return"},
            },
            {
                "task_id": "analyze",
                "agent_type": "analyst",
                "dependency_ids": ["gather"],
            },
        ],
    }

    with TestClient(application) as client:
        workflow_response = client.post("/api/v1/workflows", json=payload)
        assert workflow_response.status_code == 201
        workflow_id = workflow_response.json()["id"]
        create_response = client.post(f"/api/v1/workflows/{workflow_id}/executions")
        assert create_response.status_code == 201
        execution_id = create_response.json()["execution_id"]
        start_response = client.post(f"/api/v1/executions/{execution_id}/start")
        assert start_response.status_code == 200
        assert start_response.json()["status"] == "completed"

        application.state.workflow_engine = WorkflowEngine(settings=settings)
        retrieved = client.get(f"/api/v1/executions/{execution_id}")
        listing = client.get("/api/v1/executions", params={"limit": 1})
        cancelled_create = client.post(f"/api/v1/workflows/{workflow_id}/executions")
        cancellation = client.post(
            f"/api/v1/executions/{cancelled_create.json()['execution_id']}/cancel"
        )

    assert retrieved.status_code == 200
    assert retrieved.json()["execution_id"] == execution_id
    assert retrieved.json()["events"][-1]["event_type"] == "workflow_completed"
    assert retrieved.json()["workflow_plan"] == [
        {
            "task_id": "gather",
            "agent_type": "analyst",
            "dependency_ids": [],
            "status": "completed",
        },
        {
            "task_id": "analyze",
            "agent_type": "analyst",
            "dependency_ids": ["gather"],
            "status": "completed",
        },
    ]
    assert "do-not-return" not in str(retrieved.json()["workflow_plan"])
    assert listing.status_code == 200
    assert listing.json()["total"] >= 2
    assert cancellation.status_code == 200
    assert cancellation.json()["status"] == "cancelled"


def _approval_tool_registry() -> ToolRegistry:
    """Create a tool registry with a single tool that requires approval."""

    def guarded_handler(payload: object) -> dict[str, object]:
        return {"result": "ok"}

    tool = ToolDefinition(
        tool_id="guarded_tool",
        name="guarded_tool",
        description="Requires approval before use.",
        required_capabilities={AgentCapability.ANALYZE_SUPPLIED_DATA},
        requires_approval=True,
        approval_description="Approval required before this tool is invoked.",
        handler=guarded_handler,
    )
    return ToolRegistry([tool])


def _create_minimal_execution(session: Session) -> UUID:
    """Create a minimal workflow execution and return its ID."""
    legacy_workspace = _legacy_workspace(session)
    workflow = Workflow(
        name=f"wf-{uuid4().hex}",
        description="Minimal workflow for approval tests.",
        workflow_definition={"schema_version": 1, "steps": []},
        version=1,
        workspace=legacy_workspace,
    )
    session.add(workflow)
    session.flush()
    execution = WorkflowExecution(
        workflow_id=workflow.id,
        workspace_id=legacy_workspace.id,
        original_task="Test task",
        status="pending",
    )
    session.add(execution)
    session.flush()
    session.commit()
    return execution.id


def test_approval_request_is_persisted_as_pending(migrated_database: Engine) -> None:
    """A newly created approval request is durably stored with pending status."""
    with Session(migrated_database) as session:
        repository = ExecutionRepository(session)
        execution_id = _create_minimal_execution(session)
        approval = repository.create_approval_request(
            execution_id=execution_id,
            execution_step_id=None,
            tool_id="guarded_tool",
            action_description="Approve executing tool guarded_tool for task task-1.",
            action_digest="a" * 64,
            safe_arguments={"message": "test"},
        )
        session.commit()

    assert approval.id is not None
    assert approval.execution_id == execution_id
    assert approval.tool_id == "guarded_tool"
    assert approval.status == "pending"
    assert approval.reviewed_at is None
    assert approval.requested_at is not None

    with Session(migrated_database) as session:
        repository = ExecutionRepository(session)
        pending = repository.get_pending_approval_requests(execution_id=execution_id)
        assert len(pending) == 1
        assert pending[0].status == "pending"
        assert pending[0].action_digest == "a" * 64


def test_approval_decision_is_persisted_as_approved(migrated_database: Engine) -> None:
    """Approving a pending request persists the approved status and review time."""
    with Session(migrated_database) as session:
        repository = ExecutionRepository(session)
        execution_id = _create_minimal_execution(session)
        approval = repository.create_approval_request(
            execution_id=execution_id,
            execution_step_id=None,
            action_description="Test approval",
            action_digest="a" * 64,
            safe_arguments={"key": "value"},
        )
        session.commit()
        approval_id = approval.id

    with Session(migrated_database) as session:
        repository = ExecutionRepository(session)
        updated = repository.approve_approval_request(approval_id)
        assert updated.status == "approved"
        assert updated.reviewed_at is not None

    with Session(migrated_database) as session:
        repository = ExecutionRepository(session)
        pending = repository.get_pending_approval_requests(execution_id=execution_id)
        assert len(pending) == 0

        record = repository.get_approval_request_by_id(approval_id)
        assert record is not None
        assert record.status == "approved"


def test_rejection_decision_is_persisted_as_rejected(migrated_database: Engine) -> None:
    """Rejecting a pending request persists the rejected status and review time."""
    with Session(migrated_database) as session:
        repository = ExecutionRepository(session)
        execution_id = _create_minimal_execution(session)
        approval = repository.create_approval_request(
            execution_id=execution_id,
            execution_step_id=None,
            action_description="Test approval",
            action_digest="a" * 64,
            safe_arguments={"key": "value"},
        )
        session.commit()
        approval_id = approval.id

    with Session(migrated_database) as session:
        repository = ExecutionRepository(session)
        updated = repository.reject_approval_request(approval_id)
        assert updated.status == "rejected"
        assert updated.reviewed_at is not None

    with Session(migrated_database) as session:
        repository = ExecutionRepository(session)
        pending = repository.get_pending_approval_requests(execution_id=execution_id)
        assert len(pending) == 0

        record = repository.get_approval_request_by_id(approval_id)
        assert record is not None
        assert record.status == "rejected"


def test_approve_already_reviewed_approval_raises_error(migrated_database: Engine) -> None:
    """Approving an already-approved or rejected request raises an error."""
    with Session(migrated_database) as session:
        repository = ExecutionRepository(session)
        execution_id = _create_minimal_execution(session)
        approval = repository.create_approval_request(
            execution_id=execution_id,
            execution_step_id=None,
            action_description="Test approval",
            action_digest="a" * 64,
            safe_arguments={},
        )
        repository.approve_approval_request(approval.id)
        session.commit()

    with Session(migrated_database) as session:
        repository = ExecutionRepository(session)
        with pytest.raises(ExecutionPersistenceError, match="not pending"):
            repository.approve_approval_request(approval.id)

    with Session(migrated_database) as session:
        repository = ExecutionRepository(session)
        with pytest.raises(ExecutionPersistenceError, match="not pending"):
            repository.reject_approval_request(approval.id)


def test_reject_already_reviewed_approval_raises_error(migrated_database: Engine) -> None:
    """Rejecting an already-approved or rejected request raises an error."""
    with Session(migrated_database) as session:
        repository = ExecutionRepository(session)
        execution_id = _create_minimal_execution(session)
        approval = repository.create_approval_request(
            execution_id=execution_id,
            execution_step_id=None,
            action_description="Test approval",
            action_digest="a" * 64,
            safe_arguments={},
        )
        repository.reject_approval_request(approval.id)

    with Session(migrated_database) as session:
        repository = ExecutionRepository(session)
        with pytest.raises(ExecutionPersistenceError, match="not pending"):
            repository.reject_approval_request(approval.id)

    with Session(migrated_database) as session:
        repository = ExecutionRepository(session)
        with pytest.raises(ExecutionPersistenceError, match="not pending"):
            repository.approve_approval_request(approval.id)


def test_approval_request_not_found_raises_error(migrated_database: Engine) -> None:
    """Operating on a non-existent approval request raises an error."""
    with Session(migrated_database) as session:
        repository = ExecutionRepository(session)
        with pytest.raises(ExecutionPersistenceError, match="was not found"):
            repository.approve_approval_request(uuid4())
        with pytest.raises(ExecutionPersistenceError, match="was not found"):
            repository.reject_approval_request(uuid4())


def test_database_transaction_failure_preserves_in_memory_state(
    migrated_database: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed database transaction does not falsely update approval state."""
    with Session(migrated_database) as session:
        repository = ExecutionRepository(session)
        execution_id = _create_minimal_execution(session)
        approval = repository.create_approval_request(
            execution_id=execution_id,
            execution_step_id=None,
            action_description="Test approval",
            action_digest="a" * 64,
            safe_arguments={},
        )
        approval_id = approval.id
        session.commit()

        def failing_commit() -> None:
            raise RuntimeError("controlled commit failure")

        monkeypatch.setattr(session, "commit", failing_commit)

        with pytest.raises(ExecutionPersistenceError):
            repository.approve_approval_request(approval_id)

    with Session(migrated_database) as session:
        repository = ExecutionRepository(session)
        pending = repository.get_pending_approval_requests(execution_id=execution_id)
        assert len(pending) == 1
        assert pending[0].status == "pending"
        assert pending[0].reviewed_at is None


def test_engine_persists_approval_request_through_repository(
    migrated_database: Engine,
) -> None:
    """The WorkflowEngine persists approval requests via the repository."""
    registry = _approval_tool_registry()
    definition = WorkflowDefinition(
        name="approval persistence test",
        tasks=[
            WorkflowTask(
                task_id="research",
                agent_type=AgentRole.ANALYST,
                tool_request=WorkflowToolRequest(
                    tool_id="guarded_tool",
                    arguments={"message": "search"},
                ),
            )
        ],
    )

    with Session(migrated_database) as session:
        legacy_workspace = _legacy_workspace(session)
        workflow = Workflow(
            name=f"approval-test-{uuid4().hex}",
            description="Approval persistence test.",
            workflow_definition=definition.model_dump(mode="json"),
            version=1,
            workspace=legacy_workspace,
        )
        session.add(workflow)
        session.commit()

        repository = ExecutionRepository(session)
        engine = WorkflowEngine(
            tool_executor=ToolExecutor(registry),
            approval_repository=repository,
        )

        snapshot = engine.create_execution(
            definition,
            on_update=lambda value: repository.create_execution(
                value,
                workflow_id=workflow.id,
                workflow_version=workflow.version,
                definition=definition,
            ),
        )

        waiting = engine.run(snapshot.execution_id, on_update=repository.synchronize_execution)
        assert waiting.status == WorkflowStatus.WAITING_APPROVAL

        pending = repository.get_pending_approval_requests(execution_id=snapshot.execution_id)
        assert len(pending) == 1
        assert pending[0].status == "pending"
        assert pending[0].action_digest is not None
        assert len(pending[0].action_digest) == 64

        resumed = engine.approve(
            snapshot.execution_id,
            approved=True,
            on_update=repository.synchronize_execution,
        )
        assert resumed.status == WorkflowStatus.COMPLETED

        record = repository.get_approval_request_by_id(pending[0].id)
        assert record is not None
        assert record.status == "approved"
        assert record.reviewed_at is not None
        assert repository.get_execution(snapshot.execution_id).status == WorkflowStatus.COMPLETED

        remaining = repository.get_pending_approval_requests(execution_id=snapshot.execution_id)
        assert len(remaining) == 0


def test_engine_does_not_authorize_when_approval_commit_fails(
    migrated_database: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed approval transaction leaves the tool grant pending and unusable."""
    invoked: list[bool] = []
    registry = ToolRegistry(
        [
            ToolDefinition(
                tool_id="guarded_tool",
                name="guarded_tool",
                description="Requires approval before use.",
                required_capabilities={AgentCapability.ANALYZE_SUPPLIED_DATA},
                requires_approval=True,
                handler=lambda _payload: invoked.append(True) or {"result": "ok"},
            )
        ]
    )
    definition = WorkflowDefinition(
        name="approval transaction failure",
        tasks=[
            WorkflowTask(
                task_id="research",
                agent_type=AgentRole.ANALYST,
                tool_request=WorkflowToolRequest(
                    tool_id="guarded_tool", arguments={"message": "search"}
                ),
            )
        ],
    )
    with Session(migrated_database) as session:
        legacy_workspace = _legacy_workspace(session)
        workflow = Workflow(
            name=f"approval-failure-{uuid4().hex}",
            description="Approval transaction failure test.",
            workflow_definition=definition.model_dump(mode="json"),
            version=1,
            workspace=legacy_workspace,
        )
        session.add(workflow)
        session.commit()
        repository = ExecutionRepository(session)
        engine = WorkflowEngine(
            tool_executor=ToolExecutor(registry), approval_repository=repository
        )
        pending = engine.create_execution(
            definition,
            on_update=lambda value: repository.create_execution(
                value,
                workflow_id=workflow.id,
                workflow_version=workflow.version,
                definition=definition,
            ),
        )
        waiting = engine.run(pending.execution_id, on_update=repository.synchronize_execution)
        grant = engine._pending_approvals[(pending.execution_id, "research")]
        assert waiting.status == WorkflowStatus.WAITING_APPROVAL

        def fail_approval(_approval_id: UUID, *, commit: bool = True) -> None:
            raise ExecutionPersistenceError("controlled transaction failure")

        monkeypatch.setattr(repository, "approve_approval_request", fail_approval)
        with pytest.raises(ExecutionPersistenceError):
            engine.approve(pending.execution_id, approved=True)

        assert grant.status == "pending"
        assert grant.approval_id in engine._approval_registry
        assert invoked == []
        assert engine.get_execution(pending.execution_id).status == WorkflowStatus.WAITING_APPROVAL


def test_approval_api_auth_binding_review_and_health(
    migrated_database: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Approval endpoints authenticate operators and bind reviews to one execution."""
    token = "approval-operator-token-" + "x" * 20
    settings = Settings(_env_file=None, app_env="test", api_access_token=SecretStr(token))
    application = create_app(settings)
    calls: list[dict[str, object]] = []

    def guarded_handler(payload: object) -> dict[str, object]:
        calls.append(payload if isinstance(payload, dict) else {"payload": payload})
        return {"ok": True}

    registry = ToolRegistry(
        [
            ToolDefinition(
                tool_id="guarded_tool",
                name="guarded_tool",
                description="Operator-gated test action.",
                required_capabilities={AgentCapability.ANALYZE_SUPPLIED_DATA},
                requires_approval=True,
                handler=guarded_handler,
            )
        ]
    )

    with TestClient(application) as client:
        engine = WorkflowEngine(tool_executor=ToolExecutor(registry), settings=settings)
        application.state.workflow_engine = engine
        public_health = client.get("/api/v1/health")

        def start_waiting_execution() -> tuple[str, str]:
            workflow = client.post(
                "/api/v1/workflows",
                json={
                    "name": f"approval-api-{uuid4().hex}",
                    "tasks": [
                        {
                            "task_id": "guarded",
                            "agent_type": "analyst",
                            "tool_request": {
                                "tool_id": "guarded_tool",
                                "arguments": {"message": "sensitive-marker"},
                            },
                        }
                    ],
                },
                headers={"Authorization": f"Bearer {token}"},
            )
            assert workflow.status_code == 201, workflow.text
            execution = client.post(
                f"/api/v1/workflows/{workflow.json()['id']}/executions",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert execution.status_code == 201, execution.text
            execution_id = execution.json()["execution_id"]
            started = client.post(
                f"/api/v1/executions/{execution_id}/start",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert started.status_code == 200, started.text
            assert started.json()["status"] == "waiting_approval"
            return execution_id, started.json()["task_results"]["guarded"]["tool_result"][
                "metadata"
            ]["approval_grant_id"]

        first_execution, first_approval = start_waiting_execution()
        approval_url = f"/api/v1/executions/{first_execution}/approvals"
        assert client.get(approval_url).status_code == 401
        assert (
            client.get(approval_url, headers={"Authorization": "Bearer wrong"}).status_code == 401
        )
        listing = client.get(approval_url, headers={"Authorization": f"Bearer {token}"})
        assert listing.status_code == 200
        assert listing.json()[0]["approval_id"] == str(UUID(first_approval))
        assert "safe_arguments" not in listing.text
        assert "sensitive-marker" not in listing.text
        wrong_execution = uuid4()
        cross_review = client.post(
            f"/api/v1/executions/{wrong_execution}/approvals/{first_approval}/approve",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert cross_review.status_code == 404

        approved = client.post(
            f"/api/v1/executions/{first_execution}/approvals/{first_approval}/approve",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert approved.status_code == 200, approved.text
        assert approved.json()["status"] == "completed"
        assert len(calls) == 1
        repeated = client.post(
            f"/api/v1/executions/{first_execution}/approvals/{first_approval}/approve",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert repeated.status_code == 409

        second_execution, second_approval = start_waiting_execution()
        rejected = client.post(
            f"/api/v1/executions/{second_execution}/approvals/{second_approval}/reject",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert rejected.status_code == 200, rejected.text
        assert rejected.json()["status"] == "failed"
        assert len(calls) == 1
        repeated_rejection = client.post(
            f"/api/v1/executions/{second_execution}/approvals/{second_approval}/reject",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert repeated_rejection.status_code == 409

        cancelled_execution, cancelled_approval = start_waiting_execution()
        cancelled = client.post(
            f"/api/v1/executions/{cancelled_execution}/cancel",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["status"] == "cancelled"
        assert len(calls) == 1
        with Session(migrated_database) as session:
            cancelled_row = ExecutionRepository(session).get_approval_request_by_id(
                UUID(cancelled_approval)
            )
            assert cancelled_row is not None
            assert cancelled_row.status == "rejected"

        failed_execution, failed_approval = start_waiting_execution()
        with monkeypatch.context() as patch_context:

            def fail_decision(
                _repository,
                _approval_id: UUID,
                *,
                commit: bool = True,
                **_kwargs,
            ):
                raise ExecutionPersistenceError("controlled API persistence failure")

            patch_context.setattr(ExecutionRepository, "approve_approval_request", fail_decision)
            failed_review = client.post(
                f"/api/v1/executions/{failed_execution}/approvals/{failed_approval}/approve",
                headers={"Authorization": f"Bearer {token}"},
            )
        assert failed_review.status_code == 503
        assert len(calls) == 1

        failed_execution, failed_approval = start_waiting_execution()
        with monkeypatch.context() as patch_context:

            def fail_execution_update(_repository, _snapshot, **_kwargs) -> None:
                raise ExecutionPersistenceError("controlled execution transaction failure")

            patch_context.setattr(
                ExecutionRepository,
                "synchronize_execution",
                fail_execution_update,
            )
            failed_review = client.post(
                f"/api/v1/executions/{failed_execution}/approvals/{failed_approval}/approve",
                headers={"Authorization": f"Bearer {token}"},
            )
        assert failed_review.status_code == 503
        assert len(calls) == 1
        with Session(migrated_database) as session:
            repository = ExecutionRepository(session)
            durable_approval = repository.get_approval_request_by_id(UUID(failed_approval))
            durable_execution = repository.get_execution(UUID(failed_execution))
            assert durable_approval is not None
            assert durable_approval.status == "pending"
            assert durable_execution.status == WorkflowStatus.WAITING_APPROVAL

    assert public_health.status_code == 200


def test_openai_browser_session_authenticates_workflow_execution_and_approvals(
    migrated_database: Engine,
) -> None:
    """A browser session protects the full OpenAI-mode operator workflow."""
    origin = "http://localhost:5173"
    token = "browser-flow-operator-token-" + "x" * 16
    settings = Settings(
        _env_file=None,
        app_env="test",
        provider_mode="openai",
        openai_api_key=SecretStr("provider-key-for-test"),
        api_access_token=SecretStr(token),
        session_signing_secret=SecretStr("b" * 40),
        cors_origins=[origin],
    )
    application = create_app(settings)
    calls: list[object] = []

    def guarded_handler(payload: object) -> dict[str, bool]:
        calls.append(payload)
        return {"ok": True}

    registry = ToolRegistry(
        [
            ToolDefinition(
                tool_id="browser_guarded_tool",
                name="browser_guarded_tool",
                description="Requires operator approval.",
                required_capabilities={AgentCapability.ANALYZE_SUPPLIED_DATA},
                requires_approval=True,
                handler=guarded_handler,
            )
        ]
    )
    with TestClient(application) as client:
        application.state.workflow_engine = WorkflowEngine(
            tool_executor=ToolExecutor(registry), settings=settings
        )
        assert client.get("/api/v1/workflows").status_code == 401
        assert client.get("/api/v1/executions").status_code == 401

        login = client.post(
            "/api/v1/auth/session",
            json={"credential": token},
            headers={"Origin": origin},
        )
        assert login.status_code == 200, login.text
        assert client.get("/api/v1/auth/session").json() == {"authenticated": True}

        workflow = client.post(
            "/api/v1/workflows",
            json={
                "name": f"browser-session-{uuid4().hex}",
                "tasks": [
                    {
                        "task_id": "guarded",
                        "agent_type": "analyst",
                        "tool_request": {
                            "tool_id": "browser_guarded_tool",
                            "arguments": {"message": "private-action-argument"},
                        },
                    }
                ],
            },
            headers={"Origin": origin},
        )
        assert workflow.status_code == 201, workflow.text
        workflow_id = workflow.json()["id"]
        fetched_workflow = client.get(f"/api/v1/workflows/{workflow_id}")
        assert fetched_workflow.status_code == 200, fetched_workflow.text
        execution = client.post(
            f"/api/v1/workflows/{workflow_id}/executions", headers={"Origin": origin}
        )
        assert execution.status_code == 201, execution.text
        execution_id = execution.json()["execution_id"]
        fetched_execution = client.get(f"/api/v1/executions/{execution_id}")
        assert fetched_execution.status_code == 200, fetched_execution.text
        started = client.post(
            f"/api/v1/executions/{execution_id}/start", headers={"Origin": origin}
        )
        assert started.status_code == 200, started.text
        assert started.json()["status"] == "waiting_approval"

        approvals_url = f"/api/v1/executions/{execution_id}/approvals"
        approvals = client.get(approvals_url)
        assert approvals.status_code == 200, approvals.text
        approval = approvals.json()[0]
        assert approval["status"] == "pending"
        assert "private-action-argument" not in approvals.text
        assert "arguments" not in approval

        wrong_origin = client.post(
            f"{approvals_url}/{approval['approval_id']}/approve",
            headers={"Origin": "https://attacker.example"},
        )
        assert wrong_origin.status_code == 403
        approved = client.post(
            f"{approvals_url}/{approval['approval_id']}/approve",
            headers={"Origin": origin},
        )
        assert approved.status_code == 200, approved.text
        assert approved.json()["status"] == "completed"
        assert len(calls) == 1
        refreshed = client.get(approvals_url)
        assert refreshed.status_code == 200
        assert refreshed.json()[0]["status"] == "approved"

        logout = client.delete("/api/v1/auth/session", headers={"Origin": origin})
        assert logout.status_code == 204
        assert client.get("/api/v1/workflows").status_code == 401
        assert client.get("/api/v1/executions").status_code == 401
        assert client.get(approvals_url).status_code == 401


def test_platform_admin_operations_audit_and_sensitive_field_exclusion(
    migrated_database: Engine,
) -> None:
    origin = "http://localhost:5173"
    operator_credential = "platform-admin-test-token"
    settings = Settings(
        _env_file=None,
        app_env="test",
        cors_origins=[origin],
        api_access_token=SecretStr(operator_credential),
        session_signing_secret=SecretStr("a" * 48),
    )

    def session_override() -> Iterator[Session]:
        with Session(migrated_database) as session:
            yield session

    app = create_app(settings)
    app.dependency_overrides[get_db_session] = session_override
    password = "StrongPassword123"
    suffix = uuid4().hex
    users = [
        User(
            email=f"admin-target-{suffix}@example.com",
            password_hash=hash_password(password),
            account_status="active",
        ),
        User(
            email=f"admin-pending-{suffix}@example.com",
            password_hash=hash_password(password),
            account_status="pending",
        ),
        User(
            email=f"admin-suspended-{suffix}@example.com",
            password_hash=hash_password(password),
            account_status="suspended",
        ),
        User(
            email=f"admin-workspace-owner-{suffix}@example.com",
            password_hash=hash_password(password),
            account_status="active",
        ),
        User(
            email=f"admin-workspace-admin-{suffix}@example.com",
            password_hash=hash_password(password),
            account_status="active",
        ),
        User(
            email=f"admin-workspace-member-{suffix}@example.com",
            password_hash=hash_password(password),
            account_status="active",
        ),
    ]
    workspace = Workspace(
        name=f"Admin fixture {suffix}",
        slug=f"admin-fixture-{suffix}",
        owner=users[3],
        status="active",
    )
    workspace.memberships.extend(
        [
            WorkspaceMembership(user=users[3], role="owner"),
            WorkspaceMembership(user=users[4], role="admin"),
            WorkspaceMembership(user=users[5], role="member"),
        ]
    )
    with Session(migrated_database) as session:
        baseline_users = session.scalar(select(func.count()).select_from(User)) or 0
        baseline_user_statuses = dict(
            session.execute(
                select(User.account_status, func.count()).group_by(User.account_status)
            ).all()
        )
        baseline_workspaces = session.scalar(select(func.count()).select_from(Workspace)) or 0
        baseline_workflows = session.scalar(select(func.count()).select_from(Workflow)) or 0
        baseline_executions = (
            session.scalar(select(func.count()).select_from(WorkflowExecution)) or 0
        )
        session.add_all(users)
        session.add(workspace)
        session.flush()
        workflow = Workflow(
            name=f"Admin workflow {suffix}",
            workflow_definition={},
            version=1,
            workspace_id=workspace.id,
        )
        session.add(workflow)
        session.flush()
        execution = WorkflowExecution(
            workspace_id=workspace.id,
            workflow_id=workflow.id,
            original_task="platform admin integration test",
            status="submitted",
        )
        session.add(execution)
        session.commit()
        user_ids = [user.id for user in users]
        workspace_id = workspace.id
        target_id = users[0].id
        workflow_count = session.scalar(
            select(func.count()).select_from(Workflow).where(Workflow.workspace_id == workspace.id)
        )
        execution_count = session.scalar(
            select(func.count())
            .select_from(WorkflowExecution)
            .where(WorkflowExecution.workspace_id == workspace.id)
        )

    with TestClient(app) as operator:
        login = operator.post(
            "/api/v1/auth/session",
            json={"credential": operator_credential},
            headers={"Origin": origin},
        )
        assert login.status_code == 200
        overview = operator.get("/api/v1/platform-admin/overview")
        assert overview.status_code == 200, overview.text
        stats = overview.json()
        assert stats["users"]["total"] == baseline_users + len(users)
        assert stats["users"]["active"] == baseline_user_statuses.get("active", 0) + 4
        assert stats["users"]["pending"] == baseline_user_statuses.get("pending", 0) + 1
        assert stats["users"]["suspended"] == baseline_user_statuses.get("suspended", 0) + 1
        assert stats["workspaces"] == baseline_workspaces + 1
        assert stats["workflows"] == baseline_workflows + 1
        assert stats["executions"] == baseline_executions + 1

        found = operator.get(f"/api/v1/platform-admin/users?q=admin-target-{suffix}")
        assert found.status_code == 200
        assert found.json()["total"] == 1
        assert found.json()["items"][0]["id"] == str(target_id)
        assert "password_hash" not in found.text
        assert "session_hash" not in found.text
        filtered = operator.get("/api/v1/platform-admin/users?status=pending")
        assert filtered.status_code == 200
        assert all(user["account_status"] == "pending" for user in filtered.json()["items"])
        assert str(users[1].id) in {user["id"] for user in filtered.json()["items"]}
        detail = operator.get(f"/api/v1/platform-admin/users/{target_id}")
        assert detail.status_code == 200
        assert detail.json()["email"] == f"admin-target-{suffix}@example.com"
        assert "password_hash" not in detail.text
        assert "session_hash" not in detail.text
        assert operator.get(f"/api/v1/platform-admin/users/{uuid4()}").status_code == 404
        owner_detail = operator.get(f"/api/v1/platform-admin/users/{user_ids[3]}")
        assert owner_detail.status_code == 200
        assert owner_detail.json()["workspaces"][0]["role"] == "owner"
        missing_update = operator.patch(
            f"/api/v1/platform-admin/users/{uuid4()}/status",
            json={"status": "suspended"},
            headers={"Origin": origin},
        )
        assert missing_update.status_code == 404

        workspace_result = operator.get(f"/api/v1/platform-admin/workspaces?q={suffix}")
        assert workspace_result.status_code == 200
        assert workspace_result.json()["total"] == 1
        workspace_row = workspace_result.json()["items"][0]
        assert workspace_row["id"] == str(workspace_id)
        assert workspace_row["owner"]["email"] == users[3].email
        assert {row["role"] for row in workspace_row["members"]} == {"owner", "admin", "member"}
        assert workspace_row["workflow_count"] == workflow_count == 1
        assert workspace_row["execution_count"] == execution_count == 1
        assert "password_hash" not in workspace_result.text

        with TestClient(app) as target_client:
            target_login = target_client.post(
                "/api/v1/auth/login",
                json={
                    "email": users[0].email,
                    "password": password,
                },
                headers={"Origin": origin},
            )
            assert target_login.status_code == 200
            assert target_client.get("/api/v1/auth/user-session").status_code == 200
            target_session_cookie = target_client.cookies.get(USER_SESSION_COOKIE)
            assert target_session_cookie is not None

        # The shared operator identity is not a public User; suspending an account
        # cannot suspend the operator cookie, and that cookie remains authorized.
        suspended = operator.patch(
            f"/api/v1/platform-admin/users/{target_id}/status",
            json={"status": "suspended"},
            headers={"Origin": origin},
        )
        assert suspended.status_code == 200
        with TestClient(app) as suspended_target:
            suspended_target.cookies.set(USER_SESSION_COOKIE, target_session_cookie)
            assert suspended_target.get("/api/v1/auth/user-session").status_code == 401
        with Session(migrated_database) as session:
            target = session.get(User, target_id)
            assert target is not None and target.account_status == "suspended"
            sessions = session.scalars(
                select(UserSession).where(UserSession.user_id == target_id)
            ).all()
            assert sessions and all(item.revoked_at is not None for item in sessions)
            audit = session.scalars(
                select(PlatformAdminAudit).where(PlatformAdminAudit.target_user_id == target_id)
            ).all()
            assert len(audit) == 1
            assert audit[0].action == "user_suspended"
            assert audit[0].details == {"from": "active", "to": "suspended"}
            assert "password" not in str(audit[0].details).casefold()
            assert "session" not in str(audit[0].details).casefold()
            audit_id = audit[0].id
            with pytest.raises(DBAPIError):
                session.execute(
                    update(PlatformAdminAudit)
                    .where(PlatformAdminAudit.id == audit_id)
                    .values(action="rewritten")
                )
            session.rollback()
            with pytest.raises(DBAPIError):
                session.execute(delete(PlatformAdminAudit).where(PlatformAdminAudit.id == audit_id))
            session.rollback()

        for method in ("post", "patch", "delete"):
            result = getattr(operator, method)(
                f"/api/v1/platform-admin/audit/{audit_id}", headers={"Origin": origin}
            )
            assert result.status_code == 404

        repeated = operator.patch(
            f"/api/v1/platform-admin/users/{target_id}/status",
            json={"status": "suspended"},
            headers={"Origin": origin},
        )
        invalid = operator.patch(
            f"/api/v1/platform-admin/users/{target_id}/status",
            json={"status": "deleted"},
            headers={"Origin": origin},
        )
        assert repeated.status_code == 409
        assert invalid.status_code == 422
        activity = operator.get("/api/v1/platform-admin/overview").json()["recent_activity"]
        assert any(item["action"] == "user_suspended" for item in activity)
        with Session(migrated_database) as session:
            assert (
                session.scalar(
                    select(func.count())
                    .select_from(PlatformAdminAudit)
                    .where(PlatformAdminAudit.target_user_id == target_id)
                )
                == 1
            )

        reactivated = operator.patch(
            f"/api/v1/platform-admin/users/{target_id}/status",
            json={"status": "active"},
            headers={"Origin": origin},
        )
        assert reactivated.status_code == 200
        assert reactivated.json()["account_status"] == "active"
        assert operator.get("/api/v1/platform-admin/overview").status_code == 200
        with Session(migrated_database) as session:
            audit_rows = session.scalars(
                select(PlatformAdminAudit)
                .where(PlatformAdminAudit.target_user_id == target_id)
                .order_by(PlatformAdminAudit.occurred_at)
            ).all()
            assert [row.action for row in audit_rows] == ["user_suspended", "user_active"]
            assert all(
                row.actor_type == "operator" and row.actor_user_id is None for row in audit_rows
            )

        public_headers = {"Origin": origin}
        # Owner, workspace admin, and ordinary member have valid user sessions,
        # but none can use platform APIs; denied requests cannot mutate the target.
        with Session(migrated_database) as session:
            protected_session_ids = set(
                session.scalars(select(UserSession.id).where(UserSession.user_id == target_id))
            )
            protected_workspace_status = session.get(Workspace, workspace_id).status
            protected_audit_count = session.scalar(
                select(func.count())
                .select_from(PlatformAdminAudit)
                .where(PlatformAdminAudit.target_user_id == target_id)
            )
            session.execute(
                update(User).where(User.id == target_id).values(account_status="active")
            )
            session.commit()
        for user_id in user_ids[3:]:
            with TestClient(app) as public_client:
                public_email = next(user.email for user in users if user.id == user_id)
                public_login = public_client.post(
                    "/api/v1/auth/login",
                    json={"email": public_email, "password": password},
                    headers=public_headers,
                )
                assert public_login.status_code == 200
                denied = public_client.get("/api/v1/platform-admin/overview")
                denied_patch = public_client.patch(
                    f"/api/v1/platform-admin/users/{target_id}/status",
                    json={"status": "suspended"},
                    headers=public_headers,
                )
                assert denied.status_code == 401
                assert denied_patch.status_code == 401
        with TestClient(app) as forged:
            forged.cookies.set("agentforge_operator_session", "forged.payload")
            assert forged.get("/api/v1/platform-admin/overview").status_code == 401
        with TestClient(app) as bearer:
            assert (
                bearer.get(
                    "/api/v1/platform-admin/overview",
                    headers={"Authorization": f"Bearer {operator_credential}"},
                ).status_code
                == 401
            )
        with Session(migrated_database) as session:
            assert session.get(User, target_id).account_status == "active"
            assert (
                set(session.scalars(select(UserSession.id).where(UserSession.user_id == target_id)))
                == protected_session_ids
            )
            assert session.get(Workspace, workspace_id).status == protected_workspace_status
            assert (
                session.scalar(
                    select(func.count())
                    .select_from(PlatformAdminAudit)
                    .where(PlatformAdminAudit.target_user_id == target_id)
                )
                == protected_audit_count
            )


def test_usage_idempotency_and_provider_credential_api(migrated_database: Engine) -> None:
    """Quota retries share one usage row and credential APIs expose safe metadata only."""
    key_text = base64.urlsafe_b64encode(b"e" * 32).decode("ascii")
    token = "day-nine-operator-token"
    settings = Settings(
        _env_file=None,
        app_env="test",
        api_access_token=SecretStr(token),
        cors_origins=["http://localhost:5173"],
        credential_encryption_key=SecretStr(key_text),
        usage_workspace_execution_limit=1,
    )
    application = create_app(settings)
    owner = User(
        email=f"quota-owner-{uuid4().hex}@example.com",
        password_hash=None,
        account_status="active",
    )
    workspace = Workspace(
        name="Quota Test Workspace",
        slug=f"quota-{uuid4().hex}",
        owner=owner,
        status="active",
    )
    membership = WorkspaceMembership(workspace=workspace, user=owner, role="owner")
    with Session(migrated_database) as session:
        session.add_all([owner, workspace, membership])
        session.commit()
        owner_id, workspace_id = owner.id, workspace.id
    application.dependency_overrides[api_dependencies.require_workflow_access] = lambda: (
        api_dependencies.WorkflowAccess(workspace_id=workspace_id, user_id=owner_id, role="owner")
    )

    def db_session_override() -> Iterator[Session]:
        with Session(migrated_database) as session:
            yield session

    application.dependency_overrides[get_db_session] = db_session_override
    headers = {"Authorization": f"Bearer {token}"}
    with TestClient(application) as client:
        workflow = client.post(
            "/api/v1/workflows",
            headers=headers,
            json={
                "name": f"quota-{uuid4().hex}",
                "tasks": [{"task_id": "a", "agent_type": "analyst"}],
            },
        )
        assert workflow.status_code == 201, workflow.text
        workflow_id = workflow.json()["id"]
        first = client.post(
            f"/api/v1/workflows/{workflow_id}/executions",
            headers={**headers, "Idempotency-Key": "retry-key-0001"},
        )
        with Session(migrated_database) as session:
            usage_row = session.scalar(
                select(ExecutionUsage).where(ExecutionUsage.workspace_id == workspace_id)
            )
            assert usage_row is not None and usage_row.idempotency_key_hash is not None
        retried = client.post(
            f"/api/v1/workflows/{workflow_id}/executions",
            headers={**headers, "Idempotency-Key": "retry-key-0001"},
        )
        assert first.status_code == retried.status_code == 201
        assert first.json()["execution_id"] == retried.json()["execution_id"]
        assert (
            client.post(f"/api/v1/workflows/{workflow_id}/executions", headers=headers).status_code
            == 429
        )

        sentinel = "sentinel-provider-key-that-must-not-return"
        saved = client.put(
            "/api/v1/provider-credentials/openai",
            headers={**headers, "Origin": "http://localhost:5173"},
            json={"credential": sentinel},
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["configured"] is True
        assert sentinel not in saved.text
        listed = client.get("/api/v1/provider-credentials", headers=headers)
        assert listed.status_code == 200
        assert sentinel not in listed.text
        with Session(migrated_database) as session:
            usage_rows = session.scalar(
                select(func.count())
                .select_from(ExecutionUsage)
                .where(ExecutionUsage.workspace_id == workspace_id)
            )
            credential = session.scalar(select(ProviderCredential))
            assert usage_rows == 1
            assert credential is not None
            assert sentinel.encode() not in credential.ciphertext
        deleted = client.delete(
            "/api/v1/provider-credentials/openai",
            headers={**headers, "Origin": "http://localhost:5173"},
        )
        assert deleted.status_code == 204


def test_prepare_idempotency_concurrency_and_lease_recovery(migrated_database: Engine) -> None:
    settings = Settings(_env_file=None, app_env="test")
    application = create_app(settings)
    owner = User(email=f"prepare-owner-{uuid4().hex}@example.com", account_status="active")
    workspace = Workspace(
        name="Prepare Idempotency", slug=f"prepare-{uuid4().hex}", owner=owner, status="active"
    )
    with Session(migrated_database) as session:
        session.add_all(
            [owner, workspace, WorkspaceMembership(workspace=workspace, user=owner, role="owner")]
        )
        session.commit()
        owner_id, workspace_id = owner.id, workspace.id
    application.dependency_overrides[api_dependencies.require_workflow_access] = lambda: (
        api_dependencies.WorkflowAccess(workspace_id=workspace_id, user_id=owner_id, role="owner")
    )

    def db_session_override() -> Iterator[Session]:
        with Session(migrated_database) as session:
            yield session

    application.dependency_overrides[get_db_session] = db_session_override
    headers = {"Idempotency-Key": "prepare-concurrent-0001"}
    payload = {"task_description": "Prepare one concise analysis."}
    with TestClient(application) as client:

        def prepare():
            return client.post("/api/v1/workflows/prepare", headers=headers, json=payload)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = list(pool.map(lambda _: prepare(), range(2)))
        assert first.status_code == second.status_code == 201, (first.text, second.text)
        assert (
            first.json()["execution"]["execution_id"] == second.json()["execution"]["execution_id"]
        )
        conflict = client.post(
            "/api/v1/workflows/prepare",
            headers=headers,
            json={"task_description": "A different payload."},
        )
        assert conflict.status_code == 409
        assert conflict.json()["error"]["code"] == "idempotency_key_conflict"
        execution_id = UUID(first.json()["execution"]["execution_id"])

    with Session(migrated_database) as session:
        rows = session.scalar(
            select(func.count())
            .select_from(ExecutionUsage)
            .where(ExecutionUsage.workspace_id == workspace_id)
        )
        assert rows == 1
        lease = reserve_start(
            session,
            execution_id=execution_id,
            workspace_id=workspace_id,
            user_id=owner_id,
            settings=settings,
        )
        assert lease is not None
        usage = session.scalar(
            select(ExecutionUsage).where(ExecutionUsage.execution_id == execution_id)
        )
        assert usage is not None and usage.lease_expires_at is not None
        finish_execution(session, execution_id, "completed")
        finish_execution(session, execution_id, "completed")

    with Session(migrated_database) as session:
        usage = session.scalar(
            select(ExecutionUsage).where(ExecutionUsage.execution_id == execution_id)
        )
        assert usage is not None and usage.state == "completed" and usage.lease_id is None
        # A second reservation demonstrates the expiry recovery path; it is explicitly failed,
        # never reported successful, and its audit event is written once despite retries.
        usage.state = "started"
        usage.lease_id = uuid4()
        usage.lease_acquired_at = datetime.now(UTC) - timedelta(minutes=5)
        usage.lease_expires_at = datetime.now(UTC) - timedelta(minutes=1)
        record = session.get(WorkflowExecution, execution_id)
        assert record is not None
        record.status = "running"
        record.completed_at = None
        session.commit()
        assert (
            recover_expired_execution(
                session, execution_id=execution_id, workspace_id=workspace_id, actor="test"
            )
            == "failed"
        )
        assert (
            recover_expired_execution(
                session, execution_id=execution_id, workspace_id=workspace_id, actor="test"
            )
            == "failed"
        )
        assert record.status == "failed"
        event_count = session.scalar(
            select(func.count())
            .select_from(ExecutionEvent)
            .where(
                ExecutionEvent.execution_id == execution_id,
                ExecutionEvent.event_type == "execution_lease_recovered",
            )
        )
        assert event_count == 1


def test_execution_terminal_and_approval_usage_transitions_are_idempotent(
    migrated_database: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = User(email=f"lifecycle-{uuid4().hex}@example.com", account_status="active")
    workspace = Workspace(
        name="Lifecycle", slug=f"lifecycle-{uuid4().hex}", owner=owner, status="active"
    )
    workflow = Workflow(
        name="lifecycle",
        workflow_definition={},
        version=1,
        workspace=workspace,
        created_by=owner,
        updated_by=owner,
    )
    states = ("completed", "failed", "cancelled", "waiting_approval")
    with Session(migrated_database) as session:
        session.add_all([owner, workspace, workflow])
        session.flush()
        executions = [
            WorkflowExecution(
                workflow=workflow,
                workspace_id=workspace.id,
                original_task=state,
                status="running",
                created_by=owner,
            )
            for state in states
        ]
        session.add_all(executions)
        session.flush()
        for execution in executions:
            session.add(
                ExecutionUsage(
                    execution_id=execution.id,
                    workspace_id=workspace.id,
                    user_id=owner.id,
                    state="started",
                    lease_id=uuid4(),
                    lease_acquired_at=datetime.now(UTC),
                    lease_expires_at=datetime.now(UTC) + timedelta(minutes=2),
                )
            )
        session.commit()
        for execution, terminal_state in zip(executions, states, strict=True):
            finish_execution(session, execution.id, terminal_state)
            finish_execution(session, execution.id, terminal_state)
        for execution, terminal_state in zip(executions, states, strict=True):
            usage = session.scalar(
                select(ExecutionUsage).where(ExecutionUsage.execution_id == execution.id)
            )
            assert usage is not None
            assert usage.state == terminal_state
            assert usage.lease_id is usage.lease_acquired_at is usage.lease_expires_at is None
            if terminal_state == "waiting_approval":
                assert usage.completed_at is None
                lease = reserve_start(
                    session,
                    execution_id=execution.id,
                    workspace_id=workspace.id,
                    user_id=owner.id,
                    settings=Settings(_env_file=None, app_env="test"),
                )
                assert lease is not None
                finish_execution(session, execution.id, "cancelled")
                assert usage.state == "cancelled"
                assert usage.lease_id is None

        pending = [
            WorkflowExecution(
                workflow=workflow,
                workspace_id=workspace.id,
                original_task=f"concurrency-{index}",
                status="pending",
                created_by=owner,
            )
            for index in range(2)
        ]
        session.add_all(pending)
        session.flush()
        session.add_all(
            [
                ExecutionUsage(
                    execution_id=execution.id,
                    workspace_id=workspace.id,
                    user_id=owner.id,
                    state="attempted",
                )
                for execution in pending
            ]
        )
        session.commit()
        concurrency_settings = Settings(
            _env_file=None,
            app_env="test",
            usage_workspace_concurrency_limit=1,
            usage_user_concurrency_limit=1,
        )
        pending[0].status = "running"
        session.commit()
        lease = reserve_start(
            session,
            execution_id=pending[0].id,
            workspace_id=workspace.id,
            user_id=owner.id,
            settings=concurrency_settings,
        )
        assert lease is not None
        actual_commit = session.commit

        def fail_commit() -> None:
            raise RuntimeError("simulated transaction commit failure")

        monkeypatch.setattr(session, "commit", fail_commit)
        with pytest.raises(RuntimeError, match="simulated transaction"):
            finish_execution(session, pending[0].id, "completed")
        monkeypatch.setattr(session, "commit", actual_commit)
        session.rollback()
        with Session(migrated_database) as verification:
            still_reserved = verification.scalar(
                select(ExecutionUsage).where(ExecutionUsage.execution_id == pending[0].id)
            )
            still_running = verification.get(WorkflowExecution, pending[0].id)
            assert still_reserved is not None and still_reserved.state == "started"
            assert still_reserved.lease_id is not None
            assert still_running is not None and still_running.status == "running"
        with pytest.raises(UsageLimitExceeded, match="Execution usage limit"):
            reserve_start(
                session,
                execution_id=pending[1].id,
                workspace_id=workspace.id,
                user_id=owner.id,
                settings=concurrency_settings,
            )
