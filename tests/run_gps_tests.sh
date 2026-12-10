#!/usr/bin/env bash
# Build and run the standalone MAX-M10S GPS receiver unit tests against real
# TinyGPSPlus 1.0.3 and the Stage 4 firmware's pure GPS parser headers.
#
# Environment overrides:
#   TRACKER_DIR  Path to your esp32-gps-mileage-tracker checkout
#                (default: a sibling folder next to this repo). The test reads
#                only firmware/04_trip_logger/{debug_gsv,debug_rf,debug_status,
#                gps_antenna,gps_utc,rtc_pcf8563}.h from it; none of them
#                includes secrets.h.
#   TINYGPS_DIR  TinyGPSPlus src/ folder
#                (default: ~/Documents/Arduino/libraries/TinyGPSPlus/src)
#   CXX          C++20 compiler command (default: g++, clang++, or `python -m ziglang c++`)
#   EMU_TOOLS_PYTHON Python with ziglang (default: ~/venv-emu-tools/bin/python)
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
repo_root="$(cd "$here/.." && pwd)"
build="$repo_root/build/gps_tests"
mkdir -p "$build/include"

tracker="${TRACKER_DIR:-$repo_root/../esp32-gps-mileage-tracker}"
sketch="$tracker/firmware/04_trip_logger"
if [ ! -f "$sketch/gps_antenna.h" ]; then
    echo "Tracker firmware not found at $sketch (set TRACKER_DIR to your tracker checkout)" >&2
    exit 2
fi

if [ -n "${CXX:-}" ]; then cxx=($CXX)
elif command -v g++ >/dev/null 2>&1; then cxx=(g++)
elif command -v clang++ >/dev/null 2>&1; then cxx=(clang++)
elif "${EMU_TOOLS_PYTHON:-$HOME/venv-emu-tools/bin/python}" -m ziglang version >/dev/null 2>&1; then
    cxx=("${EMU_TOOLS_PYTHON:-$HOME/venv-emu-tools/bin/python}" -m ziglang c++)
else
    echo "No C++ compiler found: set CXX or install ziglang in EMU_TOOLS_PYTHON (see README)" >&2
    exit 2
fi

tinygps="${TINYGPS_DIR:-$HOME/Documents/Arduino/libraries/TinyGPSPlus/src}"
if [ ! -f "$tinygps/TinyGPS++.cpp" ]; then
    echo "TinyGPSPlus not found at $tinygps (set TINYGPS_DIR to its src/ folder)" >&2
    exit 1
fi

# The firmware headers come from a copy, so the compiler never searches the
# sketch folder itself (where a real secrets.h may live).
mkdir -p "$build/sketch"
for h in debug_gsv.h debug_rf.h debug_status.h gps_antenna.h gps_utc.h rtc_pcf8563.h; do
    cp "$sketch/$h" "$build/sketch/$h"
done

# Minimal Arduino.h shim for compiling real TinyGPSPlus on a host PC.
cat > "$build/include/Arduino.h" <<'EOF'
#pragma once
#include <cmath>
#include <cstdint>
typedef uint8_t byte;
static constexpr double TWO_PI = 6.28318530717958647692;
inline double radians(double d) { return d * (3.14159265358979323846 / 180.0); }
inline double degrees(double r) { return r * (180.0 / 3.14159265358979323846); }
template <typename T> inline T sq(T x) { return x * x; }
uint32_t millis();
EOF

# Compile TinyGPSPlus as a system include (1.0.3 has an unannotated switch fallthrough).
printf '#include <TinyGPS++.cpp>\n' > "$build/tinygps_library.cpp"

flags=(-std=c++20 -O1 -Wall -Wextra -Werror -UNDEBUG)

echo "== Building gps_receiver.cpp"
"${cxx[@]}" "${flags[@]}" -I"$repo_root/world" \
    -c "$repo_root/world/gps_receiver.cpp" -o "$build/gps_receiver.o"

echo "== Building TinyGPSPlus"
"${cxx[@]}" "${flags[@]}" -DARDUINO=100 -I"$build/include" -isystem "$tinygps" \
    -c "$build/tinygps_library.cpp" -o "$build/tinygps_library.o"

echo "== Building test_gps_receiver"
"${cxx[@]}" "${flags[@]}" -DARDUINO=100 \
    -I"$repo_root/world" -I"$build/sketch" \
    -I"$build/include" -isystem "$tinygps" \
    "$here/test_gps_receiver.cpp" "$build/gps_receiver.o" "$build/tinygps_library.o" \
    -o "$build/test_gps_receiver.exe"

echo "== Running test_gps_receiver"
"$build/test_gps_receiver.exe" "$repo_root/routes"
