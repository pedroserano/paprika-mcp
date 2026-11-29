FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /srv
COPY app ./app
ENV DATA_DIR=/data SEED_DIR=/seed PORT=8080 PYTHONUNBUFFERED=1
VOLUME ["/data"]
EXPOSE 8080
USER nobody
CMD ["python", "-m", "app.main"]
