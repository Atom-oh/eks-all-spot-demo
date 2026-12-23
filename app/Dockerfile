FROM scratch
COPY --chmod=0755 app /app
COPY --chmod=0644 ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
USER 65532
ENTRYPOINT ["/app"]
