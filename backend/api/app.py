import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv
# Try explicit path first, then let dotenv search upward from cwd
load_dotenv(Path(__file__).resolve().parent.parent / ".env")
load_dotenv()


from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from mangum import Mangum

from .admin_api import router as admin_router
from .claim_api import router as claim_router, public_router as claim_public_router
from .agent_api import router as agent_router, run_analysis_and_cache

app = FastAPI(title="claim-flow-agentcore")

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3000",
        "http://localhost:5173",
    ],
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(admin_router)
app.include_router(claim_router)
app.include_router(claim_public_router)
app.include_router(agent_router)

@app.get("/health")
async def health():
    return {"ok": True}

@app.get("/me")
async def me(request: Request):
    aws_event = request.scope.get("aws.event", {})
    request_context = aws_event.get("requestContext", {})
    authorizer = request_context.get("authorizer", {})

    return {
        "message": "authenticated",
        "request_context": request_context,
        "authorizer": authorizer,
    }

_mangum_handler = Mangum(app, lifespan="off")


def handler(event, context):
    # Self-invoked asynchronously (InvocationType="Event") by agent_api.py's
    # POST /agent/analyze route to run the slow multi-agent analysis outside
    # the request/response cycle — API Gateway hard-caps integration timeout
    # at 29s (edge-optimized REST APIs can't raise it at all), well short of
    # what a multi-turn agent analysis can take. This event shape never comes
    # from API Gateway, so it's safe to branch on before handing off to Mangum.
    if isinstance(event, dict) and event.get("_internal_action") == "analyze_claim":
        run_analysis_and_cache(event["claim_id"], event["actor_id"])
        return {}
    return _mangum_handler(event, context)
