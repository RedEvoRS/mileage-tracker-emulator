// Narrow, exception-contained C ABI for the Python UART/co-simulation bridge.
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
                      uint32_t fixMs, uint64_t monoMs, int64_t utcMs) noexcept {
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
