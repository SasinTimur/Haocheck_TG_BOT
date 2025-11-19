FROM python:3.11-slim

# Необязательные оптимизации: обновить пакеты и поставить зависимости для aiohttp, если нужно
RUN apt-get update && apt-get install -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Сначала зависимости
COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

# Потом остальной код
COPY . .

# По умолчанию запускаем бота
CMD ["python", "main.py"]
