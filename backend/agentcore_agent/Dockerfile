# Built with --platform linux/arm64 (required by AgentCore Runtime).
# Build context is `backend/` so this can reuse the repository layer.
FROM public.ecr.aws/docker/library/python:3.11-slim
WORKDIR /app

COPY agentcore_agent/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY repository/ ./repository/
COPY agentcore_agent/agent.py ./agent.py

EXPOSE 8080
CMD ["opentelemetry-instrument", "python", "agent.py"]
