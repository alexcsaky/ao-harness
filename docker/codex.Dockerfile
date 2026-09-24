# The image for Codex runs in client jobs (M3): the job image plus a pinned Codex CLI.
# Built by `uv run ao docker-check --build-codex`. No keys are baked in; the proxy injects the OpenAI key.
FROM python:3.12-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends nodejs npm ca-certificates git \
 && npm install -g @openai/codex@0.156.1 \
 && apt-get purge -y npm && apt-get autoremove -y && rm -rf /var/lib/apt/lists/* /root/.npm
ENV CODEX_HOME=/tmp/codex-home
WORKDIR /work
