FROM python:3.12.16-slim-trixie

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -q -r requirements.txt
COPY server.py .

# OAuth client registrations and tokens (encrypted at rest) live here.
ENV FASTMCP_HOME=/data
EXPOSE 8765
USER 1000:1000
CMD ["python", "server.py"]
