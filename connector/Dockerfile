FROM python:3.12.16-slim-trixie

WORKDIR /app
COPY requirements.txt .
# Every package, indirect ones included, is pinned and hashed (make connector-lock).
RUN pip install --no-cache-dir -q --require-hashes --no-deps -r requirements.txt
COPY server.py controls.py security_tools.py ./

# OAuth client registrations and tokens (encrypted at rest) live here.
ENV FASTMCP_HOME=/data
EXPOSE 8765
USER 1000:1000
CMD ["python", "server.py"]
