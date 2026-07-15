FROM alpine:3.21
RUN apk add --no-cache rsync
COPY entrypoint.sh /entrypoint.sh
ENTRYPOINT ["/bin/sh", "/entrypoint.sh"]
