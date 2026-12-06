# Multi-stage Dockerfile for zoom-drive
# Stage 1: Build stage (if needed for future dependencies)
FROM python:3.11-slim AS builder

WORKDIR /app

# Install system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements and install Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Stage 2: Runtime stage
FROM python:3.11-slim

WORKDIR /app

# Install runtime dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# Copy Python dependencies from builder stage
COPY --from=builder /usr/local/lib/python3.11/site-packages /usr/local/lib/python3.11/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin

# Copy application code
COPY *.py ./

# Create directory for persistent state, logs, and restore journals.
# Never declare VOLUME here: an undeclared anonymous volume hides missing disk mounts.
RUN mkdir -p /app/data

# Set environment variables
ENV PYTHONUNBUFFERED=1
ENV ENABLE_HEALTH_CHECK=true
ENV HEALTH_PORT=8080
ENV DATA_DIR=/app/data

# Expose health check and webhook ports
EXPOSE 8080 8443

HEALTHCHECK --interval=30s --timeout=10s --start-period=15s --retries=3 \
    CMD sh -c 'curl -s -o /dev/null -w "%{http_code}" "http://127.0.0.1:${PORT:-${HEALTH_PORT:-8080}}/livez" | grep -q "^200$"'

# Run the bot
CMD ["python", "bot_runtime.py", "--bot"]
