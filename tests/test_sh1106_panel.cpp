// Integration and unit tests for emu::Sh1106Panel driven by real U8g2 C core.
#include <array>
#include <cassert>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <string>
#include <vector>

#ifdef NDEBUG
#error "OLED tests require active assert(); compile with -UNDEBUG"
#endif

#include <u8g2.h>
#include "world/sh1106_panel.h"

namespace {

struct TestBus {
    emu::Sh1106Panel panel;
    std::vector<uint8_t> tx;
    bool dropAll = false;
    int dropAfter = -1;  // if >= 0, deliver this many transactions then drop
    int delivered = 0;
    int dropped = 0;
};

TestBus* g_bus = nullptr;

uint8_t testByteCb(u8x8_t*, uint8_t msg, uint8_t arg_int, void* arg_ptr) {
    assert(g_bus != nullptr);
    switch (msg) {
    case U8X8_MSG_BYTE_INIT:
    case U8X8_MSG_BYTE_SET_DC:
        return 1;
    case U8X8_MSG_BYTE_START_TRANSFER:
        g_bus->tx.clear();
        return 1;
    case U8X8_MSG_BYTE_SEND: {
        const auto* bytes = static_cast<const uint8_t*>(arg_ptr);
        g_bus->tx.insert(g_bus->tx.end(), bytes, bytes + arg_int);
        return 1;
    }
    case U8X8_MSG_BYTE_END_TRANSFER: {
        const bool shouldDrop = g_bus->dropAll ||
            (g_bus->dropAfter >= 0 && g_bus->delivered >= g_bus->dropAfter);
        if (shouldDrop) {
            ++g_bus->dropped;
        } else {
            g_bus->panel.onI2cWrite(g_bus->tx.data(), g_bus->tx.size());
            ++g_bus->delivered;
        }
        g_bus->tx.clear();
        return shouldDrop ? 0 : 1;
    }
    default:
        return 0;
    }
}

uint8_t testGpioDelayCb(u8x8_t*, uint8_t, uint8_t, void*) {
    return 1;
}

bool u8g2BufferPixel(const u8g2_t& u8g2, int x, int y) {
    assert(x >= 0 && x < emu::Sh1106Panel::kWidth);
    assert(y >= 0 && y < emu::Sh1106Panel::kHeight);
    const uint8_t* buf = u8g2_GetBufferPtr(&u8g2);
    const int tileWidth = u8g2_GetBufferTileWidth(&u8g2);
    const int page = y >> 3;
    const int bit = y & 7;
    const uint8_t byte = buf[page * tileWidth * 8 + x];
    return ((byte >> bit) & 1u) != 0u;
}

int assertMatchesU8g2Buffer(const u8g2_t& u8g2, const emu::Sh1106Panel& panel) {
    assert(u8g2_GetBufferTileWidth(&u8g2) == 16);
    assert(u8g2_GetBufferTileHeight(&u8g2) == 8);
    int lit = 0;
    for (int y = 0; y < emu::Sh1106Panel::kHeight; ++y) {
        for (int x = 0; x < emu::Sh1106Panel::kWidth; ++x) {
            const bool expected = u8g2BufferPixel(u8g2, x, y);
            const bool actual = panel.pixel(x, y);
            if (actual != expected) {
                std::fprintf(stderr, "Pixel mismatch at (%d,%d): panel=%d u8g2=%d\n",
                             x, y, int(actual), int(expected));
                assert(actual == expected);
            }
            if (actual) ++lit;
        }
    }
    return lit;
}

using Frame = std::array<std::array<bool, emu::Sh1106Panel::kWidth>, emu::Sh1106Panel::kHeight>;

Frame snapshotPanel(const emu::Sh1106Panel& panel) {
    Frame f{};
    for (int y = 0; y < emu::Sh1106Panel::kHeight; ++y) {
        for (int x = 0; x < emu::Sh1106Panel::kWidth; ++x) {
            f[static_cast<size_t>(y)][static_cast<size_t>(x)] = panel.pixel(x, y);
        }
    }
    return f;
}

void assertTerminalMatchesPanel(const emu::Sh1106Panel& panel) {
    const std::string text = panel.toTerminal();
    std::vector<std::string> lines;
    size_t start = 0;
    while (start < text.size()) {
        const size_t nl = text.find('\n', start);
        assert(nl != std::string::npos);
        lines.push_back(text.substr(start, nl - start));
        start = nl + 1;
    }
    assert(lines.size() == 18u);  // top border + 16 braille rows + bottom border

    for (int cy = 0; cy < 16; ++cy) {
        const std::string& row = lines[static_cast<size_t>(cy + 1)];
        // 1 left border + 64 braille cells + 1 right border = 66 x 3-byte UTF-8 chars
        assert(row.size() == 66u * 3u);
        for (int cx = 0; cx < 64; ++cx) {
            const size_t off = static_cast<size_t>(cx + 1) * 3u;
            const auto b0 = static_cast<uint8_t>(row[off]);
            const auto b1 = static_cast<uint8_t>(row[off + 1]);
            const auto b2 = static_cast<uint8_t>(row[off + 2]);
            assert(b0 == 0xE2u);
            assert((b1 & 0xFCu) == 0xA0u);
            assert((b2 & 0xC0u) == 0x80u);
            const uint8_t bits = static_cast<uint8_t>(((b1 & 0x03u) << 6) | (b2 & 0x3Fu));
            const int x0 = cx * 2;
            const int y0 = cy * 4;
            assert(((bits & 0x01u) != 0u) == panel.pixel(x0, y0));
            assert(((bits & 0x02u) != 0u) == panel.pixel(x0, y0 + 1));
            assert(((bits & 0x04u) != 0u) == panel.pixel(x0, y0 + 2));
            assert(((bits & 0x08u) != 0u) == panel.pixel(x0 + 1, y0));
            assert(((bits & 0x10u) != 0u) == panel.pixel(x0 + 1, y0 + 1));
            assert(((bits & 0x20u) != 0u) == panel.pixel(x0 + 1, y0 + 2));
            assert(((bits & 0x40u) != 0u) == panel.pixel(x0, y0 + 3));
            assert(((bits & 0x80u) != 0u) == panel.pixel(x0 + 1, y0 + 3));
        }
    }
}

uint32_t readBe32(const uint8_t* p) {
    return (static_cast<uint32_t>(p[0]) << 24) |
           (static_cast<uint32_t>(p[1]) << 16) |
           (static_cast<uint32_t>(p[2]) << 8) |
           static_cast<uint32_t>(p[3]);
}

void verifyPngStructure(const std::string& path, int expectedWidth, int expectedHeight) {
    std::FILE* file = std::fopen(path.c_str(), "rb");
    assert(file != nullptr);
    std::vector<uint8_t> bytes;
    uint8_t buf[4096];
    for (;;) {
        const size_t n = std::fread(buf, 1u, sizeof buf, file);
        bytes.insert(bytes.end(), buf, buf + n);
        if (n < sizeof buf) break;
    }
    assert(std::fclose(file) == 0);

    static constexpr uint8_t kSig[8] = {0x89u, 0x50u, 0x4Eu, 0x47u, 0x0Du, 0x0Au, 0x1Au, 0x0Au};
    assert(bytes.size() > 8u + 25u + 12u);
    assert(std::memcmp(bytes.data(), kSig, 8u) == 0);

    size_t pos = 8u;
    bool sawIhdr = false, sawIdat = false, sawIend = false;
    while (pos + 12u <= bytes.size()) {
        const uint32_t len = readBe32(&bytes[pos]);
        assert(pos + 12u + len <= bytes.size());
        const char* type = reinterpret_cast<const char*>(&bytes[pos + 4u]);
        const uint8_t* data = &bytes[pos + 8u];
        const uint32_t storedCrc = readBe32(&bytes[pos + 8u + len]);
        const uint32_t calcCrc =
            emu::detail::crc32Update(0xFFFFFFFFu, &bytes[pos + 4u], 4u + len) ^ 0xFFFFFFFFu;
        assert(storedCrc == calcCrc);

        if (std::memcmp(type, "IHDR", 4u) == 0) {
            assert(len == 13u);
            assert(readBe32(data) == static_cast<uint32_t>(expectedWidth));
            assert(readBe32(data + 4u) == static_cast<uint32_t>(expectedHeight));
            assert(data[8] == 8u && data[9] == 0u);  // 8-bit grayscale
            sawIhdr = true;
        } else if (std::memcmp(type, "IDAT", 4u) == 0) {
            assert(len > 6u);
            assert(data[0] == 0x78u && data[1] == 0x01u);  // zlib header
            sawIdat = true;
        } else if (std::memcmp(type, "IEND", 4u) == 0) {
            assert(len == 0u);
            assert(storedCrc == 0xAE426082u);
            sawIend = true;
        }
        pos += 12u + len;
    }
    assert(pos == bytes.size());
    assert(sawIhdr && sawIdat && sawIend);
}

void sendCmd(emu::Sh1106Panel& panel, std::initializer_list<uint8_t> cmds) {
    std::vector<uint8_t> tx;
    tx.push_back(0x00u);
    tx.insert(tx.end(), cmds.begin(), cmds.end());
    panel.onI2cWrite(tx.data(), tx.size());
}

void testU8g2Integration(const std::string& pngPath) {
    TestBus bus;
    g_bus = &bus;
    auto& panel = bus.panel;

    // Power-on reset state and empty probe (as firmware does to detect 0x3C)
    panel.powerOn();
    assert(!panel.displayOn());
    assert(panel.updates() == 0u);
    assert(panel.unknownCommands() == 0u);
    assert(panel.contrast() == 0x80u);
    assert(!panel.pixel(-1, 0) && !panel.pixel(128, 0));
    assert(!panel.pixel(0, -1) && !panel.pixel(0, 64));
    for (int y = 0; y < emu::Sh1106Panel::kHeight; ++y) {
        for (int x = 0; x < emu::Sh1106Panel::kWidth; ++x) {
            assert(!panel.pixel(x, y));
        }
    }
    const uint8_t dummy = 0u;
    panel.onI2cWrite(nullptr, 0u);
    panel.onI2cWrite(&dummy, 0u);
    assert(panel.updates() == 0u);
    assert(panel.unknownCommands() == 0u);

    // Real U8g2 SH1106 128x64 NONAME full-buffer setup
    u8g2_t u8g2{};
    u8g2_Setup_sh1106_i2c_128x64_noname_f(&u8g2, U8G2_R0, testByteCb, testGpioDelayCb);
    u8g2_SetI2CAddress(&u8g2, 0x3C << 1);
    u8g2_InitDisplay(&u8g2);
    assert(!panel.displayOn());  // initDisplay leaves panel asleep
    assert(panel.unknownCommands() == 0u);
    assert(panel.segmentRemap());
    assert(panel.comScanReverse());
    assert(panel.startLine() == 0u);
    assert(panel.displayOffset() == 0u);
    assert(panel.multiplexRatio() == 0x3Fu);
    assert(panel.contrast() == 0xCFu);
    assert(panel.clockDivide() == 0x80u);
    assert(panel.preCharge() == 0xF1u);
    assert(panel.comPins() == 0x12u);
    assert(panel.vcomDeselect() == 0x40u);
    assert(!panel.inverted());
    assert(!panel.entireDisplayOn());

    // Contrast control
    u8g2_SetContrast(&u8g2, 255u);
    assert(panel.contrast() == 255u);
    u8g2_SetContrast(&u8g2, 42u);
    assert(panel.contrast() == 42u);
    u8g2_SetContrast(&u8g2, 255u);
    assert(panel.contrast() == 255u);

    // Production status card using firmware fonts (sent while asleep, then woken)
    u8g2_ClearBuffer(&u8g2);
    u8g2_SetFontPosBaseline(&u8g2);
    u8g2_DrawVLine(&u8g2, 64, 4, 56);
    u8g2_SetFont(&u8g2, u8g2_font_helvB14_tr);
    u8g2_DrawStr(&u8g2, 5, 29, "tbeam");
    u8g2_DrawStr(&u8g2, 16, 49, "car");
    u8g2_SetFont(&u8g2, u8g2_font_helvB08_tr);
    u8g2_DrawStr(&u8g2, 69, 24, "Sats");
    u8g2_SetFont(&u8g2, u8g2_font_logisoso22_tr);
    u8g2_DrawStr(&u8g2, 99, 24, "11");
    u8g2_SetFont(&u8g2, u8g2_font_logisoso26_tr);
    u8g2_DrawStr(&u8g2, 79, 61, "OK");
    u8g2_SendBuffer(&u8g2);
    assert(!panel.displayOn());
    assert(panel.updates() == 0u);  // still dark until wake

    u8g2_SetPowerSave(&u8g2, 0);
    assert(panel.displayOn());
    assert(panel.updates() == 1u);
    const int cardLit = assertMatchesU8g2Buffer(u8g2, panel);
    assert(cardLit > 400);
    assertTerminalMatchesPanel(panel);

    // Write sample PNG and validate its structure and error handling
    assert(panel.writePng(pngPath, 4));
    verifyPngStructure(pngPath, 512, 256);
    assert(!panel.writePng(pngPath, 0));
    assert(!panel.writePng(pngPath, -2));
    assert(!panel.writePng("", 4));
    assert(!panel.writePng(pngPath + "/nonexistent_dir/out.png", 4));

    // Sending identical buffer does not spuriously bump updates
    const uint32_t updatesAfterCard = panel.updates();
    u8g2_SendBuffer(&u8g2);
    assert(panel.updates() == updatesAfterCard);
    assertMatchesU8g2Buffer(u8g2, panel);

    // Remaining firmware fonts: logisoso38 (error card) and 5x8_tf (debug screen)
    u8g2_ClearBuffer(&u8g2);
    u8g2_SetFont(&u8g2, u8g2_font_logisoso38_tr);
    u8g2_DrawStr(&u8g2, 4, 51, "E4001");
    u8g2_SendBuffer(&u8g2);
    assert(panel.updates() > updatesAfterCard);
    assert(assertMatchesU8g2Buffer(u8g2, panel) > 500);

    u8g2_ClearBuffer(&u8g2);
    u8g2_SetFont(&u8g2, u8g2_font_5x8_tf);
    u8g2_SetFontPosTop(&u8g2);
    for (int row = 0; row < 8; ++row) {
        char line[24];
        std::snprintf(line, sizeof line, "ROW%d 1234567890 ABCDE", row);
        u8g2_DrawStr(&u8g2, 2, static_cast<u8g2_uint_t>(row * 8), line);
    }
    u8g2_SendBuffer(&u8g2);
    assert(assertMatchesU8g2Buffer(u8g2, panel) > 600);
    assertTerminalMatchesPanel(panel);

    // Shapes, boxes, lines, and all four panel corners
    u8g2_ClearBuffer(&u8g2);
    u8g2_DrawFrame(&u8g2, 0, 0, 128, 64);
    u8g2_DrawBox(&u8g2, 10, 10, 25, 17);
    u8g2_DrawHLine(&u8g2, 40, 15, 80);
    u8g2_DrawVLine(&u8g2, 80, 5, 54);
    u8g2_DrawLine(&u8g2, 0, 0, 127, 63);
    u8g2_DrawLine(&u8g2, 0, 63, 127, 0);
    u8g2_DrawCircle(&u8g2, 100, 40, 14, U8G2_DRAW_ALL);
    u8g2_SendBuffer(&u8g2);
    assert(assertMatchesU8g2Buffer(u8g2, panel) > 400);
    assert(panel.pixel(0, 0) && panel.pixel(127, 0));
    assert(panel.pixel(0, 63) && panel.pixel(127, 63));

    // Full-screen fill
    u8g2_ClearBuffer(&u8g2);
    u8g2_DrawBox(&u8g2, 0, 0, 128, 64);
    u8g2_SendBuffer(&u8g2);
    assert(assertMatchesU8g2Buffer(u8g2, panel) == 128 * 64);

    // XOR pattern over full screen and overlapping shapes/text
    u8g2_SetDrawColor(&u8g2, 2);
    for (int y = 0; y < 64; y += 8) {
        for (int x = 0; x < 128; x += 8) {
            if (((x / 8) + (y / 8)) % 2 == 0) {
                u8g2_DrawBox(&u8g2, static_cast<u8g2_uint_t>(x), static_cast<u8g2_uint_t>(y), 8, 8);
            }
        }
    }
    u8g2_SetFontPosBaseline(&u8g2);
    u8g2_SetFont(&u8g2, u8g2_font_helvB14_tr);
    u8g2_DrawStr(&u8g2, 20, 40, "XOR TEST");
    u8g2_SendBuffer(&u8g2);
    const int xorLit = assertMatchesU8g2Buffer(u8g2, panel);
    assert(xorLit > 1000 && xorLit < 128 * 64 - 1000);
    u8g2_SetDrawColor(&u8g2, 1);

    // Power save on/off: display off shows blank while RAM is preserved
    const uint32_t updatesBeforeSleep = panel.updates();
    u8g2_SetPowerSave(&u8g2, 1);
    assert(!panel.displayOn());
    assert(panel.updates() == updatesBeforeSleep + 1u);
    for (int y = 0; y < emu::Sh1106Panel::kHeight; ++y) {
        for (int x = 0; x < emu::Sh1106Panel::kWidth; ++x) {
            assert(!panel.pixel(x, y));
        }
    }
    assertTerminalMatchesPanel(panel);
    // Repeated sleep does not bump updates
    u8g2_SetPowerSave(&u8g2, 1);
    assert(panel.updates() == updatesBeforeSleep + 1u);
    // Wake restores previous RAM without resending buffer
    u8g2_SetPowerSave(&u8g2, 0);
    assert(panel.displayOn());
    assert(panel.updates() == updatesBeforeSleep + 2u);
    assert(assertMatchesU8g2Buffer(u8g2, panel) == xorLit);

    // Hardware flip mode (0xA0 + 0xC0) and U8g2 software rotation (U8G2_R2)
    u8g2_ClearBuffer(&u8g2);
    u8g2_DrawBox(&u8g2, 0, 0, 14, 9);
    u8g2_SetFont(&u8g2, u8g2_font_helvB14_tr);
    u8g2_DrawStr(&u8g2, 4, 34, "UP");
    u8g2_SendBuffer(&u8g2);
    assertMatchesU8g2Buffer(u8g2, panel);
    const Frame upright = snapshotPanel(panel);

    u8g2_SetFlipMode(&u8g2, 1);
    assert(!panel.segmentRemap() && !panel.comScanReverse());
    for (int y = 0; y < emu::Sh1106Panel::kHeight; ++y) {
        for (int x = 0; x < emu::Sh1106Panel::kWidth; ++x) {
            assert(panel.pixel(x, y) == upright[static_cast<size_t>(63 - y)][static_cast<size_t>(127 - x)]);
        }
    }
    u8g2_SetFlipMode(&u8g2, 0);
    assert(panel.segmentRemap() && panel.comScanReverse());
    assertMatchesU8g2Buffer(u8g2, panel);

    u8g2_SetDisplayRotation(&u8g2, U8G2_R2);
    u8g2_ClearBuffer(&u8g2);
    u8g2_DrawBox(&u8g2, 0, 0, 14, 9);
    u8g2_SetFont(&u8g2, u8g2_font_helvB14_tr);
    u8g2_DrawStr(&u8g2, 4, 34, "UP");
    u8g2_SendBuffer(&u8g2);
    assertMatchesU8g2Buffer(u8g2, panel);
    for (int y = 0; y < emu::Sh1106Panel::kHeight; ++y) {
        for (int x = 0; x < emu::Sh1106Panel::kWidth; ++x) {
            assert(panel.pixel(x, y) == upright[static_cast<size_t>(63 - y)][static_cast<size_t>(127 - x)]);
        }
    }
    // Hardware flip cancels software R2 back to upright
    u8g2_SetFlipMode(&u8g2, 1);
    for (int y = 0; y < emu::Sh1106Panel::kHeight; ++y) {
        for (int x = 0; x < emu::Sh1106Panel::kWidth; ++x) {
            assert(panel.pixel(x, y) == upright[static_cast<size_t>(y)][static_cast<size_t>(x)]);
        }
    }
    u8g2_SetFlipMode(&u8g2, 0);
    u8g2_SetDisplayRotation(&u8g2, U8G2_R0);

    // Dropped transfer keeps old picture completely intact
    u8g2_ClearBuffer(&u8g2);
    u8g2_SetFont(&u8g2, u8g2_font_helvB14_tr);
    u8g2_DrawStr(&u8g2, 12, 38, "OLD FRAME");
    u8g2_SendBuffer(&u8g2);
    assertMatchesU8g2Buffer(u8g2, panel);
    const Frame oldFrame = snapshotPanel(panel);
    const uint32_t updatesBeforeDrop = panel.updates();

    u8g2_ClearBuffer(&u8g2);
    u8g2_DrawBox(&u8g2, 0, 0, 128, 64);
    bus.dropAll = true;
    bus.dropped = 0;
    u8g2_SendBuffer(&u8g2);
    assert(bus.dropped > 0);
    assert(panel.updates() == updatesBeforeDrop);
    assert(snapshotPanel(panel) == oldFrame);

    // Once transfers resume, the new frame arrives cleanly
    bus.dropAll = false;
    u8g2_SendBuffer(&u8g2);
    assert(panel.updates() > updatesBeforeDrop);
    assert(assertMatchesU8g2Buffer(u8g2, panel) == 128 * 64);

    // Partial mid-frame drop updates early pages and preserves trailing pages
    u8g2_ClearBuffer(&u8g2);  // all black target
    bus.delivered = 0;
    bus.dropped = 0;
    bus.dropAfter = 16;  // enough for first ~2 pages, drops the rest
    u8g2_SendBuffer(&u8g2);
    assert(bus.dropped > 0);
    assert(!panel.pixel(0, 0));    // top page cleared before drop
    assert(panel.pixel(0, 63));    // bottom page kept previous all-white picture
    bus.dropAfter = -1;

    assert(panel.unknownCommands() == 0u);
    g_bus = nullptr;
}

void testDirectSh1106Protocol() {
    emu::Sh1106Panel panel;
    panel.powerOn();

    // Configure normal upright NONAME orientation + display ON
    sendCmd(panel, {0xA1u, 0xC8u, 0xAFu});
    assert(panel.displayOn());

    // Continuation control bytes (0x80 single-cmd, 0xC0 single-data) + stream 0x40
    // Interleaves split 0x81 contrast, page 0 col 2, single data byte 0x01, stream 0x02 0x04
    const uint8_t mixed[] = {
        0x80u, 0x81u,
        0x80u, 0x5Au,
        0x80u, 0xB0u,
        0x80u, 0x10u,
        0x80u, 0x02u,
        0xC0u, 0x01u,
        0x40u, 0x02u, 0x04u,
    };
    panel.onI2cWrite(mixed, sizeof mixed);
    assert(panel.contrast() == 0x5Au);
    assert(panel.pixel(0, 0) && !panel.pixel(0, 1));
    assert(panel.pixel(1, 1) && !panel.pixel(1, 0));
    assert(panel.pixel(2, 2) && !panel.pixel(2, 0));

    // Multi-byte command split across two separate I2C transactions
    sendCmd(panel, {0x81u});
    sendCmd(panel, {0x33u});
    assert(panel.contrast() == 0x33u);

    // Multi-byte registers: DC-DC (0xAD), clock (0xD5), pre-charge (0xD9),
    // COM pins (0xDA), VCOMH (0xDB), charge pump voltage (0x30..0x33)
    sendCmd(panel, {0xADu, 0x8Au, 0xD5u, 0x61u, 0xD9u, 0x34u, 0xDAu, 0x02u, 0xDBu, 0x20u, 0x33u});
    assert(panel.dcDcControl() == 0x8Au);
    assert(panel.clockDivide() == 0x61u);
    assert(panel.preCharge() == 0x34u);
    assert(panel.comPins() == 0x02u);
    assert(panel.vcomDeselect() == 0x20u);
    assert(panel.pumpVoltage() == 0x03u);

    // Display start line (0x40..0x7F): shift up by 1 row (wraparound)
    sendCmd(panel, {0x41u});
    assert(panel.startLine() == 1u);
    assert(panel.pixel(0, 63));  // ramRow 0 wrapped to bottom row y=63
    assert(panel.pixel(1, 0));   // ramRow 1 moved to top row y=0
    assert(panel.pixel(2, 1));   // ramRow 2 moved to y=1
    sendCmd(panel, {0x40u});

    // Display offset (0xD3): shift down by 5 rows (wraparound)
    sendCmd(panel, {0xD3u, 5u});
    assert(panel.displayOffset() == 5u);
    assert(panel.pixel(0, 5));
    assert(panel.pixel(1, 6));
    assert(panel.pixel(2, 7));
    assert(!panel.pixel(0, 0));
    sendCmd(panel, {0xD3u, 0u});

    // Multiplex ratio (0xA8): restrict active rows to 0..1 (multiplex = 1)
    sendCmd(panel, {0xA8u, 1u});
    assert(panel.multiplexRatio() == 1u);
    assert(panel.pixel(0, 0));
    assert(panel.pixel(1, 1));
    assert(!panel.pixel(2, 2));  // row 2 outside active multiplex range
    sendCmd(panel, {0xA8u, 0x3Fu});
    assert(panel.pixel(2, 2));

    // Invert (0xA7/0xA6) and entire display ON (0xA5/0xA4)
    sendCmd(panel, {0xA7u});
    assert(panel.inverted());
    assert(!panel.pixel(0, 0));
    assert(panel.pixel(10, 10));

    // Entire display ON overrides both RAM and reverse display
    sendCmd(panel, {0xA5u});
    assert(panel.entireDisplayOn());
    assert(panel.pixel(0, 0));
    assert(panel.pixel(10, 10));
    // Display OFF still blanks glass even with entireDisplayOn + inverted
    sendCmd(panel, {0xAEu});
    assert(!panel.pixel(0, 0));
    assert(!panel.pixel(10, 10));
    sendCmd(panel, {0xAFu, 0xA4u, 0xA6u});
    assert(panel.pixel(0, 0) && !panel.pixel(10, 10));

    // 132-column RAM, 2-column offset, and page-local column auto-increment
    const uint32_t updatesBeforeMargin = panel.updates();
    sendCmd(panel, {0xB1u, 0x10u, 0x00u});  // page 1, col 0
    const uint8_t marginLeft[] = {0x40u, 0xFFu, 0xFFu};  // cols 0, 1 (hidden margin)
    panel.onI2cWrite(marginLeft, sizeof marginLeft);
    assert(panel.ramByte(1, 0) == 0xFFu && panel.ramByte(1, 1) == 0xFFu);
    assert(panel.updates() == updatesBeforeMargin);
    assert(!panel.pixel(0, 8));

    // Writing past col 131 stays in page 1 and does not wrap to col 0 or page 2
    sendCmd(panel, {0xB1u, 0x18u, 0x02u});  // page 1, col 130 (0x82)
    const uint8_t marginRight[] = {0x40u, 0xAAu, 0x55u, 0x77u, 0x88u};  // 130, 131, clamped...
    panel.onI2cWrite(marginRight, sizeof marginRight);
    assert(panel.ramByte(1, 130) == 0xAAu && panel.ramByte(1, 131) == 0x55u);
    assert(panel.ramByte(1, 0) == 0xFFu);   // col 0 untouched
    assert(panel.ramByte(2, 0) == 0x00u);   // page 2 untouched
    assert(panel.updates() == updatesBeforeMargin);

    // Unknown commands and malformed control byte are ignored and counted
    assert(panel.unknownCommands() == 0u);
    sendCmd(panel, {0x99u, 0xFFu, 0xE3u});  // two unknown + one NOP
    assert(panel.unknownCommands() == 2u);
    const uint8_t badCtrl[] = {0x1Fu, 0xAEu};
    panel.onI2cWrite(badCtrl, sizeof badCtrl);
    assert(panel.unknownCommands() == 3u);
    assert(panel.displayOn());  // malformed transaction did not turn display off

    // powerOn resets everything cleanly
    panel.powerOn();
    assert(!panel.displayOn());
    assert(panel.updates() == 0u);
    assert(panel.unknownCommands() == 0u);
    assert(panel.ramByte(0, 2) == 0u);
    assert(panel.contrast() == 0x80u);
}

}  // namespace

int main(int argc, char** argv) {
    const std::string pngPath = (argc > 1 && argv[1][0] != '\0')
        ? argv[1]
        : "build/sample_oled.png";
    testU8g2Integration(pngPath);
    testDirectSh1106Protocol();
    std::printf("PASS: test_sh1106_panel (PNG: %s)\n", pngPath.c_str());
    return 0;
}
