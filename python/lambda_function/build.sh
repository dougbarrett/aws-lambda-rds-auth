#!/usr/bin/env bash
# Builds lambda.zip: handler + pymysql + the shared iam_mysql_auth package + the RDS CA bundle.
set -euo pipefail
cd "$(dirname "$0")"

rm -rf build lambda.zip
mkdir -p build

# python3 -m pip, since a bare `pip` isn't always on PATH.
# --platform/--only-binary target the Lambda runtime, not the local machine (arm Mac here).
PYBIN="${PYTHON:-python3}"
"$PYBIN" -m pip install -r requirements.txt -t build --no-cache-dir \
  --platform manylinux2014_x86_64 --only-binary=:all: --python-version 3.12 2>/dev/null \
  || "$PYBIN" -m pip install -r requirements.txt -t build --no-cache-dir

cp -r ../iam_mysql_auth/iam_mysql_auth build/
cp handler.py build/

if [ -f "../certs/global-bundle.pem" ]; then
  cp ../certs/global-bundle.pem build/
else
  echo "certs/global-bundle.pem not found -- download it first:" >&2
  echo "  mkdir -p ../certs && curl -o ../certs/global-bundle.pem https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem" >&2
  exit 1
fi

(cd build && zip -rq ../lambda.zip . -x '*.pyc' -x '__pycache__/*')
echo "Built lambda.zip"
