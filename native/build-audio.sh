#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p .build
binary="$(mktemp .build/audio-capture.XXXXXX)"
trap 'rm -f "$binary"' EXIT
xcrun swiftc -O -swift-version 5 -module-cache-path .build/module-cache \
  -target "$(uname -m)-apple-macos26.0" audio_capture.swift \
  -Xlinker -sectcreate -Xlinker __TEXT -Xlinker __info_plist -Xlinker permission-info.plist \
  -o "$binary"
chmod 755 "$binary"
codesign --force --sign - --identifier dev.bongballe.10xEng.audio-capture "$binary"
mv -f "$binary" .build/audio-capture
.build/audio-capture --version
xcrun swiftc -O -swift-version 5 -module-cache-path .build/module-cache \
  -emit-library permission-check.swift -o .build/permission-check.dylib
codesign --force --sign - --identifier dev.bongballe.10xEng.permission-check .build/permission-check.dylib
