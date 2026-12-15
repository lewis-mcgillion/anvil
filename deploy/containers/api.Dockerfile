FROM python:3.12-slim
WORKDIR /app
# The server imports anvil_schema, which the SDK distribution provides and
# builds from the frozen schemas.
COPY schemas/v1 /app/schemas/v1
COPY sdk/python /app/sdk/python
COPY server /app/server
RUN pip install --no-cache-dir /app/sdk/python /app/server
USER nobody
EXPOSE 8080
CMD ["uvicorn", "anvil_server.app:app", "--app-dir", "/app/server", "--host", "0.0.0.0", "--port", "8080"]
