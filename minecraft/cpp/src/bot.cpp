#include "bot.hpp"

#include "buf.hpp"
#include "journal.hpp"
#include "../include/PacketIds.hpp"

#include <arpa/inet.h>
#include <fcntl.h>
#include <netdb.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <sys/socket.h>
#include <sys/types.h>
#include <unistd.h>

#include <algorithm>
#include <cerrno>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <sstream>

namespace ckmc {

Counters& counters() {
  static Counters totals;
  return totals;
}

std::vector<uint8_t> clientCommandBody(int action) {
  Buf b;
  b.wVar(static_cast<uint32_t>(action));
  return b.b;
}

namespace {

[[maybe_unused]] constexpr double kEastAt = 2008.0;
[[maybe_unused]] constexpr double kWestAt = 1991.0;
constexpr double kEastTarget = 2013.0;
constexpr double kWestTarget = 1986.0;
constexpr double kStep = 0.21;
constexpr int kPauseTicks = 80;
constexpr int kStallTicks = 200;
constexpr double kArrive = 0.5;
// A dead bot asks to respawn again this often until the server answers.
constexpr int kRespawnAskTicks = 40;
// After a respawn packet the bot waits this long for a position, then flies on from where it was.
constexpr int kRespawnWaitTicks = 60;
// At most one `crossed` line per bot in this many ticks.
constexpr int kCrossLogTicks = 40;
// A server that stops reading leaves the bot's packets here. Past this the connection is lost.
constexpr size_t kMaxOutBytes = 1024 * 1024;
// One readable event reads at most this many 64 KB blocks, so one busy socket cannot hold the worker.
constexpr int kMaxReadRounds = 64;
constexpr size_t kInShrinkBytes = 256 * 1024;
// A standing wander bot put back by the server within this many ticks of rising was put
// back from the rise. A relay between two servers adds a few ticks each way.
constexpr int kRiseRefusedTicks = 6;
// Two such put-backs within this many ticks are a roof.
constexpr int kRoofTicks = 60;
// How long it then walks at the server's Y before it tries the heightmap again.
constexpr int kCoverTicks = 200;
// A server position this far or less under the heightmap is the ground having gone down.
constexpr double kLowerGroundBlocks = 2.0;
// How far into the ground a standing bot says its feet are.
constexpr double kStandInto = 1e-9;
// A standing bot put back from a level step goes a block higher for this many ticks.
constexpr int kLiftTicks = 12;
// How long a bot placed before its chunks waits for them before it walks without.
constexpr int kGroundWaitTicks = 40;


const Shared& defaultShared() {
  static const Shared none{};
  return none;
}

float yawOf(double dx, double dz) {
  if (dx == 0.0 && dz == 0.0) return -90.f;
  return static_cast<float>(std::atan2(-dx, dz) * 180.0 / kPi);
}

std::string f3(double v) {
  char b[64];
  std::snprintf(b, sizeof(b), "%.4f", v);
  return b;
}

int64_t nowMs() {
  return std::chrono::duration_cast<std::chrono::milliseconds>(std::chrono::steady_clock::now().time_since_epoch()).count();
}

void raiseMax(std::atomic<uint64_t>& most, uint64_t value) {
  uint64_t had = most.load(std::memory_order_relaxed);
  while (value > had && !most.compare_exchange_weak(had, value, std::memory_order_relaxed)) {
  }
}

// What a server said, short enough for one line of the journal and with nothing in it that breaks the line.
std::string oneLine(const std::string& said, size_t most) {
  std::string words = said.substr(0, most);
  for (char& ch : words) {
    if (static_cast<unsigned char>(ch) < 0x20) ch = ' ';
  }
  return words;
}

}  // namespace

Bot::Bot(BotSpec spec, const Shared* shared, std::shared_ptr<BotView> view)
    : spec_(std::move(spec)),
      shared_(shared ? shared : &defaultShared()),
      view_(std::move(view)),
      rng_(seedFromName(spec_.name)) {
  origHost_ = spec_.host;
  origPort_ = spec_.port;
  long long ticks = static_cast<long long>(spec_.maxSeconds) * 20;
  maxTicks_ = static_cast<int>(std::clamp<long long>(ticks, 20, 2000000000LL));
  if (spec_.path.empty()) spec_.path = "seam";
  // A second window stands where the server puts it. Its own draws (how long it stays) are not its first game's.
  if (spec_.second) {
    spec_.path = "stand";
    rng_ = Rng(seedFromName(spec_.name + "#2") ^ static_cast<uint64_t>(nowMs()));
  }
  if (spec_.clearance < 1.0) spec_.clearance = 1.0;
  parseWaypoints();
  parseWanderBox();
  wander_.reset(rng_);
  javaRng_.setSeed(javaStringHash(spec_.name));
  statusOffset_ = static_cast<int>(seedFromName(spec_.name) % static_cast<uint64_t>(kStatusTicks));
  sink_ = Journal::get().openSink(spec_.logPath);
  // The role is known before the first packet: a server sends the mobs and items around a
  // player in the same burst as the join, which can all arrive before the bot's first tick.
  syncRole();
}

Bot::~Bot() {
  if (fd >= 0) {
    ::close(fd);
    fd = -1;
  }
}

void Bot::parseWanderBox() {
  if (spec_.path != "wander" || spec_.waypoints.empty() || spec_.waypoints == "-") return;
  std::stringstream in(spec_.waypoints);
  char comma;
  WanderBox box;
  if (!(in >> box.minX >> comma >> box.minZ >> comma >> box.maxX >> comma >> box.maxZ)) return;
  if (box.minX >= box.maxX || box.minZ >= box.maxZ) return;
  box.enabled = true;
  box_ = box;
}

void Bot::parseWaypoints() {
  if (spec_.path != "triangle" || spec_.waypoints.empty() || spec_.waypoints == "-") return;
  std::stringstream ss(spec_.waypoints);
  std::string item;
  while (std::getline(ss, item, ';')) {
    if (item.empty()) continue;
    Waypoint w;
    std::stringstream ps(item);
    std::string xs, ys, zs, side;
    if (!std::getline(ps, xs, ',')) continue;
    if (!std::getline(ps, ys, ',')) continue;
    if (!std::getline(ps, zs, ',')) continue;
    std::getline(ps, side, ',');
    w.x = std::strtod(xs.c_str(), nullptr);
    w.z = std::strtod(zs.c_str(), nullptr);
    w.side = side.empty() ? "east" : side;
    waypoints_.push_back(w);
  }
}

void Bot::say(const std::string& line) {
  if (spec_.second && line.compare(0, spec_.name.size(), spec_.name) == 0) {
    // A second window's lines are told from its account's first game's by the name: "Load7#2 ...".
    Journal::get().line(sink_, spec_.name + "#2" + line.substr(spec_.name.size()));
    return;
  }
  Journal::get().line(sink_, line);
}

void Bot::publish() {
  if (!view_) return;
  BotPhase phase = BotPhase::Connecting;
  if (dead) phase = BotPhase::Closed;
  else if (!established_) phase = BotPhase::Connecting;
  else if (phase_ == Phase::Login) phase = BotPhase::Login;
  else if (phase_ == Phase::Config) phase = BotPhase::Config;
  else phase = BotPhase::Play;
  bool placed = phase == BotPhase::Play && placed_;
  if (placed != pubPlaced_) {
    pubPlaced_ = placed;
    view_->placed.store(placed, std::memory_order_relaxed);
  }
  if (phase != pubPhase_) {
    pubPhase_ = phase;
    view_->phase.store(static_cast<uint8_t>(phase), std::memory_order_release);
  }
}

void Bot::settle() {
  if (!dead && established_ && fd >= 0 && !out_.empty()) flushOut();
  publish();
}

void Bot::fail(const std::string& why) {
  if (dead) return;
  say(spec_.name + " closed: " + why);
  if (away_) endedAway(why, true);
  stop(why);
}

void Bot::stop(const std::string& why) {
  if (dead) return;
  // The reason is in place before a control thread can see the bot as closed.
  if (view_) view_->reason = why;
  dead = true;
  rejoinAtTick_ = -1;
  if (away_) endedAway(why, false);
  // A second window's end is known to the game that opened it; a first game's end leaves its window to end by itself.
  if (spec_.second) spec_.second->open = false;
  endAway();
  if (stuckStage_ != 0) leaveStuck("ended");
  closeSocket();
  publish();
}

void Bot::closeSocket() {
  if (fd >= 0) {
    ::shutdown(fd, SHUT_RDWR);
    ::close(fd);
    fd = -1;
  }
  armedFd = -1;
  connGen_++;
}

void Bot::resetConnection() {
  established_ = false;
  compression_ = -1;
  pendingCompression_ = -1;
  phase_ = Phase::Login;
  placed_ = false;
  connPlaced_ = false;
  sentAbilities_ = false;
  respawnSeen_ = false;
  posSinceDeath_ = false;
  waitPosTicks_ = 0;
  needLoaded_ = false;
  haveEntityId_ = false;
  cells_.reset();
  home_.reset();
  world_.clear();
  clearActivityState();
  seq_ = 0;
  acked_ = 0;
  groundSeeking_ = false;
  fallVy_ = 0;
  coverTicks_ = 0;
  liftTicks_ = 0;
  riseRefusedTick_ = -1000000;
  jumpUnstick_ = 0;
  wanderStallSet_ = false;
  poseSent_ = false;
  lookHere_.set = false;
  lookAhead_.set = false;
  trailCount_ = 0;
  retreatTicks_ = 0;
  avoidTicks_ = 0;
  hazTurns_ = 0;
  heldSet_ = false;
  health_ = 20.f;
  in_.clear();
  out_.clear();
}

void Bot::lost(const std::string& why) {
  if (dead) return;
  if (spec_.second) {
    // A second window does not join again: how it ended is what is counted.
    Counters& c = counters();
    if (spec_.second->placed) {
      c.secondEnded.fetch_add(1, std::memory_order_relaxed);
      say(spec_.name + " was in the world and was ended: " + why);
    } else {
      c.secondLost.fetch_add(1, std::memory_order_relaxed);
      say(spec_.name + " lost before it was in the world: " + why);
    }
    stop("second window: " + why);
    return;
  }
  if (second_ && !endedBySecond_) {
    // The first game ended as its second window came (or just after the window closed): the newer login won.
    // The player goes back to the first window once the second is closed; so does the bot (tick()).
    noteCarried(act_.kind != ActKind::None, "its second window");
    second_->firstEnded = true;
    counters().secondFirstEnded.fetch_add(1, std::memory_order_relaxed);
    say(spec_.name + " ended while its second window was open: " + why);
    closeSocket();
    resetConnection();
    rejoinAtTick_ = -1;
    endedBySecond_ = true;
    publish();
    return;
  }
  if (!everPlaced_) {
    // Never in the world yet: a server that is still coming up closes a login, or refuses
    // the connection. The same waits as a rejoin, counted apart.
    int most = std::clamp(shared_->connectRetries, 0, kRejoinMaxAttempts);
    if (rejoinAttempts_ >= most) {
      fail(most > 0 ? why + " (connect retries used: " + std::to_string(most) + ")" : why);
      return;
    }
    closeSocket();
    resetConnection();
    rejoinAttempts_++;
    connectRetries_++;
    rejoinAtTick_ = ticks_ + rejoinDelayTicks(rejoinAttempts_, rng_.unit());
    counters().connectRetries.fetch_add(1, std::memory_order_relaxed);
    say(spec_.name + " connect retry " + std::to_string(rejoinAttempts_) + " after: " + why);
    return;
  }
  if (rejoinAttempts_ >= kRejoinMaxAttempts) {
    fail(why + " (" + std::to_string(kRejoinMaxAttempts) + " rejoins used)");
    return;
  }
  closeSocket();
  resetConnection();
  rejoinAttempts_++;
  rejoins_++;
  rejoinAtTick_ = ticks_ + rejoinDelayTicks(rejoinAttempts_, rng_.unit());
  counters().rejoins.fetch_add(1, std::memory_order_relaxed);
  say(spec_.name + " rejoin " + std::to_string(rejoinAttempts_) + " after: " + why);
}

void Bot::endAway() {
  if (lineWaiting_) {
    lineWaiting_ = false;
    counters().lineWaiting.fetch_sub(1, std::memory_order_relaxed);
  }
  if (fullWaiting_) {
    fullWaiting_ = false;
    counters().fullWaiting.fetch_sub(1, std::memory_order_relaxed);
  }
}

void Bot::turnedAway(const std::string& state, const std::string& said) {
  if (dead) return;
  // What the server said goes into the bot's line: "still starting" passes by itself, "not white-listed"
  // never will.
  std::string words = said;
  if (words.size() > 160) words.resize(160);
  for (char& ch : words) {
    if (static_cast<unsigned char>(ch) < 0x20) ch = ' ';
  }
  std::string why = state + " disconnect" + (words.empty() ? "" : " " + words);
  ToldAway told = readToldAway(said);
  if (spec_.second) {
    Counters& c = counters();
    if (spec_.second->placed) {
      // In the world, and ended with words: a newer login of the account (its first game joining again).
      c.secondEnded.fetch_add(1, std::memory_order_relaxed);
      say(spec_.name + " was in the world and was ended: " + why);
    } else {
      if (told.what == Told::EarlierSaving) c.secondToldEarlierSaving.fetch_add(1, std::memory_order_relaxed);
      else if (told.what == Told::StillJoining) c.secondToldStillJoining.fetch_add(1, std::memory_order_relaxed);
      else c.secondToldOther.fetch_add(1, std::memory_order_relaxed);
      say(spec_.name + " turned away: " + why);
    }
    stop("second window: " + why);
    return;
  }
  if (away_) {
    awayTold_++;
    counters().rejoinTold.fetch_add(1, std::memory_order_relaxed);
  }
  if (told.what == Told::OtherLogin) counters().toldOtherLogin.fetch_add(1, std::memory_order_relaxed);
  // Words this client was not taught: counted, so that a new line of the server's is seen.
  if (told.what == Told::Other && !words.empty()) counters().toldAwayOther.fetch_add(1, std::memory_order_relaxed);
  if (told.what == Told::Line) {
    waitInLine(told);
    return;
  }
  if (told.what == Told::Full) {
    toldFull();
    return;
  }
  if (told.what == Told::Busy) counters().busyTold.fetch_add(1, std::memory_order_relaxed);
  if (told.what == Told::TooMuchWaiting) {
    // The bot's own traffic went over what the server holds for a player it is moving to the next server. A
    // player reads the words and joins again: so does the bot, after a moment, as after any lost connection.
    // Counted as told, apart from the connections that were lost with nothing said.
    counters().toldTooMuchWaiting.fetch_add(1, std::memory_order_relaxed);
    say(spec_.name + " told its game sent more than a server holds for a player it is moving on: joins again");
  }
  if (told.what == Told::EarlierSaving) {
    // The server was still saving the game this bot had there before (the bot joined again before the server was
    // done with it). A player reads the words and joins again: so does the bot, after a moment.
    counters().toldEarlierSaving.fetch_add(1, std::memory_order_relaxed);
    say(spec_.name + " told a game of its from before is still being saved there: joins again");
  }
  if (told.what == Told::StillJoining) {
    counters().toldStillJoining.fetch_add(1, std::memory_order_relaxed);
    say(spec_.name + " told another game of its is still joining there: joins again");
  }
  lost(why);
}

void Bot::toldInPlay(const std::string& said) {
  ToldPlay what = readToldInPlay(said);
  if (what == ToldPlay::Other) return;
  Counters& c = counters();
  switch (what) {
    case ToldPlay::TooBig: {
      // "You carry too much to save: 1,184 KB, and the limit is 1,024 KB. ...": the two sizes go into the line.
      static const std::string kHead = "You carry too much to save: ";
      size_t end = said.find(". ", kHead.size());
      std::string sizes = said.compare(0, kHead.size(), kHead) == 0 ? said.substr(kHead.size(), end == std::string::npos ? 60 : std::min<size_t>(60, end - kHead.size())) : "";
      for (char& ch : sizes) {
        if (static_cast<unsigned char>(ch) < 0x20) ch = ' ';
      }
      c.toldTooBig.fetch_add(1, std::memory_order_relaxed);
      say(spec_.name + " told it carries too much to save" + (sizes.empty() ? "" : ": " + sizes));
      break;
    }
    case ToldPlay::TooMuch:
      c.toldTooMuch.fetch_add(1, std::memory_order_relaxed);
      toldStopTick_ = ticks_;
      say(spec_.name + " told it carries too much, so nothing moved");
      break;
    case ToldPlay::TakeRefused:
      c.toldTakeRefused.fetch_add(1, std::memory_order_relaxed);
      say(spec_.name + " told it carries too much to pick that up");
      break;
    case ToldPlay::Unsaved:
      c.toldUnsaved.fetch_add(1, std::memory_order_relaxed);
      toldStopTick_ = ticks_;
      say(spec_.name + " told its things could not be saved just now, so nothing moved");
      break;
    case ToldPlay::SavedAgain:
      c.toldSavedAgain.fetch_add(1, std::memory_order_relaxed);
      say(spec_.name + " told its things are saved again");
      break;
    case ToldPlay::StillCrossing:
      c.toldStillCrossing.fetch_add(1, std::memory_order_relaxed);
      toldStopTick_ = ticks_;
      say(spec_.name + " told it is still crossing to this server, so nothing moved");
      break;
    case ToldPlay::OutsideBox:
      // The server's build box for load accounts: a stop the server named, as the others are.
      c.toldOutsideBox.fetch_add(1, std::memory_order_relaxed);
      toldStopTick_ = ticks_;
      say(spec_.name + " told load accounts build only near the ground, inside the cluster, so nothing moved");
      break;
    case ToldPlay::StopUnknown: {
      std::string words = said.substr(0, 80);
      for (char& ch : words) {
        if (static_cast<unsigned char>(ch) < 0x20) ch = ' ';
      }
      c.toldStopUnknown.fetch_add(1, std::memory_order_relaxed);
      toldStopTick_ = ticks_;
      say(spec_.name + " told something was stopped, in words this client does not know: " + words);
      break;
    }
    case ToldPlay::Other:
      break;
  }
}

void Bot::waitInLine(const ToldAway& told) {
  // The game's client shows the words and does nothing; the player joins again when they say. So does the
  // bot: away for the time it was told, with no connection, and not one try sooner. It is not a failed
  // connect and uses up no retry. The place is CK's, kept by player: the client is given nothing to send back.
  closeSocket();
  resetConnection();
  int seconds = told.waitSeconds > 0 ? told.waitSeconds : kLineUnnamedSeconds;
  if (lineSinceTick_ < 0) lineSinceTick_ = ticks_;
  lineTold_++;
  if (!lineWaiting_) {
    lineWaiting_ = true;
    counters().lineWaiting.fetch_add(1, std::memory_order_relaxed);
  }
  counters().lineTold.fetch_add(1, std::memory_order_relaxed);
  rejoinAtTick_ = ticks_ + lineWaitTicks(seconds, rng_.unit());
  say(spec_.name + " told to wait in the sign-in line (" + std::to_string(told.ahead) + " ahead): joins again in " +
      std::to_string(seconds) + " s, told " + std::to_string(lineTold_) + " time(s)");
  publish();
}

void Bot::toldFull() {
  counters().fullTold.fetch_add(1, std::memory_order_relaxed);
  int again = shared_->fullRetrySeconds;
  if (again <= 0) {
    // The world has no room until players leave: the bot does not ask again and again. It ends, and is
    // counted as told full, apart from the bots that failed.
    counters().fullStopped.fetch_add(1, std::memory_order_relaxed);
    say(spec_.name + " told the shared world is full: it stops");
    stop("told the shared world is full");
    return;
  }
  closeSocket();
  resetConnection();
  if (!fullWaiting_) {
    fullWaiting_ = true;
    counters().fullWaiting.fetch_add(1, std::memory_order_relaxed);
  }
  rejoinAtTick_ = ticks_ + lineWaitTicks(again, rng_.unit());
  say(spec_.name + " told the shared world is full: joins again in " + std::to_string(again) + " s");
  publish();
}

bool Bot::start() {
  addrinfo hints{};
  hints.ai_socktype = SOCK_STREAM;
  hints.ai_family = AF_UNSPEC;
  addrinfo* res = nullptr;
  std::string port = std::to_string(spec_.port);
  if (getaddrinfo(spec_.host.c_str(), port.c_str(), &hints, &res) != 0 || !res) {
    lost("resolve " + spec_.host);
    return false;
  }
  int sock = -1;
  for (addrinfo* it = res; it; it = it->ai_next) {
#if defined(__APPLE__)
    sock = ::socket(it->ai_family, SOCK_STREAM, it->ai_protocol);
    if (sock < 0) continue;
    int fl = ::fcntl(sock, F_GETFL, 0);
    if (fl >= 0) ::fcntl(sock, F_SETFL, fl | O_NONBLOCK);
    ::fcntl(sock, F_SETFD, FD_CLOEXEC);
    int nosig = 1;
    ::setsockopt(sock, SOL_SOCKET, SO_NOSIGPIPE, &nosig, sizeof(nosig));
#else
    sock = ::socket(it->ai_family, SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC, it->ai_protocol);
    if (sock < 0) continue;
#endif
    int one = 1;
    ::setsockopt(sock, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
    int rc = ::connect(sock, it->ai_addr, it->ai_addrlen);
    if (rc == 0 || errno == EINPROGRESS) {
      fd = sock;
      break;
    }
    ::close(sock);
    sock = -1;
  }
  freeaddrinfo(res);
  if (fd < 0) {
    lost("connect " + spec_.host);
    return false;
  }
  say(spec_.name + " connecting to " + spec_.host + ":" + port);
  return true;
}

void Bot::send(int packetId, const std::vector<uint8_t>& body) {
  if (dead || fd < 0) return;
  if (out_.size() > kMaxOutBytes) {
    lost("send buffer full");
    return;
  }
  Buf payload;
  payload.b = body;
  try {
    auto frame = encodeFrame(compression_, packetId, payload);
    out_.insert(out_.end(), frame.begin(), frame.end());
  } catch (const std::exception& e) {
    fail(std::string("encode: ") + e.what());
  }
}

void Bot::sendEmpty(int packetId) { send(packetId, {}); }

void Bot::sendAbilities() {
  // FLAG_FLYING is bit 1 (value 2). That is the bit HeightmapSnap treats as abilities.flying.
  // A wander bot that should stand sends it clear. The server grants flight to load-test
  // names on join; leaving the bit set keeps that flight, and the snap will not pull them down.
  abilitiesFlying_ = !groundStand();
  uint8_t flags = abilitiesFlying_ ? static_cast<uint8_t>(0x02) : static_cast<uint8_t>(0x00);
  send(pid(SbPlay::PLAYER_ABILITIES), std::vector<uint8_t>{flags});
  sentAbilities_ = true;
}

bool Bot::groundStand() const {
  if (spec_.path == "stand") return true;
  return spec_.path == "wander" && !rally_.active && shared_ != nullptr && !shared_->altitudeOn && !ramping_;
}

bool Bot::columnFeet(double x, double z, int& feet, bool* loose) const {
  int bx = static_cast<int>(std::floor(x));
  int bz = static_cast<int>(std::floor(z));
  int y = 0;
  if (!world_.feet(bx, bz, y)) return false;
  // What stands on the column and is not in the heightmap, when the bot keeps that block:
  // snow layers, a carpet, a lily pad have a collision box, and a fence or a wall is a
  // block and a half high. The bot goes over those a block higher, and does not stand there.
  uint16_t on = world_.block(bx, y, bz);
  uint16_t top = world_.block(bx, y - 1, bz);
  bool over = (on != kUnknownState && (stateFlags(on) & gen::kCollides)) ||
              (top != kUnknownState && (stateFlags(top) & gen::kTall));
  if (over) y += 1;
  if (loose) *loose = over;
  feet = y;
  return true;
}

bool Bot::lowerGround(double x, double y, double z) {
  double feet = 0;
  if (!supportFeet(x, z, feet)) return false;
  // The lowest whole Y the bot can be standing on, given where the server has its feet.
  double to = std::ceil(y - 1e-6);
  if (to >= feet || feet - to > kLowerGroundBlocks) return false;
  constexpr double reach = 0.3 - 1e-5;
  for (double dx : {-reach, reach}) {
    for (double dz : {-reach, reach}) {
      world_.lowerFeet(static_cast<int>(std::floor(x + dx)), static_cast<int>(std::floor(z + dz)), static_cast<int>(to));
    }
  }
  return true;
}

bool Bot::supportFeet(double x, double z, double& feet, bool* loose) const {
  constexpr double reach = 0.3 - 1e-5;
  int top = 0;
  bool any = false;
  bool topLoose = false;
  for (double dx : {-reach, reach}) {
    for (double dz : {-reach, reach}) {
      int y = 0;
      bool over = false;
      if (!columnFeet(x + dx, z + dz, y, &over)) return false;
      if (!any || y > top) {
        top = y;
        topLoose = over;
      } else if (y == top && !over) {
        topLoose = false;
      }
      any = true;
    }
  }
  if (!any) return false;
  feet = static_cast<double>(top);
  if (loose) *loose = topLoose;
  return true;
}

bool Bot::onFluid(double x, double z, double feet) const { return overFluid(world_, x, z, feet); }

void Bot::enterPlay() {
  sendEmpty(pid(SbConfig::FINISH_CONFIGURATION));
  phase_ = Phase::Play;
  sentAbilities_ = false;
}

void Bot::beginConfigFromPlay() {
  say(spec_.name + " reconfigured on the same connection");
  sendEmpty(pid(SbPlay::CONFIGURATION_ACKNOWLEDGED));
  phase_ = Phase::Config;
  placed_ = false;
  waitPosTicks_ = 0;
}

void Bot::followTransfer(const std::string& host, uint32_t port) {
  if (host.empty() || port == 0 || port > 65535) {
    fail("transfer to " + host + ":" + std::to_string(port));
    return;
  }
  say(spec_.name + " transferred to " + host + ":" + std::to_string(port));
  transfersFollowed_++;
  if (!spec_.second) counters().transfers.fetch_add(1, std::memory_order_relaxed);
  reconnect(host, static_cast<int>(port), 3);
}

void Bot::reconnect(const std::string& host, int port, int handshakeState) {
  closeSocket();
  resetConnection();
  spec_.host = host;
  spec_.port = port;
  handshakeState_ = handshakeState;
  if (handshakeState == 2) cookies_.clear();
  start();
}

void Bot::onWritable() {
  if (dead || fd < 0) return;
  writeSocket();
  settle();
}

void Bot::writeSocket() {
  if (!established_) {
    int err = 0;
    socklen_t len = sizeof(err);
    if (getsockopt(fd, SOL_SOCKET, SO_ERROR, &err, &len) < 0 || err != 0) {
      lost("connect failed");
      return;
    }
    established_ = true;
    auto uuid = offlineUuid(spec_.name);
    Buf hello;
    hello.wUtf(spec_.name);
    hello.wRaw(uuid.data(), uuid.size());
    Buf handshake;
    handshake.wVar(static_cast<uint32_t>(kProtocolVersion));
    handshake.wUtf(spec_.host);
    handshake.wU16(static_cast<uint16_t>(spec_.port));
    handshake.wVar(static_cast<uint32_t>(handshakeState_));
    // Handshake is uncompressed and uses its own id, then login hello on the same socket.
    compression_ = -1;
    pendingCompression_ = -1;
    send(pid(SbHandshake::CLIENT_INTENTION), handshake.b);
    send(pid(SbLogin::HELLO), hello.b);
  }
  flushOut();
}

void Bot::flushOut() {
  while (!dead && fd >= 0 && !out_.empty()) {
#if defined(__APPLE__)
    ssize_t n = ::send(fd, out_.data(), out_.size(), 0);
#else
    ssize_t n = ::send(fd, out_.data(), out_.size(), MSG_NOSIGNAL);
#endif
    if (n < 0) {
      if (errno == EAGAIN || errno == EWOULDBLOCK) return;
      if (errno == EINTR) continue;
      lost("send failed (errno " + std::to_string(errno) + ")");
      return;
    }
    out_.erase(out_.begin(), out_.begin() + n);
  }
}

void Bot::onReadable() {
  if (dead || fd < 0) return;
  readSocket();
  settle();
}

void Bot::onSocketError() {
  if (dead || fd < 0) return;
  if (!established_) {
    lost("connect failed");
  } else {
    // Take what the server sent before it closed: a transfer or a disconnect can be in there.
    uint64_t gen = connGen_;
    readSocket();
    if (!dead && connGen_ == gen && fd >= 0) lost("socket error");
  }
  settle();
}

void Bot::readSocket() {
  // closeSocket() moves connGen_. A new socket can get the old fd number, so the number
  // alone does not say whether this is still the connection being read.
  uint64_t gen = connGen_;
  bool eof = false;
  uint8_t tmp[65536];
  for (int round = 0; round < kMaxReadRounds && !dead && connGen_ == gen; round++) {
    ssize_t n = ::recv(fd, tmp, sizeof(tmp), 0);
    if (n == 0) {
      eof = true;
      break;
    }
    if (n < 0) {
      if (errno == EAGAIN || errno == EWOULDBLOCK) break;
      if (errno == EINTR) continue;
      lost("recv failed (errno " + std::to_string(errno) + ")");
      return;
    }
    in_.insert(in_.end(), tmp, tmp + n);
    while (!dead && connGen_ == gen) {
      std::vector<uint8_t> packet;
      std::string err;
      size_t before = in_.size();
      if (!decodeFrame(in_, compression_, packet, err)) {
        if (!err.empty()) lost(err);
        break;
      }
      if (in_.size() == before) break;
      Buf body;
      int id = packetIdOf(packet, body);
      if (id < 0 || !body.ok) {
        lost("bad packet id");
        return;
      }
      handle(id, body.b.data(), body.b.size());
    }
    if (n < static_cast<ssize_t>(sizeof(tmp))) break;
  }
  if (dead || connGen_ != gen) return;
  // A login burst of chunks can leave a large empty buffer behind. Give it back.
  if (in_.empty() && in_.capacity() > kInShrinkBytes) std::vector<uint8_t>().swap(in_);
  if (!eof) return;
  // A transfer closes this socket after the packet that names the next server.
  // That end is the handoff, not a drop, once the bot has followed it. A connection
  // made to follow a transfer that closes before play is the destination still busy; try again.
  if (phase_ != Phase::Play && handshakeState_ == 3 && transferRetries_ < 4 && !spec_.host.empty()) {
    transferRetries_++;
    reconnect(spec_.host, spec_.port, 3);
    return;
  }
  lost("connection closed");
}

void Bot::handle(int packetId, const uint8_t* body, size_t len) {
  if (phase_ == Phase::Login) handleLogin(packetId, body, len);
  else if (phase_ == Phase::Config) handleConfig(packetId, body, len);
  else handlePlay(packetId, body, len);
}

void Bot::handleLogin(int packetId, const uint8_t* body, size_t len) {
  // ConnectionOptionsPacket flags (MC 26.4).
  constexpr uint8_t kOptionEncryption = 0x01;
  constexpr uint8_t kOptionCompression = 0x02;

  if (packetId == pid(CbLogin::SETUP_COMPRESSION)) {
    // 26.4 records the threshold here without activating compression on the wire yet;
    // compression activates when APPLY_OPTIONS or LOGIN_FINISHED carries kOptionCompression.
    Buf b = bufFrom(body, len);
    pendingCompression_ = static_cast<int>(b.rVar());
    if (!b.ok) fail("compression");
    return;
  }
  if (packetId == pid(CbLogin::KEY)) {
    fail("encryption requested");
    return;
  }
  if (packetId == pid(CbLogin::APPLY_OPTIONS)) {
    Buf b = bufFrom(body, len);
    uint8_t options = b.rU8();
    if (!b.ok) {
      fail("apply options");
      return;
    }
    if ((options & kOptionEncryption) != 0) {
      fail("encryption requested");
      return;
    }
    // Ack goes out under the prior framing; the new options take effect for both
    // subsequent outbound packets and the next inbound frame decoded in readSocket().
    sendEmpty(pid(SbLogin::OPTIONS_APPLIED));
    if ((options & kOptionCompression) != 0) {
      if (pendingCompression_ < 0) {
        fail("compression enabled without threshold");
        return;
      }
      compression_ = pendingCompression_;
    }
    return;
  }
  if (packetId == pid(CbLogin::LOGIN_DISCONNECT)) {
    // The reason is a JSON text.
    Buf b = bufFrom(body, len);
    std::string said = b.rUtf();
    turnedAway("login", b.ok ? said : std::string());
    return;
  }
  if (packetId == pid(CbLogin::CUSTOM_QUERY)) {
    Buf b = bufFrom(body, len);
    uint32_t tx = b.rVar();
    if (!b.ok) return;
    Buf ans;
    ans.wVar(tx);
    ans.wBool(false);
    send(pid(SbLogin::CUSTOM_QUERY_ANSWER), ans.b);
    return;
  }
  if (packetId == pid(CbLogin::COOKIE_REQUEST)) {
    Buf b = bufFrom(body, len);
    std::string key = b.rUtf();
    Buf ans;
    ans.wUtf(key);
    ans.wBool(false);
    send(pid(SbLogin::COOKIE_RESPONSE), ans.b);
    return;
  }
  if (packetId == pid(CbLogin::LOGIN_FINISHED)) {
    // 26.4 ClientboundLoginFinishedPacket: GameProfile (UUID, name, PropertyMap), sessionId (UUID), options byte.
    Buf b = bufFrom(body, len);
    uint8_t uuid[16];
    b.rRaw(uuid, 16);
    b.rUtf();
    uint32_t props = b.rVar();
    for (uint32_t i = 0; i < props && b.ok; i++) {
      b.rUtf();
      b.rUtf();
      if (b.rBool()) b.rUtf();
    }
    uint8_t sessionId[16];
    b.rRaw(sessionId, 16);
    uint8_t options = b.rU8();
    if (!b.ok) {
      fail("login finished");
      return;
    }
    if ((options & kOptionEncryption) != 0) {
      fail("encryption requested");
      return;
    }
    // 26.4 enables compression from LOGIN_FINISHED options after sending LOGIN_ACKNOWLEDGED
    // under the prior framing (matching ClientHandshakePacketListenerImpl.applyConnectionOptions).
    sendEmpty(pid(SbLogin::LOGIN_ACKNOWLEDGED));
    if ((options & kOptionCompression) != 0) {
      if (pendingCompression_ < 0) {
        fail("compression enabled without threshold");
        return;
      }
      compression_ = pendingCompression_;
    }
    phase_ = Phase::Config;
    Buf brand;
    brand.wUtf("minecraft:brand");
    brand.wUtf("vanilla");
    send(pid(SbConfig::CUSTOM_PAYLOAD), brand.b);
    Buf info;
    info.wUtf("en_us");
    info.wU8(2);
    info.wVar(0);
    info.wBool(true);
    info.wU8(0);
    info.wVar(1);
    info.wBool(false);
    info.wBool(false);
    info.wVar(0);
    send(pid(SbConfig::CLIENT_INFORMATION), info.b);
  }
}

void Bot::handleConfig(int packetId, const uint8_t* body, size_t len) {
  if (packetId == pid(CbConfig::COOKIE_REQUEST)) {
    Buf b = bufFrom(body, len);
    std::string key = b.rUtf();
    Buf ans;
    ans.wUtf(key);
    auto it = std::find_if(cookies_.begin(), cookies_.end(), [&](auto& kv) { return kv.first == key; });
    if (it == cookies_.end()) {
      ans.wBool(false);
    } else {
      ans.wBool(true);
      ans.wVar(static_cast<uint32_t>(it->second.size()));
      ans.wRaw(reinterpret_cast<const uint8_t*>(it->second.data()), it->second.size());
    }
    send(pid(SbConfig::COOKIE_RESPONSE), ans.b);
    return;
  }
  if (packetId == pid(CbConfig::STORE_COOKIE)) {
    Buf b = bufFrom(body, len);
    std::string key = b.rUtf();
    uint32_t n = b.rVar();
    if (!b.ok || n > b.left()) return;
    std::string payload(reinterpret_cast<const char*>(b.b.data() + b.r), n);
    // A server that stores the same key again replaces it, so the list cannot grow without end.
    auto it = std::find_if(cookies_.begin(), cookies_.end(), [&](auto& kv) { return kv.first == key; });
    if (it != cookies_.end()) it->second = payload;
    else cookies_.push_back({key, payload});
    return;
  }
  if (packetId == pid(CbConfig::DISCONNECT)) {
    // The reason is a text component. A CrowdyCraft server turns a joining player away here, with words.
    turnedAway("config", componentText(body, len));
    return;
  }
  if (packetId == pid(CbConfig::KEEP_ALIVE)) {
    Buf b = bufFrom(body, len);
    int64_t id = b.rI64();
    if (!b.ok) return;
    Buf ans;
    ans.wI64(id);
    send(pid(SbConfig::KEEP_ALIVE), ans.b);
    return;
  }
  if (packetId == pid(CbConfig::PING)) {
    Buf b = bufFrom(body, len);
    int32_t id = b.rI32();
    if (!b.ok) return;
    Buf ans;
    ans.wI32(id);
    send(pid(SbConfig::PONG), ans.b);
    return;
  }
  if (packetId == pid(CbConfig::RESOURCE_PACK_PUSH)) {
    if (len < 16) return;
    Buf ans;
    ans.wRaw(body, 16);
    ans.wVar(3);  // ACCEPTED
    send(pid(SbConfig::RESOURCE_PACK), ans.b);
    Buf down;
    down.wRaw(body, 16);
    down.wVar(4);  // DOWNLOADED
    send(pid(SbConfig::RESOURCE_PACK), down.b);
    Buf loaded;
    loaded.wRaw(body, 16);
    loaded.wVar(0);  // SUCCESSFULLY_LOADED
    send(pid(SbConfig::RESOURCE_PACK), loaded.b);
    return;
  }
  if (packetId == pid(CbConfig::SELECT_KNOWN_PACKS)) {
    Buf ans;
    ans.wVar(0);
    send(pid(SbConfig::SELECT_KNOWN_PACKS), ans.b);
    return;
  }
  if (packetId == pid(CbConfig::CODE_OF_CONDUCT)) {
    sendEmpty(pid(SbConfig::ACCEPT_CODE_OF_CONDUCT));
    return;
  }
  if (packetId == pid(CbConfig::TRANSFER)) {
    Buf b = bufFrom(body, len);
    std::string host = b.rUtf();
    uint32_t port = b.rVar();
    if (!b.ok) {
      fail("transfer packet short");
      return;
    }
    followTransfer(host, port);
    return;
  }
  if (packetId == pid(CbConfig::FINISH_CONFIGURATION)) {
    enterPlay();
  }
}

void Bot::handlePlay(int packetId, const uint8_t* body, size_t len) {
  if (packetId == pid(CbPlay::BUNDLE_DELIMITER)) return;
  if (packetId == pid(CbPlay::KEEP_ALIVE)) {
    Buf b = bufFrom(body, len);
    int64_t id = b.rI64();
    if (!b.ok) return;
    Buf ans;
    ans.wI64(id);
    send(pid(SbPlay::KEEP_ALIVE), ans.b);
    return;
  }
  if (packetId == pid(CbPlay::PING)) {
    Buf b = bufFrom(body, len);
    int32_t id = b.rI32();
    if (!b.ok) return;
    Buf ans;
    ans.wI32(id);
    send(pid(SbPlay::PONG), ans.b);
    return;
  }
  switch (packetId) {
    case pid(CbPlay::LEVEL_CHUNK_WITH_LIGHT):
      onChunk(body, len);
      return;
    case pid(CbPlay::FORGET_LEVEL_CHUNK): {
      // One packed chunk position, not two ints.
      Reader in(body, len);
      int64_t packed = in.i64();
      if (in.ok) world_.forget(static_cast<uint64_t>(packed));
      return;
    }
    case pid(CbPlay::BLOCK_UPDATE):
      onBlockUpdate(body, len);
      return;
    case pid(CbPlay::SECTION_BLOCKS_UPDATE):
      onSectionUpdate(body, len);
      return;
    case pid(CbPlay::BLOCK_CHANGED_ACK):
      onBlockAck(body, len);
      return;
    case pid(CbPlay::CONTAINER_SET_CONTENT):
      onContainerContent(body, len);
      return;
    case pid(CbPlay::CONTAINER_SET_SLOT):
      onContainerSlot(body, len);
      return;
    case pid(CbPlay::SET_PLAYER_INVENTORY):
      onInventorySlot(body, len);
      return;
    case pid(CbPlay::SET_HELD_SLOT): {
      Reader in(body, len);
      uint32_t slot = in.var();
      if (in.ok && slot < 9) held_ = static_cast<int>(slot);
      return;
    }
    case pid(CbPlay::ADD_ENTITY):
      if (tracksEntities()) onAddEntity(body, len);
      return;
    case pid(CbPlay::REMOVE_ENTITIES):
      if (!ents_.empty()) onRemoveEntities(body, len);
      return;
    case pid(CbPlay::MOVE_ENTITY_POS):
    case pid(CbPlay::MOVE_ENTITY_POS_ROT):
      if (!ents_.empty()) onMoveEntity(body, len);
      return;
    case pid(CbPlay::ENTITY_POSITION_SYNC):
      if (!ents_.empty()) onEntitySync(body, len, false);
      return;
    case pid(CbPlay::TELEPORT_ENTITY):
      if (!ents_.empty()) onEntitySync(body, len, true);
      return;
    case pid(CbPlay::TAKE_ITEM_ENTITY):
      onTakeItem(body, len);
      return;
    case pid(CbPlay::HURT_ANIMATION): {
      // The server sends this one only to the player who was hurt: it is never a mob's.
      return;
    }
    case pid(CbPlay::DAMAGE_EVENT): {
      // The entity hurt, the kind of damage, then who caused it and what struck (each an
      // entity id plus one, 0 for nobody). Sent to everyone who is shown the entity, and
      // to a player about itself.
      Reader in(body, len);
      uint32_t id = in.var();
      in.var();
      uint32_t cause = in.var();
      if (!in.ok) return;
      if (haveEntityId_ && static_cast<int32_t>(id) == entityId_) {
        lastDamageTick_ = ticks_;
        if (cause == 0) onHurtByWorld();
        return;
      }
      if (act_.kind == ActKind::Hit) onHurt(static_cast<int32_t>(id), cause);
      return;
    }
    case pid(CbPlay::GAME_EVENT): {
      // An event byte and a float. Event 3 is a change of game mode; 1 is creative.
      Reader in(body, len);
      uint8_t event = in.u8();
      float value = in.f32();
      if (in.ok && event == 3) creative_ = value == 1.f;
      return;
    }
    default:
      break;
  }
  if (packetId == pid(CbPlay::PLAYER_ABILITIES)) {
    // One byte of flags, then the two speeds. The server sets a load-test name flying when it
    // joins and again each time another server takes it over a line. A bot that stands says so
    // again, the way a player who is put into flight lands; a bot that flies does the same.
    if (len < 1 || !sentAbilities_) return;
    bool serverFlying = (body[0] & 0x02) != 0;
    if (serverFlying != abilitiesFlying_) sentAbilities_ = false;
    return;
  }
  if (packetId == pid(CbPlay::CHUNK_BATCH_FINISHED)) {
    Buf ans;
    ans.wF32(20.f);
    send(pid(SbPlay::CHUNK_BATCH_RECEIVED), ans.b);
    return;
  }
  if (packetId == pid(CbPlay::LOGIN)) {
    // The first field is this player's entity id. A combat-kill names the player by it.
    if (len >= 4) {
      Reader in(body, len);
      entityId_ = in.i32();
      haveEntityId_ = in.ok;
      // hardcore, the dimensions (a count and their names), max players, view distance,
      // simulation distance, three booleans, then the spawn info.
      in.u8();
      uint32_t levels = in.var();
      for (uint32_t i = 0; i < levels && in.ok && i < 64; i++) in.utf();
      in.var();
      in.var();
      in.var();
      in.skip(3);
      if (in.ok && in.left() > 0) onSpawnInfo(in);
    }
    sendEmpty(pid(SbPlay::PLAYER_LOADED));
    say(spec_.name + " login packet, waiting for a position");
    return;
  }
  if (packetId == pid(CbPlay::PLAYER_POSITION)) {
    onPosition(body, len);
    return;
  }
  if (packetId == pid(CbPlay::SET_HEALTH)) {
    // float health, VarInt food, float saturation. Only the health matters here.
    Buf b = bufFrom(body, len);
    float health = b.rF32();
    if (b.ok) onHealth(health);
    return;
  }
  if (packetId == pid(CbPlay::PLAYER_COMBAT_KILL)) {
    // VarInt player entity id, then the death message.
    Buf b = bufFrom(body, len);
    uint32_t who = b.rVar();
    if (!b.ok) return;
    if (!haveEntityId_ || static_cast<int32_t>(who) == entityId_) onDeath();
    return;
  }
  if (packetId == pid(CbPlay::RESPAWN)) {
    onRespawnPacket();
    Reader in(body, len);
    if (len > 0) onSpawnInfo(in);
    return;
  }
  if (packetId == pid(CbPlay::START_CONFIGURATION)) {
    beginConfigFromPlay();
    return;
  }
  if (packetId == pid(CbPlay::TRANSFER)) {
    Buf b = bufFrom(body, len);
    std::string host = b.rUtf();
    uint32_t port = b.rVar();
    if (!b.ok) {
      fail("transfer packet short");
      return;
    }
    followTransfer(host, port);
    return;
  }
  if (packetId == pid(CbPlay::DISCONNECT)) {
    turnedAway("play", componentText(body, len));
    return;
  }
  if (packetId == pid(CbPlay::SYSTEM_CHAT)) {
    // A text component, then whether it goes above the hotbar. What the server says of a record that is not saved
    // is short: a longer text is somebody's chat and is not read.
    if (len <= 2048) toldInPlay(componentText(body, len));
  }
}

void Bot::onDeath() {
  if (awaitingRespawn_) return;
  awaitingRespawn_ = true;
  respawnSeen_ = false;
  posSinceDeath_ = false;
  placed_ = false;
  sentAbilities_ = false;
  waitPosTicks_ = 0;
  respawnAskTick_ = ticks_;
  abortAct();
  deaths_++;
  counters().deaths.fetch_add(1, std::memory_order_relaxed);
  say(spec_.name + " died");
  send(pid(SbPlay::CLIENT_COMMAND), clientCommandBody(kPerformRespawn));
}

void Bot::onHealth(float health) {
  float before = health_;
  health_ = health;
  if (health <= 0.f) {
    onDeath();
    return;
  }
  // Less health and no damage event said who or what: a server that sends none of those
  // to the player itself. Taken for the world's doing.
  if (health < before && placed_ && ticks_ - lastDamageTick_ > 5) onHurtByWorld();
  if (!awaitingRespawn_ || respawnSeen_) return;
  // Alive again with no respawn packet in between, as after a rejoin that found the player alive.
  respawnSeen_ = true;
  if (posSinceDeath_) place();
  else if (connPlaced_) waitPosTicks_ = kRespawnWaitTicks;
}

void Bot::onRespawnPacket() {
  // The body (spawn info) is not read. A death respawn and a move to another dimension or
  // server both end the same way: the next position packet is where the bot is.
  placed_ = false;
  sentAbilities_ = false;
  world_.clear();
  clearActivityState();
  groundSeeking_ = false;
  fallVy_ = 0;
  coverTicks_ = 0;
  liftTicks_ = 0;
  riseRefusedTick_ = -1000000;
  jumpUnstick_ = 0;
  wanderStallSet_ = false;
  needLoaded_ = true;
  // Only a bot that already has a position on this connection may fly on without a new one.
  waitPosTicks_ = connPlaced_ ? kRespawnWaitTicks : 0;
  if (awaitingRespawn_) {
    respawnSeen_ = true;
    posSinceDeath_ = false;
  } else {
    say(spec_.name + " respawn packet, waiting for a position");
  }
}

void Bot::place() {
  bool respawned = awaitingRespawn_;
  awaitingRespawn_ = false;
  respawnSeen_ = false;
  posSinceDeath_ = false;
  waitPosTicks_ = 0;
  placed_ = true;
  everPlaced_ = true;
  if (spec_.second && !spec_.second->placed) {
    // The second window is in the world. It stands a few seconds, as a player who looks at it, and is closed.
    spec_.second->placed = true;
    counters().secondPlayed.fetch_add(1, std::memory_order_relaxed);
    secondCloseTick_ = ticks_ + kSecondStayTicks + static_cast<int>(rng_.unit() * kSecondStayTicks);
    say(spec_.name + " in the world: closes in " + std::to_string((secondCloseTick_ - ticks_) / 20.0).substr(0, 3) + " s");
  }
  if (away_) backInPlay();
  if (!connPlaced_) {
    connPlaced_ = true;
    placedAtTick_ = ticks_;
    statusNow_ = true;
    if (lineSinceTick_ >= 0) {
      // In the world after the sign-in line: how long it took from the first time it was told to wait.
      uint64_t waited = static_cast<uint64_t>((ticks_ - lineSinceTick_) / 20);
      Counters& c = counters();
      c.lineIn.fetch_add(1, std::memory_order_relaxed);
      c.lineWaitedSeconds.fetch_add(waited, std::memory_order_relaxed);
      uint64_t most = c.lineWaitedSecondsMax.load(std::memory_order_relaxed);
      while (waited > most && !c.lineWaitedSecondsMax.compare_exchange_weak(most, waited, std::memory_order_relaxed)) {
      }
      say(spec_.name + " in the world " + std::to_string(waited) + " s after it was first told to wait in the sign-in line (told " +
          std::to_string(lineTold_) + " time(s))");
      lineSinceTick_ = -1;
      lineTold_ = 0;
    }
  }
  if (respawned) {
    counters().respawns.fetch_add(1, std::memory_order_relaxed);
    say(spec_.name + " respawned");
    health_ = 20.f;
    trailCount_ = 0;
    retreatTicks_ = 0;
    if (stuckStage_ != 0) leaveStuck("respawn");
    heldSet_ = false;
  }
  if (needLoaded_) {
    needLoaded_ = false;
    sendEmpty(pid(SbPlay::PLAYER_LOADED));
  }
  if (!sentAbilities_) sendAbilities();
  // The chunks follow the position. A bot that walks before they are in walks blind: off
  // the edge it was put beside, into the lava next to its spawn point.
  if (world_.chunks() == 0) groundWaitUntil_ = ticks_ + kGroundWaitTicks;
}

void Bot::onPosition(const uint8_t* body, size_t len) {
  Buf b = bufFrom(body, len);
  uint32_t teleportId = b.rVar();
  double px = b.rF64();
  double py = b.rF64();
  double pz = b.rF64();
  double _dx = b.rF64();
  double _dy = b.rF64();
  double _dz = b.rF64();
  (void)_dx;
  (void)_dy;
  (void)_dz;
  float pyaw = b.rF32();
  float ppitch = b.rF32();
  int32_t rel = b.rI32();
  if (!b.ok) {
    say(spec_.name + " position packet short");
    return;
  }
  double nx = (rel & 1) ? x_ + px : px;
  bool ground = groundStand();
  // A standing bot's own Y is where it is. A flying one is `clearance` above the server's Y.
  double ny = (rel & 2) ? (ground ? y_ : surfaceY_) + py : py;
  double nz = (rel & 4) ? z_ + pz : pz;
  if (rel & 8) yaw_ = yaw_ + pyaw;
  else yaw_ = pyaw;
  if (rel & 16) pitch_ = pitch_ + ppitch;
  else pitch_ = ppitch;

  // Pulled down from where the bot was flying: the flying bit has to go out again.
  bool yanked = placed_ && ny < y_ - 2.0;
  double prevX = x_;
  double prevY = y_;
  double prevZ = z_;
  bool wasPlaced = placed_;
  surfaceY_ = ny;
  x_ = nx;
  z_ = nz;
  // On the clearance rule the first move is the whole clearance at once, as it always was.
  // With `altitude` on, or on the way back from it, the bot climbs from here 0.4 a tick.
  // Wander does not add clearance. A later tick moves this Y onto the heightmap.
  if (shared_->altitudeOn || ramping_) y_ = ny;
  else if (ground) {
    // A teleport is the new start. The next wander tick falls from here onto the heightmap.
    y_ = ny;
    fallVy_ = 0;
    if (wasPlaced && coverTicks_ == 0 && lowerGround(nx, ny, nz)) {
      // The server stood the bot lower than the heightmap it was sent: a block has gone
      // since (a leaf, snow). The columns under it are now as low as the server says.
      liftTicks_ = 0;
    } else if (wasPlaced && ticks_ - lastRiseTick_ <= kRiseRefusedTicks) {
      // Put back while it was rising, or just after. Once is the server having stood it
      // down (the mod's heightmap snap, after a server that fell behind takes a run of
      // moves in one tick): the bot rises again. Twice running is a block over its head:
      // it walks at the server's Y.
      if (ticks_ - riseRefusedTick_ <= kRoofTicks) coverTicks_ = kCoverTicks;
      riseRefusedTick_ = ticks_;
      liftTicks_ = 0;
    } else if (wasPlaced && coverTicks_ == 0 && std::fabs(ny - prevY) < 1.5 && std::hypot(nx - prevX, nz - prevZ) < 1.5) {
      // Put back from a step on level ground: something the heightmap does not count is in
      // the way (snow layers, a lily pad, a carpet, an azalea). Go over it a block higher.
      liftTicks_ = kLiftTicks;
      liftY_ = ny + 1.0;
    }
  }
  else y_ = surfaceY_ + spec_.clearance;
  if (!progressSet_) {
    progressX_ = nx;
    progressSet_ = true;
  }
  transferRetries_ = 0;
  bool toward = direction_ > 0 ? nx > progressX_ + 0.05 : nx < progressX_ - 0.05;
  if (toward) {
    progressX_ = nx;
    stallTicks_ = 0;
    stuck_ = 0;
  }
  serverX_ = nx;
  // The game answers a teleport and then says where it is in full.
  poseSent_ = false;
  if (ground) {
    bool moved = !wasPlaced || std::fabs(nx - prevX) > 0.05 || std::fabs(nz - prevZ) > 0.05 ||
                 std::fabs(ny - prevY) > 0.01;
    if (moved) wanderSettle_ = 2;
    if (wasPlaced) notePutBack(nx, ny, nz);
    retreatTicks_ = 0;
    trailCount_ = 0;
  }
  if (yanked) sentAbilities_ = false;

  Buf ans;
  ans.wVar(teleportId);
  ans.wF64(nx);
  ans.wF64(ny);
  ans.wF64(nz);
  ans.wF32(yaw_);
  ans.wF32(pitch_);
  send(pid(SbPlay::ACCEPT_TELEPORTATION), ans.b);
  say(spec_.name + " at " + f3(nx) + " " + f3(ny) + " " + f3(nz));
  noteCell();
  if (awaitingRespawn_ && !respawnSeen_) {
    // Sent before the server handled the respawn request. The bot is still dead.
    posSinceDeath_ = true;
    return;
  }
  place();
}

void Bot::noteCell() {
  const Grid& grid = shared_->grid;
  if (!grid.enabled) return;
  if (cellGen_ != shared_->gridGen) {
    cellGen_ = shared_->gridGen;
    cells_.reset();
    home_.reset();
  }
  int had = -1;
  if (home_.update(grid, x_, z_, shared_->handoffMargin, had)) {
    // So far past the line, the server that had the bot hands it on: now, give or take the server's own tick.
    handedOnTick_ = ticks_;
    handedOnWhat_ = "c" + std::to_string(had) + "->c" + std::to_string(home_.cell);
    // A leave that waits for a crossing: within a second of this.
    if (leaveArmed_ && leavePlan_.moment == LeaveMoment::Crossing && leaveAtTick_ < 0) {
      leaveAtTick_ = ticks_ + static_cast<int>(rng_.unit() * kLeaveCrossingWithinTicks);
    } else if (shared_->leaveAtHandingShare > 0.0 &&
               takesHandingOn(shared_->leaveAtHandingShare, rng_.unit(), leaveNextTick_ >= 0, leaveArmed_, second_ != nullptr)) {
      // `leave-at-handing`: the leave this bot has coming is taken here, within a second, and not when it was due.
      leaveArmed_ = true;
      leavePlan_ = leavePlan(0.5, rng_.unit());
      leaveArmedTick_ = ticks_;
      leaveAtTick_ = ticks_ + static_cast<int>(rng_.unit() * kLeaveCrossingWithinTicks);
    }
  }
  int from = -1;
  int cell = gridCell(grid, x_, z_);
  if (!cells_.update(cell, from)) return;
  crossings_++;
  counters().crossings.fetch_add(1, std::memory_order_relaxed);
  if (ticks_ - lastCrossLogTick_ < kCrossLogTicks) return;
  lastCrossLogTick_ = ticks_;
  say(spec_.name + " crossed c" + std::to_string(from) + "->c" + std::to_string(cell));
}

void Bot::setRally(double x, double z, double radius) {
  rally_.active = true;
  rally_.arrived = false;
  rally_.x = x;
  rally_.z = z;
  rally_.radius = radius;
  rally_.box.enabled = true;
  rally_.box.minX = x - radius;
  rally_.box.maxX = x + radius;
  rally_.box.minZ = z - radius;
  rally_.box.maxZ = z + radius;
}

void Bot::clearRally() { rally_ = Rally{}; }

const WanderBox& Bot::activeBox() const {
  if (rally_.active) return rally_.box;
  if (box_.enabled) return box_;
  return shared_->box;
}

double Bot::wanderStep() const {
  if (spec_.path == "stand") return 0;
  double bps = kStep * 20.0;
  if (shared_->speedOn) bps = shared_->bps;
  else if (spec_.path == "wander") bps = spec_.bps;
  // Speed 0: a wander bot stands where it is.
  if (bps <= 0.0 && spec_.path == "wander") return 0;
  return std::max(0.05, bps) / 20.0;
}

bool Bot::standsStill() const { return groundStand() && wanderStep() <= 0.0; }

void Bot::updateY() {
  // A standing wander bot owns its Y in walkOnGround. Locking it here to the last server
  // feet Y is what left the bots floating at the spawn height while they walked.
  if (groundStand()) return;
  double clearanceY = surfaceY_ + spec_.clearance;
  if (shared_->altitudeOn) {
    ramping_ = true;
    y_ = rampAltitude(y_, shared_->altitude);
  } else if (ramping_) {
    y_ = rampAltitude(y_, clearanceY);
    if (y_ == clearanceY) ramping_ = false;
  } else {
    y_ = clearanceY;
  }
}

void Bot::sendWalkPose(bool onGround) {
  // What the game's own player sends at the end of a tick (LocalPlayer.sendPosition): the
  // position when it has moved more than 0.0002 of a block since the last one sent, or 20
  // ticks have gone by without one; the heading when it has turned; both in one packet
  // when both; the on-ground flag alone when only that changed; otherwise nothing.
  poseReminder_++;
  double dx = x_ - sentX_;
  double dy = y_ - sentY_;
  double dz = z_ - sentZ_;
  bool moved = !poseSent_ || dx * dx + dy * dy + dz * dz > 2.0e-4 * 2.0e-4 || poseReminder_ >= 20;
  bool turned = !poseSent_ || yaw_ != sentYaw_;
  uint8_t flags = onGround ? 1 : 0;
  if (moved || turned) {
    Buf move;
    if (moved) {
      move.wF64(x_);
      move.wF64(y_);
      move.wF64(z_);
    }
    if (turned) {
      move.wF32(yaw_);
      move.wF32(0.f);
    }
    move.wU8(flags);
    send(pid(moved && turned ? SbPlay::MOVE_PLAYER_POS_ROT : moved ? SbPlay::MOVE_PLAYER_POS : SbPlay::MOVE_PLAYER_ROT), move.b);
  } else if (onGround != saidOnGround_) {
    send(pid(SbPlay::MOVE_PLAYER_STATUS_ONLY), std::vector<uint8_t>{flags});
  }
  if (moved) {
    sentX_ = x_;
    sentY_ = y_;
    sentZ_ = z_;
    poseReminder_ = 0;
  }
  if (turned) sentYaw_ = yaw_;
  poseSent_ = true;
  sendEmpty(pid(SbPlay::CLIENT_TICK_END));
  saidOnGround_ = onGround;
}

void Bot::sendFlyPose(bool withInput) {
  Buf move;
  move.wF64(x_);
  move.wF64(y_);
  move.wF64(z_);
  move.wF32(yaw_);
  move.wF32(pitch_);
  move.wU8(0);
  send(pid(SbPlay::MOVE_PLAYER_POS_ROT), move.b);
  if (withInput) {
    bool sprint = (ticks_ / 60) % 2 == 0;
    uint8_t bits = 0x01;
    if (sprint) bits = static_cast<uint8_t>(bits | 0x40);
    send(pid(SbPlay::PLAYER_INPUT), std::vector<uint8_t>{bits});
  } else {
    send(pid(SbPlay::PLAYER_INPUT), std::vector<uint8_t>{0});
  }
  if (ticks_ % 40 == 0) sendEmpty(pid(SbPlay::PUNCH));
  sendEmpty(pid(SbPlay::CLIENT_TICK_END));
}

void Bot::walkOnGround(double dx, double dz, double step) {
  constexpr int kJumpTicks = 12;
  constexpr double kJumpHeight = 1.25;
  bool wasResting = atRest_;
  double wasAt = surfaceY_;
  double nx = x_ + dx;
  double nz = z_ + dz;
  double feet = 0;
  bool loose = false;
  bool haveFeet = supportFeet(nx, nz, feet, &loose);
  if ((dx != 0.0 || dz != 0.0) && shared_->hazardsOn) {
    // Look at the ground ahead before the step, the way a player does.
    bool refused = false;
    if (hazHoldTicks_ > 0) {
      hazHoldTicks_--;
      refused = true;
    } else if (restFeet_ != kNotResting && !saidOnGround_ && haveFeet && feet < restFeet_ - 1e-6 && coverTicks_ == 0 && liftTicks_ == 0 &&
               jumpUnstick_ == 0) {
      // It landed last tick and has not yet said it stands: the server adds up a fall
      // until a player says so, and one short drop after another without that word in
      // between is one long fall to it. This tick the bot stands and says it.
      refused = true;
    } else if (!haveFeet && coverTicks_ == 0) {
      // Nothing is known of the ground there. Just placed, the chunks are on their way.
      refused = ticks_ < groundWaitUntil_;
    } else {
      Haz ahead = Haz::None;
      if (coverTicks_ > 0) {
        ahead = lookAhead(nx, nz, std::floor(y_ + 1e-6), kNotResting, true);
      } else {
        // The height the step is measured from: where it rested last tick; falling,
        // where it began to fall (stepping on while it falls would take it down a flight
        // of ledges, each one short, in one fall); otherwise where it is now (the server
        // has just put it somewhere, or it is at the top of a hop).
        double standsAt = wasResting ? wasAt : fallFromY_ != kNotResting ? fallFromY_ : y_;
        ahead = lookAhead(nx, nz, feet, standsAt, false);
      }
      if (ahead != Haz::None) {
        refuseStep(ahead, dx, dz);
        retreatTicks_ = 0;
        refused = true;
      } else {
        hazTurns_ = 0;
      }
    }
    if (refused) {
      nx = x_;
      nz = z_;
      haveFeet = supportFeet(nx, nz, feet, &loose);
    }
  }
  atRest_ = false;
  double restedAt = restFeet_;
  restFeet_ = kNotResting;
  if (jumpUnstick_ > 0) {
    // LoadWalker's recovery hop: up 1.25 and down again over 12 ticks, still walking.
    int t = kJumpTicks - jumpUnstick_;
    int half = kJumpTicks / 2;
    double base = (haveFeet && coverTicks_ == 0) ? feet : surfaceY_;
    double sendY = t < half ? base + kJumpHeight * (t + 1) / static_cast<double>(half)
                            : base + kJumpHeight * (kJumpTicks - t) / static_cast<double>(half);
    x_ = nx;
    z_ = nz;
    y_ = sendY;
    fallVy_ = 0;
    fallFromY_ = kNotResting;
    sendWalkPose(sendY <= base + 0.001);
    jumpUnstick_--;
    return;
  }
  bool onGround = false;
  bool rising = false;
  if (liftTicks_ > 0 && coverTicks_ == 0) {
    liftTicks_--;
    double over = haveFeet ? std::max(liftY_, feet) : liftY_;
    fallVy_ = 0;
    if (y_ < over - 1e-6) {
      y_ = rampAltitude(y_, over);
      lastRiseTick_ = ticks_;
    } else {
      x_ = nx;
      z_ = nz;
    }
    sendWalkPose(false);
    return;
  }
  if (coverTicks_ > 0) {
    // The server put the bot back when it rose: something is over its head (a cave, a tree
    // it was placed under). Walk on at the Y the server gave until the sky is open again.
    coverTicks_--;
    if (haveFeet && feet <= y_ + 1e-6) coverTicks_ = 0;
  }
  if (coverTicks_ > 0) {
    x_ = nx;
    z_ = nz;
    fallVy_ = 0;
    onGround = true;
  } else if (haveFeet && feet > y_ + 1e-6) {
    // The ground ahead is higher. Rise where the bot stands, then step onto it: the server
    // puts back a player whose move ends inside the side of a block.
    rising = true;
    groundSeeking_ = true;
    fallVy_ = 0;
    fallFromY_ = kNotResting;
    y_ = rampAltitude(y_, feet);
    lastRiseTick_ = ticks_;
  } else {
    x_ = nx;
    z_ = nz;
    if (haveFeet) {
      groundSeeking_ = true;
      if (y_ > feet + 1e-6 && fallFromY_ == kNotResting) fallFromY_ = y_;
      approachGround(y_, fallVy_, feet);
      if (std::fabs(y_ - feet) <= 0.001) {
        surfaceY_ = feet;
        atRest_ = true;
        // A landing from more than three blocks hurts: that is the bot's own doing.
        if (fallFromY_ != kNotResting && fallFromY_ - feet > 3.0) {
          lastHardLandTick_ = ticks_;
          takingDrop_ = false;
        }
        fallFromY_ = kNotResting;
        // On a fluid, or over something the heightmap leaves out, nothing is under the feet.
        if (!loose && !onFluid(x_, z_, feet)) {
          // A hair into the ground, and on the ground only from the tick after it lands.
          // The server takes a player to stand on something after a downward move that
          // the ground stopped, and it looks before it makes the move: a bot that lands
          // exactly on the surface is never stopped by it, and one that says it stands in
          // the move that lands is asked about before that move. Either way the game logs
          // "standing on air" for it and the mod counts its moves for a heightmap snap.
          y_ = feet - kStandInto;
          restFeet_ = feet;
          onGround = restedAt == feet;
        }
        if (step > 0.0 && retreatTicks_ == 0) noteTrail();
      }
    } else if (!groundSeeking_) {
      // No chunk has said where the ground is yet. The server's Y is the ground.
      y_ = surfaceY_;
      fallVy_ = 0;
      onGround = true;
    } else {
      // Walked onto a column whose chunk is not in. Keep the height.
      fallVy_ = 0;
      onGround = std::fabs(y_ - surfaceY_) <= 0.001;
    }
  }
  sendWalkPose(onGround);
  // Standing still for an action, or walking to a mob or an item, is not being held. Nor is
  // a bot that does not walk, one stepping back, or one already working its way out.
  if (rising || actHolds() || goalOn_ || step <= 0.0 || stuckStage_ != 0 || retreatTicks_ > 0 || hazTurns_ > 0) return;
  // Only the server putting the bot back can hold it: each time, the bot starts again
  // from where the server has it. Left alone it covers this distance in a few ticks.
  double need = std::min(2.0, step * 50.0);
  if (!wanderStallSet_ || std::hypot(x_ - wanderStallX_, z_ - wanderStallZ_) > need) {
    wanderStallX_ = x_;
    wanderStallZ_ = z_;
    wanderStallSet_ = true;
    wanderStallTicks_ = 0;
    heldHops_ = 0;
  } else if (++wanderStallTicks_ >= kStallTicks) {
    heldHops_++;
    // A block is in the way. Hop, and take a new heading.
    jumpUnstick_ = kJumpTicks;
    if (rally_.active || activeBox().enabled) {
      wander_.turn(rng_);
    } else {
      javaWander_.yaw = nextJavaWanderYaw(javaWander_.yaw, javaRng_);
      javaWander_.legTicks = 160 + javaRng_.nextInt(240);
    }
    wanderStallTicks_ = 0;
    say(spec_.name + " wander unstick");
  }
}

void Bot::tickWander() {
  double step = wanderStep();
  double dx = 0;
  double dz = 0;
  bool ground = groundStand();
  // Held in one place and digging or waiting to be moved: the bot stands.
  if (ground && tickStuck()) step = 0;
  // The step is the bot's own: it stands, steps back from what hurt it, or walks round
  // something it would not step onto. Otherwise the wander chooses it.
  bool own = step <= 0.0;
  if (!own && ground && retreatStep(step, dx, dz)) own = true;
  if (!own && ground && avoidTicks_ > 0) {
    avoidTicks_--;
    dx = std::cos(avoidHeading_) * step;
    dz = std::sin(avoidHeading_) * step;
    const WanderBox& box = activeBox();
    if (box.enabled && inBox(box, x_, z_) && !inBox(box, x_ + dx, z_ + dz)) {
      // The way round leads out of the box: back to the wander, which turns at its edge.
      avoidTicks_ = 0;
      dx = 0;
      dz = 0;
    } else {
      if (avoidTicks_ == 0) adoptHeading(avoidHeading_);
      own = true;
    }
  }
  if (own) {
    if (dx != 0.0 || dz != 0.0) yaw_ = yawOf(dx, dz);
  } else if (rally_.active || activeBox().enabled) {
    // A rally, the bot's own box or `bounds`: the boxed wander, which never leaves it.
    bool approaching = false;
    if (rally_.active && !rally_.arrived) {
      double tx = rally_.x - x_;
      double tz = rally_.z - z_;
      double dist = std::hypot(tx, tz);
      if (dist <= rally_.radius) {
        rally_.arrived = true;
      } else {
        approaching = true;
        double len = std::min(step, dist);
        dx = tx / dist * len;
        dz = tz / dist * len;
        wander_.heading = std::atan2(tz, tx);
      }
    }
    if (!approaching) wander_.step(rng_, activeBox(), x_, z_, step, dx, dz);
    if (dx != 0.0 || dz != 0.0) yaw_ = yawOf(dx, dz);
  } else {
    // No box anywhere: LoadWalker's headings, the same for the same name.
    if (javaWander_.tick(javaRng_, step, dx, dz)) {
      say(spec_.name + " heading yaw=" + std::to_string(javaWander_.yaw));
    }
    yaw_ = javaWander_.yaw;
  }
  if (ground) {
    if (actHolds()) {
      // Digging, building, pouring: the bot stands where it is until that is settled.
      dx = 0;
      dz = 0;
    } else if (goalOn_ && !own) {
      // A mob to reach or an item to walk over, in place of the wander step.
      double tx = goalX_ - x_;
      double tz = goalZ_ - z_;
      double dist = std::hypot(tx, tz);
      if (ticks_ >= goalUntilTick_ || dist < 0.35 || !inBounds(goalX_, goalZ_)) {
        goalOn_ = false;
      } else {
        double len = std::min(step, dist);
        dx = tx / dist * len;
        dz = tz / dist * len;
        yaw_ = yawOf(dx, dz);
      }
    }
    walkOnGround(dx, dz, step);
    return;
  }
  x_ += dx;
  z_ += dz;
  sendFlyPose(true);
}

void Bot::tickMotion() {
  if (wanderSettle_ > 0 && groundStand()) {
    wanderSettle_--;
    sendEmpty(pid(SbPlay::CLIENT_TICK_END));
    return;
  }
  updateY();
  if (rally_.active || spec_.path == "wander" || spec_.path == "stand") {
    tickWander();
    return;
  }

  if (hold_ > 0) {
    hold_--;
    if (waypoints_.empty()) yaw_ = direction_ > 0 ? -90.f : 90.f;
    sendFlyPose(false);
    if (hold_ == 0) {
      std::string side = pauseLabel_;
      int count = 0;
      if (side.empty()) {
        if (pauseSide_ > 0) {
          side = "east";
          eastPauses_++;
          count = eastPauses_;
        } else if (pauseSide_ < 0) {
          side = "west";
          westPauses_++;
          count = westPauses_;
        }
      } else if (side == "east") {
        eastPauses_++;
        count = eastPauses_;
      } else if (side == "west") {
        westPauses_++;
        count = westPauses_;
      } else if (side == "north") {
        northPauses_++;
        count = northPauses_;
      } else {
        count = 1;
      }
      if (!side.empty()) {
        say(spec_.name + " " + side + " pause done " + side + "_pauses=" + std::to_string(count));
      }
      if (!waypoints_.empty()) {
        waypointIndex_ = (waypointIndex_ + 1) % static_cast<int>(waypoints_.size());
      }
      pauseLabel_.clear();
      pauseSide_ = 0;
    }
    return;
  }

  auto beginPause = [&](const std::string& side, int sideCode) {
    pauseLabel_ = side;
    pauseSide_ = sideCode;
    hold_ = kPauseTicks;
    say(spec_.name + " " + side + " pause start x=" + f3(x_) + " z=" + f3(z_));
    sendEmpty(pid(SbPlay::CLIENT_TICK_END));
  };

  if (!waypoints_.empty()) {
    const Waypoint& target = waypoints_[static_cast<size_t>(waypointIndex_)];
    double dx = target.x - x_;
    double dz = target.z - z_;
    double dist = std::hypot(dx, dz);
    if (dist <= kArrive) {
      beginPause(target.side, target.side == "west" ? -1 : target.side == "north" ? 2 : 1);
      return;
    }
    double scale = std::min(kStep, dist) / dist;
    x_ += dx * scale;
    z_ += dz * scale;
    yaw_ = yawOf(dx, dz);
    sendFlyPose(true);
    return;
  }

  double targetX = direction_ > 0 ? kEastTarget : kWestTarget;
  if (direction_ > 0 && x_ >= targetX) {
    direction_ = -1;
    escaping_ = false;
    beginPause("east", 1);
    return;
  }
  if (direction_ < 0 && x_ <= targetX) {
    direction_ = 1;
    escaping_ = false;
    beginPause("west", -1);
    return;
  }
  stallTicks_++;
  if (stallTicks_ >= kStallTicks) {
    stuck_++;
    laneZ_ = z_ + (stuck_ % 2 == 0 ? 8.0 : -8.0);
    escaping_ = true;
    stallTicks_ = 0;
    say(spec_.name + " blocked at x=" + f3(serverX_));
  }
  double nx = x_;
  double nz = z_;
  if (escaping_) {
    double dz = laneZ_ - z_;
    if (std::fabs(dz) <= kStep) {
      escaping_ = false;
      nz = laneZ_;
      nx = x_ + direction_ * kStep;
    } else {
      nz = z_ + std::copysign(kStep, dz);
    }
    yaw_ = yawOf(nx - x_, nz - z_);
  } else {
    nx = x_ + direction_ * kStep;
    yaw_ = direction_ > 0 ? -90.f : 90.f;
  }
  x_ = nx;
  z_ = nz;
  sendFlyPose(true);
}

void Bot::sayStatus() {
  statusNow_ = false;
  say(spec_.name + " phase=play placed=1 x=" + f3(x_) + " y=" + f3(y_) + " z=" + f3(z_) +
      " walkY=" + f3(surfaceY_) +
      (spec_.path == "wander" || spec_.path == "stand" ? " heading=" + std::to_string(yaw_) + (groundStand() ? " ground" : " flying") + " role=" + roleName(role_) : "") +
      " dir=" + (direction_ > 0 ? "east" : "west") +
      (escaping_ ? " lane" : "") + " east_pauses=" + std::to_string(eastPauses_) +
      " west_pauses=" + std::to_string(westPauses_) + " north_pauses=" + std::to_string(northPauses_) +
      " transfers=" + std::to_string(transfersFollowed_) + " rejoins=" + std::to_string(rejoins_) +
      " deaths=" + std::to_string(deaths_) + " crossings=" + std::to_string(crossings_) +
      " path=" + spec_.path);
}

void Bot::tick() {
  if (dead) return;
  ticks_++;
  // Before the bot is in the world: a mobs or items bot follows entities from the first one sent.
  syncRole();
  if (ticks_ == 1) {
    const WanderBox& box = activeBox();
    if (box.enabled) {
      say(spec_.name + " box " + f3(box.minX) + " " + f3(box.minZ) + " " + f3(box.maxX) + " " + f3(box.maxZ));
    } else {
      say(spec_.name + " box off");
    }
  }
  if (spec_.second) {
    if (secondCloseTick_ >= 0 && ticks_ >= secondCloseTick_) {
      say(spec_.name + " closed, as a window that is shut");
      stop("second window closed");
      return;
    }
    if (ticks_ > maxTicks_) {
      if (!spec_.second->placed) {
        counters().secondLost.fetch_add(1, std::memory_order_relaxed);
        say(spec_.name + " neither in the world nor turned away in " + std::to_string(spec_.maxSeconds) + " s: given up");
      }
      stop("second window given up");
      return;
    }
  }
  if (ticks_ > maxTicks_) {
    say(spec_.name + " max runtime (~" + std::to_string(spec_.maxSeconds) + "s)");
    stop("max runtime");
    return;
  }
  if (endedBySecond_) {
    // No socket: the second window took the player. The first joins again once the window has closed.
    if (second_ && second_->open) return;
    if (second_ && !second_->placed) {
      // The first game was ended for the second, and the second was never let in: for that while neither played.
      counters().secondNeitherPlayed.fetch_add(1, std::memory_order_relaxed);
      say(spec_.name + " was ended for its second window, and the window never got into the world: neither played");
    }
    endedBySecond_ = false;
    second_.reset();
    away_ = true;
    awayMoment_ = LeaveMoment::SecondWindow;
    awayTicks_ = kSecondBackTicks;
    awayTold_ = 0;
    joinBegan_ = false;
    wentAtMs_ = nowMs();
    counters().rejoinAway.fetch_add(1, std::memory_order_relaxed);
    rejoinAtTick_ = ticks_ + kSecondBackTicks;
    say(spec_.name + " goes back to its first window: joins again in 1 s");
    return;
  }
  if (giveUpAtTick_ >= 0 && ticks_ >= giveUpAtTick_) {
    giveUpAtTick_ = -1;
    if (away_ && fd >= 0 && !(phase_ == Phase::Play && placed_)) {
      // The join is under way and not yet in the world: the game is closed, as a player who gives it up does.
      const char* stage = !established_ ? "connecting" : phase_ == Phase::Login ? "logging in" : phase_ == Phase::Config ? "configuring" : "waiting for its place";
      counters().rejoinGivenUp.fetch_add(1, std::memory_order_relaxed);
      awayGaveUp_ = true;
      int again = kGiveUpAgainTicks + static_cast<int>(rng_.unit() * kGiveUpAgainSpreadTicks);
      say(spec_.name + " gives up its join " + std::to_string(nowMs() - joinAtMs_) + " ms after it began (" + stage +
          (handshakeState_ == 3 ? ", at the server it was sent on to" : "") + "): joins again in " + std::to_string(again * 50) + " ms");
      closeSocket();
      resetConnection();
      rejoinAtTick_ = ticks_ + again;
      publish();
      return;
    }
  }
  if (rejoinAtTick_ >= 0) {
    // No socket. The rejoin is a fresh login: on the server `add` named, or for a bot that left by itself at the
    // address `rejoin-at` names.
    if (ticks_ >= rejoinAtTick_) {
      rejoinAtTick_ = -1;
      endAway();
      joinAgain();
      publish();
    }
    return;
  }
  if (!established_) return;
  if (phase_ != Phase::Play || !placed_) {
    if (phase_ == Phase::Play) {
      if (awaitingRespawn_ && !respawnSeen_ && ticks_ > respawnAskTick_ &&
          (ticks_ - respawnAskTick_) % kRespawnAskTicks == 0) {
        send(pid(SbPlay::CLIENT_COMMAND), clientCommandBody(kPerformRespawn));
      }
      if (waitPosTicks_ > 0 && --waitPosTicks_ == 0) {
        say(spec_.name + " no position after respawn, flying on");
        place();
      }
      sendEmpty(pid(SbPlay::CLIENT_TICK_END));
    }
    settle();
    return;
  }
  if (rejoinAttempts_ > 0 && ticks_ - placedAtTick_ >= kRejoinResetTicks) rejoinAttempts_ = 0;
  if (sentAbilities_ && abilitiesFlying_ != !groundStand()) sentAbilities_ = false;
  if (!sentAbilities_) sendAbilities();
  tickMotion();
  tickActivity();
  tickLeave();
  if (dead || fd < 0 || !placed_) {
    // It left this tick.
    settle();
    return;
  }
  if (spec_.path == "wander" && !rally_.active && ticks_ % 40 == 0 && !standsStill()) {
    say(spec_.name + " wander x=" + f3(x_) + " z=" + f3(z_) + " yaw=" + std::to_string(yaw_) + " y=" + f3(y_) +
        (groundStand() ? (saidOnGround_ ? " standing" : " in the air") : " flying"));
  }
  noteCell();
  if (statusNow_ || statusDue(ticks_, statusOffset_)) sayStatus();
  settle();
}

// ----- leaving and joining again, and a second window -----

const std::string& Bot::joinHost() const { return away_ && shared_->rejoinPort > 0 ? shared_->rejoinHost : origHost_; }

int Bot::joinPort() const { return away_ && shared_->rejoinPort > 0 ? shared_->rejoinPort : origPort_; }

void Bot::joinAgain() {
  if (away_ && !joinBegan_) {
    joinBegan_ = true;
    joinAtMs_ = nowMs();
  }
  std::string host = joinHost();
  reconnect(host, joinPort(), 2);
  if (giveUp_ && !dead && fd >= 0) {
    // This join is given up a moment after it began (tick()).
    giveUp_ = false;
    giveUpAtTick_ = ticks_ + 1 + static_cast<int>(rng_.unit() * kGiveUpMostTicks);
  }
}

void Bot::leaveNow(LeaveMoment moment, int awayTicks) {
  Counters& c = counters();
  c.rejoinAsked.fetch_add(1, std::memory_order_relaxed);
  c.rejoinMoment[static_cast<size_t>(moment)].fetch_add(1, std::memory_order_relaxed);
  c.rejoinAway.fetch_add(1, std::memory_order_relaxed);
  std::string what;
  if (moment == LeaveMoment::SetDown) what = ": " + setDownWhat_;
  else if (moment == LeaveMoment::Crossing) what = ": " + handedOnWhat_ + ", " + std::to_string(ticks_ - handedOnTick_) + " tick(s) after its server handed it on";
  else if (act_.kind != ActKind::None && act_.seq > acked_) what = ": with an action not yet answered";
  say(spec_.name + " leaves (" + kLeaveMomentNames[static_cast<size_t>(moment)] + what + "): joins again " +
      (awayTicks <= 0 ? std::string("at once") : "in " + std::to_string(awayTicks / 20) + " s"));
  away_ = true;
  awayMoment_ = moment;
  awayTicks_ = awayTicks;
  awayTold_ = 0;
  joinBegan_ = false;
  wentAtMs_ = nowMs();
  leaveArmed_ = false;
  leaveAtTick_ = -1;
  leaveNextTick_ = ticks_ + leaveIntervalTicks(shared_->rejoinPerMinute, rng_.unit(), false);
  giveUp_ = rng_.unit() < shared_->giveUpShare;
  awayGaveUp_ = false;
  noteCarried(moment == LeaveMoment::SetDown || act_.kind != ActKind::None, kLeaveMomentNames[static_cast<size_t>(moment)]);
  // What was under way is not counted as refused: the bot did not wait for its answer.
  act_ = Act{};
  // As a game that is closed: the connection goes, with nothing said first.
  closeSocket();
  resetConnection();
  if (awayTicks <= 0) joinAgain();
  else rejoinAtTick_ = ticks_ + awayTicks;
  publish();
}

void Bot::backInPlay() {
  int64_t now = nowMs();
  uint64_t back = static_cast<uint64_t>(std::max<int64_t>(0, now - wentAtMs_));
  uint64_t join = static_cast<uint64_t>(std::max<int64_t>(0, now - (joinBegan_ ? joinAtMs_ : wentAtMs_)));
  Counters& c = counters();
  c.rejoinAway.fetch_sub(1, std::memory_order_relaxed);
  std::string told = awayTold_ > 0 ? ", turned away " + std::to_string(awayTold_) + " time(s) on the way" : "";
  if (awayGaveUp_) told += ", gave a join up on the way";
  giveUpAtTick_ = -1;
  if (awayMoment_ == LeaveMoment::SecondWindow) {
    c.secondFirstBack.fetch_add(1, std::memory_order_relaxed);
    say(spec_.name + " in play again " + std::to_string(back) + " ms after its second window closed" + told);
  } else {
    c.rejoinIn.fetch_add(1, std::memory_order_relaxed);
    c.rejoinBackMs.fetch_add(back, std::memory_order_relaxed);
    raiseMax(c.rejoinBackMsMax, back);
    c.rejoinJoinMs.fetch_add(join, std::memory_order_relaxed);
    raiseMax(c.rejoinJoinMsMax, join);
    c.rejoinJoinTime[static_cast<size_t>(joinTimeBucket(static_cast<int64_t>(join)))].fetch_add(1, std::memory_order_relaxed);
    say(spec_.name + " in play again " + std::to_string(back) + " ms after it left (" + kLeaveMomentNames[static_cast<size_t>(awayMoment_)] + ", away " +
        std::to_string(awayTicks_ / 20) + " s), " + std::to_string(join) + " ms after it began to join" + told);
  }
  away_ = false;
}

void Bot::endedAway(const std::string& why, bool failed) {
  Counters& c = counters();
  carriedPending_ = false;
  giveUpAtTick_ = -1;
  c.rejoinAway.fetch_sub(1, std::memory_order_relaxed);
  if (failed) {
    // It left, or its second window took its place, and it never got back: a failure, with its last line.
    if (awayMoment_ == LeaveMoment::SecondWindow) c.secondFirstFailed.fetch_add(1, std::memory_order_relaxed);
    else c.rejoinFailed.fetch_add(1, std::memory_order_relaxed);
    say(spec_.name + " never got back after it left (" + kLeaveMomentNames[static_cast<size_t>(awayMoment_)] + "): " + oneLine(why, 200));
  }
  away_ = false;
}

std::map<int32_t, int64_t> Bot::carriedNow() const {
  std::map<int32_t, int64_t> out;
  for (const Stack& s : inv_) {
    if (s.item >= 0 && s.count > 0) out[s.item] += s.count;
  }
  return out;
}

void Bot::noteCarried(bool underWay, const std::string& when) {
  carriedThen_ = carriedNow();
  carriedThenWhole_ = invWhole_;
  carriedUnderWay_ = underWay;
  carriedWhen_ = when;
  carriedPending_ = true;
}

void Bot::checkCarried() {
  carriedPending_ = false;
  Counters& c = counters();
  if (!carriedThenWhole_ || !invWhole_) {
    // A stack this client cannot read to its end: the slots after it are not known, on one side or the other.
    c.carriedUnread.fetch_add(1, std::memory_order_relaxed);
    return;
  }
  std::map<int32_t, int64_t> now = carriedNow();
  // A bucket is one thing, full or empty; and where the kit's buckets are left out, every bucket is.
  const int32_t bucket = ids().itemBucket, water = ids().itemWaterBucket, lava = ids().itemLavaBucket;
  for (std::map<int32_t, int64_t>* carried : {&carriedThen_, &now}) {
    bucketsAsOne(*carried, bucket, water, lava);
    leaveOutOfCarried(*carried, shared_->carriedIgnore, bucket, water, lava);
  }
  switch (compareCarried(carriedThen_, now, carriedUnderWay_)) {
    case Carried::Same:
      c.carriedSame.fetch_add(1, std::memory_order_relaxed);
      break;
    case Carried::UnderWay:
      c.carriedUnderWay.fetch_add(1, std::memory_order_relaxed);
      say(spec_.name + " carries what it carried when it left (" + carriedWhen_ + ") but for what it had under way: " + carriedDifference(carriedThen_, now, bucket));
      break;
    case Carried::Differs:
      c.carriedDiffers.fetch_add(1, std::memory_order_relaxed);
      say(spec_.name + " carries otherwise than when it left (" + carriedWhen_ + "): " + carriedDifference(carriedThen_, now, bucket));
      break;
  }
}

bool Bot::takeSecond(BotSpec& out) {
  if (!secondWanted_ || dead || !second_) return false;
  secondWanted_ = false;
  out = BotSpec{};
  out.name = spec_.name;
  bool named = shared_->rejoinPort > 0;
  out.host = named ? shared_->rejoinHost : origHost_;
  out.port = named ? shared_->rejoinPort : origPort_;
  out.path = "stand";
  out.waypoints = "-";
  out.bps = 0;
  out.clearance = spec_.clearance;
  out.maxSeconds = kSecondGiveUpSeconds;
  out.logPath = spec_.logPath;
  out.second = second_;
  return true;
}

void Bot::tickLeave() {
  if (spec_.second) return;
  Counters& c = counters();
  if (second_ && !second_->open && !secondWanted_) {
    // The second window has ended and this game played throughout. When the window was in the world as well, two
    // games of one account played at once: a fault of the server's, counted apart.
    if (second_->placed) {
      c.secondBothPlayed.fetch_add(1, std::memory_order_relaxed);
      say(spec_.name + " played on while its second window was in the world: two games of one account at once");
    } else {
      c.secondFirstPlayedOn.fetch_add(1, std::memory_order_relaxed);
      say(spec_.name + " played on: its second window did not get into the world");
    }
    second_.reset();
  }
  if (shared_->rejoinPerMinute != leaveRate_) {
    leaveRate_ = shared_->rejoinPerMinute;
    leaveArmed_ = false;
    leaveAtTick_ = -1;
    leaveNextTick_ = leaveRate_ > 0 ? ticks_ + leaveIntervalTicks(leaveRate_, rng_.unit(), true) : -1;
  }
  if (shared_->secondPerMinute != secondRate_) {
    secondRate_ = shared_->secondPerMinute;
    secondNextTick_ = secondRate_ > 0 ? ticks_ + leaveIntervalTicks(secondRate_, rng_.unit(), true) : -1;
  }
  // The tick after the bot set a block or a fluid down, or threw something: noted when the packet went out.
  bool setDown = act_.startTick == ticks_ && (act_.kind == ActKind::Place || act_.kind == ActKind::Pour || act_.kind == ActKind::Dust || act_.kind == ActKind::Drop);
  if (setDown) {
    setDownTick_ = ticks_;
    static const char* const kWhat[] = {"none", "dig", "place", "pour", "scoop", "toggle", "dust", "undust", "hit", "drop"};
    setDownWhat_ = kWhat[static_cast<size_t>(act_.kind)];
    if (act_.kind != ActKind::Drop) setDownWhat_ += " " + std::to_string(act_.result.x) + " " + std::to_string(act_.result.y) + " " + std::to_string(act_.result.z);
  }
  if (awaitingRespawn_ || stuckStage_ != 0) return;
  if (!second_ && !leaveArmed_ && secondNextTick_ >= 0 && ticks_ >= secondNextTick_) {
    // A second window of this account, while this game plays: the worker makes it after this tick.
    secondNextTick_ = ticks_ + leaveIntervalTicks(secondRate_, rng_.unit(), false);
    second_ = std::make_shared<SecondLink>();
    secondWanted_ = true;
    c.secondAsked.fetch_add(1, std::memory_order_relaxed);
    say(spec_.name + " opens a second window");
    return;
  }
  if (second_) return;
  if (!leaveArmed_) {
    if (leaveNextTick_ < 0 || ticks_ < leaveNextTick_) return;
    leaveArmed_ = true;
    leavePlan_ = leavePlan(rng_.unit(), rng_.unit());
    leaveArmedTick_ = ticks_;
    leaveAtTick_ = -1;
    // Counting crossings needs the grid; setting things down needs a role that does.
    if (leavePlan_.moment == LeaveMoment::Crossing && !shared_->grid.enabled) leavePlan_.moment = LeaveMoment::Standing;
    if (leavePlan_.moment == LeaveMoment::SetDown && (role_ == Role::Idle || role_ == Role::Mobs)) leavePlan_.moment = LeaveMoment::Standing;
  }
  bool late = ticks_ - leaveArmedTick_ > (leavePlan_.moment == LeaveMoment::Crossing ? kLeaveCrossingWaitTicks : kLeaveSetDownWaitTicks);
  switch (leavePlan_.moment) {
    case LeaveMoment::Crossing:
      if (leaveAtTick_ >= 0 && ticks_ >= leaveAtTick_) leaveNow(LeaveMoment::Crossing, leavePlan_.awayTicks);
      else if (late && leaveAtTick_ < 0) leavePlan_.moment = LeaveMoment::Standing;
      break;
    case LeaveMoment::SetDown:
      if (setDownTick_ == ticks_ - 1) leaveNow(LeaveMoment::SetDown, leavePlan_.awayTicks);
      else if (late) leavePlan_.moment = LeaveMoment::Standing;
      break;
    case LeaveMoment::Standing:
    case LeaveMoment::SecondWindow:
      // With nothing under way, and not in the second after a crossing or a thing set down: those are the others'.
      if (act_.kind == ActKind::None && ticks_ - setDownTick_ > 20 && ticks_ - handedOnTick_ > 20) leaveNow(LeaveMoment::Standing, leavePlan_.awayTicks);
      break;
  }
}

}  // namespace ckmc
