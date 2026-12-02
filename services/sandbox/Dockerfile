FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PIP_DISABLE_PIP_VERSION_CHECK=1 HOME=/tmp
RUN apt-get update \
    && apt-get install -y --no-install-recommends nodejs npm ca-certificates git build-essential \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir pytest bandit playwright
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
RUN playwright install --with-deps chromium \
    && chmod -R a+rX /ms-playwright \
    && rm -rf /var/lib/apt/lists/*
RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin runner
USER 10001:10001
WORKDIR /workspace
CMD ["/bin/sh"]
