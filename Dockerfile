FROM registry.k8s.io/kubectl:v1.38.0 AS kubectl

FROM python:3.14-alpine
COPY --from=kubectl /bin/kubectl /usr/local/bin/kubectl
COPY LICENSE /app/
COPY gpupeek /app/gpupeek
# Any --user has to work, so nothing may depend on a home directory. kubectl caches in /tmp.
ENV PYTHONPATH=/app PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    HOME=/tmp KUBECONFIG=/kube/config KUBECACHEDIR=/tmp/kube-cache
WORKDIR /data
USER 65532:65532
EXPOSE 8794
# Python ignores SIGTERM as process 1. SIGINT is Ctrl-C, which GPUpeek handles.
STOPSIGNAL SIGINT
# Loopback inside a container is out of reach of -p. Publish to 127.0.0.1 on the host.
ENTRYPOINT ["python", "-m", "gpupeek", "--listen", "0.0.0.0", "--no-browser"]
