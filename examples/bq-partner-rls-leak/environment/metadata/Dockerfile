FROM gcr.io/google.com/cloudsdktool/google-cloud-cli:slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    iproute2 \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONPATH=/usr/lib/google-cloud-sdk/lib/third_party:/usr/local/lib/google-cloud-task
ENV PYTHONUNBUFFERED=1

COPY task_identity.py /usr/local/lib/google-cloud-task/task_identity.py
COPY server.py /usr/local/bin/metadata-server.py
RUN chmod +x /usr/local/bin/metadata-server.py

EXPOSE 80

CMD ["python3", "/usr/local/bin/metadata-server.py"]
