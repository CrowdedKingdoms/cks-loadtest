#pragma once

#include "activity.hpp"
#include "logic.hpp"
#include "world.hpp"

#include <array>
#include <atomic>
#include <cstddef>
#include <cstdint>
#include <memory>
#include <string>
#include <unordered_map>
#include <utility>
#include <vector>

namespace ckmc {

class LogSink;

struct BotSpec {
  std::string name;
  std::string host;
  int port = 25565;
  // seam (east/west shuttle), triangle, or wander.
  std::string path = "seam";
  // "x,y,z,side;..." for triangle. The y is not a fly height.
  // "minX,minZ,maxX,maxZ" for wander: this bot's own box.
  std::string waypoints;
  double bps = 2.0;
  double clearance = 8.0;
  int maxSeconds = 180;
  std::string logPath;
};

inline constexpr double kDefaultActionsPerMinute = 12.0;
inline constexpr double kDefaultFlowShare = 0.1;
inline constexpr int kPointGuardBlocks = 6;

// Settings every bot of one worker reads. The worker owns the struct and changes it only
// between ticks, from the commands the control threads hand it.
struct Shared {
  // `bounds`: the box of every bot that has none of its own.
  WanderBox box;
  // `speed`: wander speed for every bot, in blocks per second.
  bool speedOn = false;
  double bps = 0;
  // `altitude`: every bot flies at this feet Y.
  bool altitudeOn = false;
  double altitude = 0;
  // `grid`. gridGen changes with it, so a bot forgets the cell it had in the old grid.
  Grid grid;
  uint32_t gridGen = 0;
  // `activity`: the share of the bots given each role. activityGen changes with it, so a
  // bot looks its role up again.
  ActivitySpec activity;
  uint32_t activityGen = 0;
  // `activity-rate`: actions a bot starts in a minute.
  double actionsPerMinute = kDefaultActionsPerMinute;
  // `activity-flow`: the share of the fluids a bot pours that it leaves to flow.
  double flowShare = kDefaultFlowShare;
  // `activity-points`: block coordinates given to a role. A redstone bot works the ones in
  // its reach, and no bot digs, builds or pours within kPointGuardBlocks of any of them.
  std::array<std::vector<BlockPos>, kRoles> points;
  uint32_t pointsGen = 0;
};

enum class BotPhase : uint8_t { Connecting = 0, Login = 1, Config = 2, Play = 3, Closed = 4 };

// What a control thread may read about one bot while its worker runs it.
struct BotView {
  // Set before the worker sees the bot, never changed.
  std::string name;
  uint64_t seq = 0;
  std::atomic<uint8_t> phase{static_cast<uint8_t>(BotPhase::Connecting)};
  std::atomic<bool> placed{false};
  // Written once by the worker, before `phase` becomes Closed. Read it only after that.
  std::string reason;
};

// Totals for the life of the process.
struct Counters {
  std::atomic<uint64_t> transfers{0};
  std::atomic<uint64_t> rejoins{0};
  std::atomic<uint64_t> deaths{0};
  std::atomic<uint64_t> respawns{0};
  std::atomic<uint64_t> crossings{0};
};

Counters& counters();

// ServerboundClientCommandPacket: one VarInt, the action. 0 is "perform respawn".
inline constexpr int kPerformRespawn = 0;
std::vector<uint8_t> clientCommandBody(int action);

// One Minecraft 26.3 TCP client. One worker thread owns it and calls everything here.
class Bot {
 public:
  explicit Bot(BotSpec spec, const Shared* shared = nullptr, std::shared_ptr<BotView> view = nullptr);
  ~Bot();

  Bot(const Bot&) = delete;
  Bot& operator=(const Bot&) = delete;

  int fd = -1;
  bool dead = false;
  // The worker's note of what it last registered for this bot. -1 after the socket closes.
  int armedFd = -1;
  bool armedWrite = false;

  std::string name() const { return spec_.name; }
  uint64_t seq() const { return view_ ? view_->seq : 0; }

  // Nonblocking connect. False means no socket is open: the bot is dead, or it is waiting to rejoin.
  bool start();
  void onReadable();
  void onWritable();
  // The wait loop saw an error or a hangup on the socket.
  void onSocketError();
  bool wantsWrite() const { return !out_.empty() || !established_; }
  void tick();
  // Ends the bot for good. `why` is what `list closed` shows.
  void stop(const std::string& why);

  void setRally(double x, double z, double radius);
  void clearRally();

 private:
  enum class Phase { Login, Config, Play };

  struct Waypoint {
    double x = 0;
    double z = 0;
    std::string side;
  };

  struct Rally {
    bool active = false;
    bool arrived = false;
    double x = 0;
    double z = 0;
    double radius = 0;
    WanderBox box;
  };

  BotSpec spec_;
  // Where `add` pointed. A transfer changes spec_.host; a rejoin goes back here.
  std::string origHost_;
  int origPort_ = 0;
  const Shared* shared_;
  std::shared_ptr<BotView> view_;
  Rng rng_;
  // LoadWalker's wander: Java Random(name.hashCode()). Used when no box is in force.
  JavaRandom javaRng_{};
  JavaWander javaWander_{};
  std::shared_ptr<LogSink> sink_;

  Phase phase_ = Phase::Login;
  // Counts sockets closed. It tells one connection from the next when the fd number repeats.
  uint64_t connGen_ = 0;
  bool established_ = false;
  int compression_ = -1;
  std::vector<uint8_t> in_;
  std::vector<uint8_t> out_;
  std::vector<std::pair<std::string, std::string>> cookies_;

  // The server has sent a position and the bot is flying.
  bool placed_ = false;
  // Placed at least once on this connection, and on any connection.
  bool connPlaced_ = false;
  bool everPlaced_ = false;
  int placedAtTick_ = 0;
  // Handshake next-state: 2 is a fresh login, 3 is a transfer (the client is following a move).
  int handshakeState_ = 2;
  int transfersFollowed_ = 0;
  int transferRetries_ = 0;
  // Rejoins used since the last 120 s of play, and the tick the next one starts (-1: none waiting).
  int rejoinAttempts_ = 0;
  int rejoinAtTick_ = -1;
  int rejoins_ = 0;
  bool sentAbilities_ = false;
  int ticks_ = 0;
  int maxTicks_ = 3600;
  int statusOffset_ = 0;
  bool statusNow_ = false;

  // Survival. awaitingRespawn_ is set from the death until the bot is placed again.
  bool awaitingRespawn_ = false;
  bool respawnSeen_ = false;
  bool posSinceDeath_ = false;
  int respawnAskTick_ = 0;
  // Ticks left to wait for a position after a respawn packet. 0: not waiting.
  int waitPosTicks_ = 0;
  bool needLoaded_ = false;
  bool haveEntityId_ = false;
  int32_t entityId_ = 0;
  int deaths_ = 0;

  // Line crossings.
  CellTracker cells_;
  uint32_t cellGen_ = 0;
  int crossings_ = 0;
  int lastCrossLogTick_ = -1000000;

  int hold_ = 0;
  int pauseSide_ = 0;
  std::string pauseLabel_;
  int eastPauses_ = 0;
  int westPauses_ = 0;
  int northPauses_ = 0;
  int direction_ = 1;
  int stallTicks_ = 0;
  int stuck_ = 0;
  bool escaping_ = false;
  double laneZ_ = 0;
  double x_ = 0;
  double y_ = 0;
  double z_ = 0;
  double surfaceY_ = 0;
  // Vertical speed while a wander bot is falling onto the heightmap. 0 when standing.
  double fallVy_ = 0;
  // True once a chunk has given this bot a place to stand, so a missing column does not
  // pop it back up to the server Y it spawned at.
  bool groundSeeking_ = false;
  // The flying bit last sent. Ground wander sends it clear so the server will not keep
  // the bot in the air.
  bool abilitiesFlying_ = false;
  // The on-ground flag of the last walk pose.
  bool saidOnGround_ = false;
  // The bot's feet are at the height it stands at: on the ground, or on a fluid's surface.
  bool atRest_ = false;
  // The ground height the bot rested on at its last tick, when it did.
  double restFeet_ = -1e9;
  // The chunks the server has sent: each one's MOTION_BLOCKING heightmap, and the blocks
  // around its surface.
  World world_;
  // Set while `altitude` is on, and afterwards until the bot is back at the clearance height.
  bool ramping_ = false;
  double serverX_ = 0;
  // Ticks to wait after a server position before the next wander step. LoadWalker holds 2.
  int wanderSettle_ = 0;
  // Recovery hop after the server has kept the bot within a couple of blocks for 10 s.
  int jumpUnstick_ = 0;
  // Ticks left of walking at the server's Y, after the server refused a rise.
  int coverTicks_ = 0;
  int lastRiseTick_ = -1000000;
  // The last time the server put the bot back from a rise.
  int riseRefusedTick_ = -1000000;
  // Ticks left of walking a block above liftY_ - 1, after the server refused a level step.
  int liftTicks_ = 0;
  double liftY_ = 0;
  // Where the bot itself was when the stall watch began. The server putting it back is
  // what keeps it near there.
  double wanderStallX_ = 0;
  double wanderStallZ_ = 0;
  bool wanderStallSet_ = false;
  int wanderStallTicks_ = 0;
  // Hops in a row that did not get the bot two blocks from where it was held.
  int heldHops_ = 0;
  double progressX_ = 0;
  bool progressSet_ = false;
  float yaw_ = -90.f;
  float pitch_ = 8.f;
  Wander wander_;
  WanderBox box_{};
  Rally rally_;
  int waypointIndex_ = 0;
  std::vector<Waypoint> waypoints_;

  BotPhase pubPhase_ = BotPhase::Connecting;
  bool pubPlaced_ = false;

  void say(const std::string& line);
  void send(int packetId, const std::vector<uint8_t>& body);
  void sendEmpty(int packetId);
  void enterPlay();
  void beginConfigFromPlay();
  // The server could not keep this connection and named the server to join. Reconnect there,
  // keeping the cookies the last server stored, the way a game client follows a transfer.
  void followTransfer(const std::string& host, uint32_t port);
  void reconnect(const std::string& host, int port, int handshakeState);
  void closeSocket();
  void resetConnection();
  void handle(int packetId, const uint8_t* body, size_t len);
  void handleLogin(int packetId, const uint8_t* body, size_t len);
  void handleConfig(int packetId, const uint8_t* body, size_t len);
  void handlePlay(int packetId, const uint8_t* body, size_t len);
  void onPosition(const uint8_t* body, size_t len);
  void onDeath();
  void onHealth(float health);
  void onRespawnPacket();
  // The bot has a position to fly from. Finishes a respawn when one was pending.
  void place();
  void readSocket();
  void writeSocket();
  void flushOut();
  // After any entry point: push out what was queued, then publish the phase.
  void settle();
  void publish();
  void sendFlyPose(bool withInput);
  // LoadWalker's move: position and yaw, no input and no punch. onGround when the feet are on walk Y.
  void sendWalkPose(bool onGround);
  void tickMotion();
  void tickWander();
  // One step of a bot that stands: onto the heightmap, falling with gravity, rising in place.
  void walkOnGround(double dx, double dz, double step);
  void updateY();
  void noteCell();
  void sayStatus();
  double wanderStep() const;
  const WanderBox& activeBox() const;
  void sendAbilities();
  // path=wander, not rallied, not climbing to an altitude. Those bots stand on the ground.
  bool groundStand() const;
  // The first free Y of the column at (x, z). `loose`: a block the heightmap leaves out
  // stands there, and the Y is one above it.
  bool columnFeet(double x, double z, int& feet, bool* loose = nullptr) const;
  // Every column the bot's corners are over at `feet` has a fluid on top.
  bool onFluid(double x, double z, double feet) const;
  // Highest motion-blocking feet under the bot's corners, or false while a corner's chunk
  // is not in yet. Same reach HeightmapSnap uses (0.3).
  bool supportFeet(double x, double z, double& feet, bool* loose = nullptr) const;
  // The server has the bot's feet at y, up to two blocks under the heightmap it was sent:
  // lowers the columns under the bot to that. False when the heightmap is not above y.
  bool lowerGround(double x, double y, double z);
  // Ends the bot and logs `closed: why`.
  void fail(const std::string& why);
  // The connection is gone. Schedules a rejoin when the bot has been placed and has attempts left.
  void lost(const std::string& why);
  void parseWaypoints();
  void parseWanderBox();

  // ----- activities (bot_activity.cpp) -----

  enum class ActKind : uint8_t { None, Dig, Place, Pour, Scoop, Toggle, Dust, Undust, Hit, Drop };
  // The action under way. One at a time.
  struct Act {
    ActKind kind = ActKind::None;
    Role role = Role::Idle;
    // The block dug, or clicked on.
    BlockPos pos;
    // Where the outcome shows: the block placed, the fluid poured, the lever thrown.
    BlockPos result;
    // The state of `result` when the action began (kUnknownState: not kept).
    uint16_t before = kUnknownState;
    // The server sent the state of `result` after the action's packet went out.
    bool told = false;
    // The sequence of the packet whose acknowledgement settles it. 0: none.
    int seq = 0;
    int startTick = 0;
    // Dig: the tick to say the block is broken. -1: nothing more to send.
    int stopTick = -1;
    // The tick the acknowledgement came. -1: not yet.
    int ackTick = -1;
    int deadline = 0;
    int32_t entity = -1;
    // Pour: take it up again after a moment.
    bool scoopAfter = false;
    bool lava = false;
    int face = kFaceUp;
    // The bot digging its way out from under a lid. Not one of its role's actions.
    bool escape = false;
  };
  // A tracked entity near the bot: a mob for a `mobs` bot, an item for an `items` bot.
  struct Ent {
    int32_t type = 0;
    // 1/4096 of a block, the unit the server's moves are in.
    int64_t fx = 0;
    int64_t fy = 0;
    int64_t fz = 0;
    int seenTick = 0;
  };
  enum class Try { Started, NoItem, NoTarget, Wait };

  // Their own hand slot, 0 to 8.
  std::array<Stack, kInventorySlots> inv_{};
  int held_ = 0;
  bool creative_ = false;
  std::unordered_map<int32_t, Ent> ents_;
  Role role_ = Role::Idle;
  uint32_t actGen_ = 0xFFFFFFFFu;
  Act act_;
  // The tick the next action may start, and the tick a bot waiting for a target gives up.
  int actNextTick_ = 0;
  int actGiveUpTick_ = -1;
  // Block action sequence numbers on this connection: the last sent, the highest acknowledged.
  int seq_ = 0;
  int acked_ = 0;
  // `blocks` alternates digging and placing.
  bool placeNext_ = false;
  // `fluids`: the last sources this bot poured and left to flow. It does not take them up.
  std::array<BlockPos, 8> left_{};
  size_t leftAt_ = 0;
  size_t leftCount_ = 0;
  // `redstone`: the dust this bot laid last, to take up again.
  bool haveDust_ = false;
  BlockPos dust_;
  // The last tick each of the role's points was used.
  std::vector<int> pointUsed_;
  uint32_t pointsGen_ = 0xFFFFFFFFu;
  // Where a `mobs` or `items` bot is walking to, in place of its wander step.
  bool goalOn_ = false;
  double goalX_ = 0;
  double goalZ_ = 0;
  int goalUntilTick_ = 0;
  int goalCheckTick_ = 0;
  // The entity a drop made, to walk back over once it can be picked up.
  int dropWatchUntil_ = -1;

  void tickActivity();
  void syncRole();
  bool actHolds() const;
  void settleAct();
  void finishAct(bool ok);
  void abortAct();
  void scheduleNext(bool soon);
  Try tryStart();
  Try startBlocks();
  Try startFluids();
  Try startRedstone();
  Try startMobs();
  Try startItems();
  void beginDig(const BlockPos& pos, Role role, ActKind kind);
  // Held under a block (lava that set over the bot's head): breaks the block above it.
  void digOut();
  void beginUseOn(ActKind kind, Role role, const BlockPos& pos, int face, const BlockPos& result, float cy);
  void beginPour(const BlockPos& ground, bool lava, bool scoopAfter);
  void beginScoop(const BlockPos& source, bool lava);
  int nextSeq() { return ++seq_; }
  void selectSlot(int slot);
  int findHotbar(int item) const;
  int findHotbarCube() const;
  int findFreeHand() const;
  bool inBounds(double x, double z) const;
  bool guarded(const BlockPos& pos) const;
  bool keptFromRedstone(const BlockPos& pos) const;
  bool overMe(int x, int z) const;
  double eyeDistance(double x, double y, double z) const;
  bool clearSight(double x, double y, double z) const;
  void faceTo(double x, double z);
  void updateGoal();
  void clearActivityState();
  // Packets the activities read.
  void onChunk(const uint8_t* body, size_t len);
  void onBlockChange(int x, int y, int z, uint32_t state);
  void onBlockUpdate(const uint8_t* body, size_t len);
  void onSectionUpdate(const uint8_t* body, size_t len);
  void onBlockAck(const uint8_t* body, size_t len);
  void onContainerContent(const uint8_t* body, size_t len);
  void onContainerSlot(const uint8_t* body, size_t len);
  void onInventorySlot(const uint8_t* body, size_t len);
  void onAddEntity(const uint8_t* body, size_t len);
  void onRemoveEntities(const uint8_t* body, size_t len);
  void onMoveEntity(const uint8_t* body, size_t len);
  void onEntitySync(const uint8_t* body, size_t len, bool teleport);
  void onTakeItem(const uint8_t* body, size_t len);
  void onHurt(int32_t entity);
  void onSpawnInfo(Reader& in);
  bool tracksEntities() const { return role_ == Role::Mobs || role_ == Role::Items; }
};

}  // namespace ckmc
