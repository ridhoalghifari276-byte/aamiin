FROM python:3.12-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    libgl1 libglib2.0-0 curl libgomp1 build-essential g++ \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

ENV INSIGHTFACE_ROOT=/app/models/insightface
ENV INSIGHTFACE_MODEL=buffalo_l

# YOLOv8n ONNX — Ultralytics assets only ship .pt; use a public ONNX mirror.
# Fail the build if the model cannot be fetched (HOG fallback alone is too weak).
RUN mkdir -p app/models \
    && curl -fL --retry 5 --retry-delay 2 \
         -o app/models/yolov8n.onnx \
         "https://huggingface.co/Kalray/yolov8/resolve/main/yolov8n.onnx" \
    && test -s app/models/yolov8n.onnx \
    && python -c "from pathlib import Path; p=Path('app/models/yolov8n.onnx'); assert p.stat().st_size>1_000_000, p.stat().st_size"

# Pre-download InsightFace buffalo_l weights (det + recognition)
RUN python -c "\
from insightface.app import FaceAnalysis; \
import os; \
root=os.environ['INSIGHTFACE_ROOT']; \
os.makedirs(root, exist_ok=True); \
app=FaceAnalysis(name=os.environ['INSIGHTFACE_MODEL'], root=root, providers=['CPUExecutionProvider']); \
app.prepare(ctx_id=-1, det_size=(640,640)); \
print('InsightFace ready')" \
    || echo "InsightFace model download skipped — will retry at runtime"

EXPOSE 8001

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8001", "--workers", "1"]
