ARG BASE_IMAGE
FROM ${BASE_IMAGE}

LABEL org.opencontainers.image.title="CodeAtlas Python sandbox"
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /workspace
USER 65534:65534
RUN ["/usr/local/bin/python3", "-I", "-S", "-B", "-c", "import sys,json,tarfile,unittest; assert sys.version_info >= (3,12), 'Python 3.12+ required'"]
ENTRYPOINT ["/usr/local/bin/python3"]
CMD ["-I", "-S", "-B", "--version"]
