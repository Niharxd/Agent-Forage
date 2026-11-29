# AgentForge Day 10 Security Audit

## Scope and results

Reviewed the FastAPI authentication, workspace dependencies, workflow and
execution routes, approvals, platform administration, usage reservations,
credential encryption, database models/migrations, request validation, CORS,
frontend auth state, and dependency manifests. Ran the backend suite against
the disposable local PostgreSQL test database and the frontend tests/build.
No production database or paid provider was used. No migration was added or
run.

## Security audit matrix

| Area | Expected protection | Verification and result |
|---|---|---|
| Authentication | Valid user/operator identity; generic user login errors | HTTP login/session tests cover cookies, invalid credentials, bad origin, throttling, session expiry/revocation, and suspended/deleted users. Existing suite passes. |
| Workspace isolation | Every resource scoped to authenticated workspace | PostgreSQL HTTP tests register two users/workspaces; cross-workspace workflow, execution, approval, usage, forged workspace fields, and mixed ownership requests are denied or return no resource. No unauthorized side effects observed. |
| Role authorization | Least privilege for member, owner/admin, operator | PostgreSQL role matrix exercises member/owner/admin and operator platform actions, including approval and workflow management. Public user roles do not authorize platform administration. |
| Session security | Signed, expiring, revocable cookies | Persistent user-session tests cover expiry, revocation, malformed/unknown token, logout reuse, and suspended/deleted accounts. Operator sessions are tested for signature/origin behavior and remain process-local. |
| Execution access | Workspace ownership for read/change/recovery | PostgreSQL API tests cover execution history/details, start/cancel, approvals, and lease recovery boundaries. Cross-workspace IDs do not disclose records. |
| Approval access | Owner/admin/operator decisions, CSRF origin for cookie writes | Role and origin tests cover approval listing/decision policy, expiry, and rejected transitions. |
| Platform admin | Operator-only routes and audit behavior | HTTP/PostgreSQL tests exercise user/workspace administration and audit records; public-user cookies and invalid operator sessions are rejected. |
| Credentials | AES-GCM, workspace/provider AAD, metadata-only responses | Tests verify ciphertext persistence, round trip, tamper/context failure, missing/invalid key fail-closed behavior, and API responses without secret material. HTTP credential write origin and role checks are covered. |
| Usage limits | Atomic quota and concurrency reservation | PostgreSQL tests exercise concurrent reservations, user/workspace limits, terminal and approval-wait transitions, and idempotent release. |
| Idempotency | Same key does not duplicate; payload mismatch conflicts | PostgreSQL tests exercise duplicate keys and concurrent create/prepare behavior. Workspace and actor context are included in the persistence keying. |
| Recovery | Authorized and conservative after lease expiry | PostgreSQL lifecycle tests cover expired and unexpired leases and terminal/approval transitions. Recovery does not infer that an external action succeeded. |
| API inputs/errors | Bounded body, validation, parameterized queries, sanitized errors | HTTP tests cover size limit, malformed values, generic validation and internal errors. Search uses SQLAlchemy expressions; no raw SQL input interpolation found in reviewed API routes. |
| Browser headers/CORS | No sniffing, no referrer, no sensitive cache; strict origins | Added regression checks for `nosniff`, `no-referrer`, `no-store`, JSON CSP, production HSTS, explicit CORS, and Swagger docs compatibility. |
| Frontend auth | No bearer/password secret in browser storage; route checks are cosmetic only | Source review found only an `agentforge-auth-mode` hint in localStorage; credentials use HttpOnly cookies and form fields are cleared. Backend remains authoritative. Vitest UI tests pass. No Playwright/browser automation dependency is installed, so viewport/theme browser checks were not run. |

## Findings and changes

### Medium: API security and cache headers were absent

API JSON responses did not set browser hardening headers or disable caches.
Added `SecurityHeadersMiddleware` for `X-Content-Type-Options: nosniff`,
`Referrer-Policy: no-referrer`, and `Cache-Control: no-store`. JSON responses
receive `Content-Security-Policy: default-src 'none'; frame-ancestors 'none'`;
production responses additionally receive HSTS. Regression tests assert these
headers and verify `/docs` stays functional. Frontend hosting must configure
its own HTML CSP/HSTS because this FastAPI app does not serve the built UI.

### High/Critical dependency advisories: Vitest development dependency tree

The initial `npm audit` reported 1 moderate and 2 critical advisories. They
affected the direct dev dependency `vitest` and transitive dev dependencies
`@vitest/mocker` (moderate path traversal/code injection advisories) and
`tinypool` (critical prototype pollution/RCE advisories). `npm audit
--omit=dev` reported zero vulnerabilities, so these packages were not in the
production dependency tree. Updated Vitest to `5.1.2` (the audit-provided
compatible remediation for this project's Node >=22.12 environment) and
refreshed the lockfile. The resulting full `npm audit` reports zero known
vulnerabilities. The frontend tests and production build are rerun on this
version below.

No tenant-isolation, role, credential, quota, idempotency, or execution
recovery defect was confirmed in this review. Existing PostgreSQL integration
tests provide the regression evidence for those boundaries; this milestone
does not claim that testing proves absence of all vulnerabilities.

## Files changed

- `backend/app/agentforge/api/middleware.py` — response security headers.
- `backend/app/agentforge/main.py` — installs the header middleware.
- `backend/tests/test_api.py` — header, production HSTS, and docs regression tests.
- `frontend/package.json`, `frontend/package-lock.json` — patched Vitest tree.
- `docs/THREAT_MODEL.md` — current header/dependency findings and residuals.
- `docs/SECURITY_AUDIT_DAY10.md` — this audit record.

No database migrations were created or run.

## Verification record

Final verification commands and outcomes:

- `backend: pytest -q` — **284 passed**, one upstream pytest/AnyIO deprecation warning.
- `frontend: npm test` — **52 passed** across 8 files.
- `frontend: npm run build` — **passed** (TypeScript and Vite production build).
- `frontend: npm audit` — **0 vulnerabilities** after Vitest 5.1.2 update.
- `frontend: npm audit --omit=dev` before update — **0 vulnerabilities**; initial advisories were development-only.
- PostgreSQL — test connection to `agentforge_test` succeeded; integration suite completed.
- Browser viewport/theme checks — **not run**; Playwright is not installed and no real browser session was used.

## Remaining limitations and beta blockers

- Operator identity is one shared credential; there is no individual admin attribution or MFA.
- Operator session and login throttling state is process-local. Restart revokes operator sessions; multiple API workers do not share them.
- Execution dispatch state is process-local and synchronous. Do not deploy multiple API workers or claim distributed recovery safety.
- An expired lease requires manual owner/admin/operator recovery; a crash may leave an external side effect ambiguous.
- Public registration creates pending users; account approval/verification policy remains an operational requirement.
- Frontend HTML CSP/HSTS and HTTPS termination are deployment-layer requirements. API headers alone do not establish a secure browser deployment.
- NPM audit results are time-specific; rescan dependencies before release.
- These results do not establish production readiness or safe public-internet exposure. Complete the identity, distributed-state, deployment, and operational controls before public beta.
