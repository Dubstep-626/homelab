FROM python:3.15-slim
RUN pip install --no-cache-dir aiohttp
WORKDIR /app
COPY app.py .
RUN mkdir /data && chown 1000:1000 /data
USER 1000:1000
CMD ["python", "-u", "app.py"]
