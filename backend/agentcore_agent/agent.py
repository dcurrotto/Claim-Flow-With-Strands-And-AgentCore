import contextvars
import os
from decimal import Decimal
from typing import Any, Dict, List

from bedrock_agentcore.memory import MemoryClient
from bedrock_agentcore.runtime import BedrockAgentCoreApp
from mcp_proxy_for_aws.client import aws_iam_streamablehttp_client
from strands import Agent, tool
from strands.hooks import AfterToolCallEvent, HookProvider, HookRegistry
from strands.models import BedrockModel
from strands.tools.mcp import MCPClient

from repository.main_entry_repository import MainEntryRepository

_REGION = os.environ.get("AWS_REGION", "us-east-1")
_MODEL_ID = os.environ.get("BEDROCK_MODEL_ID", "us.anthropic.claude-sonnet-4-5-20250929-v1:0")
_CLAIMS_TABLE_NAME = os.environ["CLAIMS_TABLE_NAME"]
_WEATHER_GATEWAY_URL = os.environ["WEATHER_GATEWAY_URL"]
_MEMORY_ID = os.environ.get("MEMORY_ID")

_model = BedrockModel(model_id=_MODEL_ID, region_name=_REGION)
_memory_client = MemoryClient(region_name=_REGION) if _MEMORY_ID else None

app = BedrockAgentCoreApp()

# Populated per-invocation in `invoke()`; tool functions append into it
# directly so nested subagent tool calls land in the same flat list the
# frontend's Agent Trace panel already knows how to render.
_trace_var: contextvars.ContextVar[List[Dict[str, Any]]] = contextvars.ContextVar("trace")

_INTERNAL_TOOL_NAMES = {"get_claim_details", "assess_fraud_indicators"}


def _serialize(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, dict):
        return {k: _serialize(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_serialize(v) for v in obj]
    return obj


class TraceCollector(HookProvider):
    """Records every tool call an Agent makes into the shared per-request trace list."""

    def __init__(self, agent_name: str):
        self.agent_name = agent_name

    def register_hooks(self, registry: HookRegistry) -> None:
        registry.add_callback(AfterToolCallEvent, self._after)

    def _after(self, event: AfterToolCallEvent) -> None:
        trace = _trace_var.get(None)
        if trace is None:
            return
        tool_name = event.tool_use["name"]
        trace.append({
            "agent": self.agent_name,
            "type": "tool_call",
            "tool": tool_name,
            "input": event.tool_use.get("input", {}),
            "output": event.result,
            "source": "internal" if tool_name in _INTERNAL_TOOL_NAMES else "mcp",
        })


# ── Shared tools ─────────────────────────────────────────────────────────

@tool
def get_claim_details(claim_id: str) -> Dict[str, Any]:
    """Retrieve full claim details from the database by claim ID."""
    repo = MainEntryRepository(table_name=_CLAIMS_TABLE_NAME, region_name=_REGION)
    claim = repo.get_claim(claim_id)
    if claim is None:
        return {"error": f"Claim {claim_id} not found"}
    return _serialize(claim)


@tool
def assess_fraud_indicators(loss_type: str, estimated_amount: str, description: str) -> Dict[str, Any]:
    """Apply rules-based fraud indicator checks to a claim.

    Args:
        loss_type: auto, property, liability, etc.
        estimated_amount: Dollar amount, e.g. '$12,000' or '15000'
        description: The claimant's incident description
    """
    risk_factors = []
    risk_level = "low"

    amount = 0.0
    if estimated_amount:
        try:
            amount = float(estimated_amount.replace("$", "").replace(",", "").strip())
        except (ValueError, AttributeError):
            pass

    if amount > 50_000:
        risk_factors.append(f"High claim amount (${amount:,.0f} exceeds $50k SIU threshold)")
        risk_level = "high"

    if loss_type == "liability":
        risk_factors.append("Liability claims carry elevated fraud exposure")
        if risk_level != "high":
            risk_level = "medium"

    red_flag_terms = ["attorney", "lawyer", "whiplash", "pain and suffering", "settlement"]
    desc_lower = (description or "").lower()
    matched = [t for t in red_flag_terms if t in desc_lower]
    if matched:
        risk_factors.append(f"Fraud-correlated language detected: {', '.join(matched)}")
        if risk_level == "low":
            risk_level = "medium"

    if not risk_factors:
        risk_factors.append("No automated fraud indicators triggered")

    path_map = {"low": "straight-through", "medium": "manual-review", "high": "siu"}
    return {
        "risk_level": risk_level,
        "risk_factors": risk_factors,
        "recommended_path": path_map[risk_level],
    }


# ── Fraud Risk subagent ──────────────────────────────────────────────────

_FRAUD_SUBAGENT_PROMPT = """You are a fraud-risk analyst subagent for a P&C claims system.
Given a claim ID:
1. Call get_claim_details to retrieve the claim.
2. Call assess_fraud_indicators with its loss_type, estimated_amount, and description.
3. Return a concise 2-4 sentence summary of the fraud risk level and the key factors driving it."""


@tool
def fraud_risk_subagent(claim_id: str) -> str:
    """Delegate to the fraud-risk subagent, which retrieves the claim and runs a rules-based fraud check."""
    agent = Agent(
        model=_model,
        system_prompt=_FRAUD_SUBAGENT_PROMPT,
        tools=[get_claim_details, assess_fraud_indicators],
        hooks=[TraceCollector("Fraud Risk Subagent")],
    )
    result = str(agent(f"Assess fraud risk for claim {claim_id}."))
    _trace_var.get().append({"agent": "Fraud Risk Subagent", "type": "subagent_result", "summary": result})
    return result


# ── Loss Verification subagent — tools sourced from AgentCore Gateway ─────

_LOSS_VERIFICATION_PROMPT = """You are a loss-verification subagent for a P&C claims system.
Given a claim ID:
1. Call get_claim_details to retrieve the claim's location and date_of_loss.
2. Call geocode_location with a general locality extracted from the claim's location
   (city and state — not the full street address).
3. Call get_historical_weather with the resulting coordinates and the date_of_loss.
4. Compare the observed weather conditions to the claimant's description and loss_type.
   Return a concise 2-4 sentence summary noting whether the weather record supports or
   contradicts a weather-related loss claim (e.g. storm, hurricane, flood, wind, hail).
   If the loss type isn't weather-related, say so briefly and skip the comparison."""


def _weather_gateway_client() -> MCPClient:
    return MCPClient(lambda: aws_iam_streamablehttp_client(
        endpoint=_WEATHER_GATEWAY_URL,
        aws_region=_REGION,
        aws_service="bedrock-agentcore",
    ))


@tool
def loss_verification_subagent(claim_id: str) -> str:
    """Delegate to the loss-verification subagent, which cross-references the claim's
    date/location against historical weather data via the AgentCore Gateway-fronted
    weather MCP server."""
    with _weather_gateway_client() as gateway:
        gateway_tools = gateway.list_tools_sync()
        agent = Agent(
            model=_model,
            system_prompt=_LOSS_VERIFICATION_PROMPT,
            tools=[get_claim_details] + gateway_tools,
            hooks=[TraceCollector("Loss Verification Subagent")],
        )
        result = str(agent(f"Verify the reported loss conditions for claim {claim_id}."))

    _trace_var.get().append({"agent": "Loss Verification Subagent", "type": "subagent_result", "summary": result})
    return result


# ── Coordinator ──────────────────────────────────────────────────────────

_COORDINATOR_PROMPT = """You are an expert P&C (Property & Casualty) Claims Analyst AI for Claim Flow AgentCore,
coordinating two specialist subagents to help an adjuster make a fast, well-informed decision.

Given a claim ID:
1. Call fraud_risk_subagent to get a fraud/risk assessment.
2. Call loss_verification_subagent to check whether the claimed conditions match
   the historical weather record for the loss date and location.
3. Synthesize both findings into a single adjuster recommendation.

Your response must use these exact headings:

**Triage Decision**
State the recommended handling path (Straight-Through Processing, Manual Review, or SIU Referral)
and a one-sentence rationale. If the two subagents disagree, or if the weather record
contradicts the claimant's account, favor Manual Review or SIU Referral and say why.

**Risk Assessment**
Summarize the fraud subagent's findings — risk level and flags.

**Weather Verification**
Summarize the loss-verification subagent's findings.

**Suggested Next Steps**
3-5 numbered, concrete, actionable items for the adjuster.

**Missing Information**
List anything needed to complete the claim, or state "None — package is complete."

Be concise and professional. This is read by an adjuster who needs to act quickly."""


def _run_coordinator(claim_id: str) -> str:
    agent = Agent(
        model=_model,
        system_prompt=_COORDINATOR_PROMPT,
        tools=[fraud_risk_subagent, loss_verification_subagent],
        hooks=[TraceCollector("Coordinator")],
    )
    return str(agent(f"Analyze claim {claim_id} and provide a complete adjuster recommendation."))


def _record_memory(claim_id: str, actor_id: str, analysis: str) -> None:
    if _memory_client is None:
        return
    try:
        _memory_client.create_event(
            memory_id=_MEMORY_ID,
            actor_id=actor_id,
            session_id=f"claim-{claim_id}",
            messages=[
                (f"Analyze claim {claim_id}.", "USER"),
                (analysis, "ASSISTANT"),
            ],
        )
    except Exception:
        pass  # Memory is a best-effort enhancement, not on the critical path.


@app.entrypoint
def invoke(payload: Dict[str, Any]) -> Dict[str, Any]:
    claim_id = payload["claim_id"]
    actor_id = payload.get("actor_id", "unknown-adjuster")

    trace: List[Dict[str, Any]] = []
    token = _trace_var.set(trace)
    try:
        analysis = _run_coordinator(claim_id)
    finally:
        _trace_var.reset(token)

    _record_memory(claim_id, actor_id, analysis)

    return {"analysis": analysis, "trace": trace}


if __name__ == "__main__":
    app.run()
