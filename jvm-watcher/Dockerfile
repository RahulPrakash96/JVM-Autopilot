FROM python:3.12-slim

WORKDIR /app

COPY pyproject.toml .
COPY watcher/ watcher/

RUN pip install --no-cache-dir .

COPY watch_targets.json .

ENV PROMETHEUS_URL=http://prometheus-server.prometheus-monitoring:80
ENV JVM_ANALYSER_URL=http://jvm-analyser.tools:8080
ENV ANTHROPIC_API_KEY=""
ENV LOOP_TICK_SECONDS=30
ENV DRY_RUN=false

CMD ["jvm-watcher"]
