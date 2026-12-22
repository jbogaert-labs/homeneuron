#!/usr/bin/env bash
# Build an offline release bundle: source + wheels for Python 3.11-3.14 (Linux x86_64 and aarch64).
# The third-party versions and their hashes are fixed in deploy/requirements-bundle.txt. To update that file:
#   uv pip compile pyproject.toml --universal --generate-hashes --python-version 3.11 --no-header -o deploy/requirements-bundle.txt
# Output: dist/lokale-ai-bundle-<version>.tar.gz and .sha256
set -euo pipefail
cd "$(dirname "$0")/.."
VERSION="$(python3 -c "import re;print(re.search(r'__version__ = \"([^\"]+)\"', open('lokaleai/__init__.py').read()).group(1))")"
NAME="lokale-ai-$VERSION"
OUT="dist/$NAME"
rm -rf "$OUT" && mkdir -p "$OUT/wheels"
python3 -m pip wheel --quiet --no-deps --wheel-dir "$OUT/wheels" .
for py in 311 312 313 314; do
  for plat in manylinux2014_x86_64 manylinux2014_aarch64; do
    python3 -m pip download --quiet --only-binary=:all: --no-deps --require-hashes --python-version "$py" --platform "$plat" \
      --dest "$OUT/wheels" -r deploy/requirements-bundle.txt
  done
done
cp -a lokaleai deploy README.md README.nl.md LICENSE CHANGELOG.md "$OUT/"
find "$OUT" -name __pycache__ -prune -exec rm -rf {} +
tar -C dist -czf "dist/lokale-ai-bundle-$VERSION.tar.gz" "$NAME"
(cd dist && sha256sum "lokale-ai-bundle-$VERSION.tar.gz" > "lokale-ai-bundle-$VERSION.tar.gz.sha256")
echo "dist/lokale-ai-bundle-$VERSION.tar.gz"
