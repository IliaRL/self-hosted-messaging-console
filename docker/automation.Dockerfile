# One image for either automation: docker compose builds it with APP=signal or
# APP=telegram. The code itself is mounted from ./signal or ./telegram, so
# the image holds only Python, the dependencies and the supervisor.
FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
ARG APP
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp
COPY ${APP}/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements.txt && rm /tmp/requirements.txt
COPY --chmod=755 docker/supervise.sh /usr/local/bin/supervise.sh
WORKDIR /app
