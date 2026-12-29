FROM python:3.12.9-slim

WORKDIR /app

RUN apt-get update && apt-get install -y curl && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py .
COPY schema_migrations.py .
COPY migrations ./migrations
COPY shared ./shared

CMD ["python", "-u", "main.py"]
