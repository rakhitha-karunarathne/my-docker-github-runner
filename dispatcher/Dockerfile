FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY dispatcher.py .
COPY web/ web/
EXPOSE 8080
# Runs as root: it needs the Docker socket to start runner containers.
CMD ["python", "-u", "/app/dispatcher.py"]
