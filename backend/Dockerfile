# One image for the dashboard (api), the worker and the test runner.
FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

# Dependencies are pinned *with hashes*: pip refuses anything that doesn't
# match byte-for-byte what was reviewed (see docs/SECURITY.md).
COPY requirements.txt requirements-dev.txt ./
ARG INSTALL_DEV=false
RUN pip install --require-hashes --no-deps -r requirements.txt \
 && if [ "$INSTALL_DEV" = "true" ]; then pip install --require-hashes --no-deps -r requirements-dev.txt; fi

# Chromium for autofill, downloaded by Playwright itself (version-locked to the
# pinned playwright package), plus the system libraries and fonts it needs.
# libatomic1 first: Playwright's bundled Node.js needs it just to run the
# installer, and the slim base image doesn't ship it.
RUN apt-get update \
 && apt-get install -y --no-install-recommends libatomic1 \
 && python -m playwright install --with-deps chromium \
 && rm -rf /var/lib/apt/lists/* \
 && chmod -R a+rX /ms-playwright

RUN useradd --create-home --uid 1000 app
COPY --chown=app:app jobpilot ./jobpilot
COPY --chown=app:app tests ./tests
COPY --chown=app:app pyproject.toml ./
USER app

EXPOSE 8080
CMD ["uvicorn", "jobpilot.web.app:app", "--host", "0.0.0.0", "--port", "8080", "--proxy-headers"]
