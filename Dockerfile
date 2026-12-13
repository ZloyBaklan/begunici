FROM python:3.11-slim-trixie@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34 AS base
ENV PYTHONIOENCODING=utf-8 LANG=C.UTF-8 LC_ALL=C.UTF-8 PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

FROM base AS builder
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev libpq-dev libudev-dev libusb-1.0-0-dev
COPY requirements.txt /build/requirements.txt
RUN pip wheel --no-cache-dir --wheel-dir /wheels -r /build/requirements.txt pip==26.3.1 wheel==0.46.3

FROM base
WORKDIR /app
RUN apt-get update && apt-get upgrade -y && apt-get install -y --no-install-recommends \
    postgresql-client-17 libudev1 libusb-1.0-0 age locales \
    && sed -i '/en_US.UTF-8/s/^# //g' /etc/locale.gen && locale-gen \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -g 10001 service && useradd --no-create-home --uid 10001 --gid service service \
    && install -d -o service -g service -m 0700 /app/backups
COPY requirements.txt ./
RUN --mount=type=bind,from=builder,source=/wheels,target=/wheels \
    pip install --no-cache-dir --no-index --find-links=/wheels -r requirements.txt pip==26.3.1 wheel==0.46.3 && pip check
COPY manage.py ./
COPY begunici/ begunici/
ENV ONE_C_CATALOG_INTAKE_DIR="" ONE_C_MANUAL_LINES_FILE="" SERVE_STATIC=True STATIC_ROOT=/opt/static
RUN SECRET_KEY=build-only python manage.py collectstatic --noinput --verbosity=0
USER 10001:10001
EXPOSE 8000
CMD ["gunicorn", "begunici.wsgi:application", "--bind=0.0.0.0:8000", "--workers=2", "--threads=3", "--timeout=150", "--no-control-socket", "--forwarded-allow-ips="]
