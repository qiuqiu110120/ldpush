FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt
COPY monitor.py /app/monitor.py

RUN groupadd --system monitor && useradd --system --gid monitor --no-create-home monitor \
    && mkdir -p /data \
    && chown monitor:monitor /data

USER monitor
VOLUME ["/data"]

HEALTHCHECK --interval=1m --timeout=10s --start-period=45s --retries=3 \
    CMD ["python", "/app/monitor.py", "--healthcheck"]

CMD ["python", "/app/monitor.py"]
