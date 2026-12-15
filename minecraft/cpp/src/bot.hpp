#pragma once

#include "activity.hpp"
#include "hazards.hpp"
#include "logic.hpp"
#include "world.hpp"

#include <array>
#include <atomic>
#include <cstddef>
#include <cstdint>
#include <map>
#include <memory>
#include <string>
#include <unordered_map>
#include <utility>
#include <vector>

namespace ckmc {

class LogSink;

// A bot's second window and the bot that opened it: what each needs to know of the other. One worker owns both.
struct SecondLink {
  // The second window's connection has not ended.
  bool open = true;
  // It got into the world.
  bool placed = false;
  // The first game's connection ended while the second was open.
  bool firstEnded = false;
};

struct BotSpec {
  std::string name;
  std::string host;
  int port = 25565;
  // seam (east/west shuttle), triangle, wander, or stand (on the ground, not walking).
  std::string path = "seam";
  // "x,y,z,side;..." for triangle. The y is not a fly height.
  // "minX,minZ,maxX,maxZ" for wander: this bot's own box.
  std::string waypoints;
  double bps = 2.0;
  double clearance = 8.0;
  int maxSeconds = 180;
  std::string logPath;
  // Set: this is a second window of the account `name`, opened by the bot of that name while it plays
  // (`second-rate`). It stands, does nothing, and ends for good when it is turned away, lost or closed.
  std::shared_ptr<SecondLink> second;
};

inline constexpr double kDefaultActionsPerMinute = 12.0;
// restFeet_ when the bot is not standing on the ground.
inline constexpr double kNotResting = kNoStand;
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
  // `connect-retries`: how many times a bot that has never been in the world connects again.
  int connectRetries = kRejoinMaxAttempts;
  // `full-retry`: a bot told the shared world is full joins again after this many seconds. 0: it stops.
  int fullRetrySeconds = 0;
  // `hazards`: a walking bot keeps off lava, fire, long drops and the rest.
  bool hazardsOn = true;
  // `rise`: with hazards on, how many blocks up a walking bot goes in one step. 0: any height.
  double maxRise = kNoRiseLimit;
  // `rejoin-rate`: times a bot a minute leaves and joins again. 0: never.
  double rejoinPerMinute = 0;
  // `second-rate`: times a bot a minute opens a second window of its account. 0: never.
  double secondPerMinute = 0;
  // `giveup-share`: the share of the bots that leave whose first join is given up before it is in the world.
  double giveUpShare = 0;
  // `leave-at-handing`: the share of a bot's handings on at which it takes the leave it has coming, there and then.
  double leaveAtHandingShare = 0;
  // `carried-ignore`: items left out when what a bot carries is compared across a leave (gen::kItems indexes,
  // sorted): a server that gives its load accounts a kit tops it up as they join, so those counts differ honestly.
  std::vector<int32_t> carriedIgnore;
  // `handoff-margin`: how many blocks past a line of the grid a server hands a player on (HomeTracker).
  double handoffMargin = kDefaultHandoffMargin;
  // `rejoin-at`: the address a bot that left joins again at, and a second window joins at: the one players are
  // given, whose server sends each to the server that has them. Port 0: where the bot was added.
  std::string rejoinHost;
  int rejoinPort = 0;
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
  // The bot is held in one place and has asked to be moved; where, in whole blocks.
  std::atomic<bool> stuck{false};
  std::atomic<int32_t> stuckX{0};
  std::atomic<int32_t> stuckY{0};
  std::atomic<int32_t> stuckZ{0};
};

// Totals for the life of the process.
struct Counters {
  std::atomic<uint64_t> transfers{0};
  std::atomic<uint64_t> rejoins{0};
  std::atomic<uint64_t> deaths{0};
  std::atomic<uint64_t> respawns{0};
  std::atomic<uint64_t> crossings{0};
  // First connects made again, one per `connect retry N after:` line.
  std::atomic<uint64_t> connectRetries{0};
  // CK's sign-in line: times a bot was told to wait, bots waiting now, bots that got in after waiting, and
  // for those the seconds from first being told to being in the world, added up and the longest.
  std::atomic<uint64_t> lineTold{0};
  std::atomic<int64_t> lineWaiting{0};
  std::atomic<uint64_t> lineIn{0};
  std::atomic<uint64_t> lineWaitedSeconds{0};
  std::atomic<uint64_t> lineWaitedSecondsMax{0};
  // Times a bot was told the shared world is busy, and that it is full; bots that stopped because it is full,
  // and bots waiting to try a full world again.
  std::atomic<uint64_t> busyTold{0};
  std::atomic<uint64_t> fullTold{0};
  std::atomic<uint64_t> fullStopped{0};
  std::atomic<int64_t> fullWaiting{0};
  // Times a bot in play was told its game sent more than a server holds for a player it is moving on.
  std::atomic<uint64_t> toldTooMuchWaiting{0};
  // Times a joining bot was told a game of its from before is still being saved, and that another is still joining.
  std::atomic<uint64_t> toldEarlierSaving{0};
  std::atomic<uint64_t> toldStillJoining{0};
  // What a server told bots in play about a record that is not saved (ToldPlay), by kind, and the actions that
  // settled refused after the bot was told that something was stopped.
  std::atomic<uint64_t> toldTooBig{0};
  std::atomic<uint64_t> toldTooMuch{0};
  std::atomic<uint64_t> toldTakeRefused{0};
  std::atomic<uint64_t> toldUnsaved{0};
  std::atomic<uint64_t> toldSavedAgain{0};
  std::atomic<uint64_t> toldStillCrossing{0};
  std::atomic<uint64_t> toldOutsideBox{0};
  std::atomic<uint64_t> toldStopUnknown{0};
  std::atomic<uint64_t> actRefusedTold{0};
  // Bots held in one place now, and how many times a bot came to be.
  std::atomic<int64_t> stuckNow{0};
  std::atomic<uint64_t> stuckTotal{0};
  // Steps a bot did not take, by what was there (Haz), and steps back after it was hurt.
  std::array<std::atomic<uint64_t>, kHazKinds> hazAvoided{};
  std::atomic<uint64_t> hazRetreats{0};
  // `rejoin-rate` and `second-rate`: as FleetStats has them.
  std::atomic<uint64_t> rejoinAsked{0};
  std::array<std::atomic<uint64_t>, 3> rejoinMoment{};
  std::atomic<uint64_t> rejoinIn{0};
  std::atomic<int64_t> rejoinAway{0};
  std::atomic<uint64_t> rejoinFailed{0};
  std::atomic<uint64_t> rejoinTold{0};
  std::atomic<uint64_t> rejoinBackMs{0};
  std::atomic<uint64_t> rejoinBackMsMax{0};
  std::atomic<uint64_t> rejoinJoinMs{0};
  std::atomic<uint64_t> rejoinJoinMsMax{0};
  std::array<std::atomic<uint64_t>, 6> rejoinJoinTime{};
  std::atomic<uint64_t> toldOtherLogin{0};
  std::atomic<uint64_t> toldAwayOther{0};
  std::atomic<uint64_t> secondAsked{0};
  std::atomic<uint64_t> secondPlayed{0};
  std::atomic<uint64_t> secondToldEarlierSaving{0};
  std::atomic<uint64_t> secondToldStillJoining{0};
  std::atomic<uint64_t> secondToldOther{0};
  std::atomic<uint64_t> secondLost{0};
  std::atomic<uint64_t> secondEnded{0};
  std::atomic<uint64_t> secondFirstEnded{0};
  std::atomic<uint64_t> secondFirstPlayedOn{0};
  std::atomic<uint64_t> secondFirstBack{0};
  std::atomic<uint64_t> secondFirstFailed{0};
  std::atomic<uint64_t> secondBothPlayed{0};
  std::atomic<uint64_t> secondNeitherPlayed{0};
  std::atomic<uint64_t> rejoinGivenUp{0};
  std::atomic<uint64_t> carriedSame{0};
  std::atomic<uint64_t> carriedUnderWay{0};
  std::atomic<uint64_t> carriedDiffers{0};
  std::atomic<uint64_t> carriedUnread{0};
};

Counters& counters();

// ServerboundClientCommandPacket: one VarInt, the action. 0 is "perform respawn".
inline constexpr int kPerformRespawn = 0;
std::vector<uint8_t> clientCommandBody(int action);

// One Minecraft 26.4 TCP client. One worker thread owns it and calls everything here.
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

  // The bot wants a second window opened (`second-rate`): the spec of the bot to make for it, once. The worker
  // asks after each tick and makes that bot.
  bool takeSecond(BotSpec& out);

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
  // 26.4 ClientboundSetupCompressionPacket records the threshold here; compression activates
  // only when ClientboundApplyOptionsPacket or ClientboundLoginFinishedPacket sets the compression bit.
  int pendingCompression_ = -1;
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
  // Told to wait in CK's sign-in line and away until rejoinAtTick_; the tick it was first told (-1: not in
  // the line) and how often since. Told the world is full and away until rejoinAtTick_ (`full-retry`).
  bool lineWaiting_ = false;
  int lineSinceTick_ = -1;
  int lineTold_ = 0;
  bool fullWaiting_ = false;
  // The tick the server last said it stopped something because the record is not saved (ToldPlay::TooMuch,
  // Unsaved). Far in the past: never.
  int toldStopTick_ = -1000000;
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
  // The server that has the bot, as the cluster decides it, the tick it was last handed on, and between which cells.
  HomeTracker home_;
  int handedOnTick_ = -1000000;
  std::string handedOnWhat_;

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
  // The last position and heading a walk pose sent, and the ticks since a position went
  // out: the game sends a position when it has moved and once a second when it has not.
  bool poseSent_ = false;
  double sentX_ = 0;
  double sentY_ = 0;
  double sentZ_ = 0;
  float sentYaw_ = 0;
  int poseReminder_ = 0;
  // The bot's feet are at the height it stands at: on the ground, or on a fluid's surface.
  bool atRest_ = false;
  // The ground height the bot rested on at its last tick, when it did.
  double restFeet_ = kNotResting;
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

  // ----- hazards and being held (bot_hazards.cpp) -----

  // The looks at the column the bot is in and the one its step ends in (hazards.hpp).
  CellLook lookHere_;
  CellLook lookAhead_;
  // Counts the block changes the server sent: a look is good for one count.
  uint32_t blockGen_ = 0;
  // Steps refused in a row, and the ticks the bot then stands before it tries again.
  int hazTurns_ = 0;
  int hazHoldTicks_ = 0;
  // After a refused step: the heading the bot walks instead (radians, as Wander's), for
  // how long, and which way it is turning.
  int avoidTicks_ = 0;
  double avoidHeading_ = 0;
  double avoidSign_ = 1;
  int lastHazLogTick_ = -1000000;
  // Drops met near one place: where and when the first was, how many since and when the
  // last, and until which tick the bot, boxed in by them, takes one it would survive.
  double dropAreaX_ = 0;
  double dropAreaZ_ = 0;
  int dropAreaCount_ = 0;
  int dropAreaTick_ = 0;
  int dropLastTick_ = 0;
  int takeDropUntil_ = 0;
  // It is on its way down such a drop, since this tick.
  bool takingDrop_ = false;
  int takingDropTick_ = 0;
  // Boxed in with `rise` set: it is on its way up a rise it would not else go up, since this tick.
  bool takingRise_ = false;
  int takingRiseTick_ = 0;
  // Placed with no chunk in yet: the bot stands until this tick, or until the ground under
  // it is known, before it walks where it cannot see.
  int groundWaitUntil_ = 0;
  // The tick of the last damage event about the bot itself, and of its last hard landing.
  int lastDamageTick_ = -1000000;
  int lastHardLandTick_ = -1000000;
  // The height the bot began to fall from. kNotResting: it is not falling.
  double fallFromY_ = kNotResting;
  // Where the bot stood, a little while ago: the way back when something hurts it.
  static constexpr int kTrail = 8;
  std::array<double, kTrail> trailX_{};
  std::array<double, kTrail> trailZ_{};
  int trailAt_ = 0;
  int trailCount_ = 0;
  int trailTick_ = 0;
  float health_ = 20.f;
  // Ticks left of walking back along the trail, and how far along it the bot is.
  int retreatTicks_ = 0;
  double retreatHeading_ = 0;
  // The server putting the bot back near one spot: the spot, how often, since when.
  bool heldSet_ = false;
  double heldX_ = 0;
  double heldY_ = 0;
  double heldZ_ = 0;
  int heldCount_ = 0;
  int heldSinceTick_ = 0;
  int lastPutBackTick_ = -1000000;
  // 0: free. Otherwise the way out being tried: 1 turn, 2 jump, 3 dig, 4 asked to be moved.
  int stuckStage_ = 0;
  int stuckStageTick_ = 0;
  int stuckStep_ = 0;
  int stuckDigs_ = 0;
  int stuckWalkUntil_ = 0;
  double stuckHeading_ = 0;
  bool stuckRejoined_ = false;
  int connectRetries_ = 0;

  // ----- leaving and joining again, and a second window (logic.hpp) -----

  // The rate the next leave was drawn for, and the tick it is due (-1: none).
  double leaveRate_ = 0;
  int leaveNextTick_ = -1;
  // A leave is due and waits for its moment: which, since when, and for a crossing the tick to go at (-1: the
  // bot has not crossed yet).
  bool leaveArmed_ = false;
  LeavePlan leavePlan_{};
  int leaveArmedTick_ = 0;
  int leaveAtTick_ = -1;
  // The tick the bot last set a block or a fluid down or threw something, and what and where.
  int setDownTick_ = -1000000;
  std::string setDownWhat_;
  // The bot left (or its second window ended its game) and is not back in play: how it left, how long it chose
  // to stay away, when it closed and when it began to join again, and how often it was turned away since.
  bool away_ = false;
  LeaveMoment awayMoment_ = LeaveMoment::Standing;
  int awayTicks_ = 0;
  bool joinBegan_ = false;
  int awayTold_ = 0;
  int64_t wentAtMs_ = 0;
  int64_t joinAtMs_ = 0;
  // The first game's side of a second window: the link, whether the worker has yet to make the window, and
  // whether this game's connection ended while the window was open (it joins again when the window has closed).
  std::shared_ptr<SecondLink> second_;
  bool secondWanted_ = false;
  bool endedBySecond_ = false;
  double secondRate_ = 0;
  int secondNextTick_ = -1;
  // A second window: the tick it closes, once it is in the world (-1: not yet).
  int secondCloseTick_ = -1;
  // `giveup-share`: this leave's first join is to be given up; the tick it is given up at (-1: none under way);
  // and whether a join was given up since the bot left.
  bool giveUp_ = false;
  int giveUpAtTick_ = -1;
  bool awayGaveUp_ = false;
  // What the bot carried when it left, to compare with the first inventory the server sends it afterwards
  // (Carried): the counts by item, whether they were read whole, whether something was under way, and whether
  // the comparison is still to be made. The last inventory the server sent was read whole.
  std::map<int32_t, int64_t> carriedThen_;
  bool carriedThenWhole_ = true;
  bool carriedUnderWay_ = false;
  bool carriedPending_ = false;
  bool invWhole_ = true;
  std::string carriedWhen_;

  // What the bot carries now, by item, as the server last said.
  std::map<int32_t, int64_t> carriedNow() const;
  // Notes it as the bot leaves (`when`: how it left, for the line).
  void noteCarried(bool underWay, const std::string& when);
  // Compares it with what the server says now, once.
  void checkCarried();

  // Runs the leaves and the second windows of a bot in play.
  void tickLeave();
  void leaveNow(LeaveMoment moment, int awayTicks);
  // Connects to the address a bot that left joins again at.
  void joinAgain();
  // The bot is in play again after it left.
  void backInPlay();
  // The bot ended while it was away.
  void endedAway(const std::string& why, bool failed);
  const std::string& joinHost() const;
  int joinPort() const;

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
  // A disconnect with what the server said (`said`: the text as it came). A place in the sign-in line and a
  // full world are not a lost connection: the bot waits as it was told, or stops and is counted as told.
  void turnedAway(const std::string& state, const std::string& said);
  void waitInLine(const ToldAway& told);
  void toldFull();
  // The bot is no longer away for the line or for a full world: its connect is due, or it has ended.
  void endAway();
  // Words the server sent in play, in chat or above the hotbar (`said`: the text component's words). What it says
  // of a record that is not saved is counted and written to the bot's line; the bot does nothing else for it.
  void toldInPlay(const std::string& said);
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
    // Hit: the block the bot stood in when it struck.
    BlockPos from;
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
  // A damage event names `entity` as hurt and `cause` (an entity id plus one, 0 for none) as who did it.
  void onHurt(int32_t entity, uint32_t cause);
  void onSpawnInfo(Reader& in);
  bool tracksEntities() const { return role_ == Role::Mobs || role_ == Role::Items; }

  // ----- hazards and being held (bot_hazards.cpp) -----

  // The bot does not walk: path=stand, or a wander bot at speed 0.
  bool standsStill() const;
  // What a step to (nx, nz) would walk onto or towards, standing at `feet` there. None when
  // the way is clear or the step leads out of what the bot already stands in.
  // `restedAt`: the height the bot stands at now, or kNotResting. `cover`: it walks under
  // a roof at the server's height, where the heightmap says nothing.
  Haz lookAhead(double nx, double nz, double feet, double restedAt, bool cover);
  // A step in the direction (dx, dz) was refused: stand, and walk another way for a while.
  void refuseStep(Haz what, double dx, double dz);
  // A drop met at the bot's place: counts towards its being boxed in by drops.
  void noteDrop();
  // Walk this way (radians) for `ticks`, in place of the wander's own heading.
  void walkHeading(double radians, int ticks);
  void adoptHeading(double radians);
  void noteTrail();
  // The bot's health went down and nobody hit it: walk back the way it came.
  void onHurtByWorld();
  bool retreatStep(double step, double& dx, double& dz);
  // The server put the bot at (x, y, z) while it was in the world.
  void notePutBack(double x, double y, double z);
  // Runs the way out of a held spot. True when this tick's step is the bot standing still.
  bool tickStuck();
  void enterStuck();
  void leaveStuck(const char* how);
  void stuckStage(int stage);
  bool digToward(int dxCell, int dzCell);
  // Starts breaking a block that holds the bot, when a hand can do it in `most` ticks.
  bool beginEscapeDig(const BlockPos& pos, int face, int most);
};

}  // namespace ckmc
