FROM python:3.12-slim

WORKDIR /app

# Install dependencies
COPY pyproject.toml .
RUN pip install --no-cache-dir poetry && \
    poetry config virtualenvs.create false && \
    poetry install --only main --no-interaction --no-ansi

# Copy application code
COPY backend/ backend/
COPY frontend/ frontend/
COPY services.json services.json

EXPOSE 8080

# Start the FastAPI application (port defaults to 8080 if not set)
ENV PORT=8080
CMD sh -c "uvicorn backend.main:app --host 0.0.0.0 --port ${PORT}"
