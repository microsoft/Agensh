# Package the shared-context API; MySQL state is provided by the Compose stack.

# The sources this image is built from, recorded for the launcher's check that it is current
# (pbench_source_manifest in tasks/programbench/scripts/lib_pbench_images.sh lists a checkout the same way).
FROM python:3.13-slim AS sources
WORKDIR /sources
COPY Dockerfile requirements.txt *.py ./
RUN find . -type f | sed 's|^\./||' | LC_ALL=C sort | while IFS= read -r f; do sha256sum "$f"; done > /source.sha256

FROM python:3.13-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt
COPY shared_lessons.py verifier.py unfold.py gquery.py main.py /app/
COPY --from=sources /source.sha256 /opt/agensh-source.sha256
EXPOSE 8660
CMD ["python", "/app/main.py"]
