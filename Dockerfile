FROM python:3.11-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt && python -m pip check

COPY bot.py database.py h1_client.py platega_client.py tariffs.py ./
COPY ops/ ./ops/

CMD ["python", "bot.py"]
