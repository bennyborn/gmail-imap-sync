FROM python:3.14-alpine

# tzdata: honour TZ for log timestamps; ca-certificates: TLS verification
RUN apk add --no-cache tzdata ca-certificates \
 && addgroup -S -g 10001 app \
 && adduser -S -D -H -u 10001 -G app app \
 && mkdir -p /data \
 && chown app:app /data \
 && chmod 700 /data

COPY --chmod=0755 gmail_imap_sync.py /app/gmail_imap_sync.py

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DATA_DIR=/data

USER app
WORKDIR /app
VOLUME /data

HEALTHCHECK --interval=1m --timeout=10s --start-period=2m --retries=3 \
  CMD ["python", "/app/gmail_imap_sync.py", "health"]

ENTRYPOINT ["python", "/app/gmail_imap_sync.py"]
CMD ["run"]
