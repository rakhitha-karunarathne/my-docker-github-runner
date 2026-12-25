FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY dispatcher.py .
COPY web/ web/
# The agent's Docker clean-up keeps images with this label.
LABEL ldr.keep=true
EXPOSE 8080
# The dispatcher; the agent runs "dispatcher.py agent" from the same image. As root: the
# agent needs the Docker socket, and both use root-only key files.
CMD ["python", "-u", "/app/dispatcher.py"]
