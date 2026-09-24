# The image for the read-only browse tool (M3): Microsoft's Playwright image (browsers and system libraries)
# plus the pinned Playwright Python package, which that image does not include.
# Built automatically by `uv run ao docker-check` when missing.
FROM mcr.microsoft.com/playwright/python:v1.63.0-noble
RUN pip install --no-cache-dir --break-system-packages playwright==1.63.0
USER pwuser
WORKDIR /work
