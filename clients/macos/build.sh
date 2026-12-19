#!/bin/bash
# Builds "Meeting Recorder.app" (universal: Apple Silicon + Intel, ad-hoc signed) and a zip for
# download. Runs on any Mac with Xcode or the Command Line Tools — e.g. the Mac Studio:
#   bash clients/macos/build.sh [<output dir>]      (default: clients/macos/dist)
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
src="$here/MeetingRecorder"
out="${1:-$here/dist}"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
app="$work/Meeting Recorder.app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources" "$out"
cp "$src/Info.plist" "$app/Contents/Info.plist"

for arch in arm64 x86_64; do
  xcrun --sdk macosx swiftc -O -target "$arch-apple-macos14.4" -module-cache-path "$work/mc-$arch" \
    -framework AppKit -framework AVFoundation -framework CoreAudio -framework AudioToolbox \
    -o "$work/MeetingRecorder-$arch" "$src/main.swift"
done
lipo -create -output "$app/Contents/MacOS/MeetingRecorder" "$work/MeetingRecorder-arm64" "$work/MeetingRecorder-x86_64"

# app icon: the same red recording dot as on Windows, drawn with sips-friendly PNGs
if command -v /usr/bin/python3 >/dev/null; then
  iconset="$work/AppIcon.iconset"; mkdir -p "$iconset"
  /usr/bin/python3 - "$iconset" <<'EOF' || true
import struct, sys, zlib, math
def png(n):
    px = bytearray()
    c, ring, dot = n / 2, n * 0.34, n * 0.24
    for y in range(n):
        px.append(0)
        for x in range(n):
            d = math.hypot(x + 0.5 - c, y + 0.5 - c)
            if d <= dot: px += bytes((225, 55, 55, 255))
            elif abs(d - ring) <= max(1, n * 0.025): px += bytes((240, 240, 240, 255))
            elif d <= c - n * 0.04: px += bytes((32, 36, 44, 255))
            else: px += bytes((0, 0, 0, 0))
    raw = zlib.compress(bytes(px), 9)
    ch = lambda t, d: struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xffffffff)
    return b"\x89PNG\r\n\x1a\n" + ch(b"IHDR", struct.pack(">IIBBBBB", n, n, 8, 6, 0, 0, 0)) + ch(b"IDAT", raw) + ch(b"IEND", b"")
for s in (16, 32, 128, 256, 512):
    open(f"{sys.argv[1]}/icon_{s}x{s}.png", "wb").write(png(s))
    open(f"{sys.argv[1]}/icon_{s}x{s}@2x.png", "wb").write(png(s * 2))
EOF
  iconutil -c icns -o "$app/Contents/Resources/AppIcon.icns" "$iconset" 2>/dev/null || echo "(no icon — iconutil failed)"
fi

codesign -s - --force --deep "$app"
version=$(/usr/libexec/PlistBuddy -c "Print CFBundleShortVersionString" "$app/Contents/Info.plist")
rm -rf "$out/Meeting Recorder.app"
cp -R "$app" "$out/"
( cd "$out" && rm -f MeetingRecorder-mac.zip && ditto -c -k --keepParent "Meeting Recorder.app" MeetingRecorder-mac.zip )
echo "built Meeting Recorder $version → $out/MeetingRecorder-mac.zip ($(du -h "$out/MeetingRecorder-mac.zip" | cut -f1))"
lipo -info "$out/Meeting Recorder.app/Contents/MacOS/MeetingRecorder"
