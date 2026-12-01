FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir redis Pillow
COPY src/frontend.py ./
EXPOSE 8080
CMD ["python3", "frontend.py", "--port", "8080"]