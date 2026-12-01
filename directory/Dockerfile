FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir psycopg2-binary
COPY directory.py ./
EXPOSE 8002
CMD ["python3", "directory.py", "--port", "8002"]