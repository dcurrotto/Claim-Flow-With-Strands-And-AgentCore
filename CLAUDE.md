# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

**Claim Flow AgentCore** — a P&C Claims Workflow Orchestrator portfolio/demo app. Adjusters log in to manage a claims queue; claimants submit First Notice of Loss (FNOL) via a public intake wizard. The system auto-triages incoming claims and routes them to the appropriate handling path.

- **Frontend**: React + TypeScript + Vite SPA with Cognito-based auth
- **Backend**: FastAPI (Python) deployed as an AWS Lambda via Mangum
- **Infrastructure**: AWS SAM (Serverless Application Model) managing Lambda, API Gateway, Cognito, DynamoDB, and IAM

## AWS Account & Environment Strategy

All environments live in a single AWS account. Three separate SAM stacks are deployed into this account:

| Environment | SAM config env | Stack name | Purpose |
|---|---|---|---|
| Dev | — | — | Frontend + backend run locally; Cognito + DynamoDB deployed as a `dev` stack |
| QA | `qa` | `claim-flow-agentcore-qa` | Full stack deployed to AWS; used for testing before prod |
| Prod | `prod` | `claim-flow-agentcore-prod` | Live production |

QA CloudFront: `https://d1f3q38nur2res.cloudfront.net`  
QA API Gateway: `https://srr03p0r1b.execute-api.us-east-1.amazonaws.com/qa`

Deploy with `sam deploy --config-env qa` or `sam deploy --config-env prod`.

AWS credential profiles must be named `qa` and `prod` in `~/.aws/credentials` (both `deploy-backend.ps1` and `deploy-frontend.ps1` pass `--profile qa`/`--profile prod`).

## First-Time AWS Account Setup

When setting up a new AWS account for this project, complete these manual steps once in the AWS console.

### 1. Enable IAM Billing Access (root required)
- Top right → **Account** → **IAM user and role access to Billing information** → **Edit** → check **Activate IAM Access** → **Update**

### 2. Set Alternate Contacts (root required)
- Top right → **Account** → **Alternate contacts**
- Add business email as contact for **Billing**, **Operations**, and **Security**

### 3. Enable CloudWatch Billing Alerts
- **Billing and Cost Management** → **Billing preferences** → **Alert preferences** → **Edit**
- Enable **CloudWatch billing alerts**

### 4. Create a CloudWatch Billing Alarm
Must be done in **us-east-1 (N. Virginia)**:
- CloudWatch → **Alarms** → **Create alarm** → **Billing** → **Total Estimated Charge** → **EstimatedCharges (USD)**
- Set threshold: Greater than `20`; create SNS topic `billing-alerts` with your email

### 5. Create an AWS Budget
- **Billing and Cost Management** → **Budgets** → **Create budget**
- Monthly cost budget, name: `Claim Flow AgentCore Total`, Amount: `50`

### 6. Enable Bedrock model access (required for the AI Claims Analyst)
- **Bedrock** → **Model access** → request/enable access to the Claude model referenced by the `BedrockModelId` template parameter, in **us-east-1**
- Do this for both the `qa` and `prod` accounts/profiles before first deploying the `AgentRuntime` resource — `InvokeModel` calls fail until access is granted

### 7. Enable CloudWatch Application Signals / Transaction Search (for AgentCore Observability)
- **CloudWatch** → **Application Signals** → enable Transaction Search (one-time toggle)
- Without this, AgentCore Runtime traces still work but won't surface in the GenAI Observability dashboard


## Commands

### Frontend (`cd frontend` first)
```
npm install          # install dependencies
npm run dev          # start dev server (http://localhost:3000)
npm run build        # tsc + vite build
npm run lint         # eslint with zero warnings allowed
npm run preview      # preview production build
```

### Backend (`cd backend` first, or run from root)
```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn api.app:app --reload                       # from backend/
uvicorn backend.api.app:app --reload               # from repo root
uvicorn weather_mcp.app:app --port 8001 --reload   # weather MCP server, for standalone local testing (the deployed API talks to it via AgentCore Gateway, not localhost)
```
Health check: `http://localhost:8000/health`

### Infrastructure (`cd infrastructure` first)
```
sam build
sam deploy --guided --config-env qa    # first QA deploy (writes samconfig.toml)
sam deploy --guided --config-env prod  # first prod deploy
sam deploy --config-env qa             # subsequent QA deploys
sam deploy --config-env prod           # subsequent prod deploys
```

`samconfig.toml` stores stack names, S3 prefixes, and parameter overrides per environment. The `profile` field must match a named profile in `~/.aws/credentials`:
```ini
[qa]
aws_access_key_id = ...
aws_secret_access_key = ...

[prod]
aws_access_key_id = ...
aws_secret_access_key = ...
```

## Architecture

### Authentication Flow
Cognito is **invite-only** (`AllowAdminCreateUserOnly: true`) — no self-signup. Admins create users via the AWS console or admin API. The frontend redirects to Cognito Hosted UI, receives an auth code at the callback URL, then exchanges it for tokens via `POST /oauth2/token` (see [frontend/src/auth/cognito.ts](frontend/src/auth/cognito.ts)). Tokens (`id_token`, `access_token`, `refresh_token`) are stored in `localStorage`.

`useAuth()` ([frontend/src/hooks/useAuth.ts](frontend/src/hooks/useAuth.ts)) decodes the JWT client-side to extract `email`, `name`, `sub`, and `cognito:groups`. Role-based UI (e.g. Admin nav item) is driven by group membership (`Admins` / `Users`).

### FNOL Intake Flow
The intake wizard (`/intake`) is **fully public** — no login required.

1. Claimant completes a 3-step wizard (loss info → contact info → review)
2. Frontend POSTs to `POST /public/claims`
3. Backend auto-triages the claim and saves it to DynamoDB
4. Claimant sees a confirmation with a generated Claim ID (e.g. `CLM-2026-A3F8B2C1`)

### Auto-Triage Logic (server-side, `backend/api/claim_api.py`)
| Condition | Triage Result |
|---|---|
| `loss_type == "liability"` | `siu` |
| `estimated_amount > $50,000` | `siu` |
| `loss_type == "auto"` | `straight-through` |
| everything else | `manual-review` |

### AI Claims Analyst (`backend/agentcore_agent/agent.py`)
On the claim detail page, an adjuster can click "Analyze with AI" to get an LLM-generated recommendation, separate from the deterministic auto-triage above. This is a **Strands Agents SDK** coordinator + subagents architecture, deployed as its own container to a **separately-deployed Amazon Bedrock AgentCore Runtime** — not run in-process inside the FastAPI Lambda, and not calling the Anthropic API directly. The model is reached via Amazon Bedrock.

- **Model**: Bedrock-hosted Claude (`BEDROCK_MODEL_ID` env var, defaults to the value of the `BedrockModelId` template parameter) via `strands.models.BedrockModel`.
- **Coordinator** (`_run_coordinator` in `agent.py`) has two tools, each of which runs a full nested Strands subagent ("agents as tools" pattern) and returns its final text as the tool result:
  - **Fraud Risk subagent** (`fraud_risk_subagent`) — tools: `get_claim_details` (reads the claim via the repository layer) and `assess_fraud_indicators` (rules-based: flags `estimated_amount > $50,000`, `loss_type == "liability"`, and red-flag keywords like "attorney", "whiplash", "settlement" in the description; returns a risk level and recommended path). Both are local Strands `@tool` functions — no Gateway involved.
  - **Loss Verification subagent** (`loss_verification_subagent`) — tools: `get_claim_details` plus tools discovered dynamically from **AgentCore Gateway** (`WeatherGateway`), which fronts the **standalone weather MCP server** (`backend/weather_mcp/`) as an MCP-server Gateway target (IAM/SigV4 auth, `GATEWAY_IAM_ROLE`). That server wraps the free, key-less Open-Meteo geocoding + historical-weather APIs (`geocode_location`, `get_historical_weather`) to check whether a claimed weather event (storm, hurricane, flood, etc.) actually occurred at the loss date/location. Still its own Lambda (`WeatherMcpFunction`) behind its own API Gateway (`WeatherMcpApi`) — the Gateway target just replaces the old direct MCP call with a Gateway-mediated one.
- The coordinator's system prompt constrains its final output to fixed headings: **Triage Decision**, **Risk Assessment**, **Weather Verification**, **Suggested Next Steps**, **Missing Information**. It can override both subagents' recommendations (e.g. escalate to Manual Review/SIU) if the weather record contradicts the claimant's account.
- Every tool call (by the coordinator or either subagent, internal or Gateway-sourced) is recorded to a flat `trace` list via a Strands `HookProvider` (`TraceCollector` in `agent.py`) and returned alongside the analysis — this is what powers the "Agent Trace" UI (below).
- **Memory**: each analysis run is written to an **AgentCore Memory** resource (`ClaimAnalysisMemory`) as a short-term event, keyed by claim ID (session) and the adjuster's Cognito `sub` (actor) — short-term/session scope only for now, no long-term cross-claim strategy yet.
- **Observability**: the Runtime image runs under `opentelemetry-instrument` (`aws-opentelemetry-distro`), so traces/spans surface in CloudWatch's GenAI Observability dashboard automatically.
- Exposed via `POST /agent/analyze/{claim_id}` (`backend/api/agent_api.py`). The Lambda calls the Runtime with `boto3` (`bedrock-agentcore` client, `invoke_agent_runtime`) using its own IAM role — no direct network exposure of the Runtime to the browser. Results (`analysis` text + `trace`) are cached onto the claim record (`ai_analysis`, `ai_analysis_trace`, `ai_analysis_at`); pass `?force=true` (the "Re-analyze" button) to bypass the cache and re-run.
- Frontend: `AgentPanel` component in [frontend/src/pages/ClaimDetail.tsx](frontend/src/pages/ClaimDetail.tsx), rendered via `analyzeClaim()` in `src/api/claimApi.ts`. Output is Markdown plus a collapsible agent-trace panel — unchanged by this migration, since `agent_api.py` preserves the same response shape.

**Local dev**: `backend/.env` needs `AGENT_RUNTIME_ARN` pointing at the deployed Runtime (from the `AgentRuntimeArn` stack output) — local FastAPI dev still invokes the real, deployed QA Runtime over the network, same as it already reuses the deployed QA Cognito pool and DynamoDB table. There's no local emulation of the Runtime itself.

**Deploy**: `deploy-backend.ps1` builds and pushes the `backend/agentcore_agent` image to ECR (creating the repo and its `bedrock-agentcore.amazonaws.com` pull policy if missing) *before* `sam build`/`sam deploy`, since `AWS::BedrockAgentCore::Runtime` needs the image to already exist at deploy time and isn't itself a SAM-buildable resource. The image tag is passed through as the `AgentImageTag` parameter so every deploy reliably updates the Runtime. **Prerequisite**: Bedrock model access for the Claude model referenced by `BedrockModelId` must be enabled (console: Bedrock → Model access) in `us-east-1` before first deploy — verify the exact model ID there before deploying, since Bedrock's model ID strings don't always match the Anthropic API's own model names.

### DynamoDB Data Model
Single-table design — one table (`ClaimFlowAgentCoreMainEntry`) stores all entity types.

| EntityType | PK | SK |
|---|---|---|
| CLAIM | `CLAIM#<claimId>` | `META` |

Claim fields: `ClaimId`, `loss_type`, `date_of_loss`, `description`, `name`, `email`, `phone`, `triage`, `status`, `reported_at`, `ai_analysis`, `ai_analysis_trace`, `ai_analysis_at`.

Claim statuses: `new`, `open`, `pending`, `closed`.  
Triage values: `straight-through`, `manual-review`, `siu`.

### Frontend Structure
**Authenticated app pages** (`src/pages/`):
- `Dashboard` — claims queue with stat cards (new / open / pending / closed) and sortable table
- `ClaimDetail` — individual claim view and status management (`/claims/:id`)
- `Settings` — theme preferences (light/dark, accent color, sidebar color)
- `Admin` — admin-only operations
- `Landing` — public landing/info page
- `Callback` — Cognito OAuth callback handler

**Public (unauthenticated) pages** (`src/pages/public/`):
- `IntakePage` — 3-step FNOL wizard (loss info → contact → review → confirmation)

**Supporting:**
- `src/auth/` — Cognito token exchange, localStorage helpers, JWT decode
- `src/hooks/useAuth.ts` — reads and parses the stored JWT; no side effects
- `src/components/layout/` — `AppShell` (sidebar + header shell), `Sidebar`, `Header`
- `src/components/ui/` — primitive UI components (Button, Badge, Card, Input, EmptyState, Skeleton)
- `src/contexts/ThemeContext.tsx` — light/dark mode, accent color (5 options), sidebar color (5 options); all applied as CSS custom properties on `<html>`; persisted to `localStorage`
- `src/styles/` — `tokens.css` defines all CSS variables, `layout.css` handles the app shell layout, `ui.css` styles UI primitives
- `src/api/claimApi.ts` — typed API client for claim endpoints

### Backend Structure
`backend/api/app.py` is the FastAPI entry point with Mangum adapter (`handler` = Lambda entrypoint).

**Routers** (all in `backend/api/`):
- `claim_api.py` — `GET /claims`, `GET /claims/{id}`, `PUT /claims/{id}/status` (authenticated); `POST /public/claims` (unauthenticated)
- `admin_api.py` — admin-only operations
- `agent_api.py` — `POST /agent/analyze/{claim_id}` — invokes the AgentCore Runtime for claim analysis (see [AI Claims Analyst](#ai-claims-analyst-backendagentcore_agentagentpy))

**Layers:**
- `backend/repository/main_entry_repository.py` — all DynamoDB access; defines `EntityType` enum (includes `CLAIM`)
- `backend/agentcore_agent/` — the Strands coordinator/subagent agent code, deployed as its own container to the AgentCore Runtime (not part of `ApiFunction`'s Lambda package)
- `backend/weather_mcp/` — standalone MCP server (own Lambda, `WeatherMcpFunction`) wrapping Open-Meteo; fronted by an AgentCore Gateway target and called by the Loss Verification subagent through it

Auth: API Gateway Cognito Authorizer protects all routes by default. Public routes (`POST /public/claims`, `/health`) bypass the authorizer via explicit SAM event entries with `Auth: Authorizer: NONE`.

### Infrastructure (SAM)
`infrastructure/template.yaml` provisions:
- **Cognito User Pool** with `Admins` and `Users` groups, email-based sign-in, invite-only
- **Cognito User Pool Client** (no secret, SRP auth)
- **API Gateway** with Cognito Authorizer as default
- **API Lambda** running the FastAPI app
- **DynamoDB** — `ClaimFlowAgentCoreMainEntry` table (single-table design)
- **CloudFront + S3** — hosts the compiled frontend SPA
- **AgentCore Runtime, Gateway, GatewayTarget, Memory** (`AWS::BedrockAgentCore::*`) — the AI Claims Analyst's Strands agent, its Gateway-fronted weather MCP target, and its short-term Memory (see [AI Claims Analyst](#ai-claims-analyst-backendagentcore_agentagentpy)). The Runtime's container image is *not* managed by this template — `deploy-backend.ps1` creates the ECR repo and pushes the image before `sam deploy` runs.

## Environment Variables

Frontend reads from `.env` (Vite prefix `VITE_`):
```
VITE_COGNITO_DOMAIN=       # e.g. claim-flow-agentcore-qa.auth.us-east-1.amazoncognito.com
VITE_COGNITO_CLIENT_ID=
VITE_COGNITO_REDIRECT_URI= # must match Cognito app client callback URLs
VITE_COGNITO_LOGOUT_URI=
VITE_COGNITO_REGION=us-east-1
VITE_SYSTEM_NAME=Claim Flow AgentCore
VITE_SYSTEM_LOGO=P&C Claims Workflow Orchestrator
VITE_API_URL=              # backend API base URL
```

Backend (`ApiFunction`) reads from Lambda environment variables (set in SAM template):
```
COGNITO_USER_POOL_ID=
AGENT_RUNTIME_ARN=        # ARN of the AgentCore Runtime; local dev points this at the deployed QA Runtime
```

The AgentCore Runtime container (`backend/agentcore_agent/`) reads its own set, also set in `template.yaml`:
```
WEATHER_GATEWAY_URL=      # AgentCore Gateway URL fronting the weather MCP server
MEMORY_ID=                # AgentCore Memory ID for short-term session storage
CLAIMS_TABLE_NAME=        # ClaimFlowAgentCoreMainEntry
BEDROCK_MODEL_ID=         # Bedrock model ID for Claude — verify against enabled model access before first deploy
```

## Key Conventions

- **No UI component library** — all UI primitives are hand-rolled in `src/components/ui/` using CSS custom properties from `tokens.css`.
- **CSS custom properties over utility classes** — styling uses semantic tokens (`--color-accent`, `--color-text-muted`, etc.), not Tailwind or similar.
- **Single-table DynamoDB** — all entities share one table; always use the repository layer, never raw boto3 calls from routers.
- **Two Cognito groups** — `Admins` (elevated UI, admin nav visible) and `Users` (default for all authenticated users). Group membership comes from `cognito:groups` in the JWT.
- **Public routes** — the FNOL intake wizard and `POST /public/claims` are fully unauthenticated. Must be declared with `Auth: Authorizer: NONE` in SAM template events.
- **Invite-only auth** — users are created by admins only; there is no self-registration flow.
