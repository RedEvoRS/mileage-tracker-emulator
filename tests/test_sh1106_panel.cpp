// Generate oracle fixtures directly from real U8g2, without a second decoder.
#include <cassert>
#include <cstdint>
#include <cstdio>
#include <filesystem>
#include <string>
#include <vector>
#include <u8g2.h>
#ifdef NDEBUG
#error "OLED fixture generation requires assert(); use -UNDEBUG"
#endif

namespace {
std::vector<std::vector<uint8_t>> transactions;
std::vector<uint8_t> tx;
uint8_t bytes(u8x8_t*, uint8_t msg, uint8_t count, void* pointer) {
    switch (msg) {
    case U8X8_MSG_BYTE_START_TRANSFER: tx.clear(); break;
    case U8X8_MSG_BYTE_SEND: {
        const auto* p = static_cast<const uint8_t*>(pointer);
        tx.insert(tx.end(), p, p + count); break;
    }
    case U8X8_MSG_BYTE_END_TRANSFER: transactions.push_back(tx); break;
    default: break;
    }
    return 1;
}
uint8_t gpio(u8x8_t*, uint8_t, uint8_t, void*) { return 1; }
void hex(std::FILE* file, const uint8_t* data, size_t size) {
    for (size_t i = 0; i < size; ++i) std::fprintf(file, "%02x", data[i]);
}
void fixture(const std::string& directory, const std::string& name) {
    transactions.clear();
    u8g2_t display{};
    u8g2_Setup_sh1106_i2c_128x64_noname_f(&display, U8G2_R0, bytes, gpio);
    u8g2_SetI2CAddress(&display, 0x3C << 1);
    u8g2_InitDisplay(&display);
    u8g2_SetContrast(&display, 255);
    u8g2_ClearBuffer(&display);
    u8g2_SetFontPosBaseline(&display);
    if (name == "production") {
        u8g2_DrawVLine(&display, 64, 4, 56);
        u8g2_SetFont(&display, u8g2_font_helvB14_tr);
        u8g2_DrawStr(&display, 5, 29, "emu");
        u8g2_DrawStr(&display, 16, 49, "car");
        u8g2_SetFont(&display, u8g2_font_helvB08_tr);
        u8g2_DrawStr(&display, 69, 24, "Sats");
        u8g2_SetFont(&display, u8g2_font_logisoso22_tr);
        u8g2_DrawStr(&display, 99, 24, "11");
        u8g2_SetFont(&display, u8g2_font_logisoso26_tr);
        u8g2_DrawStr(&display, 79, 61, "OK");
    } else if (name == "error") {
        u8g2_SetFont(&display, u8g2_font_logisoso38_tr);
        u8g2_DrawStr(&display, 4, 51, "E4001");
    } else if (name == "debug") {
        u8g2_SetFont(&display, u8g2_font_5x8_tf);
        u8g2_SetFontPosTop(&display);
        for (unsigned row = 0; row < 8; ++row) {
            char line[30];
            std::snprintf(line, sizeof line, "ROW%u 1234567890 ABCDE", row);
            u8g2_DrawStr(&display, 2, row * 8, line);
        }
    } else {
        u8g2_DrawFrame(&display, 0, 0, 128, 64);
        u8g2_DrawBox(&display, 10, 10, 25, 17);
        u8g2_DrawLine(&display, 0, 0, 127, 63);
        u8g2_DrawLine(&display, 0, 63, 127, 0);
        u8g2_DrawCircle(&display, 100, 40, 14, U8G2_DRAW_ALL);
    }
    u8g2_SendBuffer(&display);
    u8g2_SetPowerSave(&display, 0);
    if (name == "sleep") u8g2_SetPowerSave(&display, 1);
    if (name == "contrast") u8g2_SetContrast(&display, 42);
    // Deliberately feed a real controller command through U8g2's byte callback.
    if (name == "invert") u8x8_SendF(u8g2_GetU8x8(&display), "c", 0xA7);
    const auto path = std::filesystem::path(directory) / (name + ".json");
    std::FILE* file = std::fopen(path.string().c_str(), "wb");
    assert(file);
    std::fprintf(file, "{\n  \"source\": \"U8g2 2.36.18 SH1106 NONAME F R0\",\n  \"transactions\": [\n");
    for (size_t i = 0; i < transactions.size(); ++i) {
        std::fprintf(file, "    \"");
        hex(file, transactions[i].data(), transactions[i].size());
        std::fprintf(file, "\"%s\n", i + 1 == transactions.size() ? "" : ",");
    }
    std::fprintf(file, "  ],\n  \"framebuffer\": \"");
    assert(u8g2_GetBufferTileWidth(&display) == 16);
    assert(u8g2_GetBufferTileHeight(&display) == 8);
    hex(file, u8g2_GetBufferPtr(&display), 1024);
    std::fprintf(file, "\",\n  \"on\": %s, \"invert\": %s, \"contrast\": %u\n}\n",
                 name == "sleep" ? "false" : "true",
                 name == "invert" ? "true" : "false", name == "contrast" ? 42 : 255);
    assert(std::fclose(file) == 0);
    std::printf("PASS: U8g2 fixture %s (%zu I2C transactions, 8192 expected pixels)\n",
                name.c_str(), transactions.size());
}
}
int main(int argc, char** argv) {
    assert(argc == 2);
    std::filesystem::create_directories(argv[1]);
    for (const char* name : {"production", "error", "debug", "geometry", "sleep", "invert", "contrast"})
        fixture(argv[1], name);
}
