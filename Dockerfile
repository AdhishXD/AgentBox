FROM python:3.12-slim

COPY sandbox_worker.py /opt/agentbox/worker.py
USER 65532:65532
WORKDIR /workspace
ENTRYPOINT ["/bin/sleep", "infinity"]
