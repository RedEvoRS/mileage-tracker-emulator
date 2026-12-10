#!/usr/bin/env bash
# Build and run the SH1106 OLED panel tests against the real U8g2 C core.
#
# Environment overrides:
#   U8G2_DIR  Path to the U8g2 library root (default: ~/Documents/Arduino/libraries/U8g2)
#   CXX       C++20 compiler command (default: g++, clang++, or `python -m ziglang c++`)
#   CC        C compiler command (derived from CXX when unset)
#   PYTHON    Python interpreter for PNG zlib validation (optional; default: python/python3)
set -euo pipefail

here="$(cd "$(dirname "$0")" && pwd)"
repo_root="$(cd "$here/.." && pwd)"
build="$repo_root/build"
u8g2="${U8G2_DIR:-$HOME/Documents/Arduino/libraries/U8g2}"

if [ ! -f "$u8g2/src/clib/u8g2.h" ] || [ ! -f "$u8g2/src/clib/u8g2_fonts.c" ]; then
    echo "ERROR: U8g2 library not found at $u8g2 (set U8G2_DIR to the U8g2 library root)" >&2
    exit 2
fi

if [ -n "${CXX:-}" ]; then
    cxx=($CXX)
elif command -v g++ >/dev/null 2>&1; then
    cxx=(g++)
elif command -v clang++ >/dev/null 2>&1; then
    cxx=(clang++)
elif python -m ziglang version >/dev/null 2>&1; then
    cxx=(python -m ziglang c++)
else
    echo "ERROR: No C++ compiler found: set CXX, install g++/clang++, or pip install ziglang" >&2
    exit 2
fi

if [ -n "${CC:-}" ]; then
    cc=($CC)
elif [ "${cxx[${#cxx[@]}-1]}" = "c++" ]; then
    cc=("${cxx[@]:0:${#cxx[@]}-1}" cc)
elif [ "${cxx[0]}" = "g++" ]; then
    cc=(gcc "${cxx[@]:1}")
elif [ "${cxx[0]}" = "clang++" ]; then
    cc=(clang "${cxx[@]:1}")
elif command -v gcc >/dev/null 2>&1; then
    cc=(gcc)
elif command -v clang >/dev/null 2>&1; then
    cc=(clang)
elif python -m ziglang version >/dev/null 2>&1; then
    cc=(python -m ziglang cc)
else
    echo "ERROR: No C compiler found: set CC alongside CXX" >&2
    exit 2
fi

u8g2_obj_dir="$build/u8g2_clib"
mkdir -p "$u8g2_obj_dir"

# Invalidate cached U8g2 objects if the compiler or U8g2 location changes.
stamp_file="$u8g2_obj_dir/.stamp"
stamp_value="${cc[*]}|$u8g2"
if [ ! -f "$stamp_file" ] || [ "$(cat "$stamp_file")" != "$stamp_value" ]; then
    rm -f "$u8g2_obj_dir/"*.o
    printf '%s\n' "$stamp_value" > "$stamp_file"
fi

echo "== Compiling real U8g2 C core ($u8g2/src/clib/*.c)"
u8g2_objs=()
pids=()
compiled=0
for src in "$u8g2/src/clib/"*.c; do
    base="$(basename "$src" .c)"
    obj="$u8g2_obj_dir/$base.o"
    u8g2_objs+=("$obj")
    if [ ! -f "$obj" ] || [ "$src" -nt "$obj" ]; then
        "${cc[@]}" -w -O1 -ffunction-sections -fdata-sections \
            -I"$u8g2/src/clib" -c "$src" -o "$obj" &
        pids+=($!)
        compiled=$((compiled + 1))
        if [ "${#pids[@]}" -ge 8 ]; then
            for pid in "${pids[@]}"; do wait "$pid"; done
            pids=()
        fi
    fi
done
for pid in "${pids[@]}"; do wait "$pid"; done
echo "   U8g2 objects: ${#u8g2_objs[@]} total ($compiled compiled)"

echo "== Building test_sh1106_panel"
test_bin="$build/test_sh1106_panel.exe"
"${cxx[@]}" -std=c++20 -O1 -Wall -Wextra -Werror -UNDEBUG \
    -ffunction-sections -fdata-sections -Wl,--gc-sections \
    -I"$repo_root" -isystem "$u8g2/src/clib" \
    "$here/test_sh1106_panel.cpp" "${u8g2_objs[@]}" -o "$test_bin"

echo "== Running test_sh1106_panel"
sample_png="$build/sample_oled.png"
"$test_bin" "$sample_png"

# Cross-check the generated PNG with Python's standard zlib decoder when available.
py=""
for cand in "${PYTHON:-}" python python3; do
    if [ -n "$cand" ] && command -v "$cand" >/dev/null 2>&1 && "$cand" -c 'import zlib' >/dev/null 2>&1; then
        py="$cand"
        break
    fi
done
if [ -n "$py" ]; then
    "$py" - "$sample_png" <<'PY'
import struct, sys, zlib
data = open(sys.argv[1], "rb").read()
assert data[:8] == b"\x89PNG\r\n\x1a\n", "bad PNG signature"
pos, idat, dims = 8, bytearray(), None
while pos < len(data):
    length, ctype = struct.unpack(">I4s", data[pos:pos + 8])
    payload = data[pos + 8:pos + 8 + length]
    (crc,) = struct.unpack(">I", data[pos + 8 + length:pos + 12 + length])
    assert (zlib.crc32(data[pos + 4:pos + 8 + length]) & 0xFFFFFFFF) == crc, f"bad CRC in {ctype}"
    if ctype == b"IHDR":
        dims = struct.unpack(">IIBBBBB", payload)
    elif ctype == b"IDAT":
        idat.extend(payload)
    elif ctype == b"IEND":
        break
    pos += 12 + length
w, h, depth, ctype, comp, filt, interlace = dims
assert (w, h, depth, ctype, comp, filt, interlace) == (512, 256, 8, 0, 0, 0, 0)
raw = zlib.decompress(bytes(idat))
assert len(raw) == h * (1 + w)
lit = sum(raw[y * (1 + w) + 1 + x] == 255 for y in range(h) for x in range(w))
assert lit > 400 * 16, f"unexpected lit count {lit}"
print(f"PASS: PNG zlib/CRC verified ({w}x{h}, {len(data)} bytes, {lit} lit pixels)")
PY
fi
