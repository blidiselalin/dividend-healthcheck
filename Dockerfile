FROM python:3.12-slim-bookworm

ARG DIVIDENDSCOPE_VERSION=0.1.0-alpha.1
LABEL org.opencontainers.image.title="DividendScope" \
      org.opencontainers.image.version="${DIVIDENDSCOPE_VERSION}" \
      org.opencontainers.image.description="Dividend portfolio monitoring and research alpha"

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential curl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN python -m pip install --no-cache-dir --upgrade 'pip>=26.2' \
    && python -m pip install --no-cache-dir -r requirements.txt

COPY . .

ENV DIVIDENDSCOPE_VERSION=${DIVIDENDSCOPE_VERSION}
ENV DIVIDENDSCOPE_DATA_DIR=/data
ENV DIVIDENDSCOPE_LOG_LEVEL=INFO
ENV PYTHONUNBUFFERED=1
ENV STREAMLIT_BROWSER_GATHER_USAGE_STATS=false

EXPOSE 8501

HEALTHCHECK --interval=30s --timeout=10s --start-period=120s --retries=3 \
    CMD curl -f http://127.0.0.1:8501/_stcore/health || exit 1

COPY scripts/docker-entrypoint.sh /docker-entrypoint.sh
RUN chmod +x /docker-entrypoint.sh

ENTRYPOINT ["/docker-entrypoint.sh"]
CMD ["streamlit", "run", "app.py", "--server.port=8501", "--server.address=0.0.0.0", "--server.headless=true", "--browser.gatherUsageStats=false"]
