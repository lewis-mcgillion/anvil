FROM python:3.12-slim
WORKDIR /app
COPY . .
RUN pip install --no-cache-dir .
USER nobody
CMD ["python", "-c", "import anvil; print(anvil.__version__)"]
