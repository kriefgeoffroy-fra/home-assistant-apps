FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8 \
    PYTHONUNBUFFERED=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates tzdata \
        cups cups-client cups-filters cups-ipp-utils ghostscript poppler-utils \
        libreoffice-writer-nogui libreoffice-calc-nogui libreoffice-impress-nogui \
        fonts-liberation fonts-crosextra-carlito fonts-crosextra-caladea fonts-dejavu-core \
        python3 python3-dkim python3-pil libheif-examples \
    && rm -rf /var/lib/apt/lists/*

COPY rootfs/ /

CMD ["python3", "-u", "/opt/imprimante/imprimante.py"]
