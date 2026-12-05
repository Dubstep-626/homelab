FROM python:3.12-slim
WORKDIR /app
# CPU-only torch for speaker verification (the CUDA wheels would add ~5 GB for nothing on the M920q)
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu torch==2.5.1 torchaudio==2.5.1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY speech.py .
VOLUME /models
CMD ["python", "-u", "speech.py"]
