# OpenSearch with the S3 repository plugin and without the plugins the sample does not use: a fresh Spot node starts faster.
FROM opensearchproject/opensearch:3.10.1
RUN set -e; cd /usr/share/opensearch/plugins; for p in *; do [ "$p" = opensearch-security ] || rm -rf "$p"; done; \
    cd ..; bin/opensearch-plugin install --batch repository-s3 >/dev/null; \
    [ "$(bin/opensearch-plugin list | tr '\n' ' ')" = "opensearch-security repository-s3 " ]
