// Narrow, exception-contained C ABI for the Python UART/co-simulation bridge.
#include "cosim_pump.h"
#include "gps_receiver.h"
#include <cstdio>
#include <exception>
#include <new>
#include <stdexcept>

#ifdef _WIN32
#define GPS_API extern "C" __declspec(dllexport)
#else
#define GPS_API extern "C" __attribute__((visibility("default")))
#endif

namespace {
struct Model { emu::GpsRoute route; emu::GpsReceiver receiver; std::string error; };
template <class F> int guarded(Model* model, F call) noexcept {
    if (!model) return 0;
    try { call(); model->error.clear(); return 1; }
    catch (const std::exception& error) { model->error = error.what(); }
    catch (...) { model->error = "GPS model failed"; }
    return 0;
}
}

GPS_API Model* gps_create() noexcept { try { return new Model; } catch (...) { return nullptr; } }
GPS_API void gps_destroy(Model* model) noexcept { delete model; }
GPS_API const char* gps_error(Model* model) noexcept { return model ? model->error.c_str() : "No GPS model"; }
GPS_API int gps_load_route(Model* model, const char* path, int64_t startUtcMs) noexcept {
    return guarded(model, [&] {
        emu::GpsRoute route;
        std::string error;
        if (!emu::GpsRoute::load(path, route, error)) throw std::runtime_error(error);
        model->route = std::move(route);
        model->receiver.setRoute(&model->route, startUtcMs);
    });
}
GPS_API int gps_apply(Model* model, int powered, int antenna, int sky, int ack,
                      uint32_t fixMs, uint32_t coldFixMs, uint64_t monoMs, int64_t utcMs) noexcept {
    return guarded(model, [&] {
        if (ack < 0 || ack > 2) throw std::runtime_error("Invalid GPS ACK mode");
        if (sky < 0 || sky > 5) throw std::runtime_error("Invalid GPS sky mode");
        emu::GpsSettings settings;
        settings.powered = powered; settings.antennaConnected = antenna;
        settings.skyVisible = sky != 0;
        settings.followRouteSky = sky == 5;
        settings.skyQuality = sky == 2 ? emu::GpsSkyQuality::Weak
                            : sky == 4 ? emu::GpsSkyQuality::Urban
                            : sky == 3 ? emu::GpsSkyQuality::Worst
                            : emu::GpsSkyQuality::Clear;
        settings.ackMode = static_cast<emu::GpsAckMode>(ack); settings.timeToFixMs = fixMs;
        settings.coldFixMs = coldFixMs;
        model->receiver.apply(settings, {monoMs, utcMs});
    });
}
GPS_API int gps_set_seed(Model* model, uint64_t seed) noexcept {
    return guarded(model, [&] { model->receiver.setNoiseSeed(seed); });
}
// The reception in effect, in gps_apply()'s numbering (0..4; never 5).
GPS_API int gps_sky_at(Model* model, int64_t utcMs) noexcept {
    if (!model) return -1;
    const emu::GpsSky sky = model->receiver.skyAt(utcMs);
    if (!sky.visible) return 0;
    return sky.quality == emu::GpsSkyQuality::Weak ? 2
         : sky.quality == emu::GpsSkyQuality::Worst ? 3
         : sky.quality == emu::GpsSkyQuality::Urban ? 4 : 1;
}
GPS_API int gps_lose_backup(Model* model) noexcept {
    return guarded(model, [&] { model->receiver.loseBackup(); });
}
GPS_API int gps_backup_lost(Model* model) noexcept { return model && model->receiver.backupLost() ? 1 : 0; }
GPS_API int gps_rebase(Model* model, uint64_t monoMs, int64_t utcMs) noexcept {
    return guarded(model, [&] { model->receiver.rebaseClock({monoMs, utcMs}); });
}
GPS_API int gps_from_firmware(Model* model, const uint8_t* data, size_t size,
                             uint64_t monoMs, int64_t utcMs) noexcept {
    return guarded(model, [&] { model->receiver.fromFirmware(data, size, {monoMs, utcMs}); });
}
GPS_API int gps_to_firmware(Model* model, uint8_t* data, size_t size,
                           uint64_t monoMs, int64_t utcMs) noexcept {
    int count = -1;
    if (!guarded(model, [&] { count = int(model->receiver.toFirmware(data, size, {monoMs, utcMs})); })) return -1;
    return count;
}
GPS_API uint64_t gps_next_byte_ms(Model* model) noexcept { return model->receiver.nextByteMonoMs(); }
GPS_API uint64_t gps_duration_ms(Model* model) noexcept { return model->route.durationMs(); }
GPS_API double gps_distance_m(Model* model) noexcept { return model->route.distanceM(); }

#ifndef _WIN32
#include <algorithm>
#include <cerrno>
#include <sys/socket.h>
#include <system_error>

// Both pumps return an emu::PumpStop. `body` and `bodySize` describe the frame when it is Frame.
struct PumpView { uint64_t simNs; const uint8_t* body; size_t bodySize; };
struct Pump { emu::CosimPump pump; std::string error; int errorNumber = 0; };
namespace {
template <class F> int pumped(Pump* pump, PumpView* view, F call) noexcept {
    try {
        const emu::PumpStop stop = call();
        view->body = pump->pump.body();
        view->bodySize = pump->pump.bodySize();
        return int(stop);
    }
    catch (const std::system_error& error) { pump->error = error.what(); pump->errorNumber = error.code().value(); }
    catch (const std::exception& error) { pump->error = error.what(); pump->errorNumber = 0; }
    catch (...) { pump->error = "co-simulation pump failed"; pump->errorNumber = 0; }
    return int(emu::PumpStop::Failed);
}
}

GPS_API Pump* cosim_create() noexcept { try { return new Pump; } catch (...) { return nullptr; } }
GPS_API void cosim_destroy(Pump* pump) noexcept { delete pump; }
GPS_API const char* cosim_error(Pump* pump) noexcept { return pump->error.c_str(); }
GPS_API int cosim_errno(Pump* pump) noexcept { return pump->errorNumber; }  // 0 if no system call failed

// For a client that only needs to know the time: skips clock broadcasts, keeping the latest.
GPS_API int cosim_wait(Pump* pump, int cosim, const int* others, size_t otherCount, int limitMs,
                       PumpView* view) noexcept {
    return pumped(pump, view, [&] {
        return pump->pump.run(cosim, -1, others, otherCount, limitMs, [&](bool waiting) {
            if (waiting) return emu::PumpStop::Frame;
            view->simNs = std::max(view->simNs, pump->pump.simNs());  // only a reset, which is a Frame, rewinds
            return emu::PumpStop::Idle;
        });
    });
}

// The receiver's clock and UART. `utcNs` moves with `view->simNs`; both stay correct wherever
// the pump stops. It stops with Due once `utcNs` reaches `dueUtcNs`, or when the route changes the
// sky. `grant` is the frame that lets a held chip run on, or null at normal speed.
GPS_API int gps_pump(Model* model, Pump* pump, int cosim, int uart, const int* others, size_t otherCount,
                     int limitMs, const uint8_t* grant, size_t grantSize, int64_t dueUtcNs, PumpView* view,
                     int64_t* utcNs, uint64_t* sentBytes) noexcept {
    return pumped(pump, view, [&] {
        const int sky = gps_sky_at(model, *utcNs / 1000000);
        uint8_t bytes[4096];
        return pump->pump.run(cosim, uart, others, otherCount, limitMs, [&](bool waiting) {
            const uint64_t simNs = pump->pump.simNs();
            if (simNs < view->simNs) return emu::PumpStop::Frame;  // the chip restarted
            *utcNs += int64_t(simNs - view->simNs);
            view->simNs = simNs;
            const emu::WorldClock now{simNs / 1000000, *utcNs / 1000000};
            if (pump->pump.takeUartReady()) {
                ssize_t got;
                while ((got = recv(uart, bytes, sizeof(bytes), MSG_DONTWAIT)) > 0)
                    model->receiver.fromFirmware(bytes, size_t(got), now);
                if (got == 0) return emu::PumpStop::Closed;
                if (errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR)
                    throw std::system_error(errno, std::generic_category(), "GPS UART read");
            }
            // Every time, even with no byte due: this also moves the receiver's own clock on.
            while (const size_t count = model->receiver.toFirmware(bytes, sizeof(bytes), now)) {
                emu::sendAll(uart, bytes, count);
                *sentBytes += count;
            }
            if (waiting && grant) emu::sendAll(cosim, grant, grantSize);
            const bool due = *utcNs >= dueUtcNs || gps_sky_at(model, now.utcMs) != sky;
            return due ? emu::PumpStop::Due : emu::PumpStop::Idle;
        });
    });
}
#endif
