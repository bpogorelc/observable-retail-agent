# One image for the offline agent: the scenario runner and the chat.
FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/app/src \
    AGENT_MODE=offline

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY config/ config/
COPY data/ data/
COPY scenarios/ scenarios/
COPY src/ src/

RUN useradd --create-home --uid 10001 agent && mkdir -p var && chown agent var
USER agent

ENTRYPOINT ["python", "-m", "retail_agent.sim"]
CMD ["list"]
