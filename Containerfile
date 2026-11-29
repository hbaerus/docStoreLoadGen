# docStoreLoadGen - self-contained client image (amd64 + arm64)
# Base image pinned by digest (multi-arch index, resolved 2026-10-03) for reproducible builds.
# To pick up newer Debian/Python patches: update the digest, e.g. with
#   podman manifest inspect docker.io/library/python:3.12-slim   (or: skopeo inspect --raw ...)
FROM docker.io/library/python:3.12-slim@sha256:dddfd7e07f9d15aeeca61529320492139d21cac7f0070c00609243e51e4e0016

ARG TARGETARCH
ARG MONGOSH_VERSION=2.12.0

RUN apt-get update \
 && apt-get install -y --no-install-recommends curl ca-certificates tzdata \
 && case "$TARGETARCH" in amd64|"") A=x64 ;; arm64) A=arm64 ;; *) echo "unsupported arch $TARGETARCH"; exit 1 ;; esac \
 && curl -fsSL "https://downloads.mongodb.com/compass/mongosh-${MONGOSH_VERSION}-linux-${A}.tgz" \
    | tar -xz -C /opt \
 && ln -s /opt/mongosh-${MONGOSH_VERSION}-linux-${A}/bin/mongosh /usr/local/bin/mongosh \
 && apt-get purge -y curl && apt-get autoremove -y && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1
WORKDIR /kit
COPY requirements.txt .
# Diagnosis only (see mlg/diag.py): PYMONGO_VERSION replaces the pinned pymongo (MLG_PYMONGO=4.8.0 ./mlg.sh build),
# MLG_DIAG=1 turns the client-side error log on in the image (MLG_DIAG=1 ./mlg.sh build).
ARG PYMONGO_VERSION=
ARG MLG_DIAG=0
ENV MLG_DIAG=$MLG_DIAG
RUN pip install --no-cache-dir -r requirements.txt \
 && if [ -n "$PYMONGO_VERSION" ]; then pip install --no-cache-dir "pymongo==$PYMONGO_VERSION"; fi \
 && python -c "import pymongo; print('pymongo', pymongo.version)"
COPY mlg ./mlg
COPY demo ./demo

# Make the kit readable for the non-root user regardless of host file modes
# (a strict umask or a copy that produced 600/700 would otherwise give EACCES on /kit/mlg/*).
RUN chmod -R a+rX /kit \
 && useradd -m mlg && mkdir -p /kit/reports && chown mlg /kit/reports
USER mlg
ENTRYPOINT ["python", "-m", "mlg"]
CMD ["--help"]
