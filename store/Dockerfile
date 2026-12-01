FROM python:3.12-slim
WORKDIR /app
COPY src/haystack_store.py src/server.py ./
# Create the volume directory inside the container
RUN mkdir -p /data
EXPOSE 8001
CMD ["python3", "server.py", "--volume", "/data/vol.hay", "--port", "8001"]