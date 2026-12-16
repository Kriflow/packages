# The Compose `chatterbox` profile (CPU wheels, slow but whole) and `chatterbox-gpu` (TORCH=cu124,
# an NVIDIA GPU). On a Mac run it natively instead (../README.md) so it gets the Apple GPU.
FROM python:3.12-slim
ARG TORCH=cpu
# OpenMP, which CTranslate2 (faster-whisper) loads
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 \
  && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /usr/local/bin/
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy HF_HOME=/models
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project --extra "$TORCH"
COPY server.py wordmatch.py ./
# faster-whisper's CTranslate2 finds CUDA's cuBLAS and cuDNN in the cu124 torch wheels' nvidia
# packages (absent from the CPU image, which then runs Whisper on the CPU).
ENV LD_LIBRARY_PATH=/app/.venv/lib/python3.12/site-packages/nvidia/cublas/lib:/app/.venv/lib/python3.12/site-packages/nvidia/cudnn/lib
EXPOSE 8881
CMD ["/app/.venv/bin/uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8881"]
