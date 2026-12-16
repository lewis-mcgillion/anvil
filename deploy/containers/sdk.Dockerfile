FROM python:3.12-slim
WORKDIR /app
COPY . .
# The build context is sdk/python, which lacks the frozen schemas a wheel build
# needs, so install the runtime requirement and run the SDK from /app.
RUN pip install --no-cache-dir -r requirements.lock
USER nobody
CMD ["python", "-c", "import anvil; print(anvil.__version__)"]
