FROM python:3.12-slim

# Set working directory
WORKDIR /app

# Set environment variables
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src

# Install system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libpq-dev \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Copy dependency definition from backend/
COPY backend/pyproject.toml backend/requirements.txt ./

# Install python dependencies
RUN pip install --no-cache-dir -r requirements.txt

# Copy application source code and scripts from backend/
COPY backend/src/ ./src/
COPY backend/scripts/ ./scripts/

# Expose default port
EXPOSE 8000

# Start Uvicorn server honoring Render's dynamic $PORT
CMD ["sh", "-c", "python -m uvicorn app.main:app --app-dir src --host 0.0.0.0 --port ${PORT:-8000}"]
