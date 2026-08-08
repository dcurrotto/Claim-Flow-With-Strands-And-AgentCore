# Claim Flow AgentCore

**An AWS-native P&C claims workflow orchestrator with a multi-agent AI assistant for claim triage.**

Claimants report a loss through a public First Notice of Loss (FNOL) wizard. Claims are auto-triaged on submission, then an adjuster can request an AI-generated analysis — built on a real multi-agent system, not a single prompt — that delegates to a fraud-risk specialist and a loss-verification specialist (the latter cross-referencing the claim against real historical weather data via an AgentCore Gateway-fronted MCP server), then synthesizes a single recommendation.

This project exists to demonstrate a production-shaped agentic AI system on AWS: real auth, real data modeling, real infrastructure-as-code, and a Strands Agents SDK multi-agent system running on a separately-deployed Amazon Bedrock AgentCore Runtime — with Gateway, Memory, and Observability — whose tool-calling behavior is explainable end to end.

**Who this is for:** P&C carriers, MGAs, and insurtech teams who want to modernize claims triage with explainable agentic AI rather than opaque black-box scoring.

---

## Overview

- **Adjusters** log in (Cognito, invite-only) to a dashboard showing the claims queue, and can drill into any claim for detail, status management, and AI-assisted analysis.
- **Claimants** submit a loss report through a fully public, unauthenticated 3-step intake wizard — no account required.
- Every submitted claim is **auto-triaged** by server-side rules into one of three handling paths.
- Adjusters can trigger a **coordinator agent** — a Strands Agents SDK agent running on a separately-deployed Bedrock AgentCore Runtime — that delegates to a fraud-risk subagent and a loss-verification subagent, then produces a structured recommendation: triage decision, risk assessment, weather verification, next steps, and missing information.

## Highlights

- End-to-end AWS stack (Cognito, API Gateway, Lambda, DynamoDB, CloudFront + S3) with IaC via SAM.
- A **Strands Agents SDK** coordinator + subagents architecture ("agents as tools"), deployed as its own container to a **separately-deployed Amazon Bedrock AgentCore Runtime** — not run in-process in the API Lambda, and not calling any LLM API directly; the model is reached via Bedrock.
- The real AgentCore pattern: **Runtime** (the agent itself), **Gateway** (fronts the weather MCP server as an MCP tool target), **Memory** (short-term, per-claim session events), and **Observability** (OpenTelemetry → CloudWatch GenAI Observability).
- One subagent's tools come from a **standalone MCP server** (its own Lambda) wrapping a free historical-weather API, reached through the Gateway — to fact-check weather-related claims against what actually happened.
- Auto-triage rules at intake plus cached AI analyses — including the full multi-agent tool-call trace — on claim records.
- Three environments (dev, QA, prod) each with separate auth and data stacks.
- Frontend React/Vite SPA with public FNOL wizard and authenticated adjuster dashboard, including a collapsible agent-trace view.

## Architecture

| Layer | Technology |
|---|---|
| Frontend | React + TypeScript + Vite SPA |
| Auth | Amazon Cognito (invite-only, hosted UI, role groups) |
| API | FastAPI on AWS Lambda (via Mangum), behind API Gateway |
| Data | DynamoDB, single-table design |
| Agentic AI | Strands Agents SDK coordinator + subagents on a separately-deployed Amazon Bedrock AgentCore Runtime |
| Agent Platform | AgentCore Gateway (MCP tool routing), AgentCore Memory (short-term session events), AgentCore Observability (OTel → CloudWatch) |
| Tool Integration | [Model Context Protocol](https://modelcontextprotocol.io/) — standalone weather MCP server, its own Lambda, fronted by AgentCore Gateway |
| Infrastructure | AWS SAM (CloudFormation), including native `AWS::BedrockAgentCore::*` resources |
| Hosting | CloudFront + S3 (frontend) |

```mermaid
flowchart LR
    subgraph Public
        C[Claimant] -->|3-step FNOL wizard| Intake["React SPA: /intake"]
    end
    subgraph Authenticated
        A[Adjuster] -->|Cognito Hosted UI| App[React SPA]
    end

    Intake -->|POST /public/claims, no auth| APIGW[API Gateway]
    App -->|Cognito-authorized requests| APIGW

    APIGW --> Lambda[FastAPI Lambda]
    Lambda --> DDB[("DynamoDB<br/>single-table")]
    Lambda -->|boto3 invoke_agent_runtime<br/>IAM-authenticated| Runtime[AgentCore Runtime:<br/>Strands Coordinator]
    Runtime --> Bedrock[(Amazon Bedrock<br/>Claude)]
    Runtime --> FraudSub[Fraud Risk Subagent]
    Runtime --> WeatherSub[Loss Verification Subagent]
    FraudSub --> Bedrock
    WeatherSub --> Bedrock
    WeatherSub -->|MCP over Gateway<br/>SigV4| Gateway[AgentCore Gateway]
    Gateway -->|IAM| MCPLambda[Weather MCP Lambda]
    MCPLambda --> OpenMeteo[(Open-Meteo API)]
    Runtime -->|short-term events| Memory[(AgentCore Memory)]
    Lambda --> DDB
```

## Agentic Claim Analysis

The centerpiece of this project is a small but real multi-agent system — not a single LLM call dressed up as "AI."

`backend/agentcore_agent/agent.py` implements an **orchestrator-workers** pattern with the **Strands Agents SDK**, deployed as its own container to a **separately-deployed Amazon Bedrock AgentCore Runtime**: a coordinator agent whose "tools" are two specialist subagents ("agents as tools"), each running its own independent Strands agent loop.

- **Coordinator** — has two tools, `fraud_risk_subagent` and `loss_verification_subagent`. Calling either one runs the corresponding subagent's full agent loop and returns its final text as the tool result. The coordinator then synthesizes both findings into one adjuster-facing recommendation, and can override either subagent (e.g. escalate to Manual Review or SIU) if their findings conflict.
- **Fraud Risk subagent** — tools: `get_claim_details` (reads the claim from DynamoDB) and `assess_fraud_indicators`, a deterministic, rules-based check (claim amount thresholds, loss-type risk, red-flag language in the claimant's description). This is plain Python, not the model — the subagent orchestrates it, it doesn't reason it out. Both are local Strands tools; no Gateway involved.
- **Loss Verification subagent** — tools: `get_claim_details` plus tools discovered dynamically through **AgentCore Gateway** from a **standalone MCP server** (`backend/weather_mcp/`, its own Lambda): `geocode_location` and `get_historical_weather`, both backed by the free Open-Meteo API. This subagent checks whether a claimed weather event (storm, hurricane, flood, etc.) actually happened at the loss date and location — a genuine remote, Gateway-mediated MCP integration, not an in-process function call.

Every tool call across all three agents — internal or Gateway-sourced — is recorded to a flat trace (via a Strands `HookProvider`) and returned alongside the analysis, powering the "Agent Trace" panel in the UI. Each run is also written to **AgentCore Memory** as a short-term event keyed by claim ID.

```mermaid
sequenceDiagram
    participant Adjuster
    participant API as FastAPI (/agent/analyze/:id)
    participant Runtime as AgentCore Runtime
    participant Coord as Coordinator (Strands)
    participant Bedrock as Claude (Amazon Bedrock)
    participant Fraud as Fraud Risk Subagent
    participant Weather as Loss Verification Subagent
    participant Gateway as AgentCore Gateway
    participant MCP as Weather MCP Server
    participant Memory as AgentCore Memory

    Adjuster->>API: POST /agent/analyze/{claim_id}
    API->>Runtime: invoke_agent_runtime (IAM)
    Runtime->>Coord: invoke({claim_id, actor_id})
    Coord->>Bedrock: system prompt + user message
    Bedrock-->>Coord: tool_use: fraud_risk_subagent
    Coord->>Fraud: run(claim_id)
    Fraud->>Bedrock: get_claim_details, assess_fraud_indicators
    Bedrock-->>Fraud: fraud risk summary
    Fraud-->>Coord: fraud risk summary
    Coord->>Bedrock: tool result
    Bedrock-->>Coord: tool_use: loss_verification_subagent
    Coord->>Weather: run(claim_id)
    Weather->>Gateway: geocode_location, get_historical_weather
    Gateway->>MCP: SigV4-signed MCP call
    MCP-->>Gateway: coordinates + historical conditions
    Gateway-->>Weather: tool result
    Weather->>Bedrock: compare claim vs. weather record
    Bedrock-->>Weather: weather verification summary
    Weather-->>Coord: weather verification summary
    Coord->>Bedrock: tool result
    Bedrock-->>Coord: final synthesized recommendation
    Coord-->>Runtime: analysis + full tool-call trace
    Runtime->>Memory: record short-term event (claim_id, actor_id)
    Runtime-->>API: {analysis, trace}
    API->>API: cache result on claim (ai_analysis, ai_analysis_trace)
    API-->>Adjuster: triage decision, risk assessment,<br/>weather verification, next steps
```

**Worth understanding, not just showing:** the call order above isn't enforced by any Python control flow — no step-1-then-step-2 logic exists in `agent.py`. It's driven entirely by each agent's system prompt, which gives the model plain-English step-by-step instructions; the model's own reasoning over those instructions produces the sequence. This is "prompt-as-control-flow," and it's a deliberate, honest characteristic of this design, not a gap. It's also why each system prompt is treated as a first-class, carefully-written artifact rather than an afterthought.

**Why a separately-deployed Runtime, not in-process:** the coordinator and subagents run in their own container on Bedrock AgentCore Runtime — reached from the API Lambda over IAM (`bedrock-agentcore:InvokeAgentRuntime`), not called as a Python function. That's what makes the Gateway, Memory, and Observability pieces real integrations rather than simulated ones: the weather tool call genuinely crosses a network boundary through Gateway, and the Runtime is independently scalable, logged, and traced from the API layer that invokes it.

Results — the analysis text and the full trace — are cached onto the claim record in DynamoDB (`ai_analysis`, `ai_analysis_trace`, `ai_analysis_at`) so re-viewing a claim doesn't re-run the agents; adjusters can force a fresh run with `?force=true`.

## Auto-Triage Logic

Applied automatically at intake, before any AI involvement (`backend/api/claim_api.py`):

| Condition | Triage Result |
|---|---|
| `loss_type == "liability"` | SIU (Special Investigations Unit) |
| `estimated_amount > $50,000` | SIU |
| `loss_type == "auto"` | Straight-through processing |
| everything else | Manual review |

## Environments

Three environments — local dev, QA, and prod — deployed as separate AWS SAM stacks, each with its own Cognito pool, DynamoDB table, and API Gateway stage. See `CLAUDE.md` for deploy commands and full environment configuration.

## Getting Started

```
# Frontend
cd frontend && npm install && npm run dev

# Backend — needs AGENT_RUNTIME_ARN set in backend/.env (points at a deployed AgentCore Runtime)
cd backend
python -m venv .venv && .venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn api.app:app --reload

# Weather MCP server — run alongside the backend, in a separate terminal
cd backend
uvicorn weather_mcp.app:app --port 8001 --reload

# Infrastructure
cd infrastructure
sam build
sam deploy --guided --config-env qa
```

Before a QA/prod deploy, Bedrock model access for the Claude model must be enabled once per environment (console: Bedrock → Model access, `us-east-1`) — see [`CLAUDE.md`](CLAUDE.md) for the full first-time AWS setup checklist.

Full command reference, environment variables, and architecture conventions are in [`CLAUDE.md`](CLAUDE.md).

## Roadmap

- **Streaming progress instead of polling** — the frontend currently polls `GET /agent/analyze/{claim_id}` every few seconds while the Runtime invocation (routed around API Gateway's 29s integration timeout via an async Lambda self-invoke) is in flight. A WebSocket or Server-Sent Events channel would let the UI show live per-agent progress instead of a single spinner.
- **Long-term Memory** — AgentCore Memory is wired up for short-term, per-claim session events only. Extracting durable strategies (e.g. an adjuster's recurring judgment calls, fraud patterns across claims) would let the coordinator reason with cross-claim context, not just the current one.
- **More MCP servers** — the weather MCP server proves the pattern; policy documents, catastrophe/CAT event feeds, or claims-history systems are natural next candidates for additional subagents to call over Gateway.
- **Multiple Runtimes** — the coordinator and both subagents currently share one AgentCore Runtime ("agents as tools", in-process). Splitting high-traffic or independently-scaled subagents into their own Runtimes would be the natural next step at higher scale.
