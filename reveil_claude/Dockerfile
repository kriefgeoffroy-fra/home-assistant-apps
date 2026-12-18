FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8 \
    PYTHONUNBUFFERED=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates tzdata python3 \
    && rm -rf /var/lib/apt/lists/*

COPY rootfs/ /

CMD ["python3", "-u", "/opt/reveil/reveil.py"]
