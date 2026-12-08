FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1
RUN pip install --no-cache-dir "websockets>=14"
WORKDIR /app
# --chmod: host file permissions (often 600) would otherwise stop the nobody user reading the code
COPY --chmod=0644 server.py client.py ./
USER nobody
