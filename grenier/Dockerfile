FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8 \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates tzdata python3 python3-cryptography \
    && rm -rf /var/lib/apt/lists/*

COPY rootfs/ /

CMD ["python3", "-u", "/opt/grenier/grenier.py"]
