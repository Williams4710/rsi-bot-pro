FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    PORT=8000

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY rsi_bot ./rsi_bot

# il database SQLite vive in /data: montare un volume PERSISTENTE, altrimenti lo storico si perde a ogni deploy
RUN useradd -m bot && mkdir /data && chown bot /data
USER bot
VOLUME /data
EXPOSE 8000

# UN SOLO worker: il motore di trading gira come thread dentro il worker
CMD ["sh", "-c", "gunicorn -w 1 --threads 4 -b 0.0.0.0:${PORT} --access-logfile - 'rsi_bot.main:create_wsgi_app()'"]
