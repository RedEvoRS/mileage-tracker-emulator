// Feed the emulator's receiver to the tracker's host UART stub. Include the
// existing fixture to share its globals, resetWorld and fake filesystem.
#include "gps_receiver.h"
#define main tracker_test_main
#include "test_gps.cpp"
#undef main

// Usage: traffic <route> <clear|urban|weak|worst|route> <out_dir> [options]
//   `route` takes the sky from the route file's own `sky` lines.
//   --sky-from MS         degraded sky starts at this route time (default 90000)
//   --sky-until MS        and ends here (default: the end of the route)
//   --power-off-after MS  USB power goes off this long after the route ends
//                         and the replay stops 18 s later; the firmware must
//                         have seen VBUS go away
//   --seed N              GPS noise seed (default 0)
//   --epoch MS            UTC milliseconds at route time 0 (default 2025-01-01 12:00)
// Without --power-off-after, USB stays on and the replay runs 6 min past the route.
struct Options {
    int64_t skyFrom = 90000;
    int64_t skyUntil = -1;
    int64_t powerOffAfter = -1;
    int64_t epoch = 1735732800000LL;
    int64_t seed = 0;
};

static bool parseOptions(int argc, char** argv, Options& options) {
    for (int i = 4; i < argc; i += 2) {
        if (i + 1 >= argc) return false;
        const std::string name(argv[i]);
        int64_t value;
        try {
            size_t used = 0;
            value = std::stoll(argv[i + 1], &used);
            if (argv[i + 1][used] != '\0') return false;
        } catch (const std::exception&) {
            return false;
        }
        if (name == "--sky-from") options.skyFrom = value;
        else if (name == "--sky-until") options.skyUntil = value;
        else if (name == "--power-off-after") options.powerOffAfter = value;
        else if (name == "--epoch") options.epoch = value;
        else if (name == "--seed" && value >= 0) options.seed = value;
        else return false;
    }
    return true;
}

int main(int argc, char** argv) {
    if (argc == 2 && std::string(argv[1]) == "--version") {
        puts(firmware::kVersion);
        return 0;
    }
    Options options;
    if (argc < 4 || !parseOptions(argc, argv, options)) {
        fprintf(stderr, "Usage: traffic <route> <sky> <out_dir> [--sky-from MS] [--sky-until MS] "
                        "[--power-off-after MS] [--epoch MS] [--seed N]\n");
        return 2;
    }
    emu::GpsRoute route;
    std::string error;
    if (!emu::GpsRoute::load(argv[1], route, error)) {
        fprintf(stderr, "Invalid traffic route: %s\n", error.c_str());
        return 2;
    }
    const auto durationMs = static_cast<int64_t>(route.durationMs());
    const int64_t skyUntil = options.skyUntil < 0 ? durationMs : options.skyUntil;
    const bool powerCut = options.powerOffAfter >= 0;
    const int64_t cutMs = durationMs + options.powerOffAfter;
    const int64_t endMs = powerCut ? cutMs + 18000 : durationMs + 360000;
    resetWorld();
    gNavPvtWaitMs = 0;
    configureGps();
    const int64_t epoch = options.epoch;
    emu::GpsReceiver receiver;
    receiver.setRoute(&route, epoch);
    receiver.setNoiseSeed(uint64_t(options.seed));
    const std::string sky(argv[2]);
    emu::GpsSettings settings;
    settings.followRouteSky = sky == "route";
    receiver.apply(settings, {0, epoch});
    unsigned resumes = 0, finalized = 0;
    double meters = 0;
    Serial.onWrite = [&](const std::string& line) {
        if (line.starts_with("Trip finalized:")) {
            ++finalized;
            meters += gTripMeters;
        }
    };
    // By default the sky changes 90 s into the route, during the first stop,
    // and clear reception returns for the final park.
    bool cut = false;
    while (g_millis < endMs) {
        if (powerCut && !cut && static_cast<int64_t>(g_millis) >= cutMs) {
            // Car off: USB goes away and the PMU raises its removal interrupt.
            cut = true;
            PMU.vbusIn = false;
            PMU.removeIrq = true;
            onPmuIrq();
        }
        const emu::WorldClock now{g_millis, epoch + g_millis};
        auto quality = emu::GpsSkyQuality::Clear;
        if (static_cast<int64_t>(g_millis) >= options.skyFrom && static_cast<int64_t>(g_millis) < skyUntil) {
            if (sky == "urban") quality = emu::GpsSkyQuality::Urban;
            if (sky == "weak") quality = emu::GpsSkyQuality::Weak;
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
    if ((powerCut && !gVbusLost) || gState != IDLE || files.size() != finalized ||
        receiver.dynamicModel() != 4 || !gNavPvt.seen) {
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
