#include "cosim_pump.h"
#ifndef _WIN32
#include <algorithm>
#include <cerrno>
#include <chrono>
#include <cstring>
#include <poll.h>
#include <stdexcept>
#include <string>
#include <sys/socket.h>

namespace emu {
namespace {

constexpr size_t kMaxFrame = 262144;
constexpr char kClockTopic[] = "SIM/CLOCK";
constexpr size_t kClockTopicSize = sizeof(kClockTopic) - 1;

[[noreturn]] void fail(const char* what) {
    throw std::runtime_error(std::string(what) + ": " + std::strerror(errno));
}

// Reads field 1 (sim_time_ns), which comes first and is left out when it is zero.
// Returns where the next field starts, or nullptr if the number is cut short.
const uint8_t* readTime(const uint8_t* at, const uint8_t* end, uint64_t& ns) {
    ns = 0;
    if (at == end || *at != 0x08) return at;
    ++at;
    for (int shift = 0; shift < 64 && at < end; shift += 7) {
        const uint8_t byte = *at++;
        ns |= uint64_t(byte & 0x7F) << shift;
        if (!(byte & 0x80)) return at;
    }
    return nullptr;
}

}  // namespace

CosimPump::Kind CosimPump::next() {
    const size_t have = end_ - begin_;
    if (have < 4) return Kind::None;
    const uint8_t* head = buffer_.data() + begin_;
    const size_t size = head[0] | size_t(head[1]) << 8 | size_t(head[2]) << 16 | size_t(head[3]) << 24;
    if (size < 2 || size > kMaxFrame) throw std::runtime_error("invalid co-simulation frame size");
    if (have < 4 + size) return Kind::None;
    body_ = begin_ + 4;
    bodySize_ = size;
    begin_ += 4 + size;

    const uint8_t* topic = head + 6;
    const size_t topicSize = head[4] | size_t(head[5]) << 8;
    if (topicSize > size - 2) throw std::runtime_error("invalid topic length");
    const uint8_t *message = topic + topicSize, *end = head + 4 + size;
    const bool clock = topicSize == kClockTopicSize && std::memcmp(topic, kClockTopic, kClockTopicSize) == 0;
    uint64_t ns = 0;
    const uint8_t* rest = readTime(message, end, ns);
    if (!rest) throw std::runtime_error("truncated protobuf");
    // TimeWaiting is field 41, a submessage: tag 41 << 3 | 2 as a varint.
    const bool waiting = !clock && end - rest >= 2 && rest[0] == 0xCA && rest[1] == 0x02;
    if (!clock && !waiting) return Kind::Message;
    simNs_ = ns;
    return clock ? Kind::Clock : Kind::Waiting;
}

bool CosimPump::fill(int fd) {
    if (begin_ > 0) {
        std::memmove(buffer_.data(), buffer_.data() + begin_, end_ - begin_);
        end_ -= begin_;
        begin_ = 0;
    }
    if (end_ == buffer_.size()) buffer_.resize(buffer_.size() * 2);  // next() caps a frame's size
    const ssize_t got = recv(fd, buffer_.data() + end_, buffer_.size() - end_, MSG_DONTWAIT);
    if (got == 0) return false;
    if (got > 0) end_ += size_t(got);
    else if (errno == ECONNRESET) return false;
    else if (errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR) fail("co-simulation read");
    return true;
}

PumpStop CosimPump::run(int cosim, int uart, const int* others, size_t otherCount, int limitMs,
                        const std::function<PumpStop(bool waiting)>& onTime) {
    using Clock = std::chrono::steady_clock;
    const auto deadline = Clock::now() + std::chrono::milliseconds(limitMs);
    std::vector<pollfd> watched{{cosim, POLLIN, 0}, {-1, POLLIN, 0}};  // poll() skips a negative fd
    for (size_t i = 0; i < otherCount; ++i) watched.push_back({others[i], POLLIN, 0});
    for (bool looked = false;; looked = true) {
        for (Kind kind; (kind = next()) != Kind::None;) {
            if (kind == Kind::Message) return PumpStop::Frame;
            if (const PumpStop stop = onTime(kind == Kind::Waiting); stop != PumpStop::Idle) return stop;
        }
        const auto left = std::chrono::duration_cast<std::chrono::milliseconds>(deadline - Clock::now()).count();
        if (looked && left <= 0) return PumpStop::Idle;
        watched[1].fd = uartReady_ ? -1 : uart;
        if (poll(watched.data(), nfds_t(watched.size()), int(std::max<long long>(left, 0))) < 0) {
            if (errno == EINTR) return PumpStop::Idle;
            fail("co-simulation wait");
        }
        if (watched[1].revents) uartReady_ = true;
        // The caller's sockets go first, so a command applies before the time that follows it.
        if (std::any_of(watched.begin() + 2, watched.end(), [](const pollfd& p) { return p.revents != 0; }))
            return PumpStop::Other;
        if (watched[0].revents && !fill(cosim)) return PumpStop::Closed;
    }
}

void sendAll(int fd, const uint8_t* data, size_t size) {
#ifdef MSG_NOSIGNAL
    constexpr int flags = MSG_NOSIGNAL;
#else
    constexpr int flags = 0;  // Python ignores SIGPIPE
#endif
    while (size > 0) {
        const ssize_t sent = send(fd, data, size, flags);
        if (sent >= 0) {
            data += sent;
            size -= size_t(sent);
        } else if (errno == EAGAIN || errno == EWOULDBLOCK) {
            pollfd room{fd, POLLOUT, 0};
            if (poll(&room, 1, 2000) == 0) throw std::runtime_error("co-simulation write timed out");
        } else if (errno != EINTR) {
            fail("co-simulation write");
        }
    }
}

}  // namespace emu
#endif
