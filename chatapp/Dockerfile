FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

RUN mkdir -p /app/instance/uploads

ENV HOST=0.0.0.0
ENV PORT=5000
ENV DEBUG=false
ENV CHAT_DATABASE_URL=sqlite:////app/instance/chat.db

EXPOSE 5000

CMD ["python", "app.py"]
