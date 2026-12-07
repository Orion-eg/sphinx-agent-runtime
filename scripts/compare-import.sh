#!/usr/bin/env bash
# Prove the import commit carried the Muse tree without editing it.
#
#   bash scripts/compare-import.sh /path/to/sphinx-0.2.0-rc3-full.zip [import-commit]
#
# Checks the bundle's sha256, extracts sphinx/ with the standard library (no
# unzip needed), and compares it byte for byte with the tree of the import
# commit. Exit 0 means the import carried the tree exactly as received.
set -euo pipefail
BUNDLE="${1:?usage: compare-import.sh <sphinx-0.2.0-rc3-full.zip> [import-commit]}"
IMPORT_COMMIT="${2:-6145b63}"
EXPECTED_SHA="3c5cc06fd7b58b244ce57c8b25f10871e0e1b49b1ca772656e68de6b2313f7cd"
cd "$(dirname "$0")/.."

ACTUAL_SHA="$(sha256sum "$BUNDLE" | cut -d' ' -f1)"
if [ "$ACTUAL_SHA" != "$EXPECTED_SHA" ]; then
  echo "bundle sha256 mismatch: $ACTUAL_SHA (expected $EXPECTED_SHA)"
  exit 1
fi
echo "bundle sha256 ok: $ACTUAL_SHA"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
python3 - "$BUNDLE" "$TMP" <<'PY'
import sys, zipfile
zipfile.ZipFile(sys.argv[1]).extractall(sys.argv[2])
PY
mkdir -p "$TMP/import"
git archive "$IMPORT_COMMIT" | tar -x -C "$TMP/import"
diff -r "$TMP/import" "$TMP/sphinx-0.2.0-rc3-full/sphinx"
echo "IMPORT TREE BYTE-IDENTICAL to $BUNDLE (import commit $IMPORT_COMMIT)"
