FROM python:3.12-slim-trixie
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TI_WEB=1 \
    TI_DATA_DIR=/var/lib/ti/data \
    PORT=10000
WORKDIR /srv
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --uid 10001 --user-group --home-dir /var/lib/ti ti \
    && install -d -m 0700 -o ti -g ti /var/lib/ti /var/lib/ti/data \
        /run/ti-egress /run/ti-analyzer \
    && install -m 0600 -o ti -g ti /dev/null /run/ti-egress/.volume \
    && install -m 0600 -o ti -g ti /dev/null /run/ti-analyzer/.volume
COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt \
    && python -m pip check
COPY app.py media.py jobs.py providers.py resolvers.py analysis_broker.py resolver_wire.py ./
COPY static/ ./static/
USER ti:ti
EXPOSE 10000
CMD ["sh", "-c", "exec python -m uvicorn app:app --host 0.0.0.0 --port \"$PORT\" --workers 1 --limit-concurrency 64 --no-proxy-headers --no-access-log"]
