FROM python:3.12.10-slim
WORKDIR /app
COPY requirements-ai.lock ./
RUN pip install --no-cache-dir -r requirements-ai.lock && useradd --create-home --uid 10001 bank \
    && install -d -o bank -g bank /app /model-cache
COPY --chown=bank:bank . .
ARG BANKING_RELEASE=dev
ENV BANKING_RELEASE=${BANKING_RELEASE}
USER bank
