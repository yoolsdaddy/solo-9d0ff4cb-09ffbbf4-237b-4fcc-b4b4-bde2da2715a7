FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY weight_patrol ./weight_patrol
RUN python -c "from weight_patrol.api import app; from weight_patrol import supervisor, worker"

EXPOSE 8080

CMD ["uvicorn", "weight_patrol.api:app", "--host", "0.0.0.0", "--port", "8080"]
