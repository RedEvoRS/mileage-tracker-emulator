// The per-message half of an ESP-EMU co-simulation client. POSIX only, like ESP-EMU.
//
// ESP-EMU broadcasts its clock about 1,000 times per emulated second to every
// client, and most of those messages need nothing done. This waits for them in
// C++, so Python only wakes for the frames that need a decision.
#pragma once
#ifndef _WIN32
#include <cstddef>
#include <cstdint>
#include <functional>
#include <vector>

namespace emu {

enum class PumpStop : int {
    Failed = -1,  // an exception; the C interface reports it
    Closed = 0,   // ESP-EMU or the UART closed its connection
    Idle = 1,     // the time limit passed, or a signal is waiting for the caller
    Other = 2,    // one of the caller's own sockets is readable
    Frame = 3,    // body() is a frame for the caller
    Due = 4,      // the caller's own time has come
};

class CosimPump {
public:
    CosimPump() : buffer_(1 << 16) {}

    // Reads frames from `cosim` until one of the PumpStop reasons. `onTime(waiting)` runs for
    // every clock broadcast, and for every TimeWaiting (the chip has used up its granted time
    // and stands still) with waiting = true. Any answer but Idle stops the pump with it.
    // `uart` (or -1) is only watched; takeUartReady() then says whether it has bytes.
    PumpStop run(int cosim, int uart, const int* others, size_t otherCount, int limitMs,
                 const std::function<PumpStop(bool waiting)>& onTime);

    uint64_t simNs() const { return simNs_; }  // emulated time of the latest clock frame
    bool takeUartReady() { const bool ready = uartReady_; uartReady_ = false; return ready; }
    const uint8_t* body() const { return buffer_.data() + body_; }  // u16 topic length, topic, message
    size_t bodySize() const { return bodySize_; }

private:
    enum class Kind { Clock, Waiting, Message };
    size_t frameSize() const;
    Kind next();  // only when frameSize() isn't 0
    bool fill(int fd);

    std::vector<uint8_t> buffer_;
    size_t begin_ = 0, end_ = 0, body_ = 0, bodySize_ = 0;
    uint64_t simNs_ = 0;
    bool uartReady_ = false;
};

void sendAll(int fd, const uint8_t* data, size_t size);  // throws if the connection fails

}  // namespace emu
#endif
