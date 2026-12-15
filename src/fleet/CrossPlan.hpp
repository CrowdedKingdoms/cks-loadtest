#pragma once

#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <mutex>
#include <vector>

/// The plan for new crossings, second by second, and the books of what the
/// client asked of the realtime servers in each second.
///
/// A fleet of real game servers starts a crossing when a player walks over a
/// border, at the pace its players walk. It does not walk them faster because
/// the platform is slow to answer. With the bound in force (`--cross-rate-bound`,
/// the default) this client does the same:
///
///   - a second may start at most its plan of new crossings (`--cross-rate`
///     of them). A walker that reaches a border after that is turned back and
///     walks on inside its region;
///   - what a second did not start is not passed to the next second. It is
///     counted as skipped, so a run that fell behind its plan says so and never
///     catches up in a burst.
///
/// Without the bound nothing is refused. The books are kept either way, so two
/// runs can be compared.
///
/// One mutex: it is taken once for a crossing, a carry attempt, a FLEET_CARRY
/// sent and a result received, a few thousand times a second at most.
namespace lt::fleet {

class CrossPlan {
public:
    /// A row of the per-second record: seconds since the first event, the plan
    /// for that second (0 outside the measured window), crossings started,
    /// walkers turned back at the rate, carry attempts, FLEET_CARRY sent and
    /// FLEET_CARRY_RESULT received.
    struct Second {
        uint32_t t = 0;
        uint32_t planned = 0;
        uint32_t started = 0;
        uint32_t turnedBack = 0;
        uint32_t attempts = 0;
        uint32_t frames = 0;
        uint32_t results = 0;
        bool measured = false;
    };

    struct Totals {
        bool bound = false;
        double ratePerS = 0;
        // The measured window.
        uint64_t planned = 0;
        uint64_t started = 0;
        uint64_t skipped = 0;        // planned in a second and not started in it
        uint64_t turnedBack = 0;     // reached a border after the second's plan was used
        uint64_t peakStartedPerS = 0;
        uint64_t peakAttemptsPerS = 0;
        uint64_t peakFramesPerS = 0;
        // The whole run, the join included.
        uint64_t startedRun = 0;
        uint64_t turnedBackRun = 0;
        uint64_t peakStartedPerSRun = 0;
        uint64_t peakAttemptsPerSRun = 0;
        uint64_t peakFramesPerSRun = 0;
        std::vector<Second> seconds;
        uint64_t secondsNotRecorded = 0;
    };

    static constexpr size_t kMaxSeconds = 7200;

    CrossPlan(double ratePerS, bool bound) : rate_(std::max(0.0, ratePerS)), bound_(bound) {}

    bool bound() const { return bound_; }

    /// A walker stands across a border. True: the crossing starts. False, only
    /// with the bound: this second's plan is used up and the walker turns back.
    bool tryStart(int64_t nowNs) {
        std::lock_guard<std::mutex> lock(mu_);
        roll(nowNs);
        if (bound_ && cur_.started >= cur_.planned) {
            ++cur_.turnedBack;
            return false;
        }
        ++cur_.started;
        return true;
    }

    void noteAttempt(int64_t nowNs) {
        std::lock_guard<std::mutex> lock(mu_);
        roll(nowNs);
        ++cur_.attempts;
    }
    void noteFrame(int64_t nowNs) {
        std::lock_guard<std::mutex> lock(mu_);
        roll(nowNs);
        ++cur_.frames;
    }
    void noteResult(int64_t nowNs) {
        std::lock_guard<std::mutex> lock(mu_);
        roll(nowNs);
        ++cur_.results;
    }

    /// Close the seconds that have ended. The run's main loop calls it, so a
    /// second in which nothing happened is still counted against the plan.
    void tick(int64_t nowNs) {
        std::lock_guard<std::mutex> lock(mu_);
        roll(nowNs);
    }

    /// The measured window opens: its seconds are counted from here.
    void openWindow(int64_t nowNs) {
        std::lock_guard<std::mutex> lock(mu_);
        roll(nowNs);
        closeSecond(1.0);
        measured_ = true;
        rebase(nowNs);
    }

    /// The measured window closes. The second it closes in is counted for the
    /// part of it that ran.
    void closeWindow(int64_t nowNs) {
        std::lock_guard<std::mutex> lock(mu_);
        if (!measured_) return;
        roll(nowNs);
        const double part = static_cast<double>(nowNs - secondStartNs()) * 1e-9;
        closeSecond(std::clamp(part, 0.0, 1.0));
        measured_ = false;
        rebase(nowNs);
    }

    /// Crossings a walk brought to a border so far (started and turned back):
    /// what the speed controller holds on the target when the bound is in force.
    uint64_t arrivals() const {
        std::lock_guard<std::mutex> lock(mu_);
        return t_.startedRun + t_.turnedBackRun + cur_.started + cur_.turnedBack;
    }

    /// Everything up to the last closed second.
    Totals totals() const {
        std::lock_guard<std::mutex> lock(mu_);
        Totals t = t_;
        t.bound = bound_;
        t.ratePerS = rate_;
        return t;
    }

    /// The plan of second `k` of the window: whole crossings, so that the sum
    /// over a run is the rate times its length whatever the rate's fraction.
    uint32_t planFor(int64_t k) const {
        if (rate_ <= 0 || k < 0) return 0;
        return static_cast<uint32_t>(std::floor(rate_ * static_cast<double>(k + 1)) -
                                     std::floor(rate_ * static_cast<double>(k)));
    }

private:
    static constexpr int64_t kSecondNs = 1000000000LL;

    int64_t secondStartNs() const { return baseNs_ + second_ * kSecondNs; }

    void rebase(int64_t nowNs) {
        baseNs_ = nowNs;
        second_ = 0;
        cur_ = Second{};
        cur_.planned = planFor(0);
    }

    void roll(int64_t nowNs) {
        if (baseNs_ == 0) {
            originNs_ = nowNs;
            rebase(nowNs);
            return;
        }
        const int64_t k = (nowNs - baseNs_) / kSecondNs;
        while (second_ < k) {
            closeSecond(1.0);
            ++second_;
            cur_ = Second{};
            cur_.planned = planFor(second_);
        }
    }

    /// Put the current second in the books. `part` is how much of it ran.
    void closeSecond(double part) {
        t_.startedRun += cur_.started;
        t_.turnedBackRun += cur_.turnedBack;
        t_.peakStartedPerSRun = std::max<uint64_t>(t_.peakStartedPerSRun, cur_.started);
        t_.peakAttemptsPerSRun = std::max<uint64_t>(t_.peakAttemptsPerSRun, cur_.attempts);
        t_.peakFramesPerSRun = std::max<uint64_t>(t_.peakFramesPerSRun, cur_.frames);
        uint32_t plan = 0;
        if (measured_) {
            plan = part >= 1.0 ? cur_.planned
                               : static_cast<uint32_t>(std::floor(cur_.planned * part));
            t_.planned += plan;
            t_.started += cur_.started;
            t_.turnedBack += cur_.turnedBack;
            if (plan > cur_.started) t_.skipped += plan - cur_.started;
            t_.peakStartedPerS = std::max<uint64_t>(t_.peakStartedPerS, cur_.started);
            t_.peakAttemptsPerS = std::max<uint64_t>(t_.peakAttemptsPerS, cur_.attempts);
            t_.peakFramesPerS = std::max<uint64_t>(t_.peakFramesPerS, cur_.frames);
        }
        const bool empty = cur_.started == 0 && cur_.turnedBack == 0 && cur_.attempts == 0 &&
                           cur_.frames == 0 && cur_.results == 0 && plan == 0;
        if (!empty) {
            if (t_.seconds.size() < kMaxSeconds) {
                Second row = cur_;
                row.t = static_cast<uint32_t>((secondStartNs() - originNs_) / kSecondNs);
                row.planned = plan;
                row.measured = measured_;
                t_.seconds.push_back(row);
            } else {
                ++t_.secondsNotRecorded;
            }
        }
        cur_.started = cur_.turnedBack = cur_.attempts = cur_.frames = cur_.results = 0;
    }

    const double rate_;
    const bool bound_;
    mutable std::mutex mu_;
    int64_t originNs_ = 0;
    int64_t baseNs_ = 0;
    int64_t second_ = 0;
    bool measured_ = false;
    Second cur_;
    Totals t_;
};

/// The share of a plan a healthy run skips by chance alone: players reach
/// borders at random, so a second's count varies by about its square root, and
/// a second that came short is not made up. About 0.4 / sqrt(rate): 2.5% at 250
/// crossings a second, 3.3% at 150, 6.3% at 40.
inline double skippedShareFromChance(double ratePerS) {
    return ratePerS > 0 ? std::min(1.0, 0.4 / std::sqrt(ratePerS)) : 0.0;
}

/// A run whose skipped crossings are more than this share of its plan did not
/// run its plan, and its summary says so whatever its pass conditions say: a
/// tenth, or twice what chance alone gives where that is more (a low rate).
inline double skippedShareLimit(double ratePerS) {
    return std::max(0.10, 2.0 * skippedShareFromChance(ratePerS));
}

} // namespace lt::fleet
