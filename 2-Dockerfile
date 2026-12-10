FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DATA_DIR=/data

WORKDIR /app
COPY bot.py ./

RUN mkdir -p /data
VOLUME ["/data"]

CMD ["python", "-u", "bot.py"]
