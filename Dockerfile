FROM python:3.15-slim AS base

# CI passes the ISO week, so the first build of each week takes new OS and
# Python package updates instead of reusing cached layers.
ARG SECURITY_REFRESH=none

# Install system dependencies (ffmpeg for ffprobe, curl, git)
RUN echo "security refresh: $SECURITY_REFRESH" && apt-get update && apt-get upgrade -y && apt-get install -y --no-install-recommends \
    ffmpeg \
    curl \
    git \
    build-essential \
    libpq-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip 'setuptools>=78.1.1' && \
    pip install --no-cache-dir -r requirements.txt

# Copy application source code
COPY media_manager/ media_manager/
COPY main.py .

# Create non-root user. /config must exist and belong to it: a new named volume
# mounted there copies this ownership (otherwise it is root-owned).
RUN useradd -m -u 1000 appuser && \
    mkdir -p /config && \
    chown -R appuser:appuser /app /config

USER appuser

EXPOSE 8088

ENV PYTHONUNBUFFERED=1

CMD ["python3", "main.py", "serve", "--host", "0.0.0.0", "--port", "8088"]
