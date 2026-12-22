// Standalone u-blox MAX-M10S GPS receiver and route model for the emulator.
// Route format (plain UTF-8; see world/GPS.md):
//   origin <lat_int> <lon_int> [alt_m]            # required first; whole integers only
//   park <seconds>                                # stay stopped for <seconds>
//   drive <heading_deg> <dist[m|km|mi]> <mph>     # straight leg with smooth accel/brake
//   turn <delta_deg> <radius_m[m]> <mph>          # +right/-left circular arc
//   sky <on|off|weak|worst|urban>                 # reception from this point of the route on
#pragma once

#include <cstddef>
#include <cstdint>
#include <deque>
#include <string>
#include <vector>

namespace emu {

struct WorldClock { uint64_t monoMs; int64_t utcMs; }; // monoMs = sketch millis() since boot; utcMs = world UTC (Unix epoch ms)
enum class GpsAckMode { Ack, Nak, Silent };
enum class GpsSkyQuality { Clear = 0, Weak = 1, Worst = 2, Urban = 3 };
struct GpsSky { bool visible = true; GpsSkyQuality quality = GpsSkyQuality::Clear; };

struct GpsSettings {
    bool powered = true;          // ALDO4 at 3.3 V and GPS_EN high
    bool antennaConnected = true;
    bool skyVisible = true;       // false = no fix (garage/tunnel)
    GpsSkyQuality skyQuality = GpsSkyQuality::Clear; // Degraded modes retain a valid, noisy fix
    bool followRouteSky = false;  // true = the route's `sky` lines decide, instead of the two fields above
    GpsAckMode ackMode = GpsAckMode::Ack;
    // How long the receiver needs an open sky after power-on before its first fix.
    uint32_t timeToFixMs = 2000;  // hot start, with the backup kept
    uint32_t coldFixMs = 33000;   // cold start, after losing the backup
};

class GpsRoute {
public:
    static bool load(const std::string& path, GpsRoute& out, std::string& error);
    static bool parse(const std::string& text, GpsRoute& out, std::string& error);
    struct Sample { double latDeg, lonDeg, speedMps, courseDeg, altM; };
    Sample at(uint64_t routeMs) const;   // before start / after end = parked at the ends
    GpsSky skyAt(uint64_t routeMs) const; // from the latest `sky` line; clear before the first one
    uint64_t nextSkyChange(uint64_t routeMs) const; // when the next `sky` line starts; UINT64_MAX after the last
    uint64_t durationMs() const { return totalDurationMs_; }
    double distanceM() const { return totalDistanceM_; } // moving distance along the route

private:
    struct Leg {
        enum class Kind : uint8_t { Park, Drive, Turn };
        Kind kind = Kind::Park;
        uint64_t startMs = 0;
        double startLat = 0, startLon = 0, startHdg = 0, deltaHdg = 0, radiusM = 0, distM = 0;
        double v0 = 0, vp = 0, v1 = 0, tAcc = 0, tCruise = 0, tDec = 0, dAcc = 0, dCruise = 0;
    };
    double originLat_ = 0, originLon_ = 0, altM_ = 250.0, endLat_ = 0, endLon_ = 0, endHdg_ = 0;
    uint64_t totalDurationMs_ = 0;
    double totalDistanceM_ = 0;
    std::vector<Leg> legs_;
    struct SkyChange { uint64_t startMs = 0; GpsSky sky; };
    std::vector<SkyChange> skyChanges_; // in route order
};

// UTC is modelled apart from position. The board feeds the receiver's backup
// domain (V_BCKP) from the battery, so by default its RTC keeps UTC across a
// power cut and NMEA/NAV-PVT carry time before the first fix. loseBackup()
// models that supply also going: the next power-on has no UTC until a fix, and
// that fix takes a cold start.
class GpsReceiver {
public:
    GpsReceiver();
    void setRoute(const GpsRoute* route, int64_t routeStartUtcMs); // route time = utcMs - routeStartUtcMs; nullptr = parked
    void setNoiseSeed(uint64_t seed) { noiseSeed_ = seed; } // another seed = the same drive with different noise
    void apply(const GpsSettings& settings, const WorldClock& now);
    GpsSky skyAt(int64_t utcMs) const;   // reception in effect: the route's or the settings'
    void rebaseClock(const WorldClock& now); // chip clock reset; external receiver/configuration stays powered
    void fromFirmware(const uint8_t* data, size_t len, const WorldClock& now);   // bytes the sketch wrote to the GPS UART
    size_t toFirmware(uint8_t* out, size_t max, const WorldClock& now);          // bytes due by `now`, paced at 960 B/s
    uint64_t nextByteMonoMs() const;     // earliest monoMs when more bytes are due (UINT64_MAX if none)
    uint8_t dynamicModel() const { return config_.dynModel; }
    void loseBackup();                   // backup domain loses its RTC: the next power-on has no UTC until a fix
    bool backupLost() const { return backupLossPending_ || !backupUtc_; } // until a fix after a later power-on
    bool utcValid() const { return utcValid_; } // NMEA time/date and NAV-PVT validDate/validTime this epoch

private:
    struct Config { uint8_t rateRmc = 1, rateGga = 1, rateGsv = 1, rateGsa = 1, rateVtg = 1, rateGll = 1, rateNavPvt = 0, dynModel = 0; };
    struct TxBurst { uint64_t nextDueUnits = 0; size_t offset = 0; std::string bytes; };
    struct UbxRx {
        uint32_t pos = 0; uint16_t len = 0;
        uint8_t cls = 0, id = 0, ckA = 0, ckB = 0;
        bool ckAOk = false;
        uint8_t payload[512] = {};
    };
    void initPowerOn(const WorldClock& now);
    void resetOnPowerOff();
    void advanceEpochs(const WorldClock& now);
    void emitEpoch(uint64_t epochMonoMs, int64_t epochUtcMs);
    void enqueueTx(std::string bytes, uint64_t startMonoMs);
    void handleCfgValset(const uint8_t* payload, uint16_t len, uint64_t monoMs);
    void sendMonRf(uint64_t monoMs);
    // Every consumer of random numbers restarts its own sequence each second, from the seed
    // and the second of the route. So the noise on a fix never depends on when the firmware
    // booted, polled MON-RF or asked for GSV.
    enum class Noise : uint64_t { Fix = 1, Signals = 2, Rf = 3 };
    void startNoise(Noise use, int64_t utcMs);
    void countSearch(int64_t toUtcMs);
    uint64_t routeMsAt(int64_t utcMs) const { return utcMs > routeStartUtcMs_ ? uint64_t(utcMs - routeStartUtcMs_) : 0ULL; }
    uint64_t nextRand();
    double randSigned();
    double randNorm();

    GpsSettings settings_;
    Config config_;
    const GpsRoute* route_ = nullptr;
    int64_t routeStartUtcMs_ = 0, lastUtcMs_ = 0, nextEpochUtcMs_ = 0;
    bool clockSynced_ = false;
    bool utcValid_ = false;          // receiver knows UTC: from backup at power-on, or from a fix
    bool backupUtc_ = true;          // backup RTC holds UTC (retained by default, as on the board)
    bool backupLossPending_ = false; // loseBackup() takes effect at the next power-on
    bool coldStart_ = false;         // this power-on began without the backup
    uint64_t searchMs_ = 0;          // time since power-on with a sky to search
    int64_t searchedToUtcMs_ = 0;    // searchMs_ is counted up to here
    uint64_t powerOnMonoMs_ = 0, lastMonoMs_ = 0, epochIndex_ = 0, txWireFreeUnits_ = 0;
    size_t txQueuedBytes_ = 0;
    std::deque<TxBurst> txQueue_;
    UbxRx rx_;
    uint64_t noiseSeed_ = 0, rngState_ = 0;
    double driftNorthM_ = 0, driftEastM_ = 0, skyNoise_ = 0, weakSpeedMps_ = 0;
};

} // namespace emu
