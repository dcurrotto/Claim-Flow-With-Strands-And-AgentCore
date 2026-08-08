from mangum import Mangum

from weather_mcp.server import mcp


def handler(event, context):
    # mcp.streamable_http_app()'s StreamableHTTPSessionManager can only have
    # its lifespan entered once per instance, and FastMCP caches that manager
    # on `mcp` itself rather than creating a fresh one per call — but `mcp`
    # is a module-level singleton, reused across invocations in a warm Lambda
    # container, while Mangum runs a full lifespan startup/shutdown cycle on
    # every single invocation. So the manager from invocation 1 is already
    # exhausted by the time invocation 2 tries to reuse it. Force a fresh one
    # each time; this is a private attribute, but the SDK gives no public way
    # to reset it and this is the documented workaround for exactly this
    # Lambda-reuse scenario.
    mcp._session_manager = None
    app = mcp.streamable_http_app()

    # API Gateway routes this Lambda behind the /mcp-weather prefix (see
    # infrastructure/template.yaml); strip it so the app's internal routing
    # (rooted at /mcp) matches regardless of the external path.
    mangum_handler = Mangum(app, api_gateway_base_path="/mcp-weather")
    return mangum_handler(event, context)
