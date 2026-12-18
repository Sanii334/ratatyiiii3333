FROM python:3.11.18-slim@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1

COPY requirements.txt ./
RUN python -m pip install --no-cache-dir -r requirements.txt && python -m pip check

COPY bot.py database.py h1_client.py lte.py platega_client.py refunds.py tariffs.py trial_campaign.py ./
COPY vpn_provider.py xui_client.py xui_provisioning.py xui_store.py xui_readiness.py xui_inventory.py xui_revocation.py ./
COPY ops/ ./ops/

CMD ["python", "bot.py"]
