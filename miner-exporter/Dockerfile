FROM python:3.12-slim
WORKDIR /app
COPY exporter.py .
USER nobody
CMD ["python", "-u", "exporter.py"]
