#include "logic.hpp"

#include "game.hpp"

#include "buf.hpp"

#include <algorithm>
#include <cmath>
#include <initializer_list>

namespace ckmc {

uint64_t seedFromName(std::string_view name) {
  uint64_t h = 14695981039346656037ULL;
  for (char c : name) {
    h ^= static_cast<uint8_t>(c);
    h *= 1099511628211ULL;
  }
  return h;
}

uint64_t Rng::next() {
  state_ += 0x9E3779B97F4A7C15ULL;
  uint64_t z = state_;
  z = (z ^ (z >> 30)) * 0xBF58476D1CE4E5B9ULL;
  z = (z ^ (z >> 27)) * 0x94D049BB133111EBULL;
  return z ^ (z >> 31);
}

double Rng::unit() { return static_cast<double>(next() >> 11) * (1.0 / 9007199254740992.0); }

double Rng::range(double lo, double hi) { return lo + (hi - lo) * unit(); }

int Rng::rangeInt(int lo, int hi) {
  if (hi <= lo) return lo;
  auto span = static_cast<uint64_t>(hi - lo) + 1;
  return lo + static_cast<int>(next() % span);
}

void Wander::reset(Rng& rng) {
  heading = rng.range(0.0, 2.0 * kPi);
  hold = rng.rangeInt(kWanderHoldMinTicks, kWanderHoldMaxTicks);
}

void Wander::turn(Rng& rng) {
  double by = rng.range(kWanderMinTurn, kWanderMaxTurn);
  if (rng.next() & 1) by = -by;
  // The heading can be negative after a mirror at an edge. Keep it in [0, 2 pi).
  heading = std::fmod(heading + by + 2.0 * kPi, 2.0 * kPi);
  if (heading < 0) heading += 2.0 * kPi;
  hold = rng.rangeInt(kWanderHoldMinTicks, kWanderHoldMaxTicks);
}

void JavaRandom::setSeed(int64_t seed) {
  seed_ = (static_cast<uint64_t>(seed) ^ 0x5DEECE66DULL) & ((1ULL << 48) - 1);
}

int JavaRandom::next(int bits) {
  seed_ = (seed_ * 0x5DEECE66DULL + 0xBULL) & ((1ULL << 48) - 1);
  return static_cast<int>(seed_ >> (48 - bits));
}

bool JavaRandom::nextBoolean() { return next(1) != 0; }

double JavaRandom::nextDouble() {
  auto hi = static_cast<int64_t>(next(26));
  auto lo = static_cast<int64_t>(next(27));
  return static_cast<double>((hi << 27) + lo) / static_cast<double>(1ULL << 53);
}

int JavaRandom::nextInt(int bound) {
  if (bound <= 0) return 0;
  int r = next(31);
  int m = bound - 1;
  if ((bound & m) == 0) return static_cast<int>((static_cast<int64_t>(bound) * r) >> 31);
  // Java's rejection loop. The compare is a signed 32-bit subtract, so it wraps.
  for (int u = r;;) {
    r = u % bound;
    auto diff = static_cast<int32_t>(static_cast<uint32_t>(u) - static_cast<uint32_t>(r) + static_cast<uint32_t>(m));
    if (diff >= 0) return r;
    u = next(31);
  }
}

int32_t javaStringHash(std::string_view name) {
  int32_t h = 0;
  for (unsigned char c : name) h = static_cast<int32_t>(static_cast<uint32_t>(h) * 31u + c);
  return h;
}

float nextJavaWanderYaw(float previous, JavaRandom& rng) {
  double mag = 30.0 + rng.nextDouble() * (180.0 - 30.0);
  double signedTurn = rng.nextBoolean() ? mag : -mag;
  float yaw = previous + static_cast<float>(signedTurn);
  yaw = std::fmod(yaw, 360.f);
  if (yaw <= -180.f) yaw += 360.f;
  if (yaw > 180.f) yaw -= 360.f;
  return yaw;
}

void javaWanderDelta(float yawDeg, double blocksPerTick, double& dx, double& dz) {
  double yawRad = static_cast<double>(yawDeg) * kPi / 180.0;
  dx = -std::sin(yawRad) * blocksPerTick;
  dz = std::cos(yawRad) * blocksPerTick;
}

bool JavaWander::tick(JavaRandom& rng, double blocksPerTick, double& dx, double& dz) {
  bool opened = legTicks <= 0;
  if (opened) {
    yaw = nextJavaWanderYaw(yaw, rng);
    legTicks = 160 + rng.nextInt(240);
  }
  legTicks--;
  javaWanderDelta(yaw, blocksPerTick, dx, dz);
  return opened;
}

void Wander::step(Rng& rng, const WanderBox& box, double x, double z, double stepLen, double& dx, double& dz) {
  dx = 0;
  dz = 0;
  if (box.enabled && !inBox(box, x, z)) {
    double insetX = std::min(kWanderInset, (box.maxX - box.minX) / 2.0);
    double insetZ = std::min(kWanderInset, (box.maxZ - box.minZ) / 2.0);
    double tx = std::clamp(x, box.minX + insetX, box.maxX - insetX);
    double tz = std::clamp(z, box.minZ + insetZ, box.maxZ - insetZ);
    double ddx = tx - x;
    double ddz = tz - z;
    double dist = std::hypot(ddx, ddz);
    if (dist <= 0.0) return;
    heading = std::atan2(ddz, ddx);
    double len = std::min(stepLen, dist);
    dx = ddx / dist * len;
    dz = ddz / dist * len;
    return;
  }
  hold--;
  if (hold <= 0) turn(rng);
  dx = std::cos(heading) * stepLen;
  dz = std::sin(heading) * stepLen;
  if (!box.enabled) return;
  bool mirrored = false;
  if (x + dx < box.minX || x + dx > box.maxX) {
    dx = -dx;
    mirrored = true;
  }
  if (z + dz < box.minZ || z + dz > box.maxZ) {
    dz = -dz;
    mirrored = true;
  }
  if (!mirrored) return;
  heading = std::atan2(dz, dx);
  // A box narrower than two steps: the mirrored step can leave by the other edge.
  if (x + dx < box.minX) dx = box.minX - x;
  else if (x + dx > box.maxX) dx = box.maxX - x;
  if (z + dz < box.minZ) dz = box.minZ - z;
  else if (z + dz > box.maxZ) dz = box.maxZ - z;
}

double rampAltitude(double current, double target, double maxStep) {
  double delta = target - current;
  if (std::fabs(delta) <= maxStep) return target;
  return current + (delta > 0 ? maxStep : -maxStep);
}

double rejoinBaseSeconds(int attempt) {
  if (attempt <= 1) return 2.0;
  if (attempt == 2) return 4.0;
  if (attempt == 3) return 8.0;
  if (attempt == 4) return 16.0;
  return 30.0;
}

int rejoinDelayTicks(int attempt, double unit) {
  double u = std::clamp(unit, 0.0, 1.0);
  return static_cast<int>(std::lround(rejoinBaseSeconds(attempt) * 20.0 * (0.75 + 0.5 * u)));
}

int spanSeconds(const std::string& text) {
  size_t at = 0;
  long total = 0;
  bool any = false;
  for (;;) {
    size_t start = at;
    long n = 0;
    while (at < text.size() && text[at] >= '0' && text[at] <= '9' && n < 100000000) n = n * 10 + (text[at++] - '0');
    if (at == start || at >= text.size() || text[at] != ' ') break;
    size_t unit = at + 1;
    long each = 0;
    size_t len = 0;
    if (text.compare(unit, 4, "hour") == 0) each = 3600, len = 4;
    else if (text.compare(unit, 6, "minute") == 0) each = 60, len = 6;
    else if (text.compare(unit, 6, "second") == 0) each = 1, len = 6;
    else break;
    at = unit + len;
    if (at < text.size() && text[at] == 's') at++;
    total += n * each;
    any = true;
    if (at < text.size() && text[at] == ' ') at++;
    else break;
  }
  if (!any) return -1;
  return static_cast<int>(std::min<long>(total, 24L * 3600L));
}

ToldAway readToldAway(const std::string& text) {
  ToldAway out;
  if (text.find("The shared world has a line") != std::string::npos) {
    out.what = Told::Line;
    static const std::string kAgain = "Join again in about ";
    size_t at = text.find(kAgain);
    if (at != std::string::npos) {
      int seconds = spanSeconds(text.substr(at + kAgain.size(), 64));
      if (seconds > 0) out.waitSeconds = seconds;
    } else if (text.find("Join again within 50 minutes") != std::string::npos) {
      out.waitSeconds = kLineAwayMaxSeconds;
    }
    static const std::string kAbout = "About ";
    static const std::string kAhead = " players are ahead of you";
    size_t ahead = text.find(kAhead);
    if (text.find("One player is ahead of you") != std::string::npos) {
      out.ahead = 1;
    } else if (ahead != std::string::npos) {
      size_t from = text.rfind(kAbout, ahead);
      if (from != std::string::npos) {
        long n = 0;
        for (size_t i = from + kAbout.size(); i < ahead; i++) {
          if (text[i] >= '0' && text[i] <= '9' && n < 100000000) n = n * 10 + (text[i] - '0');
          else if (text[i] != ',') {
            n = 0;
            break;
          }
        }
        out.ahead = n;
      }
    }
    return out;
  }
  if (text.find("The shared world is full") != std::string::npos) {
    out.what = Told::Full;
    return out;
  }
  if (text.find("Your game sent more than this server holds for a player it is moving to the next server") != std::string::npos) {
    out.what = Told::TooMuchWaiting;
    return out;
  }
  if (text.find("Your game from before is still being saved on this server") != std::string::npos) {
    out.what = Told::EarlierSaving;
    return out;
  }
  if (text.find("Another game of yours is still joining this server") != std::string::npos) {
    out.what = Told::StillJoining;
    return out;
  }
  if (text.find("multiplayer.disconnect.duplicate_login") != std::string::npos || text.find("You logged in from another location") != std::string::npos) {
    out.what = Told::OtherLogin;
    return out;
  }
  if (text.find("The shared world is busy") != std::string::npos) out.what = Told::Busy;
  return out;
}

LeavePlan leavePlan(double unitMoment, double unitAway) {
  LeavePlan plan;
  int moment = std::clamp(static_cast<int>(std::clamp(unitMoment, 0.0, 1.0) * 3.0), 0, 2);
  int away = std::clamp(static_cast<int>(std::clamp(unitAway, 0.0, 1.0) * 3.0), 0, 2);
  plan.moment = static_cast<LeaveMoment>(moment);
  plan.awayTicks = kLeaveAwayTicks[away];
  return plan;
}

bool takesHandingOn(double share, double unit, bool rejoins, bool armed, bool secondOpen) {
  return rejoins && !armed && !secondOpen && share > 0.0 && unit < share;
}

int leaveIntervalTicks(double perMinute, double unit, bool first) {
  double mean = 1200.0 / std::max(0.001, perMinute);
  double u = std::clamp(unit, 0.0, 1.0);
  double part = first ? 0.1 + 1.4 * u : 0.5 + u;
  return static_cast<int>(std::clamp(mean * part, 20.0, 2000000000.0));
}

Carried compareCarried(const std::map<int32_t, int64_t>& before, const std::map<int32_t, int64_t>& after, bool underWay) {
  int differing = 0;
  int64_t most = 0;
  auto look = [&](int32_t item) {
    auto b = before.find(item);
    auto a = after.find(item);
    int64_t by = (a == after.end() ? 0 : a->second) - (b == before.end() ? 0 : b->second);
    if (by == 0) return;
    differing++;
    most = std::max<int64_t>(most, by < 0 ? -by : by);
  };
  for (const auto& kv : before) look(kv.first);
  for (const auto& kv : after) {
    if (before.find(kv.first) == before.end()) look(kv.first);
  }
  if (differing == 0) return Carried::Same;
  return underWay && most <= 1 && differing <= 2 ? Carried::UnderWay : Carried::Differs;
}

void bucketsAsOne(std::map<int32_t, int64_t>& carried, int32_t bucket, int32_t water, int32_t lava) {
  if (bucket < 0) return;
  for (int32_t full : {water, lava}) {
    if (full < 0 || full == bucket) continue;
    auto it = carried.find(full);
    if (it == carried.end()) continue;
    carried[bucket] += it->second;
    carried.erase(full);
  }
}

void leaveOutOfCarried(std::map<int32_t, int64_t>& carried, const std::vector<int32_t>& ignore, int32_t bucket, int32_t water, int32_t lava) {
  bool buckets = false;
  for (int32_t item : ignore) {
    carried.erase(item);
    if (item >= 0 && (item == water || item == lava || item == bucket)) buckets = true;
  }
  if (buckets) {
    for (int32_t item : {bucket, water, lava}) {
      if (item >= 0) carried.erase(item);
    }
  }
}

std::string carriedDifference(const std::map<int32_t, int64_t>& before, const std::map<int32_t, int64_t>& after, int32_t anyBucket) {
  std::map<int32_t, std::pair<int64_t, int64_t>> all;
  for (const auto& kv : before) all[kv.first].first = kv.second;
  for (const auto& kv : after) all[kv.first].second = kv.second;
  std::string out;
  int shown = 0;
  int more = 0;
  for (const auto& kv : all) {
    if (kv.second.first == kv.second.second) continue;
    if (shown >= 6) {
      more++;
      continue;
    }
    if (!out.empty()) out += ", ";
    out += (kv.first >= 0 && kv.first == anyBucket ? std::string("bucket (full or empty)")
            : kv.first >= 0 && kv.first < kItemCount ? std::string(gen::kItems[kv.first].name) : "item " + std::to_string(kv.first)) + " " +
           std::to_string(kv.second.first) + " to " + std::to_string(kv.second.second);
    shown++;
  }
  if (more > 0) out += " and " + std::to_string(more) + " more";
  return out;
}

int joinTimeBucket(int64_t ms) {
  for (int i = 0; i < 5; i++) {
    if (ms <= kJoinTimeEdgesMs[i]) return i;
  }
  return 5;
}

ToldPlay readToldInPlay(const std::string& text) {
  auto begins = [&text](const char* words) { return text.rfind(words, 0) == 0; };
  if (begins("You carry too much to pick that up")) return ToldPlay::TakeRefused;
  if (begins("You carry too much to save")) return ToldPlay::TooBig;
  if (begins("You carry too much.")) return ToldPlay::TooMuch;
  if (begins("Your things could not be saved just now")) return ToldPlay::Unsaved;
  if (begins("Your things are saved again")) return ToldPlay::SavedAgain;
  if (begins("You are still crossing to this server")) return ToldPlay::StillCrossing;
  if (begins("CrowdyCraft: load accounts build only near the ground")) return ToldPlay::OutsideBox;
  // A stop in words this client was not taught: counted, so that it is seen.
  if (text.find(", so nothing moved.") != std::string::npos && text.rfind("<", 0) != 0) return ToldPlay::StopUnknown;
  return ToldPlay::Other;
}

int lineWaitTicks(int toldSeconds, double unit) {
  double u = std::clamp(unit, 0.0, 1.0);
  return std::max(1, toldSeconds) * 20 + static_cast<int>(u * kLineLateTicks);
}

namespace {

// One NBT payload of `type` at `at`: every string in it is added to `out`. False when the bytes run out or the
// type is not one.
bool nbtStrings(const uint8_t* b, size_t len, size_t& at, int type, int depth, std::string& out) {
  auto need = [&](size_t n) { return len - at >= n; };
  auto u16 = [&]() { uint16_t v = static_cast<uint16_t>((b[at] << 8) | b[at + 1]); at += 2; return v; };
  auto i32 = [&]() {
    int32_t v = static_cast<int32_t>((static_cast<uint32_t>(b[at]) << 24) | (static_cast<uint32_t>(b[at + 1]) << 16) |
                                     (static_cast<uint32_t>(b[at + 2]) << 8) | static_cast<uint32_t>(b[at + 3]));
    at += 4;
    return v;
  };
  if (depth > 16) return false;
  switch (type) {
    case 1: if (!need(1)) return false; at += 1; return true;
    case 2: if (!need(2)) return false; at += 2; return true;
    case 3: case 5: if (!need(4)) return false; at += 4; return true;
    case 4: case 6: if (!need(8)) return false; at += 8; return true;
    case 7: case 11: case 12: {
      if (!need(4)) return false;
      int32_t n = i32();
      size_t each = type == 7 ? 1 : type == 11 ? 4 : 8;
      if (n < 0 || !need(static_cast<size_t>(n) * each)) return false;
      at += static_cast<size_t>(n) * each;
      return true;
    }
    case 8: {
      if (!need(2)) return false;
      size_t n = u16();
      if (!need(n)) return false;
      if (n > 0) {
        if (!out.empty()) out += ' ';
        out.append(reinterpret_cast<const char*>(b + at), n);
      }
      at += n;
      return true;
    }
    case 9: {
      if (!need(5)) return false;
      int inner = b[at++];
      int32_t n = i32();
      if (n < 0) return false;
      for (int32_t i = 0; i < n; i++) {
        if (!nbtStrings(b, len, at, inner, depth + 1, out)) return false;
      }
      return true;
    }
    case 10: {
      for (;;) {
        if (!need(1)) return false;
        int inner = b[at++];
        if (inner == 0) return true;
        if (!need(2)) return false;
        size_t name = u16();
        if (!need(name)) return false;
        // Of a text component only what says something counts: its text, the key of a text the game translates
        // (`multiplayer.disconnect.not_whitelisted`), and what is appended to either. Not its colour or its style.
        std::string key(reinterpret_cast<const char*>(b + at), name);
        at += name;
        std::string skipped;
        bool shown = key == "text" || key == "translate" || key == "extra";
        if (!nbtStrings(b, len, at, inner, depth + 1, shown ? out : skipped)) return false;
      }
    }
    default: return false;
  }
}

}  // namespace

std::string componentText(const uint8_t* body, size_t len) {
  if (body == nullptr || len < 1) return "";
  size_t at = 1;
  std::string out;
  if (!nbtStrings(body, len, at, body[0], 0, out)) return "";
  return out;
}

int gridCell(const Grid& grid, double x, double z) {
  if (!grid.enabled || !(grid.cell > 0.0) || grid.cols <= 0 || grid.rows <= 0) return -1;
  double col = std::floor((x - grid.originX) / grid.cell);
  double row = std::floor((z - grid.originZ) / grid.cell);
  if (!(col >= 0.0) || !(row >= 0.0) || col >= grid.cols || row >= grid.rows) return -1;
  return static_cast<int>(row) * grid.cols + static_cast<int>(col);
}

double pastCell(const Grid& grid, int cell, double x, double z) {
  if (!grid.enabled || !(grid.cell > 0.0) || grid.cols <= 0 || cell < 0) return 0.0;
  double minX = grid.originX + (cell % grid.cols) * grid.cell;
  double minZ = grid.originZ + (cell / grid.cols) * grid.cell;
  double dx = std::max({minX - x, x - (minX + grid.cell), 0.0});
  double dz = std::max({minZ - z, z - (minZ + grid.cell), 0.0});
  return std::max(dx, dz);
}

std::string formatStats(const FleetStats& s) {
  std::string out = "ok";
  auto field = [&out](const char* key, uint64_t value) {
    out += ' ';
    out += key;
    out += '=';
    out += std::to_string(value);
  };
  field("total", s.total);
  field("connecting", s.connecting);
  field("login", s.login);
  field("config", s.config);
  field("play", s.play);
  field("placed", s.placed);
  field("closed", s.closed);
  field("transfers", s.transfers);
  field("rejoins", s.rejoins);
  field("deaths", s.deaths);
  field("respawns", s.respawns);
  field("crossings", s.crossings);
  field("tick_ms_max", s.tickMsMax);
  for (size_t role = 1; role < 6; role++) {
    std::string base = std::string("act_") + kRoleNames[role];
    field((base + "_sent").c_str(), s.actSent[role]);
    field((base + "_ok").c_str(), s.actOk[role]);
    field((base + "_refused").c_str(), s.actRefused[role]);
  }
  field("act_skipped_no_item", s.actSkippedNoItem);
  field("act_skipped_no_target", s.actSkippedNoTarget);
  field("act_items_picked", s.actItemsPicked);
  field("act_escapes", s.actEscapes);
  field("connect_retries", s.connectRetries);
  field("line_told", s.lineTold);
  field("line_waiting", s.lineWaiting);
  field("line_in", s.lineIn);
  field("line_waited_s", s.lineWaitedSeconds);
  field("line_waited_s_max", s.lineWaitedSecondsMax);
  field("busy_told", s.busyTold);
  field("full_told", s.fullTold);
  field("full_stopped", s.fullStopped);
  field("full_waiting", s.fullWaiting);
  field("told_too_much_waiting", s.toldTooMuchWaiting);
  field("told_earlier_saving", s.toldEarlierSaving);
  field("told_still_joining", s.toldStillJoining);
  field("told_too_big", s.toldTooBig);
  field("told_too_much", s.toldTooMuch);
  field("told_take_refused", s.toldTakeRefused);
  field("told_unsaved", s.toldUnsaved);
  field("told_saved_again", s.toldSavedAgain);
  field("told_still_crossing", s.toldStillCrossing);
  field("told_outside_box", s.toldOutsideBox);
  field("told_stop_unknown", s.toldStopUnknown);
  field("act_refused_told", s.actRefusedTold);
  field("stuck_now", s.stuckNow);
  field("stuck_total", s.stuckTotal);
  for (size_t kind = 1; kind < 10; kind++) field((std::string("haz_avoided_") + kHazardNames[kind]).c_str(), s.hazAvoided[kind]);
  field("haz_retreats", s.hazRetreats);
  field("rejoin_asked", s.rejoinAsked);
  field("rejoin_standing", s.rejoinMoment[0]);
  field("rejoin_after_crossing", s.rejoinMoment[1]);
  field("rejoin_after_set_down", s.rejoinMoment[2]);
  field("rejoin_in", s.rejoinIn);
  field("rejoin_away", s.rejoinAway);
  field("rejoin_failed", s.rejoinFailed);
  field("rejoin_told", s.rejoinTold);
  field("rejoin_back_ms", s.rejoinBackMs);
  field("rejoin_back_ms_max", s.rejoinBackMsMax);
  field("rejoin_join_ms", s.rejoinJoinMs);
  field("rejoin_join_ms_max", s.rejoinJoinMsMax);
  for (size_t i = 0; i < 6; i++) field((std::string("rejoin_join_") + kJoinTimeNames[i]).c_str(), s.rejoinJoinTime[i]);
  field("told_other_login", s.toldOtherLogin);
  field("told_away_other", s.toldAwayOther);
  field("second_asked", s.secondAsked);
  field("second_played", s.secondPlayed);
  field("second_told_earlier_saving", s.secondToldEarlierSaving);
  field("second_told_still_joining", s.secondToldStillJoining);
  field("second_told_other", s.secondToldOther);
  field("second_lost", s.secondLost);
  field("second_ended", s.secondEnded);
  field("second_first_ended", s.secondFirstEnded);
  field("second_first_played_on", s.secondFirstPlayedOn);
  field("second_first_back", s.secondFirstBack);
  field("second_first_failed", s.secondFirstFailed);
  field("second_both_played", s.secondBothPlayed);
  field("second_neither_played", s.secondNeitherPlayed);
  field("rejoin_given_up", s.rejoinGivenUp);
  field("carried_same", s.carriedSame);
  field("carried_under_way", s.carriedUnderWay);
  field("carried_differs", s.carriedDiffers);
  field("carried_unread", s.carriedUnread);
  return out;
}

bool motionColumnFeet(const uint64_t* data, int count, int localX, int localZ, int& feetY) {
  if (data == nullptr || count != kHeightmapLongs) return false;
  if (localX < 0 || localX > 15 || localZ < 0 || localZ > 15) return false;
  int index = localX + localZ * 16;
  int valuesPerLong = 64 / kHeightmapBits;
  int cell = index / valuesPerLong;
  int bit = (index - cell * valuesPerLong) * kHeightmapBits;
  uint64_t mask = (1ULL << kHeightmapBits) - 1ULL;
  int raw = static_cast<int>((data[cell] >> bit) & mask);
  if (raw <= 0) return false;
  feetY = raw + kOverworldMinY;
  return true;
}

void approachGround(double& y, double& vy, double feet) {
  if (y > feet + 1e-6) {
    vy = (vy - 0.08) * 0.98;
    if (vy < -3.92) vy = -3.92;
    y += vy;
    if (y <= feet) {
      y = feet;
      vy = 0;
    }
    return;
  }
  if (y < feet - 1e-6) {
    vy = 0;
    y = rampAltitude(y, feet);
    return;
  }
  y = feet;
  vy = 0;
}

bool readChunkGround(const uint8_t* body, size_t len, ChunkGround& out) {
  out = {};
  out.feet.fill(kNoColumn);
  Buf b = bufFrom(body, len);
  out.x = b.rI32();
  out.z = b.rI32();
  uint32_t maps = b.rVar();
  if (!b.ok || maps > 16) return false;
  uint64_t packed[kHeightmapLongs];
  bool found = false;
  for (uint32_t i = 0; i < maps && b.ok; i++) {
    uint32_t type = b.rVar();
    uint32_t n = b.rVar();
    if (!b.ok || n > 64) return false;
    if (type == static_cast<uint32_t>(kMotionBlockingId) && n == static_cast<uint32_t>(kHeightmapLongs)) {
      for (int j = 0; j < kHeightmapLongs; j++) packed[j] = static_cast<uint64_t>(b.rI64());
      found = b.ok;
    } else {
      for (uint32_t j = 0; j < n; j++) b.rI64();
    }
  }
  if (!b.ok || !found) return false;
  for (int i = 0; i < kHeightmapColumns; i++) {
    int feet = 0;
    if (motionColumnFeet(packed, kHeightmapLongs, i & 15, i >> 4, feet)) {
      out.feet[static_cast<size_t>(i)] = static_cast<int16_t>(feet);
    }
  }
  out.ok = true;
  return true;
}

}  // namespace ckmc
