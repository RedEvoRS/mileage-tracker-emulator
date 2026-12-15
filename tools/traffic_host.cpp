// Feed the emulator's receiver to the tracker's host UART stub. Include the
// existing fixture to share its globals, resetWorld and fake filesystem.
#include "gps_receiver.h"
#define main tracker_test_main
#include "test_gps.cpp"
#undef main

int main(int argc, char** argv) {
    if (argc == 2 && std::string(argv[1]) == "--version") {
        puts(firmware::kVersion);
        return 0;
    }
    if (argc != 4) return 2;
    emu::GpsRoute route;
    std::string error;
    if (!emu::GpsRoute::load(argv[1], route, error)) {
        fprintf(stderr, "Invalid traffic route: %s\n", error.c_str());
        return 2;
    }
    resetWorld();
    gNavPvtWaitMs = 0;
    configureGps();
    constexpr int64_t epoch = 1735732800000LL;
    emu::GpsReceiver receiver;
    receiver.setRoute(&route, epoch);
    emu::GpsSettings settings;
    receiver.apply(settings, {0, epoch});
    const std::string sky(argv[2]);
    unsigned resumes = 0, finalized = 0;
    double meters = 0;
    Serial.onWrite = [&](const std::string& line) {
        if (line.starts_with("Trip finalized:")) {
            ++finalized;
            meters += gTripMeters;
        }
    };
    // Change sky 90 s into the route, during the first stop.
    // Restore clear reception for the final park.
    while (g_millis < route.durationMs() + 360000) {
        const emu::WorldClock now{g_millis, epoch + g_millis};
        auto quality = emu::GpsSkyQuality::Clear;
        if (g_millis >= 90000 && g_millis < route.durationMs()) {
            if (sky == "urban") quality = emu::GpsSkyQuality::Urban;
            if (sky == "worst") quality = emu::GpsSkyQuality::Worst;
        }
        if (quality != settings.skyQuality) {
            settings.skyQuality = quality;
            receiver.apply(settings, now);
        }
        if (!GPSSerial.tx.empty()) {
            receiver.fromFirmware(reinterpret_cast<const uint8_t*>(GPSSerial.tx.data()), GPSSerial.tx.size(), now);
            GPSSerial.tx.clear();
        }
        uint8_t bytes[256];
        const auto n = receiver.toFirmware(bytes, sizeof bytes, now);
        GPSSerial.rx.append(reinterpret_cast<const char*>(bytes), n);
        const auto before = gState;
        loop();
        if (before == COOLDOWN && gState == ACTIVE) ++resumes;
        if (g_millis < now.monoMs + 10) g_millis = now.monoMs + 10;
    }
    auto files = tripFiles();
    if (gState != IDLE || files.size() != finalized || receiver.dynamicModel() != 4 || !gNavPvt.seen) {
        fprintf(stderr, "Traffic replay ended without configured GPS or with an unfinished trip\n");
        return 1;
    }
    for (unsigned i = 0; i < files.size(); ++i) {
        std::ofstream out(std::string(argv[3]) + "/" + std::to_string(i) + ".gpx", std::ios::binary);
        out << g_disk.files.at(files[i]);
        out.close();
        if (!out) return 1;
    }
    printf("%.9f %.9f %u %u\n", route.distanceM(), meters, finalized, resumes);
}
