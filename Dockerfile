FROM python:3.12-slim
WORKDIR /app
COPY requirements-server.txt .
RUN pip install --no-cache-dir -r requirements-server.txt
COPY server.py .
COPY templates templates
COPY static static
ENV PYTHONUNBUFFERED=1 BOOTH_HOST=0.0.0.0 BOOTH_DATA=/data
CMD ["python", "server.py"]
