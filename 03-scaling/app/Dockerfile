FROM scratch
COPY --chmod=0755 scaling /scaling
COPY --chmod=0644 rds-ca.pem /rds-ca.pem
USER 65532:65532
ENTRYPOINT ["/scaling"]
