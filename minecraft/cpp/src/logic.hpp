#pragma once

#include <array>
#include <cstdint>
#include <map>
#include <string>
#include <string_view>
#include <vector>

// The parts of a bot that need no socket: wander headings, the altitude ramp, the rejoin
// schedule, grid cells, and the `stats` reply. protocol_test steps these directly.
namespace ckmc {

inline constexpr double kPi = 3.14159265358979323846;

// Rectangle a wandering bot stays in. Not enabled leaves wander unbounded.
struct WanderBox {
  bool enabled = false;
  double minX = 0;
  double minZ = 0;
  double maxX = 0;
  double maxZ = 0;
};

inline bool inBox(const WanderBox& box, double x, double z) {
  return x >= box.minX && x <= box.maxX && z >= box.minZ && z <= box.maxZ;
}

// FNV-1a, 64 bit. std::hash differs between standard libraries and this must not.
uint64_t seedFromName(std::string_view name);

// splitmix64. The same name gives the same run on every platform, which the
// distributions in <random> do not promise.
class Rng {
 public:
  explicit Rng(uint64_t seed = 0) : state_(seed) {}
  uint64_t next();
  // [0, 1)
  double unit();
  // [lo, hi)
  double range(double lo, double hi);
  // lo..hi, both included
  int rangeInt(int lo, int hi);

 private:
  uint64_t state_;
};

inline constexpr int kWanderHoldMinTicks = 160;  // 8 s
inline constexpr int kWanderHoldMaxTicks = 400;  // 20 s
// A turn is 30 to 90 degrees, to either side. Never less than 30. Not more than 90, so a
// bot keeps going roughly the way it was and gets across a large box: with turns of up to
// 180 degrees it doubles back half the time and stays near where it started.
inline constexpr double kWanderMinTurn = kPi / 6.0;
inline constexpr double kWanderMaxTurn = kPi / 2.0;
// How far inside the nearest edge a bot outside its box aims.
inline constexpr double kWanderInset = 1.0;

// One bot's wander heading. `heading` is radians, the step is (cos, sin) in (x, z).
struct Wander {
  double heading = 0;
  // Ticks left on this heading.
  int hold = 0;

  void reset(Rng& rng);
  // A new heading 30 to 90 degrees from this one, and a new 8 to 20 s hold.
  void turn(Rng& rng);
  // One tick from (x, z). Sets the step to take. Inside the box the step never leaves it:
  // the heading is mirrored on the edge it would cross. Outside the box the step goes
  // straight toward the nearest spot inside.
  void step(Rng& rng, const WanderBox& box, double x, double z, double stepLen, double& dx, double& dz);
};

// java.util.Random. LoadWalker seeds it with the bot name's Java String.hashCode so the
// same name walks the same headings the Java bots walk. splitmix64 does not.
class JavaRandom {
 public:
  JavaRandom() = default;
  explicit JavaRandom(int64_t seed) { setSeed(seed); }
  void setSeed(int64_t seed);
  int next(int bits);
  bool nextBoolean();
  double nextDouble();
  // 0 .. bound-1. `bound` must be positive.
  int nextInt(int bound);

 private:
  uint64_t seed_ = 0;
};

// Java String.hashCode, 32-bit signed. ASCII names match a Java string of the same bytes.
int32_t javaStringHash(std::string_view name);

// Next Minecraft yaw, at least 30 and less than 180 degrees off `previous`, either way.
// Not aimed at a coordinate. LoadWalker.nextWanderYaw.
float nextJavaWanderYaw(float previous, JavaRandom& rng);

// One unguided step. `yawDeg` is Minecraft yaw (east -90, south 0).
void javaWanderDelta(float yawDeg, double blocksPerTick, double& dx, double& dz);

// LoadWalker's wander. yaw starts at 0 and legTicks at 0, so the first tick picks a heading.
// A leg then lasts 160 + nextInt(240) ticks: 8 s to just under 20 s.
struct JavaWander {
  float yaw = 0.f;
  int legTicks = 0;

  // Writes this tick's step. True when the tick opened a new heading.
  bool tick(JavaRandom& rng, double blocksPerTick, double& dx, double& dz);
};

inline constexpr double kMaxClimbPerTick = 0.4;

// The next Y on the way to `target`, at most `maxStep` from `current`.
double rampAltitude(double current, double target, double maxStep = kMaxClimbPerTick);

inline constexpr int kRejoinMaxAttempts = 10;
// 120 s of play on one connection clears the attempts used.
inline constexpr int kRejoinResetTicks = 2400;

// 2, 4, 8, 16, then 30 s. `attempt` starts at 1.
double rejoinBaseSeconds(int attempt);
// The base delay, jittered by 25% either way, in ticks. `unit` is in [0, 1).
int rejoinDelayTicks(int attempt, double unit);

// ----- What a server said as it turned a bot away -----
//
// A CrowdyCraft server (cks-minecraft-mod) disconnects a joining player with words when Crowded Kingdoms' sign-in line
// holds their sign-in for longer than a login can wait, when CK is busy and names no place, and when the app is at its
// compute ceiling and no hub starts for them. The game's own client shows the words on its disconnect screen and does
// nothing more: the player reads them and joins again by hand. It is given no ticket: the place in the line is CK's,
// kept by player. So a bot does what a player who does as told does: it stays away for the time the words name and
// joins again then, never sooner.

// TooMuchWaiting is said in play, not at a join: the server that holds a player's connection while it moves them to
// the next server keeps what their game sends meanwhile, up to a bound, and a game that sends more is disconnected
// with "Your game sent more than this server holds for a player it is moving to the next server. Join again to
// carry on." (cks-minecraft-mod PR 136). The bot's own traffic went over that bound. A player reads it and joins
// again; so does the bot, after a moment, as after any lost connection, and it is counted as told.
//
// EarlierSaving and StillJoining are said at a join to a player who has another game on that server (cks-minecraft-mod
// PRs 141 and 144, its dev of 2026-12-07). "Your game from before is still being saved on this server. Join again in a
// moment.": a game of theirs was in the server's world as this one came, was ended, and its record was not saved and
// let go within fifteen seconds. "Another game of yours is still joining this server. Join again in a moment.":
// another login of theirs was under way and did not end within fifteen seconds. A bot gets them when it joins again
// before the server is done with its last connection. A player reads them and joins again; so does the bot, after a
// moment, as after any join that did not get in, and each is counted under its own name.
//
// OtherLogin is said in play to a game whose player logged in again: the game's own "You logged in from another
// location" (it comes as the key multiplayer.disconnect.duplicate_login). A CrowdyCraft server ends the game that
// was there, saves it, and lets the newer one in (cks-minecraft-mod PRs 141 and 144).
enum class Told : uint8_t { Other = 0, Line = 1, Busy = 2, Full = 3, TooMuchWaiting = 4, EarlierSaving = 5, StillJoining = 6, OtherLogin = 7 };

struct ToldAway {
  Told what = Told::Other;
  // Line: the seconds the words say to stay away before joining again; 0 when they name none.
  int waitSeconds = 0;
  // Line: the players the words say are ahead; 0 when they name none.
  long ahead = 0;
};

// Reads the words that server turns a joining player away with (its session/LineMessage and hubs/WorldFull, as of
// its dev of 2026-12-06): "The shared world has a line, ..." with "Join again in about <time>" or "Join again within
// 50 minutes"; "The shared world is busy."; "The shared world is full ...". `text` is the disconnect's text as it
// came: a JSON text in the login state (a line break is the two characters \n there), the words of a text
// component otherwise. Anything else is Other.
ToldAway readToldAway(const std::string& text);

// A length of time as that server writes one, at the start of `text`: "40 seconds", "2 minutes 30 seconds",
// "1 hour 20 minutes". In seconds; -1 when `text` does not begin with one.
int spanSeconds(const std::string& text);

// The words of a disconnect in the configuration or the play state: a text component as network NBT (no name). A
// literal is one string; of a compound, every string in it, in order, a space between. Empty when it is not one.
std::string componentText(const uint8_t* body, size_t len);

// ----- told in play: a record that is not saved -----
//
// A CrowdyCraft server lets a player whose record CK does not have as it is now give nothing to the world and
// take nothing from it (cks-minecraft-mod PR 122), and by default refuses a take that would make the record too
// big to save. It tells the player in words, in chat or above the hotbar (both are the system chat packet). The
// game's client shows them; what the player then does is theirs. A bot does nothing more than before, and counts
// what it was told: an action the server stopped for this is not one that failed.

enum class ToldPlay : uint8_t { Other = 0, TooBig = 1, TooMuch = 2, TakeRefused = 3, Unsaved = 4, SavedAgain = 5, StopUnknown = 6, StillCrossing = 7, OutsideBox = 8 };

// Reads the words that server tells a player in play (its cluster/UnsavedRecord, as of its dev of 2026-12-07):
// TooBig "You carry too much to save: N KB, and the limit is M KB. ..." (chat, as the state begins and every five
// minutes); TooMuch "You carry too much. ..." (above the hotbar: something was stopped because the record is too
// big, or a swap that would make it so was not made); TakeRefused "You carry too much to pick that up. ..." (a
// thing was left lying; the player is saved and stopped in nothing else); Unsaved "Your things could not be saved
// just now, so nothing moved. ..." (something was stopped because a save was not taken for another reason);
// SavedAgain "Your things are saved again.". StillCrossing "You are still crossing to this server, so nothing
// moved. ..." (above the hotbar: a player a server has taken on and not yet claimed in CK was stopped in
// something; cks-minecraft-mod PR 135, its cluster/UnsavedRecord as of its dev of 2026-12-07 13:04Z). OutsideBox
// "CrowdyCraft: load accounts build only near the ground, inside the cluster." (above the hotbar: the server's
// build box for load accounts refused a block, a bucket or a dig; its dev/LoadAccounts.OUTSIDE_BOX). StopUnknown:
// words that say something was stopped (", so nothing moved.") and are none of these: a stop this client has not
// been taught, counted so that it is seen and given its own name. Anything else is Other.
ToldPlay readToldInPlay(const std::string& text);

// The server says why it stopped something at most every two seconds: an action that settles refused counts as
// one the bot was told about when the words came no longer than this before it began.
inline constexpr int kToldStopTicks = 40;

// A player told to join again "within 50 minutes" to keep their place comes back inside the 50.
inline constexpr int kLineAwayMaxSeconds = 45 * 60;
// The wait when the line's words name no time (they always do today).
inline constexpr int kLineUnnamedSeconds = 30;
// A bot comes back up to this many ticks after the time it was told (5 s), so that bots told the same time do not
// all join in one tick. Never before it: a join made early is one more sign-in for CK and the same words again.
inline constexpr int kLineLateTicks = 100;

// The ticks a bot told to stay away `toldSeconds` waits. `unit` is in [0, 1).
int lineWaitTicks(int toldSeconds, double unit);

// ----- leaving and joining again (`rejoin-rate`), and a second window (`second-rate`) -----
//
// A player leaves and joins again all the time, and a server has work to do at each: the leaving game's record is
// saved and let go, and the game that joins waits for that. A bot never left unless its connection was lost. With
// `rejoin-rate` a bot in play closes its connection now and then, as a game that is closed does (nothing is said
// first), and joins again: at once, after one second or after five, a third of the times each. A third of the
// times it leaves while it stands, a third within a second of the moment its server hands it on (HomeTracker:
// the server on the other side is taking it on, or has just), and a third in the tick after it set a block or
// a fluid down or threw something: what it gave the world a moment before must be there, once, when it is back.

enum class LeaveMoment : uint8_t { Standing = 0, Crossing = 1, SetDown = 2, SecondWindow = 3 };
inline constexpr const char* kLeaveMomentNames[4] = {"standing", "after a crossing", "after it set something down", "its second window"};
// The ticks a bot stays away: at once, one second, five seconds.
inline constexpr int kLeaveAwayTicks[3] = {0, 20, 100};

struct LeavePlan {
  LeaveMoment moment = LeaveMoment::Standing;
  int awayTicks = 0;
};

// What a bot's next leave is: `unitMoment` and `unitAway` are in [0, 1), a third each.
LeavePlan leavePlan(double unitMoment, double unitAway);
// The ticks to a bot's next leave (or second window) at `perMinute` a bot a minute: half to one and a half times
// the mean. `first`: the one after the rate was set, a tenth to one and a half, so that bots given a rate together
// do not all go at the same time. `unit` is in [0, 1).
int leaveIntervalTicks(double perMinute, double unit, bool first);
// `leave-at-handing`: whether a bot takes the leave it has coming at this handing on, within a second of it, and
// not at the time it was due. A leave whose moment is drawn first and then waits for a handing on catches few (a
// bot is handed on about once in four minutes: 25 of 225 leaves on the local soak of 2026-12-08); a bot that takes
// a share of its handings on leaves there as often as that share. Only a bot that leaves at all (`rejoins`), with
// no leave armed and no second window open. `unit` is in [0, 1).
bool takesHandingOn(double share, double unit, bool rejoins, bool armed, bool secondOpen);
// A bot that waits for a crossing leaves this many ticks after its server handed it on, at the most.
inline constexpr int kLeaveCrossingWithinTicks = 20;
// A bot that waits for a crossing and is not handed on in this long (five minutes) leaves standing; one that
// waits to set something down, in this long (three minutes). On the local soak of 2026-12-08 a bot was handed on
// about once in four minutes and a wait of 45 s caught 8 crossings in 263 leaves.
inline constexpr int kLeaveCrossingWaitTicks = 6000;
inline constexpr int kLeaveSetDownWaitTicks = 3600;
// A second window that got into the world stays this long, and up to as long again, before it is closed.
inline constexpr int kSecondStayTicks = 40;
// A second window that is neither in the world nor turned away after this long is given up.
inline constexpr int kSecondGiveUpSeconds = 60;
// The first game joins again this long after its second window closed.
inline constexpr int kSecondBackTicks = 20;
// The upper edges, in milliseconds, of the counts of how long a join took: up to 1 s, 2 s, 5 s, 15 s, 30 s, longer.
inline constexpr int kJoinTimeEdgesMs[5] = {1000, 2000, 5000, 15000, 30000};
inline constexpr const char* kJoinTimeNames[6] = {"le_1s", "le_2s", "le_5s", "le_15s", "le_30s", "gt_30s"};
int joinTimeBucket(int64_t ms);

// A share of the bots that leave give their first join up (`giveup-share`): they connect, begin to log in, and close
// the connection so many ticks later, before they are in the world, as a player who closes the game while it
// joins. Then they join again as before. The ticks: one to eight (50 to 400 ms; a join through the default
// server takes about 300 ms on one machine), so that a join is given up at every stage of it.
inline constexpr int kGiveUpMostTicks = 8;
// A bot that gave a join up joins again half a second to two seconds later.
inline constexpr int kGiveUpAgainTicks = 10;
inline constexpr int kGiveUpAgainSpreadTicks = 30;

// ----- what a bot carries across a leave -----
//
// What the server says a bot carries (its inventory, as the game is sent it) is noted when the bot leaves and read
// again from the first inventory the server sends after it is back: every item's count, added up over its slots.
// Same: nothing differs. Under way: the bot left with something under way (it had set a block or a fluid down or
// thrown something in the tick before, or an action of its was not yet answered), no item differs by more than
// one and no more than two items differ: the server did or did not take that action, and either is right (a
// block set down is one block less; a bucket poured is the same bucket, see bucketsAsOne). Differs: anything else. A player's things must
// not change while they are away, so Differs is what a run looks for.
enum class Carried : uint8_t { Same = 0, UnderWay = 1, Differs = 2 };
Carried compareCarried(const std::map<int32_t, int64_t>& before, const std::map<int32_t, int64_t>& after, bool underWay);
// The items that differ, in words: "emerald 16 to 15, cobblestone 40 to 64" (six at the most, then "and N more").
// `anyBucket`: the item buckets are counted under (bucketsAsOne), named "bucket (full or empty)".
std::string carriedDifference(const std::map<int32_t, int64_t>& before, const std::map<int32_t, int64_t>& after, int32_t anyBucket = -1);
// A bucket is one thing, full or empty: the water and lava buckets are counted under the empty bucket's item, so
// that a bucket poured or filled is no difference by itself (it was two items differing, each by one, and a
// difference "otherwise" for a bot that left more than a tick after its pour). Items that are -1 are not known
// and are left as they are.
void bucketsAsOne(std::map<int32_t, int64_t>& carried, int32_t bucket, int32_t water, int32_t lava);
// `carried-ignore`: those items are taken out. Where a full bucket is among them (a kit's), every bucket is: the
// kit's bucket, poured, is an empty one, and the server that tops the kit up makes that slot a full one again at
// the join, so an empty bucket there is the kit's own and differs as honestly as the full one does (the fifth
// soak's one line that differed: "bucket 1 to 0"). Call it after bucketsAsOne.
void leaveOutOfCarried(std::map<int32_t, int64_t>& carried, const std::vector<int32_t>& ignore, int32_t bucket, int32_t water, int32_t lava);

// The mesh as a grid of square cells, one per server. Cell (0, 0) starts at the origin.
struct Grid {
  bool enabled = false;
  double originX = 0;
  double originZ = 0;
  double cell = 0;
  int cols = 0;
  int rows = 0;
};

// row * cols + col, or -1 when the grid is off or the position is outside it.
int gridCell(const Grid& grid, double x, double z);

// The cell a bot was last seen in on its current connection.
struct CellTracker {
  int cell = -1;

  void reset() { cell = -1; }
  // True when `next` is a cell and is not the last cell seen. `from` is that last cell.
  // A position outside the grid (-1) changes nothing.
  bool update(int next, int& from) {
    if (next < 0) return false;
    if (cell < 0) {
      cell = next;
      return false;
    }
    if (next == cell) return false;
    from = cell;
    cell = next;
    return true;
  }
};

// How far (x, z) is outside that cell's square, in blocks: 0 inside it, and 0 when the grid is off or `cell` is none.
double pastCell(const Grid& grid, int cell, double x, double z);

// A CrowdyCraft cluster does not hand a player on at the line between two servers but `margin_blocks` past it (8
// unless the cluster says otherwise), so that a player who walks along a line is not passed to and fro.
inline constexpr double kDefaultHandoffMargin = 8.0;

// The server that has a bot, by that rule: the one whose cell it was first seen in, until the bot is `margin`
// blocks outside that cell; then the one whose cell it stands in.
struct HomeTracker {
  int cell = -1;

  void reset() { cell = -1; }
  // True when the bot has just come to be `margin` blocks or more outside the cell that had it, in another cell:
  // the moment its server hands it on. `from` is the cell that had it. A position outside the grid changes nothing.
  bool update(const Grid& grid, double x, double z, double margin, int& from) {
    int now = gridCell(grid, x, z);
    if (now < 0) return false;
    if (cell < 0) {
      cell = now;
      return false;
    }
    if (now == cell || pastCell(grid, cell, x, z) < margin) return false;
    from = cell;
    cell = now;
    return true;
  }
};

inline constexpr int kStatusTicks = 600;  // 30 s

// True on the tick a bot prints its `phase=play` line. `offset` spreads the bots out.
inline bool statusDue(int ticks, int offset) { return (ticks + offset) % kStatusTicks == 0; }

struct FleetStats {
  uint64_t total = 0;
  uint64_t connecting = 0;
  uint64_t login = 0;
  uint64_t config = 0;
  uint64_t play = 0;
  uint64_t placed = 0;
  uint64_t closed = 0;
  uint64_t transfers = 0;
  uint64_t rejoins = 0;
  uint64_t deaths = 0;
  uint64_t respawns = 0;
  uint64_t crossings = 0;
  uint64_t tickMsMax = 0;
  // Activities, by role: idle (never counted), blocks, fluids, redstone, mobs, items.
  std::array<uint64_t, 6> actSent{};
  std::array<uint64_t, 6> actOk{};
  std::array<uint64_t, 6> actRefused{};
  uint64_t actSkippedNoItem = 0;
  uint64_t actSkippedNoTarget = 0;
  uint64_t actItemsPicked = 0;
  uint64_t actEscapes = 0;
  uint64_t connectRetries = 0;
  // CK's sign-in line: times a bot was told to wait, bots waiting now, bots that got into the world after
  // waiting, and for those the seconds from first being told to being in, added up and the longest.
  uint64_t lineTold = 0;
  uint64_t lineWaiting = 0;
  uint64_t lineIn = 0;
  uint64_t lineWaitedSeconds = 0;
  uint64_t lineWaitedSecondsMax = 0;
  // Times a bot was told the shared world is busy (no place named), and that it is full; bots that stopped
  // because it is full, and bots waiting to try a full world again (`full-retry`).
  uint64_t busyTold = 0;
  uint64_t fullTold = 0;
  uint64_t fullStopped = 0;
  uint64_t fullWaiting = 0;
  // Times a bot in play was told its game sent more than a server holds for a player it is moving to the next
  // server, and was disconnected. Each is also a rejoin.
  uint64_t toldTooMuchWaiting = 0;
  // Times a joining bot was told a game of its from before is still being saved on that server, and that another
  // game of its is still joining it. Each joins again after a moment.
  uint64_t toldEarlierSaving = 0;
  uint64_t toldStillJoining = 0;
  // A record that is not saved: times a bot was told its record is too big to save; that something was stopped
  // because it carries too much; that a thing was left lying because the record would be too big with it; that
  // something was stopped because a save was not taken for another reason; that its things are saved again; and
  // the actions that settled refused after the bot was told one of the two stops.
  uint64_t toldTooBig = 0;
  uint64_t toldTooMuch = 0;
  uint64_t toldTakeRefused = 0;
  uint64_t toldUnsaved = 0;
  uint64_t toldSavedAgain = 0;
  // Times a bot was told something was stopped because it was still crossing to that server (not yet claimed).
  uint64_t toldStillCrossing = 0;
  // Times a bot was told the server's build box for load accounts refused what it did (too far from the ground,
  // or outside the cluster's ranges).
  uint64_t toldOutsideBox = 0;
  // Times a bot was told something was stopped in words this client does not know.
  uint64_t toldStopUnknown = 0;
  uint64_t actRefusedTold = 0;
  uint64_t stuckNow = 0;
  uint64_t stuckTotal = 0;
  // By kind: none (never counted), lava, fire, magma, cactus, berry, powder_snow, drop, water, rise.
  std::array<uint64_t, 10> hazAvoided{};
  uint64_t hazRetreats = 0;
  // `rejoin-rate`: times a bot left to join again, by the moment it left at (standing, after a crossing, after it
  // set something down); bots back in play after it; bots away now; bots that never got back; times a bot that
  // had left was turned away with words before it was back.
  uint64_t rejoinAsked = 0;
  std::array<uint64_t, 3> rejoinMoment{};
  uint64_t rejoinIn = 0;
  uint64_t rejoinAway = 0;
  uint64_t rejoinFailed = 0;
  uint64_t rejoinTold = 0;
  // For the bots back in play: the milliseconds from the close to being in play, added up and the longest; the
  // same from the moment the bot began to join again (the close plus the time it chose to stay away); and how
  // many of those joins took up to 1 s, 2 s, 5 s, 15 s, 30 s, longer.
  uint64_t rejoinBackMs = 0;
  uint64_t rejoinBackMsMax = 0;
  uint64_t rejoinJoinMs = 0;
  uint64_t rejoinJoinMsMax = 0;
  std::array<uint64_t, 6> rejoinJoinTime{};
  // Times a game was told its player logged in from another place; times a bot was disconnected with words
  // this client does not know.
  uint64_t toldOtherLogin = 0;
  uint64_t toldAwayOther = 0;
  // `second-rate`: second windows opened; that got into the world; that were turned away because a game from
  // before is still being saved, because another is still joining, with other words; that were lost with
  // nothing said, or given up; that were in the world and were ended.
  uint64_t secondAsked = 0;
  uint64_t secondPlayed = 0;
  uint64_t secondToldEarlierSaving = 0;
  uint64_t secondToldStillJoining = 0;
  uint64_t secondToldOther = 0;
  uint64_t secondLost = 0;
  uint64_t secondEnded = 0;
  // The first game of a bot with a second window: ended while the second was open; played on throughout; back in
  // play after the second closed, and never back. And the two faults: the second got into the world and the
  // first was never ended (two games of one account at once); the first was ended and the second never got into
  // the world (neither played).
  uint64_t secondFirstEnded = 0;
  uint64_t secondFirstPlayedOn = 0;
  uint64_t secondFirstBack = 0;
  uint64_t secondFirstFailed = 0;
  uint64_t secondBothPlayed = 0;
  uint64_t secondNeitherPlayed = 0;
  // `giveup-share`: joins a bot that had left gave up before it was in the world.
  uint64_t rejoinGivenUp = 0;
  // What a bot carried when it left against what it carries when it is back (Carried): the same; differing only
  // by what it had under way; differing otherwise; and not compared because an inventory could not be read whole.
  uint64_t carriedSame = 0;
  uint64_t carriedUnderWay = 0;
  uint64_t carriedDiffers = 0;
  uint64_t carriedUnread = 0;
};

// The hazard names in the `stats` keys, by kind (game.hpp's Haz).
inline constexpr const char* kHazardNames[10] = {"none", "lava", "fire", "magma", "cactus", "berry", "powder_snow", "drop", "water", "rise"};

// The role names in the `stats` keys and the `activity` spec, by role number.
inline constexpr const char* kRoleNames[6] = {"idle", "blocks", "fluids", "redstone", "mobs", "items"};

// The `stats` reply, without the newline.
std::string formatStats(const FleetStats& stats);

// Overworld MOTION_BLOCKING heightmap, as ClientboundLevelChunkWithLightPacket sends it.
// 384 blocks of world height pack into 9 bits. The stored value plus the min build height
// (-64) is the feet Y: the first block above the surface. An empty column stores 0.
inline constexpr int kMotionBlockingId = 4;
inline constexpr int kHeightmapBits = 9;
inline constexpr int kHeightmapColumns = 256;
inline constexpr int kHeightmapLongs = 37;  // ceil(256 / (64 / 9))
inline constexpr int kOverworldMinY = -64;
inline constexpr int16_t kNoColumn = static_cast<int16_t>(-32768);

// Feet Y of one local column, or false when `count` is not an overworld heightmap or the
// column has no motion-blocking block.
bool motionColumnFeet(const uint64_t* data, int count, int localX, int localZ, int& feetY);

// One tick toward `feet`. Vanilla gravity downward (0.08, then * 0.98), never past `feet`.
// Upward at most 0.4, the same step the altitude ramp uses.
void approachGround(double& y, double& vy, double feet);

// ChunkPos as FriendlyByteBuf writes it: x in the low 32 bits, z in the high 32.
inline uint64_t chunkKey(int cx, int cz) {
  return static_cast<uint64_t>(static_cast<uint32_t>(cx)) |
         (static_cast<uint64_t>(static_cast<uint32_t>(cz)) << 32);
}

// MOTION_BLOCKING columns from a level-chunk-with-light body (packet id already removed).
struct ChunkGround {
  int x = 0;
  int z = 0;
  std::array<int16_t, kHeightmapColumns> feet{};
  bool ok = false;
};

bool readChunkGround(const uint8_t* body, size_t len, ChunkGround& out);

}  // namespace ckmc
