# Isolated re-execution runner with the example agent.
# Build from the repository root: docker build -f deploy/containers/runner.Dockerfile .
FROM python:3.12-slim AS build
RUN pip install --no-cache-dir "protobuf>=7.35,<8"
COPY deploy/containers/runner/ /opt/anvil/
COPY server/anvil_server/runner_pb2.py /opt/anvil/anvil_server/runner_pb2.py
RUN touch /opt/anvil/anvil_server/__init__.py

# Flatten onto an empty image. The supervisor refuses images whose config
# carries any environment beyond PATH, HOME, LANG and TZ, and the Python base
# image sets GPG_KEY and PYTHON_SHA256.
FROM scratch
COPY --from=build / /
ENV PATH=/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8
USER 65534:65534
CMD ["/usr/local/bin/python3", "-E", "-s", "/opt/anvil/runner.py"]
