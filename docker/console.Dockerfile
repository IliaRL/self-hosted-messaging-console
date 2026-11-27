FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp CONSOLE_ROOT=/data
# ffmpeg converts voice messages recorded in the console.
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
COPY console/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements.txt && rm /tmp/requirements.txt
WORKDIR /app
COPY console/console ./console
COPY console/static ./static
# No access log: it would record every page and device that opened the console.
CMD ["uvicorn", "console.app:app", "--host", "0.0.0.0", "--port", "8765", "--no-access-log"]
