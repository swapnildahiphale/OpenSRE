FROM python:3.11-slim
WORKDIR /app
RUN pip install --no-cache-dir fastapi httpx uvicorn[standard]
COPY main.py .
USER 1000
ENV PYTHONUNBUFFERED=1
EXPOSE 8002
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8002"]