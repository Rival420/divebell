FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py checks.py ./
COPY templates ./templates
COPY static ./static

EXPOSE 5000

# 1 worker, threaded — this is a personal probe, not a fleet service.
CMD ["gunicorn", "-b", "0.0.0.0:5000", "-w", "1", "--threads", "8", \
     "--timeout", "120", "app:app"]
