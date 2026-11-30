#!/bin/bash
# Builds the native pacer into native/build/ (git-ignored) and prints its hash. Never run at import or install time.
# Universal (arm64 + x86_64) when both Rust targets are installed; otherwise the host architecture only.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
out="$here/build"
export CARGO_TARGET_DIR="$out/target"
mkdir -p "$out"
cd "$here/pacer"
cargo test --release --quiet
installed="$(rustup target list --installed 2>/dev/null || true)"
libs=()
for t in aarch64-apple-darwin x86_64-apple-darwin; do
  if [[ "$installed" == *"$t"* ]]; then
    cargo build --release --target "$t" --quiet
    libs+=("$out/target/$t/release/libsparephone_pacer.dylib")
  else
    echo "note: target $t not installed; skipped" >&2
  fi
done
if [[ ${#libs[@]} -eq 0 ]]; then
  cargo build --release --quiet
  libs=("$out/target/release/libsparephone_pacer.dylib")
fi
lib="$out/libsparephone_pacer.dylib"
if [[ ${#libs[@]} -gt 1 ]]; then lipo -create "${libs[@]}" -output "$lib"; else cp "${libs[0]}" "$lib"; fi
install_name_tool -id "@rpath/libsparephone_pacer.dylib" "$lib"
codesign --force --sign - "$lib"           # ad hoc: arm64 refuses unsigned code (a release uses a real identity)
( cd "$out" && shasum -a 256 libsparephone_pacer.dylib > libsparephone_pacer.dylib.sha256 )
echo "architectures: $(lipo -archs "$lib")"
cat "$out/libsparephone_pacer.dylib.sha256"
