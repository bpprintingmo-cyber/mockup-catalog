FROM python:3.12-slim
RUN apt-get update \
 && apt-get install -y --no-install-recommends poppler-utils \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
RUN pip install --no-cache-dir "psycopg[binary]==3.2.*"
COPY catalog_connector.py portal.py size_overrides.json ./
ENV HOST=0.0.0.0 PORT=8787
EXPOSE 8787
USER nobody
CMD ["python", "catalog_connector.py"]
