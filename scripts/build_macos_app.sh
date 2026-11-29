#!/bin/zsh
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PACKAGE="$ROOT/macos/MontageAgent"
APP_NAME="${MONTAGE_APP_BUNDLE_NAME-Montage Agent.app}"
if [[ "$APP_NAME" != *.app || "${APP_NAME:t}" != "$APP_NAME" ]]; then
  print -u2 "MONTAGE_APP_BUNDLE_NAME must be a single .app filename"
  exit 2
fi
APP="$ROOT/dist/$APP_NAME"
BUILD="$PACKAGE/.build/release/MontageAgent"
SIGN_IDENTITY="${MONTAGE_CODESIGN_IDENTITY--}"
if [[ -z "$SIGN_IDENTITY" ]]; then
  print -u2 "MONTAGE_CODESIGN_IDENTITY must be a signing identity or '-' for ad-hoc testing"
  exit 2
fi
DIST_SIGNING="${MONTAGE_DISTRIBUTION_SIGNING-0}"
case "$DIST_SIGNING" in
  0) ;;
  1)
    DIST_IDENTITY_PREFIX="Developer ID Application: "
    DIST_IDENTITY_LABEL="${SIGN_IDENTITY#$DIST_IDENTITY_PREFIX}"
    if [[ "$SIGN_IDENTITY" != "$DIST_IDENTITY_PREFIX"* ||
          "$DIST_IDENTITY_LABEL" != *[![:space:]]* ]]; then
      print -u2 "distribution signing requires an explicit Developer ID Application identity"
      exit 2
    fi
    ;;
  *)
    print -u2 "MONTAGE_DISTRIBUTION_SIGNING must be 0 or 1, got: '$DIST_SIGNING'"
    exit 2
    ;;
esac

SWIFT_FLAGS=()
case "${MONTAGE_SWIFT_DISABLE_SANDBOX-0}" in
  0) ;;
  1) SWIFT_FLAGS+=(--disable-sandbox) ;;
  *)
    print -u2 "MONTAGE_SWIFT_DISABLE_SANDBOX must be 0 or 1, got: '${MONTAGE_SWIFT_DISABLE_SANDBOX-}'"
    exit 2
    ;;
esac

swift build -c release --package-path "$PACKAGE" "${SWIFT_FLAGS[@]}"

mkdir -p "$ROOT/dist"
if [[ -L "$APP" || ( -e "$APP" && ! -d "$APP" ) ]]; then
  print -u2 "refusing to replace an unsafe app bundle path: $APP"
  exit 2
fi
STAGING="$(mktemp -d "$ROOT/dist/.montage-agent-build.XXXXXX")"
STAGED_APP="$STAGING/Montage Agent.app"
mkdir -p "$STAGED_APP/Contents/MacOS" "$STAGED_APP/Contents/Resources/bridge/scripts"
cp "$BUILD" "$STAGED_APP/Contents/MacOS/MontageAgent"
cp "$PACKAGE/Resources/Info.plist" "$STAGED_APP/Contents/Info.plist"
for LANGUAGE in en zh-Hans; do
  mkdir -p "$STAGED_APP/Contents/Resources/$LANGUAGE.lproj"
  cp "$PACKAGE/Resources/$LANGUAGE.lproj/"*.strings "$STAGED_APP/Contents/Resources/$LANGUAGE.lproj/"
done
# The bundled bridge remains under Resources/bridge/scripts, so its existing
# parents[1]/scripts imports resolve without a checkout-specific path.
BRIDGE_SCRIPTS="$STAGED_APP/Contents/Resources/bridge/scripts"
RUNTIME_MANIFEST="$ROOT/packaging/macos-runtime-files.txt"
if [[ ! -f "$RUNTIME_MANIFEST" ]]; then
  print -u2 "missing runtime manifest: $RUNTIME_MANIFEST"
  exit 2
fi
while IFS= read -r REL || [[ -n "$REL" ]]; do
  [[ -z "$REL" || "$REL" == \#* ]] && continue
  if [[ "$REL" == /* || "$REL" == *".."* || "$REL" != scripts/* ]]; then
    print -u2 "invalid runtime manifest entry: $REL"
    exit 2
  fi
  SRC_FILE="$ROOT/$REL"
  if [[ ! -f "$SRC_FILE" ]]; then
    print -u2 "missing runtime file: $REL"
    exit 2
  fi
  DEST_REL="${REL#scripts/}"
  mkdir -p "$BRIDGE_SCRIPTS/$(dirname "$DEST_REL")"
  cp -p "$SRC_FILE" "$BRIDGE_SCRIPTS/$DEST_REL"
done < "$RUNTIME_MANIFEST"
# Closed checksum-pinned Node codec closure; never copy arbitrary node_modules.
python3 - "$ROOT" "$STAGED_APP/Contents/Resources/bridge" <<'PYCODE'
import hashlib, json, pathlib, shutil, sys
root, destination = map(pathlib.Path, sys.argv[1:])
seen = {}
for manifest_name, expected_format in (("macos-source-color-codec.json", "montage-source-color-codec-closure-1"),
                                       ("macos-offline-drx-codec.json", "montage-offline-drx-codec-closure-1")):
    manifest = json.loads((root / "packaging" / manifest_name).read_text())
    if manifest.get("format") != expected_format:
        raise SystemExit("invalid codec closure manifest")
    for row in manifest["files"]:
        relative = pathlib.PurePosixPath(row["path"])
        if relative.is_absolute() or ".." in relative.parts or not str(relative).startswith("vendor/davinci-resolve-mcp/"):
            raise SystemExit("invalid codec closure path")
        if str(relative) in seen and seen[str(relative)] != row["sha256"]:
            raise SystemExit("conflicting codec closure checksum")
        seen[str(relative)] = row["sha256"]
        source = root / relative
        if any(parent.is_symlink() for parent in [source, *source.parents] if parent != root and root in parent.parents):
            raise SystemExit("codec closure must not traverse symlinks")
        if not source.is_file() or hashlib.sha256(source.read_bytes()).hexdigest() != row["sha256"]:
            raise SystemExit("codec closure checksum mismatch")
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
# Only a native-accepted closed registry may enter an App bundle.
registry = destination / 'scripts/resources/source-color/native-cst-v2'
if registry.exists():
    sys.path.insert(0, str(root))
    from scripts.source_color_registry import load_verified_recipe, PROFILES
    for profile in PROFILES:
        load_verified_recipe(profile, registry_root=registry.resolve())
PYCODE
CACHE_HITS="$(find "$BRIDGE_SCRIPTS" \( -name '__pycache__' -o -name '*.pyc' -o -name '*.pyo' \) -print)"
if [[ -n "$CACHE_HITS" ]]; then
  print -u2 "refusing to sign staged app: Python cache artifacts in bridge scripts:"
  print -u2 -- "$CACHE_HITS"
  exit 2
fi
cp -R "$ROOT/contracts" "$STAGED_APP/Contents/Resources/bridge/contracts"
LICENSE_MANIFEST="$ROOT/packaging/app-license-files.txt"
LICENSE_ROOT="$STAGED_APP/Contents/Resources/licenses"
if [[ ! -f "$LICENSE_MANIFEST" ]]; then
  print -u2 "missing App license manifest: $LICENSE_MANIFEST"
  exit 2
fi
mkdir -p "$LICENSE_ROOT"
while IFS= read -r REL || [[ -n "$REL" ]]; do
  [[ -z "$REL" || "$REL" == \#* ]] && continue
  if [[ "$REL" == /* || "$REL" == *".."* ]]; then
    print -u2 "invalid App license manifest entry: $REL"
    exit 2
  fi
  SRC_FILE="$ROOT/$REL"
  if [[ ! -f "$SRC_FILE" || -L "$SRC_FILE" ]]; then
    print -u2 "missing or redirected App license file: $REL"
    exit 2
  fi
  mkdir -p "$LICENSE_ROOT/$(dirname "$REL")"
  cp -p "$SRC_FILE" "$LICENSE_ROOT/$REL"
done < "$LICENSE_MANIFEST"
cp -p "$LICENSE_MANIFEST" "$LICENSE_ROOT/APP_LICENSE_FILES.txt"
chmod +x "$STAGED_APP/Contents/MacOS/MontageAgent"
CODESIGN_ARGS=(--force --deep)
if [[ "$DIST_SIGNING" == 1 ]]; then
  CODESIGN_ARGS+=(--options runtime --timestamp)
fi
CODESIGN_ARGS+=(--sign "$SIGN_IDENTITY")
codesign "${CODESIGN_ARGS[@]}" "$STAGED_APP"
codesign --verify --deep --strict "$STAGED_APP"
if [[ "$DIST_SIGNING" == 1 ]]; then
  SIGN_DETAILS="$(codesign -d --verbose=4 "$STAGED_APP" 2>&1)"
  if ! print -r -- "$SIGN_DETAILS" | grep -q '^Authority=Developer ID Application:'; then
    print -u2 "distribution signature readback is not Developer ID Application"
    exit 2
  fi
  if ! print -r -- "$SIGN_DETAILS" | grep -q '^CodeDirectory .*flags=.*runtime'; then
    print -u2 "distribution signature readback is missing Hardened Runtime"
    exit 2
  fi
  if ! print -r -- "$SIGN_DETAILS" | grep -q '^Timestamp='; then
    print -u2 "distribution signature readback is missing a secure timestamp"
    exit 2
  fi
fi

if [[ -d "$APP" ]]; then
  BACKUP="$ROOT/dist/$APP_NAME.previous.$(date +%Y%m%d%H%M%S)"
  mv "$APP" "$BACKUP"
fi
mv "$STAGED_APP" "$APP"
codesign --verify --deep --strict "$APP"
if [[ "$SIGN_IDENTITY" == - ]]; then
  print -u2 "Ad-hoc test build: its code identity changes after rebuilding; existing file grants may need renewal."
fi
print -r -- "$APP"
