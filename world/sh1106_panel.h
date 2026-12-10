// Standalone SH1106 128x64 I2C OLED controller model (0x3C) for the PC emulator.
#pragma once

#include <algorithm>
#include <array>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <string>
#include <vector>

namespace emu {
namespace detail {

inline void appendBe32(std::vector<uint8_t>& out, uint32_t value) {
    out.push_back(static_cast<uint8_t>((value >> 24) & 0xFFu));
    out.push_back(static_cast<uint8_t>((value >> 16) & 0xFFu));
    out.push_back(static_cast<uint8_t>((value >> 8) & 0xFFu));
    out.push_back(static_cast<uint8_t>(value & 0xFFu));
}

inline uint32_t crc32Update(uint32_t crc, const uint8_t* data, size_t len) {
    for (size_t i = 0; i < len; ++i) {
        crc ^= data[i];
        for (int bit = 0; bit < 8; ++bit) {
            crc = (crc >> 1) ^ (0xEDB88320u & (0u - (crc & 1u)));
        }
    }
    return crc;
}

inline uint32_t adler32(const uint8_t* data, size_t len) {
    uint32_t s1 = 1u;
    uint32_t s2 = 0u;
    for (size_t i = 0; i < len; ++i) {
        s1 = (s1 + data[i]) % 65521u;
        s2 = (s2 + s1) % 65521u;
    }
    return (s2 << 16) | s1;
}

inline void appendPngChunk(std::vector<uint8_t>& out, const char type[4],
                           const uint8_t* data, size_t len) {
    appendBe32(out, static_cast<uint32_t>(len));
    const auto* typeBytes = reinterpret_cast<const uint8_t*>(type);
    out.insert(out.end(), typeBytes, typeBytes + 4);
    if (len > 0) {
        out.insert(out.end(), data, data + len);
    }
    uint32_t crc = 0xFFFFFFFFu;
    crc = crc32Update(crc, typeBytes, 4);
    if (len > 0) {
        crc = crc32Update(crc, data, len);
    }
    appendBe32(out, crc ^ 0xFFFFFFFFu);
}

inline bool writeGrayscalePng(const std::string& path, int width, int height,
                              const std::vector<uint8_t>& rawScanlines) {
    // Wrap unfiltered scanlines in a RFC 1950 zlib stream using RFC 1951 stored blocks.
    std::vector<uint8_t> zlib;
    const size_t maxBlock = 65535u;
    const size_t blockCount = (rawScanlines.size() + maxBlock - 1u) / maxBlock;
    zlib.reserve(2u + rawScanlines.size() + blockCount * 5u + 4u);
    zlib.push_back(0x78u);  // CMF: deflate, 32 KiB window
    zlib.push_back(0x01u);  // FLG: FCHECK=1 ((0x78*256 + 0x01) % 31 == 0)

    size_t offset = 0;
    do {
        const size_t remaining = rawScanlines.size() - offset;
        const size_t chunk = std::min(maxBlock, remaining);
        const bool isFinal = (offset + chunk) == rawScanlines.size();
        const auto len16 = static_cast<uint16_t>(chunk);
        const auto nlen16 = static_cast<uint16_t>(~len16);
        zlib.push_back(isFinal ? 0x01u : 0x00u);
        zlib.push_back(static_cast<uint8_t>(len16 & 0xFFu));
        zlib.push_back(static_cast<uint8_t>((len16 >> 8) & 0xFFu));
        zlib.push_back(static_cast<uint8_t>(nlen16 & 0xFFu));
        zlib.push_back(static_cast<uint8_t>((nlen16 >> 8) & 0xFFu));
        if (chunk > 0) {
            zlib.insert(zlib.end(),
                        rawScanlines.begin() + static_cast<std::ptrdiff_t>(offset),
                        rawScanlines.begin() + static_cast<std::ptrdiff_t>(offset + chunk));
        }
        offset += chunk;
    } while (offset < rawScanlines.size());
    appendBe32(zlib, adler32(rawScanlines.data(), rawScanlines.size()));

    std::vector<uint8_t> png;
    png.reserve(8u + 25u + 12u + zlib.size() + 12u);
    static constexpr uint8_t kSignature[8] = {
        0x89u, 0x50u, 0x4Eu, 0x47u, 0x0Du, 0x0Au, 0x1Au, 0x0Au
    };
    png.insert(png.end(), kSignature, kSignature + 8);

    std::vector<uint8_t> ihdr;
    ihdr.reserve(13u);
    appendBe32(ihdr, static_cast<uint32_t>(width));
    appendBe32(ihdr, static_cast<uint32_t>(height));
    ihdr.push_back(8u);  // bit depth: 8-bit grayscale
    ihdr.push_back(0u);  // color type: grayscale
    ihdr.push_back(0u);  // compression: deflate
    ihdr.push_back(0u);  // filter: adaptive
    ihdr.push_back(0u);  // interlace: none
    appendPngChunk(png, "IHDR", ihdr.data(), ihdr.size());
    appendPngChunk(png, "IDAT", zlib.data(), zlib.size());
    appendPngChunk(png, "IEND", nullptr, 0u);

    std::FILE* file = std::fopen(path.c_str(), "wb");
    if (!file) return false;
    const size_t written = std::fwrite(png.data(), 1u, png.size(), file);
    const int closed = std::fclose(file);
    return written == png.size() && closed == 0;
}

}  // namespace detail

class Sh1106Panel {
public:
    static constexpr int kWidth = 128, kHeight = 64;
    static constexpr int kPages = 8, kRamCols = 132, kColOffset = 2;

    Sh1106Panel() { powerOn(); }

    void powerOn() {
        for (auto& page : ram_) page.fill(0u);
        page_ = 0u;
        col_ = 0u;
        displayOn_ = false;
        inverted_ = false;
        entireDisplayOn_ = false;
        segmentRemap_ = false;
        comScanReverse_ = false;
        startLine_ = 0u;
        displayOffset_ = 0u;
        multiplexRatio_ = 0x3Fu;
        contrast_ = 0x80u;
        clockDivide_ = 0x50u;
        preCharge_ = 0x22u;
        comPins_ = 0x12u;
        vcomDeselect_ = 0x35u;
        dcDcControl_ = 0x8Bu;
        pumpVoltage_ = 0x02u;  // 0x32 (8.0 V POR)
        pendingCmd_ = 0u;
        hasPendingCmd_ = false;
        updates_ = 0u;
        unknownCommands_ = 0u;
    }

    void onI2cWrite(const uint8_t* data, size_t len) {
        if (!data || len == 0u) return;
        bool dirty = false;
        size_t i = 0u;
        while (i < len) {
            const uint8_t ctrl = data[i++];
            if ((ctrl & 0x3Fu) != 0u) {
                ++unknownCommands_;
                break;
            }
            const bool continuation = (ctrl & 0x80u) != 0u;
            const bool isData = (ctrl & 0x40u) != 0u;
            if (i >= len) break;
            if (continuation) {
                if (isData) writeRamByte(data[i++], dirty);
                else handleCommandByte(data[i++], dirty);
            } else {
                while (i < len) {
                    if (isData) writeRamByte(data[i++], dirty);
                    else handleCommandByte(data[i++], dirty);
                }
            }
        }
        if (dirty) ++updates_;
    }

    bool displayOn() const { return displayOn_; }

    bool pixel(int x, int y) const {
        if (!displayOn_) return false;
        if (x < 0 || x >= kWidth || y < 0 || y >= kHeight) return false;
        // NONAME 128x64 SH1106 glass maps top-to-bottom (y=0..63) to COM63..COM0
        // and left-to-right (x=0..127) to SEG129..SEG2 (2-column symmetric margin).
        // U8g2's normal init sets 0xA1 (segment remap) and 0xC8 (COM reverse).
        const int scanRow = comScanReverse_
            ? (y - static_cast<int>(displayOffset_) + kHeight) % kHeight
            : ((kHeight - 1 - y) - static_cast<int>(displayOffset_) + kHeight) % kHeight;
        if (scanRow > static_cast<int>(multiplexRatio_)) return false;
        if (entireDisplayOn_) return true;  // 0xA5 overrides RAM and normal/reverse
        const int ramRow = (static_cast<int>(startLine_) + scanRow) % kHeight;
        const int ramCol = segmentRemap_
            ? (x + kColOffset)
            : (kRamCols - 1 - kColOffset - x);
        const bool bit = ((ram_[static_cast<size_t>(ramRow >> 3)]
                               [static_cast<size_t>(ramCol)] >> (ramRow & 7)) & 1u) != 0u;
        return inverted_ ? !bit : bit;
    }

    uint32_t updates() const { return updates_; }

    std::string toTerminal() const {
        // 64x16 Unicode Braille cells (2x4 pixels each) preserve the 2:1 OLED aspect ratio.
        static constexpr const char* kTopLeft = "\xE2\x94\x8C";
        static constexpr const char* kTopRight = "\xE2\x94\x90";
        static constexpr const char* kBottomLeft = "\xE2\x94\x94";
        static constexpr const char* kBottomRight = "\xE2\x94\x98";
        static constexpr const char* kHoriz = "\xE2\x94\x80";
        static constexpr const char* kVert = "\xE2\x94\x82";
        static constexpr int kCellCols = kWidth / 2;
        static constexpr int kCellRows = kHeight / 4;

        std::string out;
        out.reserve(static_cast<size_t>((kCellRows + 2) * (kCellCols * 3 + 7)));

        out += kTopLeft;
        for (int c = 0; c < kCellCols; ++c) out += kHoriz;
        out += kTopRight;
        out += '\n';

        for (int cy = 0; cy < kCellRows; ++cy) {
            out += kVert;
            const int y0 = cy * 4;
            for (int cx = 0; cx < kCellCols; ++cx) {
                const int x0 = cx * 2;
                uint8_t bits = 0u;
                if (pixel(x0, y0)) bits |= 0x01u;
                if (pixel(x0, y0 + 1)) bits |= 0x02u;
                if (pixel(x0, y0 + 2)) bits |= 0x04u;
                if (pixel(x0 + 1, y0)) bits |= 0x08u;
                if (pixel(x0 + 1, y0 + 1)) bits |= 0x10u;
                if (pixel(x0 + 1, y0 + 2)) bits |= 0x20u;
                if (pixel(x0, y0 + 3)) bits |= 0x40u;
                if (pixel(x0 + 1, y0 + 3)) bits |= 0x80u;
                // UTF-8 encode U+2800 | bits
                out.push_back(static_cast<char>(0xE2u));
                out.push_back(static_cast<char>(0xA0u | (bits >> 6)));
                out.push_back(static_cast<char>(0x80u | (bits & 0x3Fu)));
            }
            out += kVert;
            out += '\n';
        }

        out += kBottomLeft;
        for (int c = 0; c < kCellCols; ++c) out += kHoriz;
        out += kBottomRight;
        out += '\n';
        return out;
    }

    bool writePng(const std::string& path, int scale = 4) const {
        if (path.empty() || scale < 1 || scale > 64) return false;
        const int outWidth = kWidth * scale;
        const int outHeight = kHeight * scale;
        std::vector<uint8_t> raw;
        raw.reserve(static_cast<size_t>(outHeight) * static_cast<size_t>(outWidth + 1));
        for (int py = 0; py < outHeight; ++py) {
            raw.push_back(0u);  // PNG filter type 0 (None)
            const int y = py / scale;
            for (int px = 0; px < outWidth; ++px) {
                raw.push_back(pixel(px / scale, y) ? 0xFFu : 0x00u);
            }
        }
        return detail::writeGrayscalePng(path, outWidth, outHeight, raw);
    }

    // Additional controller-state inspection accessors
    uint8_t contrast() const { return contrast_; }
    bool inverted() const { return inverted_; }
    bool entireDisplayOn() const { return entireDisplayOn_; }
    bool segmentRemap() const { return segmentRemap_; }
    bool comScanReverse() const { return comScanReverse_; }
    uint8_t startLine() const { return startLine_; }
    uint8_t displayOffset() const { return displayOffset_; }
    uint8_t multiplexRatio() const { return multiplexRatio_; }
    uint8_t clockDivide() const { return clockDivide_; }
    uint8_t preCharge() const { return preCharge_; }
    uint8_t comPins() const { return comPins_; }
    uint8_t vcomDeselect() const { return vcomDeselect_; }
    uint8_t pumpVoltage() const { return pumpVoltage_; }
    uint8_t dcDcControl() const { return dcDcControl_; }
    uint32_t unknownCommands() const { return unknownCommands_; }

    uint8_t ramByte(int page, int col) const {
        if (page < 0 || page >= kPages || col < 0 || col >= kRamCols) return 0u;
        return ram_[static_cast<size_t>(page)][static_cast<size_t>(col)];
    }

private:
    template <typename T>
    void setVisible(T& field, T value, bool& dirty) {
        if (field != value) {
            field = value;
            if (displayOn_) dirty = true;
        }
    }

    void writeRamByte(uint8_t value, bool& dirty) {
        if (col_ < kRamCols) {
            uint8_t& slot = ram_[page_][col_];
            if (slot != value) {
                slot = value;
                if (displayOn_ && col_ >= kColOffset && col_ < kColOffset + kWidth) {
                    dirty = true;
                }
            }
            ++col_;
        }
    }

    void handleCommandByte(uint8_t byte, bool& dirty) {
        if (hasPendingCmd_) {
            const uint8_t cmd = pendingCmd_;
            hasPendingCmd_ = false;
            applyCommandArg(cmd, byte, dirty);
            return;
        }
        if (byte <= 0x0Fu) {
            col_ = static_cast<uint8_t>((col_ & 0xF0u) | (byte & 0x0Fu));
            return;
        }
        if (byte <= 0x1Fu) {
            col_ = static_cast<uint8_t>((col_ & 0x0Fu) | ((byte & 0x0Fu) << 4));
            return;
        }
        if (byte >= 0x30u && byte <= 0x33u) {
            pumpVoltage_ = static_cast<uint8_t>(byte & 0x03u);
            return;
        }
        if (byte >= 0x40u && byte <= 0x7Fu) {
            setVisible(startLine_, static_cast<uint8_t>(byte & 0x3Fu), dirty);
            return;
        }
        if (byte >= 0xB0u && byte <= 0xB7u) {
            page_ = static_cast<uint8_t>(byte & 0x07u);
            return;
        }
        switch (byte) {
        // Multi-byte commands (SH1106 + SSD1306-compat commands from U8g2 NONAME init)
        case 0x20u:  // SSD1306 addressing mode (ignored; SH1106 stays in page mode)
        case 0x81u:  // Contrast control
        case 0x8Du:  // SSD1306 charge pump (ignored on SH1106)
        case 0xA8u:  // Multiplex ratio
        case 0xADu:  // DC-DC control mode
        case 0xD3u:  // Display offset
        case 0xD5u:  // Display clock divide / oscillator frequency
        case 0xD9u:  // Dis-charge / pre-charge period
        case 0xDAu:  // COM pads hardware configuration
        case 0xDBu:  // VCOMH deselect level
            pendingCmd_ = byte;
            hasPendingCmd_ = true;
            return;
        case 0x2Eu:  // SSD1306 deactivate scroll (emitted by U8g2 NONAME init)
        case 0xE3u:  // SH1106 NOP
            return;
        case 0xA0u: setVisible(segmentRemap_, false, dirty); return;
        case 0xA1u: setVisible(segmentRemap_, true, dirty); return;
        case 0xA4u: setVisible(entireDisplayOn_, false, dirty); return;
        case 0xA5u: setVisible(entireDisplayOn_, true, dirty); return;
        case 0xA6u: setVisible(inverted_, false, dirty); return;
        case 0xA7u: setVisible(inverted_, true, dirty); return;
        case 0xAEu:
            if (displayOn_) {
                displayOn_ = false;
                dirty = true;
            }
            return;
        case 0xAFu:
            if (!displayOn_) {
                displayOn_ = true;
                dirty = true;
            }
            return;
        case 0xC0u: setVisible(comScanReverse_, false, dirty); return;
        case 0xC8u: setVisible(comScanReverse_, true, dirty); return;
        default:
            ++unknownCommands_;
            return;
        }
    }

    void applyCommandArg(uint8_t cmd, uint8_t arg, bool& dirty) {
        switch (cmd) {
        case 0x81u: contrast_ = arg; break;
        case 0xA8u: setVisible(multiplexRatio_, static_cast<uint8_t>(arg & 0x3Fu), dirty); break;
        case 0xADu: dcDcControl_ = arg; break;
        case 0xD3u: setVisible(displayOffset_, static_cast<uint8_t>(arg & 0x3Fu), dirty); break;
        case 0xD5u: clockDivide_ = arg; break;
        case 0xD9u: preCharge_ = arg; break;
        case 0xDAu: comPins_ = arg; break;
        case 0xDBu: vcomDeselect_ = arg; break;
        case 0x20u:  // SSD1306 addressing mode (no-op on SH1106)
        case 0x8Du:  // SSD1306 charge pump (no-op on SH1106)
            break;
        default:
            ++unknownCommands_;
            break;
        }
    }

    std::array<std::array<uint8_t, kRamCols>, kPages> ram_{};
    uint8_t page_ = 0u;
    uint8_t col_ = 0u;
    bool displayOn_ = false;
    bool inverted_ = false;
    bool entireDisplayOn_ = false;
    bool segmentRemap_ = false;
    bool comScanReverse_ = false;
    uint8_t startLine_ = 0u;
    uint8_t displayOffset_ = 0u;
    uint8_t multiplexRatio_ = 0x3Fu;
    uint8_t contrast_ = 0x80u;
    uint8_t clockDivide_ = 0x50u;
    uint8_t preCharge_ = 0x22u;
    uint8_t comPins_ = 0x12u;
    uint8_t vcomDeselect_ = 0x35u;
    uint8_t dcDcControl_ = 0x8Bu;
    uint8_t pumpVoltage_ = 0x02u;
    uint8_t pendingCmd_ = 0u;
    bool hasPendingCmd_ = false;
    uint32_t updates_ = 0u;
    uint32_t unknownCommands_ = 0u;
};

}  // namespace emu
