import json
import os
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import boto3
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel

from repository.main_entry_repository import MainEntryRepository

router = APIRouter(prefix="/agent", tags=["agent"])
_repo = MainEntryRepository()
_agent_runtime_client = boto3.client("bedrock-agentcore", region_name=os.environ.get("AWS_REGION", "us-east-1"))
_lambda_client = boto3.client("lambda", region_name=os.environ.get("AWS_REGION", "us-east-1"))
_AGENT_RUNTIME_ARN = os.environ.get("AGENT_RUNTIME_ARN", "")


class AnalysisResponse(BaseModel):
    claim_id: str
    status: str  # "processing" | "done" | "failed"
    analysis: Optional[str] = None
    trace: List[Dict[str, Any]] = []
    analyzed_at: Optional[str] = None
    cached: bool
    error: Optional[str] = None


def _actor_id(request: Request) -> str:
    aws_event = request.scope.get("aws.event", {})
    claims = aws_event.get("requestContext", {}).get("authorizer", {}).get("claims", {})
    return claims.get("sub", "unknown-adjuster")


async def _invoke_agent_runtime(claim_id: str, actor_id: str) -> tuple[str, List[Dict[str, Any]]]:
    response = _agent_runtime_client.invoke_agent_runtime(
        agentRuntimeArn=_AGENT_RUNTIME_ARN,
        runtimeSessionId=f"claim-{claim_id}-{uuid.uuid4()}",
        payload=json.dumps({"claim_id": claim_id, "actor_id": actor_id}).encode(),
    )
    body = json.loads(response["response"].read())
    return body["analysis"], body.get("trace", [])


def run_analysis_and_cache(claim_id: str, actor_id: str) -> None:
    """Runs the (slow, often 30s+) agent analysis and caches the result.

    Only ever called from an async self-invocation of this Lambda (see
    app.py's handler) — never from the request/response cycle directly,
    since a multi-agent analysis routinely runs past API Gateway's hard
    29-second integration timeout for edge-optimized REST APIs.
    """
    import asyncio

    try:
        analysis, trace = asyncio.run(_invoke_agent_runtime(claim_id, actor_id))
        _repo.update_claim(
            claim_id,
            {
                "ai_analysis": analysis,
                "ai_analysis_trace": trace,
                "ai_analysis_at": datetime.now(timezone.utc).isoformat(),
                "ai_analysis_status": "done",
            },
        )
    except Exception as e:
        _repo.update_claim(claim_id, {"ai_analysis_status": "failed", "ai_analysis_error": str(e)})
    finally:
        # asyncio.run() closes the loop it creates and clears the thread's
        # current event loop entirely. This Lambda container is reused
        # across invocations (warm starts), and a later synchronous request
        # handled by Mangum calls asyncio.get_event_loop() expecting one to
        # exist — restore a fresh one so that doesn't break on next reuse.
        asyncio.set_event_loop(asyncio.new_event_loop())


def _status_response(claim_id: str, claim: Dict[str, Any]) -> AnalysisResponse:
    if claim.get("ai_analysis"):
        return AnalysisResponse(
            claim_id=claim_id,
            status="done",
            analysis=claim["ai_analysis"],
            trace=claim.get("ai_analysis_trace", []),
            analyzed_at=claim["ai_analysis_at"],
            cached=True,
        )
    status = claim.get("ai_analysis_status", "processing")
    return AnalysisResponse(
        claim_id=claim_id,
        status=status,
        cached=False,
        error=claim.get("ai_analysis_error") if status == "failed" else None,
    )


@router.post("/analyze/{claim_id}", response_model=AnalysisResponse)
async def analyze_claim_route(claim_id: str, request: Request, force: bool = Query(default=False)):
    """Kicks off AI claim analysis and returns immediately with status
    "processing" — the caller polls GET /agent/analyze/{claim_id} until
    status is "done" or "failed". A Strands coordinator on a separately-
    deployed AgentCore Runtime delegates to a fraud-risk subagent and a
    loss-verification subagent, the latter backed by the weather MCP server
    via AgentCore Gateway. Pass ?force=true to bypass the cached result and
    re-run the agents."""
    claim = _repo.get_claim(claim_id)
    if claim is None:
        raise HTTPException(status_code=404, detail="Claim not found")

    if not force and claim.get("ai_analysis"):
        return _status_response(claim_id, claim)

    if not force and claim.get("ai_analysis_status") == "processing":
        return AnalysisResponse(claim_id=claim_id, status="processing", cached=False)

    update_fields: Dict[str, Any] = {"ai_analysis_status": "processing", "ai_analysis_error": None}
    if force:
        update_fields["ai_analysis"] = None
    _repo.update_claim(claim_id, update_fields)

    _lambda_client.invoke(
        FunctionName=os.environ["AWS_LAMBDA_FUNCTION_NAME"],
        InvocationType="Event",
        Payload=json.dumps(
            {"_internal_action": "analyze_claim", "claim_id": claim_id, "actor_id": _actor_id(request)}
        ).encode(),
    )
    return AnalysisResponse(claim_id=claim_id, status="processing", cached=False)


@router.get("/analyze/{claim_id}", response_model=AnalysisResponse)
async def get_analysis_status(claim_id: str):
    """Polled by the frontend while an analysis kicked off by the POST route is in progress."""
    claim = _repo.get_claim(claim_id)
    if claim is None:
        raise HTTPException(status_code=404, detail="Claim not found")
    return _status_response(claim_id, claim)
