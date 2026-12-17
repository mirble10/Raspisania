FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt ./
RUN python -m pip install -r requirements.txt

COPY app ./app
COPY bot.py ./

# Проверяем все импорты при сборке, до запуска сервиса.
RUN python -c "import bot; print('Bot dependencies OK')"

CMD ["python", "bot.py"]
