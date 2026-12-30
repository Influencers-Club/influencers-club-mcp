#!/usr/bin/env bash
# Adds the internal ic-otel wheel to the deployment package. Run by the deploy workflows
# only. This repo is public: never commit the wheel, and never put it in an Actions
# artifact or cache, which outsiders can read.
set -euo pipefail

VERSION=0.3.0
WHEEL="ic_otel-${VERSION}-py3-none-any.whl"

if [[ -z "${CODEARTIFACT_DOMAIN_OWNER:-}" ]]; then
    echo "CODEARTIFACT_DOMAIN_OWNER is not set: deploying without OpenTelemetry"
    exit 0
fi

mkdir -p vendor
aws codeartifact get-package-version-asset \
    --domain influencersclub --domain-owner "$CODEARTIFACT_DOMAIN_OWNER" \
    --repository python-internal --region eu-west-1 \
    --format pypi --package ic-otel --package-version "$VERSION" \
    --asset "$WHEEL" "vendor/$WHEEL" > /dev/null
echo "./vendor/${WHEEL}[starlette]" >> requirements.txt
