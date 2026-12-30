# Code Factory egress proxy (brief 02 WS-P 3): a standard-library Python HTTP/CONNECT proxy with a host allow-list.
# Build: sandbox-image/egress-proxy/build.sh   (tag codefactory-egress-proxy:local, what DockerSandboxProvider uses)
FROM python:3.12-alpine
# The base image is rebuilt less often than its packages are fixed.
RUN apk upgrade --no-cache && adduser -D -H -u 10001 proxy
COPY proxy.py /opt/egress/proxy.py
USER 10001
EXPOSE 3128
ENTRYPOINT ["python", "-u", "/opt/egress/proxy.py"]
