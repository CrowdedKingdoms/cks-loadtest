#include "bot.hpp"
#include "world.hpp"
#include "game.hpp"
#include "activity.hpp"
#include "buf.hpp"
#include "control.hpp"
#include "fleet.hpp"
#include "journal.hpp"
#include "logic.hpp"
#include "PacketIds.hpp"

#include <arpa/inet.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <signal.h>
#include <sys/resource.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <sys/types.h>
#include <unistd.h>
#if defined(__APPLE__)
#include <mach/mach.h>
#endif

#include <algorithm>
#include <atomic>
#include <cerrno>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <functional>
#include <iostream>
#include <iterator>
#include <set>
#include <string>
#include <thread>
#include <vector>

using namespace ckmc;

static const char* kJournalPath = "/tmp/ck-mc-load-protocol-test.journal";

static void fail(const std::string& why) {
  std::cerr << "protocol_test: " << why << "\n";
  // The bots' last lines say what they were doing when the check failed.
  Journal::get().flush();
  std::ifstream in(kJournalPath);
  std::vector<std::string> lines;
  std::string line;
  while (std::getline(in, line)) lines.push_back(line);
  size_t from = lines.size() > 12 ? lines.size() - 12 : 0;
  for (size_t i = from; i < lines.size(); i++) std::cerr << "  journal: " << lines[i] << "\n";
  std::exit(1);
}

static void check(bool ok, const std::string& what) {
  if (!ok) fail(what);
}

static std::chrono::steady_clock::time_point now() { return std::chrono::steady_clock::now(); }

static double secondsSince(std::chrono::steady_clock::time_point t) {
  return std::chrono::duration<double>(now() - t).count();
}

static int listenEphemeral(int& port) {
#if defined(__APPLE__)
  int fd = ::socket(AF_INET, SOCK_STREAM, 0);
  if (fd >= 0) ::fcntl(fd, F_SETFD, FD_CLOEXEC);
#else
  int fd = ::socket(AF_INET, SOCK_STREAM | SOCK_CLOEXEC, 0);
#endif
  if (fd < 0) fail("socket");
  int one = 1;
  setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
  sockaddr_in addr{};
  addr.sin_family = AF_INET;
  addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
  addr.sin_port = 0;
  if (bind(fd, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) < 0) fail("bind");
  if (listen(fd, 128) < 0) fail("listen");
  socklen_t len = sizeof(addr);
  if (getsockname(fd, reinterpret_cast<sockaddr*>(&addr), &len) < 0) fail("getsockname");
  port = ntohs(addr.sin_port);
  return fd;
}

// A loopback port with nothing listening on it.
static int closedPort() {
  int port = 0;
  int fd = listenEphemeral(port);
  ::close(fd);
  return port;
}

// The scripted server writes several small packets in a row. Without this the second one
// waits for the bot's kernel to acknowledge the first. A game server sets the same option.
static void noDelay(int fd) {
  int one = 1;
  setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &one, sizeof(one));
}

static int acceptWithin(int lst, int ms) {
  pollfd p{};
  p.fd = lst;
  p.events = POLLIN;
  int rc = ::poll(&p, 1, ms);
  if (rc <= 0) return -1;
  int fd = ::accept(lst, nullptr, nullptr);
  if (fd >= 0) noDelay(fd);
  return fd;
}

static void sendAll(int fd, const std::vector<uint8_t>& bytes) {
  size_t off = 0;
  while (off < bytes.size()) {
#if defined(__APPLE__)
    ssize_t n = ::send(fd, bytes.data() + off, bytes.size() - off, 0);
#else
    ssize_t n = ::send(fd, bytes.data() + off, bytes.size() - off, MSG_NOSIGNAL);
#endif
    if (n < 0) fail("send");
    off += static_cast<size_t>(n);
  }
}

static void setRecvTimeout(int fd, int ms) {
  timeval tv{};
  tv.tv_sec = ms / 1000;
  tv.tv_usec = (ms % 1000) * 1000;
  setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
}

static bool readFrame(int fd, std::vector<uint8_t>& acc, int compression, std::vector<uint8_t>& packet) {
  for (int spins = 0; spins < 200; spins++) {
    std::string err;
    if (decodeFrame(acc, compression, packet, err)) {
      if (!err.empty()) fail(err);
      return true;
    }
    if (!err.empty()) fail(err);
    uint8_t tmp[4096];
    ssize_t n = ::recv(fd, tmp, sizeof(tmp), 0);
    if (n < 0) {
      if (errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR) return false;
      if (errno == ECONNRESET) return false;
      fail("recv");
    }
    if (n == 0) return false;
    acc.insert(acc.end(), tmp, tmp + n);
  }
  return false;
}

// The server end of one bot's connection.
struct Peer {
  int fd = -1;
  std::vector<uint8_t> acc;
  int compression = -1;
  // From the handshake.
  int nextState = -1;
  std::string host;
  int port = 0;
};

static bool nextPacket(Peer& p, int& id, Buf& body) {
  std::vector<uint8_t> packet;
  if (!readFrame(p.fd, p.acc, p.compression, packet)) return false;
  id = packetIdOf(packet, body);
  return id >= 0;
}

static void sendPacket(Peer& p, int id, const Buf& body) { sendAll(p.fd, encodeFrame(p.compression, id, body)); }

// Reads what the bot sends for `ms`. `seen` returns true to stop early.
static void collect(Peer& p, int ms, const std::function<bool(int, Buf&)>& seen) {
  auto deadline = now() + std::chrono::milliseconds(ms);
  setRecvTimeout(p.fd, 100);
  while (now() < deadline) {
    int id = -1;
    Buf body;
    if (!nextPacket(p, id, body)) continue;
    if (seen(id, body)) break;
  }
}

static Buf positionBody(uint32_t teleportId, double x, double y, double z) {
  Buf pos;
  pos.wVar(teleportId);
  pos.wF64(x);
  pos.wF64(y);
  pos.wF64(z);
  pos.wF64(0);
  pos.wF64(0);
  pos.wF64(0);
  pos.wF32(0);
  pos.wF32(0);
  pos.wI32(0);
  return pos;
}

struct Move {
  double x = 0;
  double y = 0;
  double z = 0;
  bool airborne = false;
};

// A position from the bot: with its heading (a bot that flies, or one that turned as it
// stepped) or without (a walking bot that kept its heading, as the game sends it).
static bool isMove(int id) { return id == pid(SbPlay::MOVE_PLAYER_POS_ROT) || id == pid(SbPlay::MOVE_PLAYER_POS); }

static bool readMove(const Buf& body, Move& m) {
  bool withRot = body.b.size() >= 8 * 3 + 4 * 2 + 1;
  if (!withRot && body.b.size() < 8 * 3 + 1) return false;
  Buf b;
  b.b = body.b;
  m.x = b.rF64();
  m.y = b.rF64();
  m.z = b.rF64();
  if (withRot) {
    b.rF32();
    b.rF32();
  }
  uint8_t flags = b.rU8();
  m.airborne = b.ok && flags == 0;
  return b.ok;
}

struct JoinOptions {
  double x = 1990.5;
  double y = 64.0;
  double z = -55.0;
  // The first field of the play login packet. -1 sends an empty body.
  int entityId = -1;
  // Configuration: store this cookie (key, value) when the key is not empty.
  std::string storeKey;
  std::string storeValue;
  // Configuration: ask for this cookie when the key is not empty.
  std::string askKey;
  bool cookiePresent = false;
  std::string cookieValue;
};

// How long the scripted server waits for a bot's next packet, and for a connection it
// expects. Far longer than a bot needs: on a busy Mac loopback data has been seen to sit
// unacknowledged for more than 5 s (this test as it was before the survival work failed
// five runs in forty that way), and a late packet is not what these tests are about.
static const int kPatienceMs = 30000;

static Buf loginFinishedBody(std::string_view name, uint8_t options) {
  auto uuid = offlineUuid(name);
  Buf b;
  b.wRaw(uuid.data(), uuid.size());
  b.wUtf(name);
  b.wVar(0);  // properties
  uint8_t sessionId[16] = {};
  b.wRaw(sessionId, sizeof(sessionId));
  b.wU8(options);
  return b;
}

// Handshake, login, configuration, then the play login packet and one position.
static void joinWorld(Peer& p, JoinOptions& o) {
  setRecvTimeout(p.fd, kPatienceMs);
  std::vector<uint8_t> packet;
  if (!readFrame(p.fd, p.acc, -1, packet)) fail("handshake");
  {
    Buf body;
    int id = packetIdOf(packet, body);
    if (id != pid(SbHandshake::CLIENT_INTENTION)) fail("first packet is not the handshake");
    uint32_t protocol = body.rVar();
    p.host = body.rUtf();
    int hi = body.rU8();
    int lo = body.rU8();
    p.port = (hi << 8) | lo;
    p.nextState = static_cast<int>(body.rVar());
    if (!body.ok || protocol != static_cast<uint32_t>(kProtocolVersion)) fail("handshake fields");
  }
  if (!readFrame(p.fd, p.acc, -1, packet)) fail("hello");
  Buf comp;
  comp.wVar(256);
  // 26.4 sends SETUP_COMPRESSION and LOGIN_FINISHED uncompressed; compression activates after LOGIN_ACKNOWLEDGED.
  sendAll(p.fd, encodeFrame(-1, pid(CbLogin::SETUP_COMPRESSION), comp));
  sendAll(p.fd, encodeFrame(-1, pid(CbLogin::LOGIN_FINISHED), loginFinishedBody("Test", 0x02)));
  {
    int id = -1;
    Buf body;
    if (!nextPacket(p, id, body) || id != pid(SbLogin::LOGIN_ACKNOWLEDGED)) {
      fail("missing uncompressed login ack before compression activation");
    }
  }
  p.compression = 256;
  bool info = false;
  bool brand = false;
  for (int i = 0; i < 6 && !(info && brand); i++) {
    int id = -1;
    Buf body;
    if (!nextPacket(p, id, body)) {
      fail("config prelude: after " + std::to_string(i) + " packets, brand=" +
           std::to_string(brand) + " info=" + std::to_string(info));
    }
    if (id == pid(SbConfig::CLIENT_INFORMATION)) info = true;
    if (id == pid(SbConfig::CUSTOM_PAYLOAD)) brand = true;
  }
  if (!info || !brand) fail("missing brand or client information");
  if (!o.storeKey.empty()) {
    Buf store;
    store.wUtf(o.storeKey);
    store.wVar(static_cast<uint32_t>(o.storeValue.size()));
    store.wRaw(reinterpret_cast<const uint8_t*>(o.storeValue.data()), o.storeValue.size());
    sendPacket(p, pid(CbConfig::STORE_COOKIE), store);
  }
  if (!o.askKey.empty()) {
    Buf ask;
    ask.wUtf(o.askKey);
    sendPacket(p, pid(CbConfig::COOKIE_REQUEST), ask);
  }
  sendPacket(p, pid(CbConfig::SELECT_KNOWN_PACKS), Buf{});
  sendPacket(p, pid(CbConfig::CODE_OF_CONDUCT), Buf{});
  bool packs = false;
  bool conduct = false;
  bool cookie = o.askKey.empty();
  for (int i = 0; i < 8 && !(packs && conduct && cookie); i++) {
    int id = -1;
    Buf body;
    if (!nextPacket(p, id, body)) fail("no answer to known packs, code of conduct or cookie request");
    if (id == pid(SbConfig::SELECT_KNOWN_PACKS)) packs = true;
    if (id == pid(SbConfig::ACCEPT_CODE_OF_CONDUCT)) conduct = true;
    if (id == pid(SbConfig::COOKIE_RESPONSE)) {
      cookie = true;
      std::string key = body.rUtf();
      o.cookiePresent = body.rBool();
      if (o.cookiePresent) {
        uint32_t n = body.rVar();
        if (!body.ok || n > body.left()) fail("cookie response short");
        o.cookieValue.assign(reinterpret_cast<const char*>(body.b.data() + body.r), n);
      }
      if (key != o.askKey) fail("cookie response for the wrong key");
    }
  }
  sendPacket(p, pid(CbConfig::FINISH_CONFIGURATION), Buf{});
  bool finish = false;
  for (int i = 0; i < 4 && !finish; i++) {
    int id = -1;
    Buf body;
    if (!nextPacket(p, id, body)) fail("no finish configuration");
    if (id == pid(SbConfig::FINISH_CONFIGURATION)) finish = true;
  }
  if (!finish) fail("client did not finish configuration");
  Buf login;
  if (o.entityId >= 0) login.wI32(o.entityId);
  sendPacket(p, pid(CbPlay::LOGIN), login);
  sendPacket(p, pid(CbPlay::PLAYER_POSITION), positionBody(7, o.x, o.y, o.z));
}

struct Seen {
  bool abilities = false;
  bool flyingBit = false;
  bool moveAir = false;
  bool moveGround = false;
  bool forward = false;
  bool sprint = false;
  bool punch = false;
  bool loaded = false;
  bool accept = false;
  double moveY = 0;
};

static void note(Seen& seen, int id, const Buf& body) {
  if (id == pid(SbPlay::PLAYER_LOADED)) seen.loaded = true;
  if (id == pid(SbPlay::ACCEPT_TELEPORTATION)) seen.accept = true;
  if (id == pid(SbPlay::PLAYER_ABILITIES) && !body.b.empty()) {
    seen.abilities = true;
    seen.flyingBit = (body.b[0] & 0x02) != 0;
  }
  if (id == pid(SbPlay::PLAYER_INPUT) && !body.b.empty()) {
    if (body.b[0] & 0x01) seen.forward = true;
    if (body.b[0] & 0x40) seen.sprint = true;
  }
  if (id == pid(SbPlay::PUNCH)) seen.punch = true;
  if (isMove(id)) {
    Move m;
    if (readMove(body, m)) {
      seen.moveY = m.y;
      if (m.airborne) seen.moveAir = true;
      else seen.moveGround = true;
    }
  }
}

static void serveOne(int client, Seen& seen, bool playLongEnoughForPunch, bool wantAir = true) {
  Peer p;
  p.fd = client;
  JoinOptions o;
  joinWorld(p, o);
  // Ends as soon as everything was seen: about 3 s with the arm swing, well under 1 s without.
  // Seam and altitude bots fly. A wander bot with no altitude stands: abilities with the
  // flying bit clear, and a move that says its feet are on the ground.
  collect(p, kPatienceMs, [&](int id, Buf& body) {
    note(seen, id, body);
    bool pose = wantAir ? (seen.flyingBit && seen.moveAir && seen.forward)
                        : (!seen.flyingBit && seen.moveGround);
    return seen.loaded && seen.accept && seen.abilities && pose &&
           (!playLongEnoughForPunch || (seen.sprint && seen.punch));
  });
}

static long selfRssKb() {
#if defined(__APPLE__)
  mach_task_basic_info info{};
  mach_msg_type_number_t count = MACH_TASK_BASIC_INFO_COUNT;
  if (task_info(mach_task_self(), MACH_TASK_BASIC_INFO, reinterpret_cast<task_info_t>(&info), &count) != KERN_SUCCESS) {
    return -1;
  }
  return static_cast<long>(info.resident_size / 1024);
#else
  std::ifstream status("/proc/self/status");
  std::string line;
  while (std::getline(status, line)) {
    if (line.rfind("VmRSS:", 0) == 0) return std::strtol(line.c_str() + 6, nullptr, 10);
  }
  return -1;
#endif
}

static std::string readFile(const std::string& path) {
  std::ifstream in(path);
  return std::string((std::istreambuf_iterator<char>(in)), std::istreambuf_iterator<char>());
}

// Lines of the journal that are exactly `line`.
static int journalCount(const std::string& line) {
  Journal::get().flush();
  std::ifstream in(kJournalPath);
  std::string got;
  int n = 0;
  while (std::getline(in, got)) {
    if (got == line) n++;
  }
  return n;
}

static bool journalHasPrefix(const std::string& prefix) {
  Journal::get().flush();
  std::ifstream in(kJournalPath);
  std::string got;
  while (std::getline(in, got)) {
    if (got.rfind(prefix, 0) == 0) return true;
  }
  return false;
}

static void waitFor(const std::function<bool()>& done, int ms, const std::string& what) {
  auto deadline = now() + std::chrono::milliseconds(ms);
  while (now() < deadline) {
    if (done()) return;
    std::this_thread::sleep_for(std::chrono::milliseconds(10));
  }
  if (!done()) fail("timed out: " + what);
}

// ---------------------------------------------------------------------------------------
// Unit tests: no sockets.

static void testControlLines() {
  std::string buf = "add A 127.0.0.1 1 seam 2 8 5 - /dev/null\r\nstats\n\n  bogus  \nlist closed\nspee";
  std::string copy = buf;
  std::vector<std::string> lines = takeLines(copy);
  check(lines.size() == 5, "takeLines: five complete lines, got " + std::to_string(lines.size()));
  check(lines[0] == "add A 127.0.0.1 1 seam 2 8 5 - /dev/null", "takeLines: \\r\\n is stripped");
  check(lines[1] == "stats" && lines[2].empty() && lines[3] == "  bogus  " && lines[4] == "list closed", "takeLines: lines");
  check(copy == "spee", "takeLines: the partial line stays in the buffer");
  std::string none = "no newline yet";
  check(takeLines(none).empty() && none == "no newline yet", "takeLines: nothing to take");

  auto f = splitFields("  rally \t 10  -20 5  ");
  check(f.size() == 4 && f[0] == "rally" && f[1] == "10" && f[2] == "-20" && f[3] == "5", "splitFields");
  auto c = splitCommas("-100,-200,300,400");
  check(c.size() == 4 && c[0] == "-100" && c[3] == "400", "splitCommas");

  bool threw = false;
  try {
    parseNumber("12abc");
  } catch (const std::exception&) {
    threw = true;
  }
  check(threw, "parseNumber refuses trailing text");
  check(parseNumber("-2.5") == -2.5 && parseWhole("42") == 42, "parseNumber, parseWhole");

  WanderBox box = parseBounds({"-10", "-20", "30", "40"});
  check(box.enabled && box.minX == -10 && box.minZ == -20 && box.maxX == 30 && box.maxZ == 40, "parseBounds");
  threw = false;
  try {
    parseBounds({"10", "0", "5", "9"});
  } catch (const std::exception&) {
    threw = true;
  }
  check(threw, "parseBounds refuses min above max");
  Grid grid = parseGrid({"-5000", "-5000", "1000", "10", "10"});
  check(grid.enabled && grid.cols == 10 && grid.rows == 10 && grid.cell == 1000, "parseGrid");

  // The same buffer through a handler: one reply per command, in order, none for the blank line.
  Fleet fleet(1);
  fleet.start();
  ControlHandler handler(fleet);
  std::string out;
  bool quit = handler.feed(buf, out);
  check(!quit, "feed: no quit yet");
  check(buf == "spee", "feed: the partial line stays");
  std::vector<std::string> replies = takeLines(out);
  check(replies.size() == 4, "feed: four replies, got " + std::to_string(replies.size()));
  check(replies[0] == "ok", "feed: add -> ok, got " + replies[0]);
  check(replies[1].rfind("ok total=1 ", 0) == 0, "feed: stats sees the add before it, got " + replies[1]);
  check(replies[2] == "err unknown", "feed: unknown command, got " + replies[2]);
  check(replies[3].rfind("ok", 0) == 0, "feed: list closed, got " + replies[3]);

  buf += "d 3\naltitude 200\naltitude off\nbounds -100 -100 100 100\ngrid 0 0 512 10 10\nrally 0 0 30 5\nunrally\n"
         "speed fast\nlist nowhere\nadd too few\nquit\nstats\n";
  out.clear();
  quit = handler.feed(buf, out);
  check(quit, "feed: quit is seen");
  check(buf.empty(), "feed: the buffer was consumed");
  replies = takeLines(out);
  std::vector<std::string> want = {"ok", "ok", "ok", "ok", "ok", "ok rallied=0", "ok",
                                   "err bad number fast", "err unknown phase nowhere", "err add needs 9 fields", "ok"};
  check(replies.size() == want.size(), "feed: " + std::to_string(want.size()) + " replies and none after quit, got " +
                                           std::to_string(replies.size()));
  for (size_t i = 0; i < want.size(); i++) {
    check(replies[i] == want[i], "feed: reply " + std::to_string(i) + " is '" + replies[i] + "', want '" + want[i] + "'");
  }
  fleet.stop();
}

static void testStatsFormat() {
  FleetStats s;
  s.total = 400;
  s.connecting = 3;
  s.login = 2;
  s.config = 1;
  s.play = 390;
  s.placed = 388;
  s.closed = 4;
  s.transfers = 17;
  s.rejoins = 5;
  s.deaths = 9;
  s.respawns = 8;
  s.crossings = 1234;
  s.tickMsMax = 6;
  s.actSent = {0, 11, 12, 13, 14, 15};
  s.actOk = {0, 21, 22, 23, 24, 25};
  s.actRefused = {0, 31, 32, 33, 34, 35};
  s.actSkippedNoItem = 41;
  s.actSkippedNoTarget = 42;
  s.actItemsPicked = 43;
  s.actEscapes = 44;
  s.connectRetries = 51;
  s.lineTold = 81;
  s.lineWaiting = 82;
  s.lineIn = 83;
  s.lineWaitedSeconds = 84;
  s.lineWaitedSecondsMax = 85;
  s.busyTold = 86;
  s.fullTold = 87;
  s.fullStopped = 88;
  s.fullWaiting = 89;
  s.toldTooMuchWaiting = 90;
  s.toldEarlierSaving = 99;
  s.toldStillJoining = 100;
  s.toldTooBig = 91;
  s.toldTooMuch = 92;
  s.toldTakeRefused = 93;
  s.toldUnsaved = 94;
  s.toldSavedAgain = 95;
  s.toldStillCrossing = 98;
  s.toldOutsideBox = 101;
  s.toldStopUnknown = 97;
  s.actRefusedTold = 96;
  s.stuckNow = 52;
  s.stuckTotal = 53;
  s.hazAvoided = {0, 61, 62, 63, 64, 65, 66, 67, 68, 70};
  s.hazRetreats = 69;
  s.rejoinAsked = 110;
  s.rejoinMoment = {111, 112, 113};
  s.rejoinIn = 114;
  s.rejoinAway = 115;
  s.rejoinFailed = 116;
  s.rejoinTold = 117;
  s.rejoinBackMs = 118;
  s.rejoinBackMsMax = 119;
  s.rejoinJoinMs = 120;
  s.rejoinJoinMsMax = 121;
  s.rejoinJoinTime = {122, 123, 124, 125, 126, 127};
  s.toldOtherLogin = 128;
  s.toldAwayOther = 129;
  s.secondAsked = 130;
  s.secondPlayed = 131;
  s.secondToldEarlierSaving = 132;
  s.secondToldStillJoining = 133;
  s.secondToldOther = 134;
  s.secondLost = 135;
  s.secondEnded = 136;
  s.secondFirstEnded = 137;
  s.secondFirstPlayedOn = 138;
  s.secondFirstBack = 139;
  s.secondFirstFailed = 140;
  s.secondBothPlayed = 141;
  s.secondNeitherPlayed = 142;
  s.rejoinGivenUp = 143;
  s.carriedSame = 144;
  s.carriedUnderWay = 145;
  s.carriedDiffers = 146;
  s.carriedUnread = 147;
  std::string got = formatStats(s);
  std::string want = "ok total=400 connecting=3 login=2 config=1 play=390 placed=388 closed=4 transfers=17 rejoins=5 "
                     "deaths=9 respawns=8 crossings=1234 tick_ms_max=6 "
                     "act_blocks_sent=11 act_blocks_ok=21 act_blocks_refused=31 "
                     "act_fluids_sent=12 act_fluids_ok=22 act_fluids_refused=32 "
                     "act_redstone_sent=13 act_redstone_ok=23 act_redstone_refused=33 "
                     "act_mobs_sent=14 act_mobs_ok=24 act_mobs_refused=34 "
                     "act_items_sent=15 act_items_ok=25 act_items_refused=35 "
                     "act_skipped_no_item=41 act_skipped_no_target=42 act_items_picked=43 act_escapes=44 "
                     "connect_retries=51 line_told=81 line_waiting=82 line_in=83 line_waited_s=84 line_waited_s_max=85 "
                     "busy_told=86 full_told=87 full_stopped=88 full_waiting=89 told_too_much_waiting=90 told_earlier_saving=99 told_still_joining=100 "
                     "told_too_big=91 told_too_much=92 told_take_refused=93 told_unsaved=94 told_saved_again=95 told_still_crossing=98 told_outside_box=101 told_stop_unknown=97 act_refused_told=96 "
                     "stuck_now=52 stuck_total=53 "
                     "haz_avoided_lava=61 haz_avoided_fire=62 haz_avoided_magma=63 haz_avoided_cactus=64 haz_avoided_berry=65 "
                     "haz_avoided_powder_snow=66 haz_avoided_drop=67 haz_avoided_water=68 haz_avoided_rise=70 haz_retreats=69 "
                     "rejoin_asked=110 rejoin_standing=111 rejoin_after_crossing=112 rejoin_after_set_down=113 rejoin_in=114 rejoin_away=115 "
                     "rejoin_failed=116 rejoin_told=117 rejoin_back_ms=118 rejoin_back_ms_max=119 rejoin_join_ms=120 rejoin_join_ms_max=121 "
                     "rejoin_join_le_1s=122 rejoin_join_le_2s=123 rejoin_join_le_5s=124 rejoin_join_le_15s=125 rejoin_join_le_30s=126 rejoin_join_gt_30s=127 "
                     "told_other_login=128 told_away_other=129 "
                     "second_asked=130 second_played=131 second_told_earlier_saving=132 second_told_still_joining=133 second_told_other=134 "
                     "second_lost=135 second_ended=136 second_first_ended=137 second_first_played_on=138 second_first_back=139 "
                     "second_first_failed=140 second_both_played=141 second_neither_played=142 "
                     "rejoin_given_up=143 carried_same=144 carried_under_way=145 carried_differs=146 carried_unread=147";
  check(got == want, "formatStats: " + got);
  // A flat list of key=number, so a tool that sums the generators needs no change per key.
  std::string zeros = formatStats(FleetStats{});
  check(zeros.rfind("ok total=0 connecting=0 login=0 config=0 play=0 placed=0 closed=0 transfers=0 rejoins=0 deaths=0 "
                    "respawns=0 crossings=0 tick_ms_max=0 act_blocks_sent=0 ",
                    0) == 0,
        "formatStats: zeros");
  size_t fields = 0;
  for (size_t at = zeros.find(' '); at != std::string::npos; at = zeros.find(' ', at + 1)) {
    size_t eq = zeros.find('=', at);
    size_t end = zeros.find(' ', at + 1);
    check(eq != std::string::npos && (end == std::string::npos || eq < end), "formatStats: a field with no =");
    std::string value = zeros.substr(eq + 1, end == std::string::npos ? std::string::npos : end - eq - 1);
    check(value == "0", "formatStats: a value that is not a number: " + value);
    fields++;
  }
  check(fields == 13 + 15 + 4 + 3 + 10 + 9 + 10 + 2 + 20 + 13 + 5, "formatStats: " + std::to_string(fields) + " fields");
  for (int role = 0; role < kRoles; role++) {
    check(std::string(roleName(static_cast<Role>(role))) == kRoleNames[role], "role names");
  }
}

static double angleBetween(double a, double b) {
  double d = std::fabs(std::fmod(a - b, 2.0 * kPi));
  if (d > kPi) d = 2.0 * kPi - d;
  return d;
}

static void packColumn(uint64_t* data, int localX, int localZ, int raw) {
  int index = localX + localZ * 16;
  int per = 64 / kHeightmapBits;
  int cell = index / per;
  int bit = (index - cell * per) * kHeightmapBits;
  data[cell] |= static_cast<uint64_t>(raw) << bit;
}

// A level-chunk body as far as the heightmaps: every column's feet Y from `feetAt(lx, lz)`.
static Buf heightChunk(int cx, int cz, const std::function<int(int, int)>& feetAt) {
  uint64_t data[kHeightmapLongs] = {};
  for (int lz = 0; lz < 16; lz++) {
    for (int lx = 0; lx < 16; lx++) packColumn(data, lx, lz, feetAt(lx, lz) - kOverworldMinY);
  }
  Buf body;
  body.wI32(cx);
  body.wI32(cz);
  body.wVar(1);
  body.wVar(static_cast<uint32_t>(kMotionBlockingId));
  body.wVar(static_cast<uint32_t>(kHeightmapLongs));
  for (int i = 0; i < kHeightmapLongs; i++) body.wI64(static_cast<int64_t>(data[i]));
  return body;
}

static Buf flatChunk(int cx, int cz, int feetY) {
  uint64_t data[kHeightmapLongs] = {};
  int raw = feetY - kOverworldMinY;
  for (int lz = 0; lz < 16; lz++) {
    for (int lx = 0; lx < 16; lx++) packColumn(data, lx, lz, raw);
  }
  Buf body;
  body.wI32(cx);
  body.wI32(cz);
  body.wVar(1);
  body.wVar(static_cast<uint32_t>(kMotionBlockingId));
  body.wVar(static_cast<uint32_t>(kHeightmapLongs));
  for (int i = 0; i < kHeightmapLongs; i++) body.wI64(static_cast<int64_t>(data[i]));
  return body;
}

static void testGroundColumns() {
  uint64_t data[kHeightmapLongs] = {};
  packColumn(data, 6, 9, 128);
  int feet = 0;
  check(motionColumnFeet(data, kHeightmapLongs, 6, 9, feet) && feet == 64, "heightmap: column feet " + std::to_string(feet));
  check(!motionColumnFeet(data, kHeightmapLongs, 0, 0, feet), "heightmap: an empty column is not ground");
  Buf chunk = flatChunk(124, -4, 70);
  ChunkGround got;
  check(readChunkGround(chunk.b.data(), chunk.b.size(), got) && got.ok && got.x == 124 && got.z == -4,
        "heightmap: chunk was not read");
  check(got.feet[6 + 9 * 16] == 70, "heightmap: packed feet " + std::to_string(got.feet[6 + 9 * 16]));
  check(chunkKey(124, -4) == (static_cast<uint64_t>(static_cast<uint32_t>(124)) |
                              (static_cast<uint64_t>(static_cast<uint32_t>(-4)) << 32)),
        "heightmap: chunk key packs x low and z high");

  double y = 90;
  double vy = 0;
  approachGround(y, vy, 84);
  check(y < 90 && y > 84, "ground: a drop starts falling, y=" + std::to_string(y));
  for (int i = 0; i < 80 && std::fabs(y - 84) > 1e-6; i++) approachGround(y, vy, 84);
  check(y == 84 && vy == 0, "ground: the fall stops on the surface, y=" + std::to_string(y));
  y = 40;
  vy = 0;
  approachGround(y, vy, 64);
  check(std::fabs(y - 40.4) < 1e-9, "ground: a climb is 0.4, y=" + std::to_string(y));
}

// A wander bot given a chunk stands on that motion-blocking surface, and does not
// keep the flying bit that would stop the server from agreeing.
static void testWanderLands() {
  int port = 0;
  int lst = listenEphemeral(port);
  Fleet fleet(1);
  fleet.start();
  BotSpec spec;
  spec.name = "Ground1";
  spec.host = "127.0.0.1";
  spec.port = port;
  spec.path = "wander";
  spec.bps = 2;
  spec.clearance = 8;
  spec.maxSeconds = 30;
  spec.logPath = "/dev/null";
  fleet.add(spec);

  Peer p;
  p.fd = acceptWithin(lst, kPatienceMs);
  if (p.fd < 0) fail("ground: no connection");
  JoinOptions o;
  o.x = 8.5;
  o.y = 100.0;
  o.z = 8.5;
  joinWorld(p, o);
  sendPacket(p, pid(CbPlay::LEVEL_CHUNK_WITH_LIGHT), flatChunk(0, 0, 64));

  bool flying = false;
  bool landed = false;
  double lowest = 1000;
  collect(p, kPatienceMs, [&](int id, Buf& body) {
    if (id == pid(SbPlay::PLAYER_ABILITIES) && !body.b.empty() && (body.b[0] & 0x02)) flying = true;
    Move m;
    if (isMove(id) && readMove(body, m)) {
      if (m.y < lowest) lowest = m.y;
      if (std::fabs(m.y - 64.0) < 1e-6 && !m.airborne) landed = true;
    }
    return landed;
  });
  check(!flying, "ground: wander sent the flying bit");
  check(landed, "ground: did not stand on the heightmap, lowest y=" + std::to_string(lowest));

  fleet.stopAll();
  fleet.stop();
  ::close(p.fd);
  ::close(lst);
}

static void testJavaWander() {
  check(javaStringHash("Load1") == 73590763, "java hash Load1");
  check(javaStringHash("") == 0, "java hash empty");
  JavaRandom rng(javaStringHash("Load1"));
  JavaWander w;
  double x = 2000.5;
  double z = 2000.5;
  const double step = 0.1;
  const double wantX[5] = {2000.4803908604342, 2000.4607817208685, 2000.4411725813027, 2000.421563441737,
                           2000.4019543021711};
  const double wantZ[5] = {2000.4019414376737, 2000.3038828753474, 2000.2058243130211, 2000.1077657506949,
                           2000.0097071883686};
  for (int t = 0; t < 5; t++) {
    double dx = 0;
    double dz = 0;
    bool opened = w.tick(rng, step, dx, dz);
    x += dx;
    z += dz;
    if (t == 0) {
      check(opened, "java wander: the first tick opens a heading");
      check(std::fabs(w.yaw - 168.69151f) < 0.001f, "java wander: first yaw " + std::to_string(w.yaw));
    } else {
      check(!opened, "java wander: the leg holds");
    }
    check(std::fabs(x - wantX[t]) < 1e-6 && std::fabs(z - wantZ[t]) < 1e-6,
          "java wander: step " + std::to_string(t) + " at " + std::to_string(x) + " " + std::to_string(z));
  }
  check(w.legTicks == 288, "java wander: leg ticks left " + std::to_string(w.legTicks));
  JavaRandom turns(7);
  float yaw = 0.f;
  bool past90 = false;
  for (int i = 0; i < 40; i++) {
    float next = nextJavaWanderYaw(yaw, turns);
    float turn = std::fabs(next - yaw);
    if (turn > 180.f) turn = 360.f - turn;
    check(turn + 1e-3f >= 30.f, "java wander: turn " + std::to_string(turn));
    if (turn > 90.f) past90 = true;
    yaw = next;
  }
  check(past90, "java wander: a turn can be more than 90 degrees");
}

static void testGround() {
  uint64_t data[kHeightmapLongs] = {};
  auto put = [&](int lx, int lz, int raw) {
    int index = lx + lz * 16;
    int per = 64 / kHeightmapBits;
    int cell = index / per;
    int bit = (index - cell * per) * kHeightmapBits;
    data[cell] |= static_cast<uint64_t>(raw) << bit;
  };
  put(3, 5, 156);
  int feet = 0;
  check(motionColumnFeet(data, kHeightmapLongs, 3, 5, feet) && feet == 92,
        "ground: column feet " + std::to_string(feet));
  check(!motionColumnFeet(data, kHeightmapLongs, 0, 0, feet), "ground: an empty column is not ground");
  check(!motionColumnFeet(data, 3, 3, 5, feet), "ground: a short heightmap is ignored");

  double y = 100;
  double vy = 0;
  bool sank = false;
  for (int i = 0; i < 400; i++) {
    double prev = y;
    approachGround(y, vy, 64);
    if (y < prev - 1e-9) sank = true;
    check(y + 1e-6 >= 64.0, "ground: fell through the floor to " + std::to_string(y));
  }
  check(sank, "ground: did not fall");
  check(std::fabs(y - 64.0) < 1e-6 && vy == 0.0, "ground: landed at " + std::to_string(y));
  approachGround(y, vy, 64);
  check(std::fabs(y - 64.0) < 1e-6, "ground: did not stay down");

  y = 64;
  vy = 1;
  approachGround(y, vy, 66);
  check(std::fabs(y - 64.4) < 1e-9 && vy == 0.0, "ground: step up " + std::to_string(y));

  Buf body;
  body.wI32(4);
  body.wI32(-2);
  body.wVar(2);
  body.wVar(1);
  body.wVar(1);
  body.wI64(0);
  body.wVar(static_cast<uint32_t>(kMotionBlockingId));
  body.wVar(static_cast<uint32_t>(kHeightmapLongs));
  for (int i = 0; i < kHeightmapLongs; i++) body.wI64(static_cast<int64_t>(data[i]));
  ChunkGround chunk;
  check(readChunkGround(body.b.data(), body.b.size(), chunk), "ground: chunk parsed");
  check(chunk.ok && chunk.x == 4 && chunk.z == -2, "ground: chunk coords");
  check(chunk.feet[static_cast<size_t>(3 + 5 * 16)] == 92, "ground: stored feet");
  check(chunk.feet[0] == kNoColumn, "ground: empty stored as none");
}

static void testWander() {
  WanderBox box;
  box.enabled = true;
  box.minX = 0;
  box.minZ = 0;
  box.maxX = 400;
  box.maxZ = 400;
  // 10 blocks per second: 10,000 blocks of flight in 20,000 ticks, twenty-five widths of the
  // box. Every one of 5,000 names sees all four quadrants at that speed. At the default 2 a
  // bot flies only 2,000 blocks in that time and about four in ten names get round the box,
  // so this test would not hold there (CK-MC-LOAD.md, "Wander").
  const double step = 10.0 / 20.0;
  const double eps = 1e-9;
  for (int bot = 1; bot <= 64; bot++) {
    std::string name = "Load" + std::to_string(bot);
    Rng rng(seedFromName(name));
    Wander w;
    w.reset(rng);
    // Start in the middle of one quadrant.
    double x = 100;
    double z = 100;
    std::set<int> quadrants;
    double worst = 0;
    for (int tick = 0; tick < 20000; tick++) {
      double dx = 0;
      double dz = 0;
      w.step(rng, box, x, z, step, dx, dz);
      check(std::hypot(dx, dz) <= step + eps, name + ": a step is no longer than the speed allows");
      x += dx;
      z += dz;
      double out = std::max({box.minX - x, x - box.maxX, box.minZ - z, z - box.maxZ, 0.0});
      worst = std::max(worst, out);
      quadrants.insert((x >= 200 ? 1 : 0) + (z >= 200 ? 2 : 0));
    }
    check(worst <= step + eps, name + ": left the box by " + std::to_string(worst));
    check(worst <= eps, name + ": a bot that starts inside never leaves, left by " + std::to_string(worst));
    check(quadrants.size() >= 4, name + ": visited " + std::to_string(quadrants.size()) + " quadrants of 4");
  }

  // The same name gives the same run.
  {
    Rng a(seedFromName("Load7"));
    Rng b(seedFromName("Load7"));
    Rng other(seedFromName("Load8"));
    Wander wa, wb, wo;
    wa.reset(a);
    wb.reset(b);
    wo.reset(other);
    double ax = 50, az = 50, bx = 50, bz = 50, ox = 50, oz = 50;
    for (int tick = 0; tick < 5000; tick++) {
      double dx = 0, dz = 0;
      wa.step(a, box, ax, az, step, dx, dz);
      ax += dx;
      az += dz;
      wb.step(b, box, bx, bz, step, dx, dz);
      bx += dx;
      bz += dz;
      wo.step(other, box, ox, oz, step, dx, dz);
      ox += dx;
      oz += dz;
    }
    check(ax == bx && az == bz, "wander: the same name repeats its path");
    check(ax != ox || az != oz, "wander: another name takes another path");
    // Known answers, so a run on Linux and a run on macOS start from the same numbers.
    check(seedFromName("") == 0xcbf29ce484222325ULL && seedFromName("a") == 0xaf63dc4c8601ec8cULL, "seed: FNV-1a 64");
    Rng zero(0);
    check(zero.next() == 0xe220a8397b1dcdafULL, "rng: splitmix64");
  }

  // A turn is at least 30 degrees and the next hold is 8 to 20 s.
  {
    Rng rng(seedFromName("turns"));
    Wander w;
    w.reset(rng);
    double least = 10;
    double most = 0;
    int holdMin = 1000000;
    int holdMax = 0;
    int left = 0;
    for (int i = 0; i < 20000; i++) {
      double before = w.heading;
      w.turn(rng);
      least = std::min(least, angleBetween(before, w.heading));
      most = std::max(most, angleBetween(before, w.heading));
      if (std::sin(w.heading - before) > 0) left++;
      holdMin = std::min(holdMin, w.hold);
      holdMax = std::max(holdMax, w.hold);
      check(w.heading >= 0 && w.heading < 2.0 * kPi, "wander: the heading stays in one turn of the circle");
    }
    check(least >= kPi / 6.0 - 1e-9, "wander: a turn of " + std::to_string(least * 180.0 / kPi) + " degrees");
    check(most <= kPi / 2.0 + 1e-9, "wander: a turn of " + std::to_string(most * 180.0 / kPi) + " degrees");
    check(left > 9000 && left < 11000, "wander: turns go to both sides");
    check(holdMin >= 160 && holdMax <= 400, "wander: hold ticks " + std::to_string(holdMin) + ".." + std::to_string(holdMax));
    check(holdMin <= 170 && holdMax >= 390, "wander: holds cover 8 to 20 s");
  }

  // The heading is kept for the hold, in open space.
  {
    Rng rng(seedFromName("holds"));
    Wander w;
    w.reset(rng);
    WanderBox open;
    double x = 0, z = 0;
    int run = 0;
    int shortest = 1000000;
    int longest = 0;
    double last = w.heading;
    for (int tick = 0; tick < 200000; tick++) {
      double dx = 0, dz = 0;
      w.step(rng, open, x, z, step, dx, dz);
      x += dx;
      z += dz;
      if (w.heading != last) {
        if (tick > 400) {
          shortest = std::min(shortest, run);
          longest = std::max(longest, run);
        }
        check(angleBetween(w.heading, last) >= kPi / 6.0 - 1e-9, "wander: a new heading is 30 degrees away");
        last = w.heading;
        run = 0;
      }
      run++;
    }
    check(shortest >= 160 && longest <= 400, "wander: kept a heading for " + std::to_string(shortest) + ".." +
                                                 std::to_string(longest) + " ticks");
  }

  // Outside the box: straight back in, then it stays in.
  {
    Rng rng(seedFromName("outside"));
    Wander w;
    w.reset(rng);
    double x = 520;
    double z = -90;
    double lastDist = 1e18;
    bool entered = false;
    for (int tick = 0; tick < 5000; tick++) {
      double dx = 0, dz = 0;
      w.step(rng, box, x, z, step, dx, dz);
      x += dx;
      z += dz;
      if (!entered) {
        // Distance to the box shrinks on every step until the bot is in.
        double ddx = std::max({box.minX - x, x - box.maxX, 0.0});
        double ddz = std::max({box.minZ - z, z - box.maxZ, 0.0});
        double dist = std::hypot(ddx, ddz);
        check(dist < lastDist, "wander: outside the box every step goes toward it");
        lastDist = dist;
        if (inBox(box, x, z)) entered = true;
      } else {
        check(inBox(box, x, z), "wander: back inside, the bot stays inside");
      }
    }
    check(entered, "wander: the bot got back into its box");
  }

  // A box narrower than a step.
  {
    WanderBox tiny;
    tiny.enabled = true;
    tiny.minX = 10;
    tiny.maxX = 10.05;
    tiny.minZ = 10;
    tiny.maxZ = 10.05;
    Rng rng(seedFromName("tiny"));
    Wander w;
    w.reset(rng);
    double x = 10.02, z = 10.02;
    for (int tick = 0; tick < 2000; tick++) {
      double dx = 0, dz = 0;
      w.step(rng, tiny, x, z, step, dx, dz);
      x += dx;
      z += dz;
      check(x >= 10 - eps && x <= 10.05 + eps && z >= 10 - eps && z <= 10.05 + eps, "wander: a tiny box holds the bot");
    }
  }
}

static void testAltitudeRamp() {
  double y = 64.0;
  int ticks = 0;
  while (y != 200.0) {
    double next = rampAltitude(y, 200.0);
    check(next > y && next - y <= kMaxClimbPerTick + 1e-12, "ramp: climbs at most 0.4 a tick");
    y = next;
    check(++ticks < 1000, "ramp: reaches the target");
  }
  check(ticks == 340, "ramp: 136 blocks take 340 ticks, took " + std::to_string(ticks));
  while (y != 72.0) {
    double next = rampAltitude(y, 72.0);
    check(next < y && y - next <= kMaxClimbPerTick + 1e-12, "ramp: descends at most 0.4 a tick");
    y = next;
  }
  check(rampAltitude(72.0, 72.0) == 72.0, "ramp: holds at the target");
  check(rampAltitude(72.0, 72.3) == 72.3, "ramp: a short last step lands on the target");
  check(kMaxClimbPerTick == 0.4, "ramp: the limit is 0.4");
}

static void testRejoinBackoff() {
  const double base[10] = {2, 4, 8, 16, 30, 30, 30, 30, 30, 30};
  for (int attempt = 1; attempt <= 10; attempt++) {
    double b = base[attempt - 1];
    check(rejoinBaseSeconds(attempt) == b, "backoff: attempt " + std::to_string(attempt));
    int lo = rejoinDelayTicks(attempt, 0.0);
    int mid = rejoinDelayTicks(attempt, 0.5);
    int hi = rejoinDelayTicks(attempt, 0.999999);
    check(lo == static_cast<int>(std::lround(b * 20 * 0.75)), "backoff: -25%");
    check(mid == static_cast<int>(std::lround(b * 20)), "backoff: no jitter in the middle");
    check(hi <= static_cast<int>(std::lround(b * 20 * 1.25)) && hi > mid, "backoff: +25%");
    Rng rng(seedFromName("backoff" + std::to_string(attempt)));
    for (int i = 0; i < 1000; i++) {
      int t = rejoinDelayTicks(attempt, rng.unit());
      check(t >= lo && t <= static_cast<int>(std::lround(b * 20 * 1.25)), "backoff: jitter stays within 25%");
    }
  }
  check(kRejoinMaxAttempts == 10, "backoff: ten attempts");
  check(kRejoinResetTicks == 120 * 20, "backoff: 120 s of play clears the count");
}

static void testGrid() {
  Grid g;
  g.enabled = true;
  g.originX = -1000;
  g.originZ = -1000;
  g.cell = 100;
  g.cols = 20;
  g.rows = 20;
  check(gridCell(g, -1000, -1000) == 0, "grid: the origin is cell 0");
  check(gridCell(g, -900.01, -1000) == 0 && gridCell(g, -900, -1000) == 1, "grid: a cell ends where the next begins");
  check(gridCell(g, -1, -1) == 9 * 20 + 9, "grid: just below zero");
  check(gridCell(g, 0, 0) == 10 * 20 + 10, "grid: zero");
  check(gridCell(g, -0.5, 0.5) == 10 * 20 + 9, "grid: x below zero, z above");
  check(gridCell(g, 999.99, 999.99) == 399, "grid: the last cell");
  check(gridCell(g, 1000, 0) == -1 && gridCell(g, 0, 1000) == -1, "grid: past the far edge");
  check(gridCell(g, -1000.01, 0) == -1 && gridCell(g, 0, -1000.01) == -1, "grid: before the origin");

  // Floor, not truncation: -0.5 / 16 truncates to column 0, and that would be wrong.
  Grid zero;
  zero.enabled = true;
  zero.cell = 16;
  zero.cols = 4;
  zero.rows = 4;
  check(gridCell(zero, -0.5, 8) == -1, "grid: floor division on a negative coordinate");
  check(gridCell(zero, 8, -0.5) == -1, "grid: floor division on a negative z");
  check(gridCell(zero, 15.99, 0) == 0 && gridCell(zero, 16, 0) == 1 && gridCell(zero, 0, 16) == 4, "grid: columns and rows");
  Grid shifted = zero;
  shifted.originX = -64;
  shifted.originZ = -64;
  shifted.cols = 8;
  shifted.rows = 8;
  check(gridCell(shifted, -0.5, -0.5) == 3 * 8 + 3, "grid: negative coordinates inside a grid that starts below zero");
  check(gridCell(shifted, -63.9, -48) == 1 * 8 + 0, "grid: negative row");
  check(gridCell(Grid{}, 0, 0) == -1, "grid: off");

  CellTracker t;
  int from = -1;
  check(!t.update(5, from), "cells: the first cell is not a crossing");
  check(!t.update(5, from), "cells: the same cell is not a crossing");
  check(t.update(6, from) && from == 5, "cells: 5 -> 6");
  check(!t.update(-1, from), "cells: outside the grid is not a crossing");
  check(!t.update(6, from), "cells: back in the same cell after being outside");
  check(!t.update(-1, from) && t.update(7, from) && from == 6, "cells: out, then in by another cell");
  t.reset();
  check(!t.update(9, from), "cells: a new connection starts over");
}

static void testRespawnPacket() {
  check(pid(SbPlay::CLIENT_COMMAND) == 12, "client command id");
  std::vector<uint8_t> body = clientCommandBody(kPerformRespawn);
  check(body == std::vector<uint8_t>{0x00}, "perform respawn is one VarInt, 0");
  Buf b;
  b.b = body;
  // Before compression is set: length, id, action.
  check(encodeFrame(-1, pid(SbPlay::CLIENT_COMMAND), b) == (std::vector<uint8_t>{0x02, 0x0C, 0x00}), "respawn frame");
  // In play, under the compression threshold: length, 0 for "not compressed", id, action.
  check(encodeFrame(256, pid(SbPlay::CLIENT_COMMAND), b) == (std::vector<uint8_t>{0x03, 0x00, 0x0C, 0x00}),
        "respawn frame with compression on");
  check(clientCommandBody(1) == std::vector<uint8_t>{0x01}, "another action");
}

static void testStatusCadence() {
  int due = 0;
  for (int tick = 1; tick <= 6000; tick++) due += statusDue(tick, 137) ? 1 : 0;
  check(due == 10, "status: once every 600 ticks");
  check(statusDue(600 - 137, 137) && !statusDue(600, 137), "status: the offset moves the tick");
  std::set<int> offsets;
  for (int bot = 1; bot <= 400; bot++) {
    offsets.insert(static_cast<int>(seedFromName("Load" + std::to_string(bot)) % static_cast<uint64_t>(kStatusTicks)));
  }
  check(offsets.size() > 200, "status: 400 bots spread over " + std::to_string(offsets.size()) + " ticks");
}

// ---------------------------------------------------------------------------------------
// Against a scripted server on loopback.

// Death, respawn, a respawn packet that is not a death, the altitude ramp and the crossing counter.
static void testSurvival() {
  Counters& c = counters();
  uint64_t deaths0 = c.deaths.load();
  uint64_t respawns0 = c.respawns.load();
  uint64_t crossings0 = c.crossings.load();

  int port = 0;
  int lst = listenEphemeral(port);
  Fleet fleet(1);
  fleet.start();
  fleet.setGrid(parseGrid({"-2000", "-2000", "100", "80", "40"}));
  fleet.setAltitude(true, 70.0);
  BotSpec spec;
  spec.name = "Surv1";
  spec.host = "127.0.0.1";
  spec.port = port;
  spec.path = "wander";
  // Its own small box, inside grid cell 19 * 80 + 39 = 1559.
  spec.waypoints = "1985,-60,1995,-50";
  spec.bps = 2;
  spec.clearance = 8;
  spec.maxSeconds = 120;
  spec.logPath = "/dev/null";
  fleet.add(spec);

  Peer p;
  p.fd = acceptWithin(lst, kPatienceMs);
  if (p.fd < 0) fail("survival: no connection");
  JoinOptions o;
  o.entityId = 4242;
  joinWorld(p, o);
  check(p.nextState == 2, "survival: a first login has handshake state 2");

  // Altitude 70 from a server Y of 64: 0.4 a tick, never the whole way at once.
  std::vector<Move> moves;
  int atTarget = 0;
  collect(p, kPatienceMs, [&](int id, Buf& body) {
    Move m;
    if (isMove(id) && readMove(body, m)) {
      moves.push_back(m);
      if (m.y == 70.0) atTarget++;
    }
    return atTarget >= 5;
  });
  check(atTarget >= 5, "survival: the bot reached altitude 70");
  check(moves.front().y <= 64.4 + 1e-9 && moves.front().y > 64.0, "survival: first move Y " + std::to_string(moves.front().y));
  for (size_t i = 1; i < moves.size(); i++) {
    check(std::fabs(moves[i].y - moves[i - 1].y) <= 0.4 + 1e-9, "survival: climbed more than 0.4 in one tick");
    check(moves[i].airborne, "survival: on the ground");
    double dist = std::hypot(moves[i].x - moves[i - 1].x, moves[i].z - moves[i - 1].z);
    check(std::fabs(dist - 0.1) < 1e-6, "survival: wander step " + std::to_string(dist));
  }
  for (const Move& m : moves) {
    check(m.x >= 1985 && m.x <= 1995 && m.z >= -60 && m.z <= -50, "survival: left its own box");
  }
  // 64.4, 64.8, ... 70.0 is fifteen moves, and four more at 70 make the five that end the wait.
  check(moves.size() >= 19, "survival: the 6-block climb took " + std::to_string(moves.size() - 4) + " moves, not 15");

  // A kill of somebody else is not this bot's death.
  Buf other;
  other.wVar(99);
  other.wU8(0);
  sendPacket(p, pid(CbPlay::PLAYER_COMBAT_KILL), other);
  bool asked = false;
  collect(p, 400, [&](int id, Buf&) {
    if (id == pid(SbPlay::CLIENT_COMMAND)) asked = true;
    return asked;
  });
  check(!asked, "survival: answered a kill of another player");

  // Health 0: the bot asks to respawn and stops flying.
  Buf health;
  health.wF32(0.f);
  health.wVar(20);
  health.wF32(5.f);
  sendPacket(p, pid(CbPlay::SET_HEALTH), health);
  Buf kill;
  kill.wVar(4242);
  kill.wU8(0);
  sendPacket(p, pid(CbPlay::PLAYER_COMBAT_KILL), kill);
  std::vector<uint8_t> commandBody;
  collect(p, kPatienceMs, [&](int id, Buf& body) {
    if (id == pid(SbPlay::CLIENT_COMMAND)) {
      asked = true;
      commandBody = body.b;
    }
    return asked;
  });
  check(asked, "survival: no respawn request after health 0");
  check(commandBody == std::vector<uint8_t>{0x00}, "survival: the respawn request is action 0");
  int movesWhileDead = 0;
  int asksWhileDead = 0;
  collect(p, 600, [&](int id, Buf&) {
    if (isMove(id)) movesWhileDead++;
    if (id == pid(SbPlay::CLIENT_COMMAND)) asksWhileDead++;
    return false;
  });
  check(movesWhileDead == 0, "survival: moved while dead");
  check(asksWhileDead == 0, "survival: the health packet and the kill packet are one death");

  // The server respawns the player in the next cell east.
  sendPacket(p, pid(CbPlay::RESPAWN), Buf{});
  sendPacket(p, pid(CbPlay::PLAYER_POSITION), positionBody(9, 2050.5, 64.0, -55.0));
  bool accepted = false;
  bool loaded = false;
  bool flying = false;
  moves.clear();
  collect(p, kPatienceMs, [&](int id, Buf& body) {
    if (id == pid(SbPlay::ACCEPT_TELEPORTATION) && body.rVar() == 9) accepted = true;
    if (id == pid(SbPlay::PLAYER_LOADED)) loaded = true;
    if (id == pid(SbPlay::PLAYER_ABILITIES) && !body.b.empty() && (body.b[0] & 0x02)) flying = true;
    Move m;
    if (isMove(id) && readMove(body, m)) moves.push_back(m);
    return moves.size() >= 10;
  });
  check(accepted, "survival: the respawn position was not accepted");
  check(loaded, "survival: no player-loaded after the respawn");
  check(flying, "survival: the flying abilities were not sent again");
  check(moves.size() >= 10, "survival: the bot did not fly on after the respawn");
  check(moves.front().y <= 64.4 + 1e-9, "survival: after the respawn the climb starts from the server Y");
  for (size_t i = 1; i < moves.size(); i++) {
    check(std::fabs(moves[i].y - moves[i - 1].y) <= 0.4 + 1e-9, "survival: climbed more than 0.4 after the respawn");
    double dist = std::hypot(moves[i].x - moves[i - 1].x, moves[i].z - moves[i - 1].z);
    check(std::fabs(dist - 0.1) < 1e-6, "survival: wander step after respawn " + std::to_string(dist));
    // 55 blocks east of its box: every step goes back west.
    check(moves[i].x < moves[i - 1].x, "survival: outside its box the bot flies straight back");
  }

  // A respawn packet with no death. The keep-alive answer marks the point the bot has read it.
  auto respawnSent = now();
  auto respawnNoDeath = [&](int64_t marker) {
    respawnSent = now();
    sendPacket(p, pid(CbPlay::RESPAWN), Buf{});
    Buf keep;
    keep.wI64(marker);
    sendPacket(p, pid(CbPlay::KEEP_ALIVE), keep);
    bool marked = false;
    collect(p, kPatienceMs, [&](int id, Buf& body) {
      if (id == pid(SbPlay::KEEP_ALIVE) && body.rI64() == marker) marked = true;
      return marked;
    });
    check(marked, "survival: no keep-alive answer");
  };
  respawnNoDeath(777);
  int movesWaiting = 0;
  bool askedAgain = false;
  collect(p, 500, [&](int id, Buf&) {
    if (isMove(id)) movesWaiting++;
    if (id == pid(SbPlay::CLIENT_COMMAND)) askedAgain = true;
    return false;
  });
  check(movesWaiting == 0, "survival: moved after a respawn packet, before the position");
  check(!askedAgain, "survival: asked to respawn without a death");
  sendPacket(p, pid(CbPlay::PLAYER_POSITION), positionBody(10, 2050.5, 64.0, -55.0));
  accepted = false;
  loaded = false;
  int movesAfter = 0;
  collect(p, kPatienceMs, [&](int id, Buf& body) {
    if (id == pid(SbPlay::ACCEPT_TELEPORTATION) && body.rVar() == 10) accepted = true;
    if (id == pid(SbPlay::PLAYER_LOADED)) loaded = true;
    if (isMove(id)) movesAfter++;
    return movesAfter >= 5;
  });
  check(accepted && loaded && movesAfter >= 5, "survival: did not carry on after a respawn packet and a position");

  // A respawn packet and no position at all: the bot flies on from where it was after 3 s.
  respawnNoDeath(778);
  double firstMove = -1;
  collect(p, kPatienceMs, [&](int id, Buf&) {
    if (isMove(id)) firstMove = secondsSince(respawnSent);
    return firstMove >= 0;
  });
  // 60 ticks after the bot read the packet, so never under 3 s after the server sent it.
  check(firstMove >= 2.95, "survival: flew on only " + std::to_string(firstMove) + " s after a respawn packet");
  check(firstMove <= 12.0, "survival: flew on " + std::to_string(firstMove) + " s after a respawn packet");

  check(c.deaths.load() - deaths0 == 1, "survival: deaths counted " + std::to_string(c.deaths.load() - deaths0));
  check(c.respawns.load() - respawns0 == 1, "survival: respawns counted " + std::to_string(c.respawns.load() - respawns0));
  check(c.crossings.load() - crossings0 == 1, "survival: crossings counted " + std::to_string(c.crossings.load() - crossings0));
  FleetStats stats = fleet.stats();
  check(stats.total == 1 && stats.play == 1 && stats.placed == 1, "survival: stats " + formatStats(stats));
  check(fleet.list("placed") == "ok Surv1" && fleet.list("play") == "ok Surv1" && fleet.list("closed") == "ok",
        "survival: list");
  check(journalCount("Surv1 died") == 1, "survival: one died line");
  check(journalCount("Surv1 respawned") == 1, "survival: one respawned line");
  check(journalCount("Surv1 crossed c1559->c1560") == 1, "survival: the crossed line");
  check(journalCount("Surv1 respawn packet, waiting for a position") == 2, "survival: the respawn packet lines");
  check(journalCount("Surv1 no position after respawn, flying on") == 1, "survival: the fly-on line");
  check(journalCount("Surv1 box 1985.0000 -60.0000 1995.0000 -50.0000") == 1, "survival: the box line");

  fleet.stopAll();
  waitFor([&] { return fleet.stats().closed == 1; }, kPatienceMs, "survival: stop-all");
  check(fleet.list("closed") == "ok Surv1:stopped", "survival: list closed is " + fleet.list("closed"));
  fleet.stop();
  ::close(p.fd);
  ::close(lst);
}

// A wander bot on real ground, against a scripted server: a pit it has to climb out of, a
// box it stays in, a server that puts it into flight, 13 s with nothing in its way, and a
// server that refuses a rise.
static void testGroundWalk() {
  int port = 0;
  int lst = listenEphemeral(port);
  Fleet fleet(1);
  fleet.start();
  BotSpec spec;
  spec.name = "Pit1";
  spec.host = "127.0.0.1";
  spec.port = port;
  spec.path = "wander";
  spec.waypoints = "2,2,14,14";
  spec.bps = 2;
  spec.clearance = 8;
  spec.maxSeconds = 120;
  spec.logPath = "/dev/null";
  fleet.add(spec);

  Peer p;
  p.fd = acceptWithin(lst, kPatienceMs);
  if (p.fd < 0) fail("ground: no connection");
  JoinOptions o;
  o.x = 8.5;
  o.y = 64.0;
  o.z = 8.5;
  joinWorld(p, o);
  // Three columns by three at feet 64 around the bot, everything else three blocks higher.
  auto feetAt = [](int lx, int lz) { return (lx >= 7 && lx <= 9 && lz >= 7 && lz <= 9) ? 64 : 67; };
  sendPacket(p, pid(CbPlay::LEVEL_CHUNK_WITH_LIGHT), heightChunk(0, 0, feetAt));
  // The highest column under a player standing at (x, z), as the server would find it.
  auto support = [&](double x, double z) {
    int top = 0;
    for (double dx : {-0.3 + 1e-5, 0.3 - 1e-5}) {
      for (double dz : {-0.3 + 1e-5, 0.3 - 1e-5}) {
        top = std::max(top, feetAt(static_cast<int>(std::floor(x + dx)), static_cast<int>(std::floor(z + dz))));
      }
    }
    return top;
  };

  std::vector<Move> moves;
  bool out = false;
  collect(p, kPatienceMs, [&](int id, Buf& body) {
    Move m;
    if (isMove(id) && readMove(body, m)) {
      moves.push_back(m);
      if (std::fabs(m.y - 67.0) < 1e-6 && !m.airborne && support(m.x, m.z) == 67) out = true;
    }
    return out && moves.size() >= 260;
  });
  check(out, "ground: the bot did not climb out of the pit");
  check(moves.size() >= 260, "ground: the bot stopped walking");
  bool rose = false;
  for (size_t i = 0; i < moves.size(); i++) {
    const Move& m = moves[i];
    check(m.x >= 2 && m.x <= 14 && m.z >= 2 && m.z <= 14, "ground: left its box at " + std::to_string(m.x) + " " + std::to_string(m.z));
    // Never inside the side of a block: the feet are at or above every column the body is over.
    check(m.y + 1e-6 >= support(m.x, m.z),
          "ground: at y " + std::to_string(m.y) + " inside a column of " + std::to_string(support(m.x, m.z)));
    if (i == 0) continue;
    const Move& was = moves[i - 1];
    double dist = std::hypot(m.x - was.x, m.z - was.z);
    check(dist <= 0.1 + 1e-6, "ground: a step of " + std::to_string(dist));
    check(m.y - was.y <= 0.4 + 1e-9, "ground: rose " + std::to_string(m.y - was.y) + " in one tick");
    if (m.y > was.y) {
      rose = true;
      check(dist < 1e-9, "ground: moved sideways while rising");
      check(m.airborne, "ground: said it stood while rising");
    }
  }
  check(rose, "ground: never rose");
  // 13 s of walking with nothing in the way: no hop, no step back to where the server last put it.
  check(journalCount("Pit1 wander unstick") == 0, "ground: an unobstructed bot hopped");

  // The server puts the player into flight (a load-test name, on a join or over a line).
  // The bot says again that it is not flying.
  Buf fly;
  fly.wU8(0x02 | 0x04);
  fly.wF32(0.05f);
  fly.wF32(0.1f);
  sendPacket(p, pid(CbPlay::PLAYER_ABILITIES), fly);
  bool landed = false;
  bool flew = false;
  collect(p, kPatienceMs, [&](int id, Buf& body) {
    if (id == pid(SbPlay::PLAYER_ABILITIES) && !body.b.empty()) {
      if (body.b[0] & 0x02) flew = true;
      else landed = true;
    }
    return landed;
  });
  check(landed && !flew, "ground: the bot did not answer the server's flight with its own abilities");

  fleet.stopAll();
  waitFor([&] { return fleet.stats().closed == 1; }, kPatienceMs, "ground: stop-all");
  ::close(p.fd);

  // Under a roof: the heightmap says 80, the server has the bot at 64 and puts it back when
  // it rises. The bot then walks at the server's Y.
  spec.name = "Roof1";
  spec.waypoints = "-";
  fleet.add(spec);
  Peer q;
  q.fd = acceptWithin(lst, kPatienceMs);
  if (q.fd < 0) fail("ground: no second connection");
  joinWorld(q, o);
  for (int cx = -1; cx <= 1; cx++) {
    for (int cz = -1; cz <= 1; cz++) sendPacket(q, pid(CbPlay::LEVEL_CHUNK_WITH_LIGHT), flatChunk(cx, cz, 80));
  }
  bool refused = false;
  int level = 0;
  int lifted = 0;
  uint32_t teleport = 20;
  collect(q, kPatienceMs, [&](int id, Buf& body) {
    Move m;
    if (!isMove(id) || !readMove(body, m)) return false;
    if (m.y > 64.0 + 1e-9) {
      // Each rise is refused, as a block over the head refuses it.
      lifted++;
      refused = true;
      level = 0;
      sendPacket(q, pid(CbPlay::PLAYER_POSITION), positionBody(teleport++, m.x, 64.0, m.z));
    } else if (refused) {
      level++;
    }
    return level >= 60;
  });
  check(refused, "ground: the bot under a roof never tried to rise");
  check(level >= 60, "ground: after a refused rise the bot did not walk on at the server's Y");
  // One rise refused is tried again (a server may only have stood the bot down); the second is a roof.
  check(lifted >= 2, "ground: one refused rise was taken for a roof");
  check(lifted <= 8, "ground: the bot kept rising into the roof, " + std::to_string(lifted) + " moves");

  fleet.stopAll();
  waitFor([&] { return fleet.stats().closed == 2; }, kPatienceMs, "ground: second stop-all");
  ::close(q.fd);

  // Something the heightmap does not count (snow two layers deep, a lily pad): the server
  // refuses a level step. The bot goes over it a block higher, and does not say it stands.
  spec.name = "Snow1";
  fleet.add(spec);
  Peer r;
  r.fd = acceptWithin(lst, kPatienceMs);
  if (r.fd < 0) fail("ground: no third connection");
  joinWorld(r, o);
  for (int cx = -1; cx <= 1; cx++) {
    for (int cz = -1; cz <= 1; cz++) sendPacket(r, pid(CbPlay::LEVEL_CHUNK_WITH_LIGHT), flatChunk(cx, cz, 64));
  }
  int level0 = 0;
  bool putBack = false;
  bool over = false;
  bool stoodInAir = false;
  Move last;
  collect(r, kPatienceMs, [&](int id, Buf& body) {
    Move m;
    if (!isMove(id) || !readMove(body, m)) return false;
    if (!putBack) {
      if (std::fabs(m.y - 64.0) < 1e-6 && ++level0 == 10) {
        putBack = true;
        sendPacket(r, pid(CbPlay::PLAYER_POSITION), positionBody(40, last.x, 64.0, last.z));
      }
      last = m;
      return false;
    }
    if (m.y > 64.0 + 1e-9 && !m.airborne) stoodInAir = true;
    if (m.y >= 65.0 - 1e-9 && std::hypot(m.x - last.x, m.z - last.z) > 0.3) over = true;
    return over;
  });
  check(putBack && over, "ground: a bot put back from a level step did not go over a block higher");
  check(!stoodInAir, "ground: the bot said it stood while it was a block up");

  // The server stands the bot a block under the heightmap it sent (a leaf has gone since,
  // and the mod snaps a player who says it stands above the ground). The bot takes the
  // server's word for that column and does not rise back.
  Buf keep;
  keep.wI64(4411);
  sendPacket(r, pid(CbPlay::PLAYER_POSITION), positionBody(41, 8.5, 63.0, 8.5));
  sendPacket(r, pid(CbPlay::KEEP_ALIVE), keep);
  bool marked = false;
  std::vector<Move> lowered;
  collect(r, kPatienceMs, [&](int id, Buf& body) {
    if (id == pid(SbPlay::KEEP_ALIVE) && body.rI64() == 4411) marked = true;
    Move m;
    if (!marked || !isMove(id) || !readMove(body, m)) return false;
    lowered.push_back(m);
    return lowered.size() >= 2;
  });
  check(lowered.size() >= 2, "ground: no move after the server lowered the bot");
  check(std::fabs(lowered[0].y - 63.0) < 1e-6 && std::fabs(lowered[1].y - 63.0) < 1e-6,
        "ground: stood a block under its heightmap by the server, the bot went to y " + std::to_string(lowered[0].y) + " and " +
            std::to_string(lowered[1].y));
  // On the ground from the tick after it comes to rest, and a hair into it.
  check(lowered[0].airborne && !lowered[1].airborne, "ground: the bot says it stands in the move that lands");
  check(lowered[1].y < 63.0, "ground: the bot stands exactly on the surface");

  fleet.stopAll();
  fleet.stop();
  ::close(r.fd);
  ::close(lst);
}

// A transfer keeps the cookies and uses handshake state 3. A dropped socket rejoins the
// server `add` named, after the backoff, with state 2 and no cookies.
static void testTransferAndRejoin() {
  Counters& c = counters();
  uint64_t transfers0 = c.transfers.load();
  uint64_t rejoins0 = c.rejoins.load();

  int portA = 0;
  int portB = 0;
  int lstA = listenEphemeral(portA);
  int lstB = listenEphemeral(portB);
  Fleet fleet(1);
  fleet.start();
  BotSpec spec;
  spec.name = "Rej1";
  spec.host = "127.0.0.1";
  spec.port = portA;
  spec.path = "wander";
  spec.bps = 2;
  spec.clearance = 8;
  spec.maxSeconds = 120;
  spec.logPath = "/dev/null";
  fleet.add(spec);

  // First login on A. A stores a cookie and transfers the bot to B.
  Peer a;
  a.fd = acceptWithin(lstA, kPatienceMs);
  if (a.fd < 0) fail("rejoin: no first connection");
  JoinOptions first;
  first.storeKey = "ck:test";
  first.storeValue = "from-a";
  joinWorld(a, first);
  check(a.nextState == 2, "rejoin: first login state " + std::to_string(a.nextState));
  int moves = 0;
  collect(a, kPatienceMs, [&](int id, Buf&) {
    if (isMove(id)) moves++;
    return moves >= 3;
  });
  check(moves >= 3, "rejoin: the bot did not fly on A");
  Buf transfer;
  transfer.wUtf("127.0.0.1");
  transfer.wVar(static_cast<uint32_t>(portB));
  sendPacket(a, pid(CbPlay::TRANSFER), transfer);

  Peer b;
  b.fd = acceptWithin(lstB, kPatienceMs);
  if (b.fd < 0) fail("rejoin: the transfer was not followed");
  ::close(a.fd);
  JoinOptions second;
  second.askKey = "ck:test";
  joinWorld(b, second);
  check(b.nextState == 3, "rejoin: a transfer has handshake state 3, got " + std::to_string(b.nextState));
  check(b.port == portB, "rejoin: the transfer handshake names B's port");
  check(second.cookiePresent && second.cookieValue == "from-a", "rejoin: the transfer kept the cookie");
  moves = 0;
  collect(b, kPatienceMs, [&](int id, Buf&) {
    if (isMove(id)) moves++;
    return moves >= 3;
  });
  check(moves >= 3, "rejoin: the bot did not fly on B");

  // B drops the socket. The bot waits 2 s (1.5 to 2.5 with jitter) and logs in again on A.
  ::close(b.fd);
  auto dropped = now();
  Peer again;
  again.fd = acceptWithin(lstA, kPatienceMs);
  double waited = secondsSince(dropped);
  if (again.fd < 0) fail("rejoin: the bot did not come back to the server it was added with");
  // Never sooner than 2 s less 25%. Later is the machine, not the bot: 2.5 s is the most it waits.
  check(waited >= 1.4, "rejoin: came back after only " + std::to_string(waited) + " s");
  check(waited <= 10.0, "rejoin: came back after " + std::to_string(waited) + " s");
  pollfd onB{};
  onB.fd = lstB;
  onB.events = POLLIN;
  check(::poll(&onB, 1, 0) == 0, "rejoin: the bot went back to the transfer target");
  JoinOptions third;
  third.askKey = "ck:test";
  joinWorld(again, third);
  check(again.nextState == 2, "rejoin: a rejoin is a fresh login, state " + std::to_string(again.nextState));
  check(again.port == portA && again.host == "127.0.0.1", "rejoin: the handshake names the first server");
  check(!third.cookiePresent, "rejoin: a rejoin carries no cookies");
  moves = 0;
  collect(again, kPatienceMs, [&](int id, Buf&) {
    if (isMove(id)) moves++;
    return moves >= 3;
  });
  check(moves >= 3, "rejoin: the bot did not fly after the rejoin");

  check(c.transfers.load() - transfers0 == 1, "rejoin: transfers counted");
  check(c.rejoins.load() - rejoins0 == 1, "rejoin: rejoins counted");
  FleetStats stats = fleet.stats();
  check(stats.play == 1 && stats.placed == 1 && stats.closed == 0, "rejoin: stats " + formatStats(stats));
  check(journalCount("Rej1 transferred to 127.0.0.1:" + std::to_string(portB)) == 1, "rejoin: the transferred line");
  check(journalCount("Rej1 rejoin 1 after: connection closed") == 1, "rejoin: the rejoin line");
  check(journalCount("Rej1 connecting to 127.0.0.1:" + std::to_string(portA)) == 2, "rejoin: two connects to A");

  // A kick is a rejoin too, and the count goes up.
  sendPacket(again, pid(CbPlay::DISCONNECT), Buf{});
  waitFor([&] { return journalCount("Rej1 rejoin 2 after: play disconnect") == 1; }, kPatienceMs, "rejoin: the second rejoin line");
  check(fleet.list("connecting") == "ok Rej1", "rejoin: a bot waiting to rejoin is connecting");

  fleet.stop();
  ::close(again.fd);
  ::close(lstA);
  ::close(lstB);
}

// 400 bots on two workers: every one placed, and a tick pass far below the 50 ms tick.
static void testFourHundred() {
  const int kBots = 400;
  int port = 0;
  int lst = listenEphemeral(port);
  std::atomic<bool> serving{true};
  std::atomic<int> joined{0};
  std::vector<std::thread> peers;
  std::thread acceptor([&] {
    while (serving.load() && static_cast<int>(peers.size()) < kBots) {
      int fd = acceptWithin(lst, 100);
      if (fd < 0) continue;
      peers.emplace_back([fd, &serving, &joined] {
        Peer p;
        p.fd = fd;
        JoinOptions o;
        joinWorld(p, o);
        joined.fetch_add(1);
        setRecvTimeout(fd, 200);
        uint8_t sink[8192];
        while (serving.load()) {
          ssize_t n = ::recv(fd, sink, sizeof(sink), 0);
          if (n == 0) break;
          if (n < 0 && errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR) break;
        }
        ::close(fd);
      });
    }
  });

  Fleet fleet(2);
  fleet.start();
  fleet.setBounds(parseBounds({"1790.5", "-255", "2190.5", "145"}));
  for (int i = 0; i < kBots; i++) {
    BotSpec spec;
    spec.name = "Mass" + std::to_string(i + 1);
    spec.host = "127.0.0.1";
    spec.port = port;
    spec.path = "wander";
    spec.bps = 4;
    spec.clearance = 8;
    spec.maxSeconds = 120;
    spec.logPath = "/dev/null";
    fleet.add(std::move(spec));
    if (i % 20 == 19) std::this_thread::sleep_for(std::chrono::milliseconds(20));
  }
  waitFor([&] { return fleet.stats().placed == static_cast<uint64_t>(kBots); }, 120000, "400 bots placed");
  fleet.stats();  // start a fresh tick maximum
  std::this_thread::sleep_for(std::chrono::seconds(3));
  FleetStats stats = fleet.stats();
  check(stats.total == static_cast<uint64_t>(kBots) && stats.play == static_cast<uint64_t>(kBots) &&
            stats.placed == static_cast<uint64_t>(kBots) && stats.closed == 0,
        "400 bots: " + formatStats(stats));
  std::cout << "protocol_test: 400 bots on 2 workers, 3 s of play: tick_ms_max=" << stats.tickMsMax << "\n";
  // The tick is 50 ms. A pass normally takes a few; the limit leaves room for a busy machine.
  check(stats.tickMsMax < 50, "400 bots: a tick pass took " + std::to_string(stats.tickMsMax) + " ms");

  check(fleet.rally(1990.5, -55, 20, 10) == 10, "400 bots: rally picks the first ten in play");
  check(fleet.rally(1990.5, -55, 20, -1) == static_cast<size_t>(kBots), "400 bots: rally with no count picks all");
  fleet.unrally();
  std::string all = fleet.list("play");
  check(all.rfind("ok Mass1,Mass2,", 0) == 0, "400 bots: list is in add order");
  check(static_cast<int>(std::count(all.begin(), all.end(), ',')) == kBots - 1, "400 bots: list play names every bot");
  std::string capped = fleet.list("play", 100);
  check(capped.size() < 100 && capped.size() > 80 && capped.rfind(",...") == capped.size() - 4,
        "400 bots: a capped list ends with ..., got " + capped);
  std::string full = fleet.list("placed");
  check(full.size() + 1 <= Fleet::kListCap, "400 bots: the list fits the 64 KB cap");

  fleet.stopAll();
  waitFor([&] { return fleet.stats().closed == static_cast<uint64_t>(kBots); }, kPatienceMs, "400 bots stopped");
  fleet.stop();
  serving.store(false);
  acceptor.join();
  for (auto& t : peers) t.join();
  check(joined.load() == kBots, "400 bots: joined " + std::to_string(joined.load()));
  ::close(lst);
}

// Bots that cannot connect end as closed, with a reason, and their memory is given back.
// The words a CrowdyCraft server turns a joining player away with, to the letter (cks-minecraft-mod at its dev of
// 2026-12-06: session/LineMessage, hubs/WorldFull, "The shared world is busy."), and what a bot reads in them.
static void testToldAwayWords() {
  check(spanSeconds("40 seconds, when") == 40 && spanSeconds("10 seconds.") == 10, "span: seconds");
  check(spanSeconds("2 minutes, when") == 120 && spanSeconds("1 minute 30 seconds.") == 90, "span: minutes");
  check(spanSeconds("1 hour 20 minutes. Join") == 4800 && spanSeconds("2 hours") == 7200, "span: hours");
  check(spanSeconds("soon") == -1 && spanSeconds("") == -1 && spanSeconds("40") == -1 && spanSeconds("40 blocks") == -1, "span: what is none");
  const std::string line = "The shared world has a line, and you have a place in it.\nAbout 420 players are ahead of you.\n"
                           "Join again in about 40 seconds, when your turn should come.\n"
                           "The line keeps your place until one minute after your turn.\n"
                           "If you join before your turn, you see this message again with the new wait.";
  ToldAway told = readToldAway(line);
  check(told.what == Told::Line && told.waitSeconds == 40 && told.ahead == 420, "told: the line's message, a wait and how many are ahead");
  // In the login state the text is JSON: a line break is two characters there.
  std::string json = "{\"text\":\"The shared world has a line, and you have a place in it.\\nAbout 1,500 players are ahead of you.\\n"
                     "Join again in about 2 minutes 30 seconds, when your turn should come.\"}";
  told = readToldAway(json);
  check(told.what == Told::Line && told.waitSeconds == 150 && told.ahead == 1500, "told: the same as JSON, a count with a comma");
  told = readToldAway("The shared world has a line, and you have a place in it.\nOne player is ahead of you.\nJoin again in about 30 seconds.\n"
                      "The line keeps your place until one minute after your turn.");
  check(told.what == Told::Line && told.waitSeconds == 30 && told.ahead == 1, "told: one ahead, a wait CK did not estimate");
  told = readToldAway("The shared world has a line, and you have a place in it.\nJoin again in about 10 seconds, when your turn should come.");
  check(told.what == Told::Line && told.waitSeconds == 10 && told.ahead == 0, "told: nobody ahead");
  told = readToldAway("The shared world has a line, and you have a place in it.\nAbout 99,000 players are ahead of you.\n"
                      "The wait is about 1 hour 20 minutes. Join again within 50 minutes to keep your place.\n"
                      "When you join again, you see this message with the new wait.");
  check(told.what == Told::Line && told.waitSeconds == kLineAwayMaxSeconds && told.ahead == 99000 && kLineAwayMaxSeconds < 50 * 60,
        "told: a wait longer than CK keeps a place: back inside the 50 minutes");
  check(readToldAway("The shared world is full right now. There is room when other players leave. Join again later.").what == Told::Full, "told: the world is full");
  check(readToldAway("The shared world is full for this server's operator.").what == Told::Full, "told: the operator's player limit");
  told = readToldAway("The shared world is busy.");
  check(told.what == Told::Busy && told.waitSeconds == 0, "told: busy, no place named");
  for (const char* other : {"", "You are not white-listed on this server!", "Could not read your place in the shared world. Try again in a moment.",
                            "Server closed", "Join again in about 40 seconds"}) {
    check(readToldAway(other).what == Told::Other, std::string("told: not one of them: ") + other);
  }
  // In play: the relay's words to a player whose game sent more than it holds while it moved them on.
  check(readToldAway("Your game sent more than this server holds for a player it is moving to the next server. Join again to carry on.").what == Told::TooMuchWaiting,
        "told: more than a server holds for a player it is moving on");
  // At a join: another game of the player's on that server (cks-minecraft-mod PRs 141 and 144).
  check(readToldAway("Your game from before is still being saved on this server. Join again in a moment.").what == Told::EarlierSaving,
        "told: a game from before is still being saved");
  check(readToldAway("{\"text\":\"Another game of yours is still joining this server. Join again in a moment.\"}").what == Told::StillJoining,
        "told: another game is still joining");
  // Never sooner than told, and at most five seconds later.
  check(lineWaitTicks(40, 0.0) == 800 && lineWaitTicks(40, 0.999999) < 800 + kLineLateTicks + 1 && lineWaitTicks(40, 0.5) == 850, "told: the wait in ticks");
  check(lineWaitTicks(0, 0.0) == 20, "told: a wait of nothing is still a second");

  // A text component as the configuration and play states send it: a literal is one string tag.
  auto nbtString = [](const std::string& s) {
    std::vector<uint8_t> b;
    b.push_back(8);
    b.push_back(static_cast<uint8_t>(s.size() >> 8));
    b.push_back(static_cast<uint8_t>(s.size() & 0xff));
    b.insert(b.end(), s.begin(), s.end());
    return b;
  };
  std::vector<uint8_t> literal = nbtString(line);
  check(componentText(literal.data(), literal.size()) == line, "component: a literal's words");
  // A compound: {text: "The shared world", color: "red", extra: [{text: "is full right now."}, {text: "Join again later.", bold: 1b}]}.
  std::vector<uint8_t> compound = {10};
  auto named = [&](uint8_t type, const std::string& name) {
    compound.push_back(type);
    compound.push_back(static_cast<uint8_t>(name.size() >> 8));
    compound.push_back(static_cast<uint8_t>(name.size() & 0xff));
    compound.insert(compound.end(), name.begin(), name.end());
  };
  auto str = [&](const std::string& s) {
    compound.push_back(static_cast<uint8_t>(s.size() >> 8));
    compound.push_back(static_cast<uint8_t>(s.size() & 0xff));
    compound.insert(compound.end(), s.begin(), s.end());
  };
  named(8, "text");
  str("The shared world");
  named(8, "color");
  str("red");
  named(9, "extra");
  compound.push_back(10);
  for (uint8_t byte : {0, 0, 0, 2}) compound.push_back(byte);
  named(8, "text");
  str("is full right now.");
  compound.push_back(0);
  named(8, "text");
  str("Join again later.");
  named(1, "bold");
  compound.push_back(1);
  compound.push_back(0);
  compound.push_back(0);
  std::string words = componentText(compound.data(), compound.size());
  check(words == "The shared world is full right now. Join again later.", "component: a compound's text and what is appended, not its style: " + words);
  check(readToldAway(words).what == Told::Full, "component: and it is read as the words are");
  check(componentText(nullptr, 0).empty() && componentText(literal.data(), 2).empty() && componentText(compound.data(), compound.size() - 3).empty(),
        "component: a body cut short is no text");
  // A text the game translates has no words of its own: its key is kept, so a bot's line still says why.
  compound = {10};
  named(8, "translate");
  str("multiplayer.disconnect.not_whitelisted");
  compound.push_back(0);
  check(componentText(compound.data(), compound.size()) == "multiplayer.disconnect.not_whitelisted", "component: a translated text's key");
  std::vector<uint8_t> junk = {99, 1, 2, 3};
  check(componentText(junk.data(), junk.size()).empty(), "component: what is not a tag is no text");
}

// Handshake and login, then the configuration state up to where a CrowdyCraft server signs the player in, and
// there a disconnect with `words`, as that server turns a joining player away.
static void turnAway(Peer& p, const std::string& words) {
  setRecvTimeout(p.fd, kPatienceMs);
  std::vector<uint8_t> packet;
  if (!readFrame(p.fd, p.acc, -1, packet)) fail("told: handshake");
  if (!readFrame(p.fd, p.acc, -1, packet)) fail("told: hello");
  Buf comp;
  comp.wVar(256);
  sendAll(p.fd, encodeFrame(-1, pid(CbLogin::SETUP_COMPRESSION), comp));
  sendAll(p.fd, encodeFrame(-1, pid(CbLogin::LOGIN_FINISHED), loginFinishedBody("Test", 0x02)));
  int id = -1;
  Buf body;
  if (!nextPacket(p, id, body) || id != pid(SbLogin::LOGIN_ACKNOWLEDGED)) fail("told: no uncompressed login acknowledged");
  p.compression = 256;
  Buf text;
  text.wU8(8);
  text.wU16(static_cast<uint16_t>(words.size()));
  text.wRaw(reinterpret_cast<const uint8_t*>(words.data()), words.size());
  sendPacket(p, pid(CbConfig::DISCONNECT), text);
}

// A bot told to wait in CK's sign-in line stays away as long as it was told and joins again then; one told the
// world is full stops, or with `full-retry` joins again later; one told the world is busy tries again as before.
static void testToldAway() {
  Counters& c = counters();
  uint64_t retries0 = c.connectRetries.load();
  uint64_t rejoins0 = c.rejoins.load();
  int port = 0;
  int lst = listenEphemeral(port);
  Fleet fleet(1);
  fleet.start();
  auto add = [&](const std::string& name) {
    BotSpec spec;
    spec.name = name;
    spec.host = "127.0.0.1";
    spec.port = port;
    spec.path = "wander";
    spec.bps = 2;
    spec.clearance = 8;
    spec.maxSeconds = 120;
    spec.logPath = "/dev/null";
    fleet.add(spec);
  };
  auto noConnect = [&](int ms) {
    pollfd on{};
    on.fd = lst;
    on.events = POLLIN;
    return ::poll(&on, 1, ms) == 0;
  };

  // The line. The server's own words, with a wait short enough for a test.
  add("Line1");
  Peer first;
  first.fd = acceptWithin(lst, kPatienceMs);
  if (first.fd < 0) fail("told: the bot did not connect");
  // From before the words are sent: the bot's wait begins when it has read them, which is later.
  auto away = now();
  turnAway(first, "The shared world has a line, and you have a place in it.\nAbout 20 players are ahead of you.\n"
                  "Join again in about 3 seconds, when your turn should come.\nThe line keeps your place until one minute after your turn.\n"
                  "If you join before your turn, you see this message again with the new wait.");
  waitFor([&] { return journalCount("Line1 told to wait in the sign-in line (20 ahead): joins again in 3 s, told 1 time(s)") == 1; }, kPatienceMs,
          "told: the line's line in the journal");
  ::close(first.fd);
  FleetStats stats = fleet.stats();
  check(stats.lineTold == 1 && stats.lineWaiting == 1 && stats.closed == 0 && stats.lineIn == 0, "told: waiting in the line is counted, and is no failure: " + formatStats(stats));
  check(c.connectRetries.load() == retries0, "told: a wait in the line uses up no connect retry");
  check(fleet.list("connecting") == "ok Line1", "told: a bot waiting in the line is connecting");
  // Nothing comes for the first two of its three seconds, however long the lines above took to be seen.
  int quiet = 2000 - static_cast<int>(secondsSince(away) * 1000.0);
  check(quiet <= 0 || noConnect(quiet), "told: the bot joined again before the time it was told");
  // Told a second time, as a player who came a little early is: it waits again, and that is no failure either.
  Peer second;
  second.fd = acceptWithin(lst, kPatienceMs);
  double waited = secondsSince(away);
  if (second.fd < 0) fail("told: the bot did not come back");
  // Sixty ticks and no fewer: three seconds, less what a tick that ran late and the next that made it up can take off.
  check(waited >= 2.9, "told: came back after only " + std::to_string(waited) + " s of the 3 it was told");
  check(waited <= 3.0 + 5.0 + 10.0, "told: came back after " + std::to_string(waited) + " s");
  turnAway(second, "The shared world has a line, and you have a place in it.\nOne player is ahead of you.\n"
                   "Join again in about 1 seconds, when your turn should come.");
  waitFor([&] { return journalCount("Line1 told to wait in the sign-in line (1 ahead): joins again in 1 s, told 2 time(s)") == 1; }, kPatienceMs,
          "told: told a second time");
  ::close(second.fd);
  Peer third;
  third.fd = acceptWithin(lst, kPatienceMs);
  if (third.fd < 0) fail("told: the bot did not come back the second time");
  JoinOptions in;
  joinWorld(third, in);
  check(third.nextState == 2, "told: the join after the wait is a fresh login");
  waitFor([&] { return fleet.stats().lineIn == 1; }, kPatienceMs, "told: in the world after the line");
  stats = fleet.stats();
  check(stats.lineTold == 2 && stats.lineWaiting == 0 && stats.lineIn == 1 && stats.lineWaitedSeconds >= 4 && stats.lineWaitedSecondsMax == stats.lineWaitedSeconds &&
            stats.play == 1 && stats.closed == 0,
        "told: in after the line: " + formatStats(stats));
  check(c.connectRetries.load() == retries0 && c.rejoins.load() == rejoins0, "told: still no retry and no rejoin used");
  check(journalHasPrefix("Line1 in the world "), "told: the line that says how long it took");

  // Full: the bot stops, is counted as told and not as failed, and does not come back.
  add("Full1");
  Peer full;
  full.fd = acceptWithin(lst, kPatienceMs);
  if (full.fd < 0) fail("told: Full1 did not connect");
  turnAway(full, "The shared world is full right now. There is room when other players leave. Join again later.");
  waitFor([&] { return fleet.stats().fullStopped == 1; }, kPatienceMs, "told: stopped when told the world is full");
  ::close(full.fd);
  stats = fleet.stats();
  check(stats.fullTold == 1 && stats.fullStopped == 1 && stats.fullWaiting == 0 && stats.closed == 1, "told: full: " + formatStats(stats));
  check(c.connectRetries.load() == retries0, "told: told full is no connect retry");
  check(fleet.list("closed") == "ok Full1:told the shared world is full", "told: the closed list names it: " + fleet.list("closed"));
  check(journalCount("Full1 told the shared world is full: it stops") == 1, "told: the full line");
  check(noConnect(3500), "told: a bot told the world is full came back");

  // `full-retry`: the same words, and the bot waits and joins again, and is in when there is room.
  fleet.setFullRetry(2);
  add("Full2");
  Peer again;
  again.fd = acceptWithin(lst, kPatienceMs);
  if (again.fd < 0) fail("told: Full2 did not connect");
  auto toldAt = now();
  turnAway(again, "The shared world is full right now. There is room when other players leave. Join again later.");
  waitFor([&] { return fleet.stats().fullWaiting == 1; }, kPatienceMs, "told: waiting to try a full world again");
  ::close(again.fd);
  stats = fleet.stats();
  check(stats.fullTold == 2 && stats.fullStopped == 1 && stats.closed == 1, "told: full-retry: " + formatStats(stats));
  Peer room;
  room.fd = acceptWithin(lst, kPatienceMs);
  if (room.fd < 0) fail("told: Full2 did not come back");
  check(secondsSince(toldAt) >= 1.9, "told: Full2 came back sooner than full-retry says");
  JoinOptions in2;
  joinWorld(room, in2);
  waitFor([&] { return fleet.stats().play == 2; }, kPatienceMs, "told: in once there is room");
  check(fleet.stats().fullWaiting == 0 && c.connectRetries.load() == retries0, "told: no longer waiting, and no retry used");
  fleet.setFullRetry(0);

  // Busy with no place: tried again as a connect that did not get in always was, and counted.
  add("Busy1");
  Peer busy;
  busy.fd = acceptWithin(lst, kPatienceMs);
  if (busy.fd < 0) fail("told: Busy1 did not connect");
  turnAway(busy, "The shared world is busy.");
  waitFor([&] { return journalCount("Busy1 connect retry 1 after: config disconnect The shared world is busy.") == 1; }, kPatienceMs, "told: busy is a connect retry");
  ::close(busy.fd);
  check(fleet.stats().busyTold == 1 && c.connectRetries.load() == retries0 + 1, "told: busy counted: " + formatStats(fleet.stats()));

  // In play, told its game sent more than a server holds for a player it is moving to the next server (the relay's
  // bound, cks-minecraft-mod PR 136): counted as told, and the bot joins again after a moment, as a player would.
  // A rejoin, not a failure, and no connect retry.
  uint64_t rejoinsBefore = c.rejoins.load();
  uint64_t retriesBefore = c.connectRetries.load();
  const std::string much = "Your game sent more than this server holds for a player it is moving to the next server. Join again to carry on.";
  Buf words;
  words.wU8(8);
  words.wU16(static_cast<uint16_t>(much.size()));
  words.wRaw(reinterpret_cast<const uint8_t*>(much.data()), much.size());
  sendPacket(room, pid(CbPlay::DISCONNECT), words);
  waitFor([&] { return journalCount("Full2 told its game sent more than a server holds for a player it is moving on: joins again") == 1; }, kPatienceMs,
          "told: too much waiting, said in the journal");
  ::close(room.fd);
  stats = fleet.stats();
  check(stats.toldTooMuchWaiting == 1 && stats.closed == 1 && c.rejoins.load() == rejoinsBefore + 1 && c.connectRetries.load() == retriesBefore,
        "told: too much waiting is counted, is a rejoin and no failure: " + formatStats(stats));
  Peer rejoined;
  rejoined.fd = acceptWithin(lst, kPatienceMs);
  if (rejoined.fd < 0) fail("told: the bot told it sent too much did not join again");

  // Told at a join that a game of its from before is still being saved there, and that another is still joining
  // (cks-minecraft-mod PRs 141 and 144): each counted under its own name, and the bot joins again after a moment.
  // (Busy1 and Full2 are joining again as well as the new bot: whichever connects is the one told.)
  add("Twice1");
  auto toldEither = [&](const std::string& what) {
    return journalCount("Twice1 " + what) + journalCount("Busy1 " + what) + journalCount("Full2 " + what);
  };
  Peer saving;
  saving.fd = acceptWithin(lst, kPatienceMs);
  if (saving.fd < 0) fail("told: nobody joined to be told its game is still being saved");
  turnAway(saving, "Your game from before is still being saved on this server. Join again in a moment.");
  waitFor([&] { return toldEither("told a game of its from before is still being saved there: joins again") == 1; }, kPatienceMs,
          "told: still being saved, said in the journal");
  ::close(saving.fd);
  Peer joining;
  joining.fd = acceptWithin(lst, kPatienceMs);
  if (joining.fd < 0) fail("told: nobody joined to be told another game is still joining");
  turnAway(joining, "Another game of yours is still joining this server. Join again in a moment.");
  waitFor([&] { return toldEither("told another game of its is still joining there: joins again") == 1; }, kPatienceMs,
          "told: still joining, said in the journal");
  ::close(joining.fd);
  check(fleet.stats().toldEarlierSaving == 1 && fleet.stats().toldStillJoining == 1,
        "told: each counted under its own name: " + formatStats(fleet.stats()));
  // And whoever was told joins again: a connection comes.
  Peer onceMore;
  onceMore.fd = acceptWithin(lst, kPatienceMs);
  if (onceMore.fd < 0) fail("told: nobody joined again after the two were told");
  ::close(onceMore.fd);

  fleet.stop();
  ::close(third.fd);
  ::close(rejoined.fd);
  ::close(lst);
}

static void testClosedBots() {
  int port = closedPort();
  Fleet fleet(2);
  fleet.start();
  // No second try here: the retries have their own test (testConnectRetry).
  fleet.setConnectRetries(0);
  const int kBots = 300;
  for (int i = 0; i < kBots; i++) {
    BotSpec spec;
    spec.name = "Dead" + std::to_string(i + 1);
    spec.host = "127.0.0.1";
    spec.port = port;
    spec.path = "wander";
    spec.maxSeconds = 30;
    spec.logPath = "/dev/null";
    fleet.add(std::move(spec));
  }
  waitFor([&] { return fleet.stats().closed == static_cast<uint64_t>(kBots); }, kPatienceMs, "300 refused bots closed");
  FleetStats stats = fleet.stats();
  check(stats.total == static_cast<uint64_t>(kBots) && stats.connecting == 0 && stats.play == 0, "closed: " + formatStats(stats));
  check(fleet.started() == kBots && fleet.finished() == kBots, "closed: started and finished");
  std::string closed = fleet.list("closed");
  check(closed.rfind("ok Dead1:connect", 0) == 0, "closed: the list gives name:reason, got " + closed.substr(0, 60));
  std::string capped = fleet.list("closed", 256);
  check(capped.size() < 256 && capped.rfind(",...") == capped.size() - 4, "closed: capped list");
  check(journalHasPrefix("Dead1 closed: connect"), "closed: the closed line");
  fleet.stop();
}

// The checks this test had before the mesh work: the offline UUID, framing, one bot's
// packets, and ten bots' memory.
static void testBasics() {
  auto uuid = offlineUuid("Load1");
  const char* expect = "0992312cc0783fb3907d03a0edcf65ef";
  std::string hex;
  for (uint8_t byte : uuid) {
    char b[3];
    std::snprintf(b, sizeof(b), "%02x", byte);
    hex += b;
  }
  if (hex != expect) fail("offline uuid " + hex);

  Buf raw;
  raw.wVar(2);
  raw.wU8(0x80);
  raw.wU8(1);
  std::string err;
  std::vector<uint8_t> packet;
  if (!decodeFrame(raw.b, -1, packet, err) || packet.size() != 2 || packet[0] != 0x80 || packet[1] != 1) {
    fail("frame roundtrip");
  }
  Buf body;
  body.wUtf("hi");
  auto framed = encodeFrame(256, 3, body);
  std::vector<uint8_t> acc = framed;
  if (!decodeFrame(acc, 256, packet, err) || packet.empty() || packet[0] != 3) fail("compressed frame");

  int port = 0;
  int lst = listenEphemeral(port);
  Fleet fleet(2);
  fleet.start();
  BotSpec spec;
  spec.name = "Load1";
  spec.host = "127.0.0.1";
  spec.port = port;
  spec.path = "seam";
  spec.clearance = 8;
  spec.maxSeconds = 120;
  spec.logPath = "/tmp/ck-mc-load-protocol-test.log";
  std::remove(spec.logPath.c_str());
  fleet.add(spec);

  sockaddr_in clientAddr{};
  socklen_t clen = sizeof(clientAddr);
  int client = ::accept(lst, reinterpret_cast<sockaddr*>(&clientAddr), &clen);
  if (client < 0) fail("accept");
  noDelay(client);
  Seen seen;
  serveOne(client, seen, true);
  if (!seen.loaded || !seen.accept) fail("did not enter the world");
  if (!seen.flyingBit) fail("flying ability bit not set");
  if (!seen.moveAir) fail("move packet was not airborne");
  if (seen.moveY < 71.0 || seen.moveY > 73.0) fail("fly height " + std::to_string(seen.moveY));
  if (!seen.forward) fail("no forward input");
  if (!seen.sprint) fail("no sprint input");
  if (!seen.punch) fail("no arm swing");
  fleet.stopBot("Load1");
  ::close(client);

  // The bot's own log file gets the same lines the journal does.
  Journal::get().flush();
  std::string all = readFile(spec.logPath);
  if (all.find("phase=play") == std::string::npos) fail("missing phase=play log");
  if (all.find(" at ") == std::string::npos) fail("missing server position log");
  if (all.find("Load1 box off") == std::string::npos) fail("missing box log");
  if (journalCount("Load1 at 1990.5000 64.0000 -55.0000") != 1) fail("the journal is missing the position line");

  // Ten clients in this same process. RSS must stay under one Java walker's 512 MB heap.
  int port2 = 0;
  int lst2 = listenEphemeral(port2);
  std::vector<std::thread> servers;
  std::atomic<int> joined{0};
  for (int i = 0; i < 10; i++) {
    BotSpec many;
    many.name = "Load" + std::to_string(i + 1);
    many.host = "127.0.0.1";
    many.port = port2;
    many.path = "wander";
    many.bps = 2;
    many.clearance = 8;
    many.maxSeconds = 120;
    fleet.add(std::move(many));
  }
  for (int i = 0; i < 10; i++) {
    int c = ::accept(lst2, nullptr, nullptr);
    if (c < 0) fail("accept ten");
    noDelay(c);
    servers.emplace_back([c, &joined] {
      Seen local;
      serveOne(c, local, false, false);
      if (local.moveGround && local.abilities && !local.flyingBit) joined.fetch_add(1);
      ::close(c);
    });
  }
  for (auto& t : servers) t.join();
  if (joined.load() != 10) fail("ten-bot join count " + std::to_string(joined.load()));

  long rssKb = selfRssKb();
  std::cout << "protocol_test: ten bots VmRSS_kB=" << rssKb
            << " java_one_bot_heap_kB=" << (512 * 1024) << "\n";
  if (rssKb < 0) fail("no VmRSS");
  if (rssKb >= 512 * 1024) fail("rss is not below one Java walker heap");

  fleet.stop();
  ::close(lst);
  ::close(lst2);
}

// MC 26.4 compression timing:
// 1. SETUP_COMPRESSION + LOGIN_FINISHED(options=0x00) keeps compression off even though threshold arrived.
// 2. SETUP_COMPRESSION + APPLY_OPTIONS(options=0x02) sends OPTIONS_APPLIED uncompressed, then LOGIN_FINISHED(0x00)
//    and LOGIN_ACKNOWLEDGED + Config packets run compressed.
// (SETUP_COMPRESSION + LOGIN_FINISHED(options=0x02) is exercised by joinWorld in every socket test.)
static void testCompression264() {
  int port = 0;
  int lst = listenEphemeral(port);
  Fleet fleet(1);
  fleet.start();

  // Case 1: SETUP_COMPRESSION followed by LOGIN_FINISHED with options=0 (compression NOT enabled).
  {
    BotSpec spec;
    spec.name = "CompOff1";
    spec.host = "127.0.0.1";
    spec.port = port;
    spec.path = "stand";
    spec.maxSeconds = 30;
    spec.logPath = "/dev/null";
    fleet.add(spec);

    Peer p;
    p.fd = acceptWithin(lst, kPatienceMs);
    if (p.fd < 0) fail("comp264 off: no connection");
    setRecvTimeout(p.fd, kPatienceMs);
    std::vector<uint8_t> packet;
    if (!readFrame(p.fd, p.acc, -1, packet)) fail("comp264 off: handshake");
    if (!readFrame(p.fd, p.acc, -1, packet)) fail("comp264 off: hello");
    Buf comp;
    comp.wVar(256);
    // Write SETUP_COMPRESSION and LOGIN_FINISHED(0x00) in one write to ensure SETUP_COMPRESSION does not flip framing early.
    auto f1 = encodeFrame(-1, pid(CbLogin::SETUP_COMPRESSION), comp);
    auto f2 = encodeFrame(-1, pid(CbLogin::LOGIN_FINISHED), loginFinishedBody("CompOff1", 0x00));
    f1.insert(f1.end(), f2.begin(), f2.end());
    sendAll(p.fd, f1);
    int id = -1;
    Buf body;
    if (!nextPacket(p, id, body) || id != pid(SbLogin::LOGIN_ACKNOWLEDGED)) fail("comp264 off: ack");
    bool brand = false, info = false;
    for (int i = 0; i < 4 && !(brand && info); i++) {
      if (!nextPacket(p, id, body)) fail("comp264 off: config packets must stay uncompressed");
      if (id == pid(SbConfig::CUSTOM_PAYLOAD)) brand = true;
      if (id == pid(SbConfig::CLIENT_INFORMATION)) info = true;
    }
    check(brand && info, "comp264 off: expected uncompressed brand and client info");
    fleet.stopBot("CompOff1");
    ::close(p.fd);
  }

  // Case 2: SETUP_COMPRESSION + APPLY_OPTIONS(0x02), then compressed LOGIN_FINISHED(0x00).
  {
    BotSpec spec;
    spec.name = "CompApply1";
    spec.host = "127.0.0.1";
    spec.port = port;
    spec.path = "stand";
    spec.maxSeconds = 30;
    spec.logPath = "/dev/null";
    fleet.add(spec);

    Peer p;
    p.fd = acceptWithin(lst, kPatienceMs);
    if (p.fd < 0) fail("comp264 apply: no connection");
    setRecvTimeout(p.fd, kPatienceMs);
    std::vector<uint8_t> packet;
    if (!readFrame(p.fd, p.acc, -1, packet)) fail("comp264 apply: handshake");
    if (!readFrame(p.fd, p.acc, -1, packet)) fail("comp264 apply: hello");
    Buf comp;
    comp.wVar(256);
    Buf opt;
    opt.wU8(0x02);
    auto f1 = encodeFrame(-1, pid(CbLogin::SETUP_COMPRESSION), comp);
    auto f2 = encodeFrame(-1, pid(CbLogin::APPLY_OPTIONS), opt);
    f1.insert(f1.end(), f2.begin(), f2.end());
    sendAll(p.fd, f1);
    int id = -1;
    Buf body;
    if (!nextPacket(p, id, body) || id != pid(SbLogin::OPTIONS_APPLIED)) fail("comp264 apply: uncompressed options applied");
    p.compression = 256;
    sendPacket(p, pid(CbLogin::LOGIN_FINISHED), loginFinishedBody("CompApply1", 0x00));
    if (!nextPacket(p, id, body) || id != pid(SbLogin::LOGIN_ACKNOWLEDGED)) fail("comp264 apply: compressed login ack");
    bool brand = false, info = false;
    for (int i = 0; i < 4 && !(brand && info); i++) {
      if (!nextPacket(p, id, body)) fail("comp264 apply: compressed config packets");
      if (id == pid(SbConfig::CUSTOM_PAYLOAD)) brand = true;
      if (id == pid(SbConfig::CLIENT_INFORMATION)) info = true;
    }
    check(brand && info, "comp264 apply: expected compressed brand and client info");
    fleet.stopBot("CompApply1");
    ::close(p.fd);
  }

  fleet.stop();
  ::close(lst);
}

#include "activity_tests.inc"
#include "hazard_tests.inc"
#include "rejoin_tests.inc"

int main(int argc, char** argv) {
  signal(SIGPIPE, SIG_IGN);
  rlimit lim{};
  if (getrlimit(RLIMIT_NOFILE, &lim) == 0 && lim.rlim_cur != RLIM_INFINITY && lim.rlim_cur < 4096) {
    lim.rlim_cur = (lim.rlim_max == RLIM_INFINITY || lim.rlim_max > 4096) ? 4096 : lim.rlim_max;
    setrlimit(RLIMIT_NOFILE, &lim);
  }
  // Bot lines go to one file, the way --journal sends them, and stdout stays readable.
  std::remove(kJournalPath);
  Journal::get().open(kJournalPath);

  // With no argument every section runs. One argument names the only section to run:
  // unit, basics, ground, activity, hazards, survival, rejoin, leave, told, closed or mass.
  std::string only = argc > 1 ? argv[1] : "";
  auto wanted = [&](const char* section) { return only.empty() || only == section; };

  if (wanted("unit")) {
    testControlLines();
    testStatsFormat();
    testGroundColumns();
    testWanderLands();
    testJavaWander();
    testGround();
    testWander();
    testAltitudeRamp();
    testRejoinBackoff();
    testToldAwayWords();
    testToldInPlayWords();
    testLeaveLogic();
    testGrid();
    testRespawnPacket();
    testStatusCadence();
    testGameTables();
    testActivitySpec();
    testActionBodies();
    testStacks();
    testWorld();
    testHazardLooks();
    std::cout << "protocol_test: unit tests ok\n";
  }
  if (wanted("basics")) {
    testCompression264();
    testBasics();
  }
  if (wanted("ground")) {
    testGroundWalk();
    std::cout << "protocol_test: ground ok\n";
  }
  if (wanted("activity")) {
    testBlocksRole();
    testFluidsRole();
    testRedstoneRole();
    testMobsRole();
    testItemsRole();
    testToldInPlay();
    std::cout << "protocol_test: activity ok\n";
  }
  if (wanted("hazards")) {
    testHazardsSection();
    std::cout << "protocol_test: hazards ok\n";
  }
  if (wanted("survival")) {
    testSurvival();
    std::cout << "protocol_test: survival ok\n";
  }
  if (wanted("rejoin")) {
    testTransferAndRejoin();
    std::cout << "protocol_test: transfer and rejoin ok\n";
  }
  if (wanted("told")) {
    testToldAway();
    std::cout << "protocol_test: told to wait, told full ok\n";
  }
  if (wanted("closed")) {
    testClosedBots();
    std::cout << "protocol_test: closed bots ok\n";
  }
  if (wanted("mass")) {
    testFourHundredActive();
    testFourHundred();
    std::cout << "protocol_test: after 400 bots VmRSS_kB=" << selfRssKb() << "\n";
  }
  // After the others: `told` reads the process's counts of what joining bots were told as they stand, and a bot
  // that left is told the same words here.
  if (wanted("leave")) {
    testLeaveAndJoinAgain();
    testSecondWindow();
    testGiveUpAndCarried();
    std::cout << "protocol_test: leaving and joining again, a second window ok\n";
  }

  Journal::get().stop();
  std::cout << "protocol_test: ok\n";
  return 0;
}
