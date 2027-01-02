FROM python:3.11-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# An MCP preview runs as appuser and could chmod anything appuser owns, so appuser owns
# nothing: not even its home, where libpq looks for certificates. Temporary files go to
# /scratch, which appuser can use but not list, so previews cannot find each other.
RUN useradd -M -u 1000 appuser && \
    install -d /home/appuser && \
    install -d -g appuser -m 1730 /scratch

# Install Node.js (required for MCP preview functionality)
RUN apt-get update && apt-get upgrade -y && \
    apt-get install -y --no-install-recommends curl && \
    curl -fsSL https://deb.nodesource.com/setup_20.x | bash - && \
    apt-get install -y nodejs && \
    rm -rf /var/lib/apt/lists/*

COPY requirements.runtime.txt /app/requirements.runtime.txt
RUN pip install --no-cache-dir -r /app/requirements.runtime.txt \
    && pip install --no-cache-dir --upgrade \
    "certifi>=2026.10.19" \
    "idna>=3.15" \
    "urllib3>=2.8.0" \
    "pyasn1>=0.6.2" \
    "jaraco.context>=6.1.0" \
    "starlette>=1.3.1" \
    "anyio>=4.14.2" \
    "PyJWT>=2.15.0"

# Install uv package manager (required for Python MCP servers like AWS EKS MCP)
RUN pip install --no-cache-dir uv

# Patch setuptools' vendored wheel to fix CVE-2026-24049 (must run AFTER all pip installs)
# setuptools bundles an old wheel in _vendor/ that Trivy flags as vulnerable
RUN pip install --no-cache-dir --upgrade "wheel>=0.46.2" && \
    SITE_PKGS=$(python -c "import site; print(site.getsitepackages()[0])") && \
    rm -rf $SITE_PKGS/setuptools/_vendor/wheel-*.dist-info && \
    cp -r $SITE_PKGS/wheel $SITE_PKGS/setuptools/_vendor/ && \
    cp -r $SITE_PKGS/wheel-*.dist-info $SITE_PKGS/setuptools/_vendor/

COPY src /app/src
COPY alembic /app/alembic
COPY alembic.ini /app/alembic.ini
COPY scripts /app/scripts
COPY templates /app/templates

RUN chmod -R a+rX,go-w /app
# Fails the build if appuser owns anything.
RUN test -z "$(find / -xdev -path /proc -prune -o -user appuser -print | tee /dev/stderr)"
USER appuser

ENV PYTHONPATH=/app \
    TMPDIR=/scratch

EXPOSE 8080

CMD ["python", "-m", "uvicorn", "src.api.main:app", "--host", "0.0.0.0", "--port", "8080"]
