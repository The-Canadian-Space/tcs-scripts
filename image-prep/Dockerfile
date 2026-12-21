# Pinned by digest (tcs-docs#364): the base moves only with a tested bump, never on a rebuild.
# python:3.12.16-slim (Debian 13 trixie), pulled 2026-12-21 (tcs-docs#388).
FROM python:3.12.16-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14

# libwebp + libjpeg are the only system deps Pillow needs beyond what's
# already in python:3.12-slim. Install via apt, then drop apt lists for size.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        libjpeg62-turbo \
        libwebp7 \
    && rm -rf /var/lib/apt/lists/*

# Non-root user — service binds in-network only, no need to run as root.
RUN useradd --create-home --shell /usr/sbin/nologin --uid 1000 imageprep

WORKDIR /app

# Install Python deps before copying source so docker layer cache hits on rebuilds.
# requirements.lock holds the exact tested versions (tcs-docs#364); requirements.txt keeps the ranges, which
# the weekly maintenance check builds a candidate from.
COPY requirements.txt requirements.lock /app/
RUN pip install --no-cache-dir -r requirements.lock

# App code + bundled fonts (Space Grotesk variable TTF for the /header endpoint,
# design lock: tcs-scripts#5). OFL.txt travels with the font for license compliance.
# provenance.py signs /header output with a C2PA manifest (tcs-scripts#21);
# backfill_sign.py is the one-shot re-signer for headers written before that.
COPY app.py provenance.py backfill_sign.py /app/
COPY fonts/ /app/fonts/

# Output volume mount point for /header's generated JPEGs. Owner must match the
# runtime user so writes succeed once a host bind-mount is attached.
# /app/certs is where compose mounts the C2PA signing cert + key (read-only).
# Left empty in the image on purpose: no material means signing is disabled
# and headers are written unsigned (fail-open), never a crash.
RUN mkdir -p /output /app/certs \
    && chown -R imageprep:imageprep /output /app/fonts /app/certs

USER imageprep
EXPOSE 3001

# Healthcheck wired into Docker so docker ps and compose show liveness.
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:3001/healthz', timeout=2)"

CMD ["gunicorn", "--bind", "0.0.0.0:3001", "--workers", "1", "--threads", "2", \
     "--timeout", "60", "--access-logfile", "-", "--error-logfile", "-", "app:app"]
