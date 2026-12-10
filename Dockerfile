FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

RUN mkdir -p /app/storage

ENV DATABASE_PATH=/app/storage/serviceapp_leads.db
ENV PYTHONUNBUFFERED=1

EXPOSE 8000

CMD ["uvicorn", "app.marketing_app:app", "--host", "0.0.0.0", "--port", "8000"]
