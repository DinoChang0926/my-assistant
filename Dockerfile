FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1
WORKDIR /app

# Only installed if .env says so, because it adds about 300 MB
ARG CODING_AGENT=""
COPY docker/install_coding_agent.sh /tmp/
RUN sh /tmp/install_coding_agent.sh "$CODING_AGENT"

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ ./src/
COPY my-tools/ ./my-tools/

CMD ["python", "-m", "src.main"]
