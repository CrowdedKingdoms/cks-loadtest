// What a bot on the ground does besides walking: it reads the blocks, items and entities
// around it and, by its role, digs and builds, pours and takes up fluids, throws levers and
// lays dust, hits mobs, drops and picks up items. Every action is a packet the game's own
// client sends, and counts as done only when the server shows its effect.

#include "bot.hpp"

#include "buf.hpp"
#include "journal.hpp"
#include "../include/PacketIds.hpp"

#include <algorithm>
#include <cmath>
#include <cstdio>
#include <cstdlib>

namespace ckmc {
namespace {

// Chunks kept per bot. A server forgets a chunk when it leaves the view; past this many
// the bot drops those more than kKeepChunks chunks away by itself.
constexpr size_t kMaxChunks = 1600;
constexpr int kKeepChunks = 18;
// A standing player's eyes above its feet.
constexpr double kEye = 1.62;
// From the eyes to the middle of a block. The server allows 4.5 to the block's box and a
// block more for lag.
constexpr double kReach = 4.0;
// From the eyes to the middle of a mob. The server allows 3 to its box and 3 more.
constexpr double kHitReach = 3.0;
// A block a bare hand breaks in more ticks than this is left alone.
constexpr int kMaxDigTicks = 120;
// A bot held in one place for this many hops breaks the block over its head, when a hand
// can do it in this many ticks (cobblestone is 200).
constexpr int kHeldHops = 3;
constexpr int kMaxEscapeDigTicks = 400;
// After the acknowledgement, how long the effect may take to show: a block in another
// server's chunks is changed there and mirrored back.
constexpr int kAckGraceTicks = 40;
constexpr int kActTimeoutTicks = 100;
// A poured fluid runs this long before the bot takes it up again.
constexpr int kFlowTicks = 20;
constexpr int kHurtWaitTicks = 20;
constexpr int kDropWaitTicks = 30;
// A dropped item can be picked up by its thrower after 40 ticks.
constexpr int kItemPickupTicks = 45;
constexpr int kGoalTicks = 120;
constexpr int kGoalCheckTicks = 10;
constexpr double kMobSeekBlocks = 12.0;
constexpr double kItemSeekBlocks = 8.0;
constexpr size_t kMaxEntities = 512;
constexpr double kFixed = 4096.0;

int64_t toFixed(double v) { return static_cast<int64_t>(std::llround(v * kFixed)); }

bool isAir(uint16_t state) { return state != kUnknownState && (stateFlags(state) & gen::kAir) != 0; }

}  // namespace

// ----- packets -----

void Bot::onChunk(const uint8_t* body, size_t len) {
  if (spec_.path != "wander" && spec_.path != "stand") return;
  if (!world_.addChunk(body, len)) return;
  blockGen_++;
  if (world_.chunks() > kMaxChunks) {
    world_.prune(static_cast<int>(std::floor(x_ / 16.0)), static_cast<int>(std::floor(z_ / 16.0)), kKeepChunks);
  }
}

void Bot::onBlockChange(int x, int y, int z, uint32_t state) {
  world_.setBlock(x, y, z, state);
  // What the bot last saw of the ground around it may no longer be so.
  if (std::fabs(x + 0.5 - x_) < 10.0 && std::fabs(z + 0.5 - z_) < 10.0) blockGen_++;
  if (act_.kind != ActKind::None && act_.result.x == x && act_.result.y == y && act_.result.z == z) act_.told = true;
}

void Bot::onBlockUpdate(const uint8_t* body, size_t len) {
  if (world_.chunks() == 0) return;
  Reader in(body, len);
  BlockPos pos = unpackBlockPos(in.i64());
  uint32_t state = in.var();
  if (in.ok) onBlockChange(pos.x, pos.y, pos.z, state);
}

void Bot::onSectionUpdate(const uint8_t* body, size_t len) {
  if (world_.chunks() == 0) return;
  Reader in(body, len);
  // The section: x in the top 22 bits, z in the next 22, y in the low 20.
  int64_t at = in.i64();
  int sx = static_cast<int>(at >> 42);
  int sz = static_cast<int>((at << 22) >> 42);
  int sy = static_cast<int>((at << 44) >> 44);
  uint32_t count = in.var();
  if (!in.ok || count > 4096) return;
  for (uint32_t i = 0; i < count; i++) {
    // The state id above 12 bits of place in the section: x, z, y, four bits each.
    uint64_t packed = in.varLong();
    if (!in.ok) return;
    auto state = static_cast<uint32_t>(packed >> 12);
    int lx = static_cast<int>((packed >> 8) & 15);
    int lz = static_cast<int>((packed >> 4) & 15);
    int ly = static_cast<int>(packed & 15);
    onBlockChange(sx * 16 + lx, sy * 16 + ly, sz * 16 + lz, state);
  }
}

void Bot::onBlockAck(const uint8_t* body, size_t len) {
  Reader in(body, len);
  uint32_t seq = in.var();
  if (in.ok && static_cast<int>(seq) > acked_) acked_ = static_cast<int>(seq);
}

void Bot::onContainerContent(const uint8_t* body, size_t len) {
  Reader in(body, len);
  uint32_t container = in.var();
  in.var();  // state id
  uint32_t count = in.var();
  if (!in.ok || container != 0 || count > 256) return;
  invWhole_ = true;
  for (uint32_t i = 0; i < count; i++) {
    Stack stack;
    bool whole = readStack(in, stack);
    int slot = menuSlotToInventory(static_cast<int>(i));
    if (slot >= 0) inv_[static_cast<size_t>(slot)] = stack;
    // A stack with a component the bot cannot step over: the slots after it stay as they were.
    if (!whole) {
      invWhole_ = false;
      break;
    }
  }
  // The first inventory the server sends a bot that had left: what it carries now against what it carried then.
  if (carriedPending_ && !spec_.second) checkCarried();
}

void Bot::onContainerSlot(const uint8_t* body, size_t len) {
  Reader in(body, len);
  uint32_t container = in.var();
  in.var();  // state id
  int slot = in.i16();
  if (!in.ok || container != 0) return;
  Stack stack;
  readStack(in, stack);
  int at = menuSlotToInventory(slot);
  if (at >= 0) inv_[static_cast<size_t>(at)] = stack;
}

void Bot::onInventorySlot(const uint8_t* body, size_t len) {
  Reader in(body, len);
  uint32_t slot = in.var();
  if (!in.ok || slot >= static_cast<uint32_t>(kInventorySlots)) return;
  Stack stack;
  readStack(in, stack);
  inv_[slot] = stack;
}

void Bot::onAddEntity(const uint8_t* body, size_t len) {
  Reader in(body, len);
  uint32_t id = in.var();
  in.skip(16);  // uuid
  uint32_t type = in.var();
  double x = in.f64();
  double y = in.f64();
  double z = in.f64();
  if (!in.ok) return;
  const Ids& known = ids();
  bool item = static_cast<int>(type) == known.entityItem;
  bool wanted = (role_ == Role::Mobs && entityIsMob(static_cast<int>(type))) || (role_ == Role::Items && item);
  if (!wanted) return;
  if (ents_.size() >= kMaxEntities && ents_.find(static_cast<int32_t>(id)) == ents_.end()) return;
  Ent ent;
  ent.type = static_cast<int32_t>(type);
  ent.fx = toFixed(x);
  ent.fy = toFixed(y);
  ent.fz = toFixed(z);
  ent.seenTick = ticks_;
  ents_[static_cast<int32_t>(id)] = ent;
  // The item this bot just dropped: the game's leaves its hand a little under its eyes,
  // and the mod's shared drop lies on the ground a step in front of it. An item that
  // appears further off is somebody else's (a block another bot broke).
  if (item && act_.kind == ActKind::Drop && std::hypot(x - x_, z - z_) < 1.6 && y > y_ - 1.0 && y < y_ + kEye + 0.5) {
    finishAct(true);
  }
}

void Bot::onRemoveEntities(const uint8_t* body, size_t len) {
  Reader in(body, len);
  uint32_t count = in.var();
  for (uint32_t i = 0; i < count && in.ok; i++) {
    uint32_t id = in.var();
    if (!in.ok) break;
    auto it = ents_.find(static_cast<int32_t>(id));
    if (it == ents_.end()) continue;
    // An item that goes while the bot stands on it was picked up. The game says who took
    // one of its own (onTakeItem, which has dropped it from this list by now); the mod's
    // shared drops are a hub's and only go.
    if (role_ == Role::Items && it->second.type == ids().entityItem && ticks_ - it->second.seenTick >= kItemPickupTicks &&
        std::hypot(it->second.fx / kFixed - x_, it->second.fz / kFixed - z_) <= 1.6) {
      activityCounters().picked.fetch_add(1, std::memory_order_relaxed);
    }
    ents_.erase(it);
  }
}

void Bot::onMoveEntity(const uint8_t* body, size_t len) {
  Reader in(body, len);
  uint32_t id = in.var();
  if (!in.ok) return;
  auto it = ents_.find(static_cast<int32_t>(id));
  if (it == ents_.end()) return;
  // On-ground in the low bit, then how many steps the move comes in. No steps: one delta.
  uint32_t steps = in.var() >> 1;
  int64_t dx = 0;
  int64_t dy = 0;
  int64_t dz = 0;
  if (steps == 0) {
    dx = in.i16();
    dy = in.i16();
    dz = in.i16();
  } else {
    for (uint32_t i = 0; i < steps && in.ok; i++) {
      in.var();  // ticks
      dx += in.i16();
      dy += in.i16();
      dz += in.i16();
    }
  }
  if (!in.ok) return;
  it->second.fx += dx;
  it->second.fy += dy;
  it->second.fz += dz;
}

void Bot::onEntitySync(const uint8_t* body, size_t len, bool teleport) {
  Reader in(body, len);
  uint32_t id = in.var();
  if (!in.ok) return;
  auto it = ents_.find(static_cast<int32_t>(id));
  if (it == ents_.end()) return;
  double x = 0;
  double y = 0;
  double z = 0;
  if (teleport) {
    x = in.f64();
    y = in.f64();
    z = in.f64();
  } else {
    // A path: 0 is one position, 1 a list of positions with a tick each; the last is where it ends.
    uint32_t kind = in.var();
    if (kind == 0) {
      x = in.f64();
      y = in.f64();
      z = in.f64();
    } else {
      uint32_t n = in.var();
      if (!in.ok || n == 0 || n > 1024) return;
      for (uint32_t i = 0; i < n && in.ok; i++) {
        x = in.f64();
        y = in.f64();
        z = in.f64();
        in.var();
      }
    }
  }
  if (!in.ok) return;
  it->second.fx = toFixed(x);
  it->second.fy = toFixed(y);
  it->second.fz = toFixed(z);
}

void Bot::onTakeItem(const uint8_t* body, size_t len) {
  Reader in(body, len);
  uint32_t item = in.var();
  uint32_t who = in.var();
  if (!in.ok) return;
  ents_.erase(static_cast<int32_t>(item));
  if (haveEntityId_ && static_cast<int32_t>(who) == entityId_ && role_ != Role::Idle) {
    activityCounters().picked.fetch_add(1, std::memory_order_relaxed);
  }
}

void Bot::onHurt(int32_t entity, uint32_t cause) {
  if (act_.kind != ActKind::Hit || entity != act_.entity) return;
  // The mob was hurt, and by this bot: a hit somebody else landed in the same second, a
  // fall or the sun on a zombie is not this bot's hit.
  if (haveEntityId_ && cause != static_cast<uint32_t>(entityId_) + 1) return;
  finishAct(true);
}

void Bot::onSpawnInfo(Reader& in) {
  // 26.4 CommonPlayerSpawnInfo: the dimension type (an id), the dimension's name, the game mode
  // (26.4 removed the 8-byte hashed seed between dimension and game mode).
  in.var();
  std::string_view dimension = in.utf();
  uint32_t mode = in.var();
  if (!in.ok) return;
  creative_ = mode == 1;
  world_.setMinY(dimension == "minecraft:the_nether" || dimension == "minecraft:the_end" ? 0 : kOverworldMinY);
}

// ----- the bot's own state -----

void Bot::clearActivityState() {
  if (act_.kind != ActKind::None) abortAct();
  act_ = Act{};
  ents_.clear();
  for (Stack& s : inv_) s = Stack{};
  held_ = 0;
  goalOn_ = false;
  haveDust_ = false;
  actGiveUpTick_ = -1;
}

void Bot::syncRole() {
  if (actGen_ == shared_->activityGen) return;
  actGen_ = shared_->activityGen;
  // A second window does nothing: it has no role, whatever its account's first game has.
  if (spec_.second) return;
  Role next = roleFor(spec_.name, shared_->activity);
  if (next == role_) return;
  abortAct();
  role_ = next;
  ents_.clear();
  goalOn_ = false;
  haveDust_ = false;
  placeNext_ = false;
  actGiveUpTick_ = -1;
  // The first action comes a random part of an interval from now, so that bots given
  // their roles together do not act together.
  double interval = 1200.0 / std::max(0.1, shared_->actionsPerMinute);
  actNextTick_ = ticks_ + static_cast<int>(interval * rng_.unit());
  say(spec_.name + " role " + roleName(role_));
}

bool Bot::actHolds() const {
  switch (act_.kind) {
    case ActKind::Dig:
    case ActKind::Place:
    case ActKind::Pour:
    case ActKind::Scoop:
    case ActKind::Toggle:
    case ActKind::Dust:
    case ActKind::Undust:
      return true;
    case ActKind::None:
    case ActKind::Hit:
    case ActKind::Drop:
      break;
  }
  return false;
}

void Bot::scheduleNext(bool soon) {
  double interval = 1200.0 / std::max(0.1, shared_->actionsPerMinute);
  if (soon) {
    actNextTick_ = ticks_ + kGoalCheckTicks;
    return;
  }
  // 30% either way, so that two bots never stay in step.
  actNextTick_ = ticks_ + std::max(1, static_cast<int>(interval * rng_.range(0.7, 1.3)));
  actGiveUpTick_ = -1;
}

void Bot::finishAct(bool ok) {
  if (act_.kind == ActKind::None) return;
  ActivityCounters& c = activityCounters();
  auto role = static_cast<size_t>(act_.role);
  // A scoop that was waiting its turn after a pour was never sent.
  bool sent = !(act_.kind == ActKind::Scoop && act_.seq == 0);
  if (sent) {
    if (!act_.escape) (ok ? c.ok[role] : c.refused[role]).fetch_add(1, std::memory_order_relaxed);
    // Refused, and the server said why while it was under way (or just before: it says so every two seconds at
    // the most): stopped by the rule for a record that is not saved, and counted as that beside `refused`.
    if (!ok && !act_.escape && toldStopTick_ >= act_.startTick - kToldStopTicks) counters().actRefusedTold.fetch_add(1, std::memory_order_relaxed);
    static const char* const kWhat[] = {"none", "dig", "place", "pour", "scoop", "toggle", "dust", "undust", "hit", "drop"};
    std::string line = spec_.name + " act " + (act_.escape ? "escape" : roleName(act_.role)) + " " + kWhat[static_cast<size_t>(act_.kind)];
    if (act_.kind == ActKind::Hit) {
      // Which mob, what kind, how far the bot had it from its eyes when it hit, and the
      // blocks the two stood in: a mob over a line from the bot is another server's.
      line += " entity " + std::to_string(act_.entity);
      if (act_.result.x >= 0 && act_.result.x < kEntityCount) line += std::string(" ") + gen::kEntities[act_.result.x].name;
      char more[96];
      std::snprintf(more, sizeof(more), " dist=%.2f mob=%d,%d,%d me=%d,%d,%d", act_.result.y / 100.0, act_.pos.x, act_.pos.y, act_.pos.z,
                    act_.from.x, act_.from.y, act_.from.z);
      line += more;
    } else if (act_.kind != ActKind::Drop) {
      line += " " + std::to_string(act_.result.x) + " " + std::to_string(act_.result.y) + " " + std::to_string(act_.result.z);
    }
    say(line + (ok ? " ok" : " refused"));
  }
  if (act_.kind == ActKind::Dig && act_.stopTick >= 0) {
    // Still digging: tell the server the bot has let go.
    send(pid(SbPlay::PLAYER_ACTION), playerActionBody(kActionAbortDestroy, act_.pos, act_.face, nextSeq()));
  }
  if (ok && act_.kind == ActKind::Dust) {
    haveDust_ = true;
    dust_ = act_.result;
  }
  if (ok && act_.kind == ActKind::Pour && !act_.scoopAfter) {
    // Left to flow. The bot fills its bucket somewhere else, never here.
    left_[leftAt_++ % left_.size()] = act_.result;
    leftCount_ = std::min(leftCount_ + 1, left_.size());
  }
  if (ok && act_.kind == ActKind::Pour && act_.scoopAfter) {
    // Let it run a moment, then take it up: the same hold, a second action.
    Act next;
    next.kind = ActKind::Scoop;
    next.role = act_.role;
    next.pos = act_.result;
    next.result = act_.result;
    next.lava = act_.lava;
    next.startTick = ticks_ + kFlowTicks;
    next.deadline = next.startTick + kActTimeoutTicks;
    act_ = next;
    return;
  }
  act_ = Act{};
}

void Bot::abortAct() {
  if (act_.kind == ActKind::None) return;
  finishAct(false);
  // A pour that was refused leaves no scoop behind; one that was pending is dropped.
  act_ = Act{};
}

void Bot::selectSlot(int slot) {
  if (slot < 0 || slot > 8 || slot == held_) return;
  send(pid(SbPlay::SET_CARRIED_ITEM), carriedItemBody(slot));
  held_ = slot;
}

int Bot::findHotbar(int item) const {
  if (item < 0) return -1;
  if (inv_[static_cast<size_t>(held_)].item == item && inv_[static_cast<size_t>(held_)].count > 0) return held_;
  for (int i = 0; i < 9; i++) {
    if (inv_[static_cast<size_t>(i)].item == item && inv_[static_cast<size_t>(i)].count > 0) return i;
  }
  return -1;
}

int Bot::findHotbarCube() const {
  auto fits = [&](int i) { return inv_[static_cast<size_t>(i)].count > 0 && itemPlacesCube(inv_[static_cast<size_t>(i)].item); };
  if (fits(held_)) return held_;
  for (int i = 0; i < 9; i++) {
    if (fits(i)) return i;
  }
  return -1;
}

int Bot::findFreeHand() const {
  // A hand that does nothing of its own to the block clicked: empty, or an item that
  // neither places a block nor is a bucket.
  const Ids& known = ids();
  auto fits = [&](int i) {
    const Stack& s = inv_[static_cast<size_t>(i)];
    if (s.count <= 0 || s.item < 0) return true;
    if (gen::kItems[s.item].block >= 0) return false;
    return s.item != known.itemBucket && s.item != known.itemWaterBucket && s.item != known.itemLavaBucket;
  };
  if (fits(held_)) return held_;
  for (int i = 0; i < 9; i++) {
    if (fits(i)) return i;
  }
  return -1;
}

bool Bot::inBounds(double x, double z) const {
  const WanderBox& box = activeBox();
  if (box.enabled && !inBox(box, x, z)) return false;
  if (shared_->grid.enabled && gridCell(shared_->grid, x, z) < 0) return false;
  return true;
}

bool Bot::guarded(const BlockPos& pos) const {
  for (const std::vector<BlockPos>& points : shared_->points) {
    for (const BlockPos& p : points) {
      if (std::abs(p.x - pos.x) <= kPointGuardBlocks && std::abs(p.y - pos.y) <= kPointGuardBlocks &&
          std::abs(p.z - pos.z) <= kPointGuardBlocks) {
        return true;
      }
    }
  }
  return false;
}

bool Bot::keptFromRedstone(const BlockPos& pos) const {
  // A place another role's points guard and no redstone point does: a stage that is not the
  // redstone role's to work on (a clock, a ring of pistons). Dust beside its wire would rewire it.
  bool other = false;
  for (size_t role = 0; role < shared_->points.size(); role++) {
    for (const BlockPos& p : shared_->points[role]) {
      if (std::abs(p.x - pos.x) > kPointGuardBlocks || std::abs(p.y - pos.y) > kPointGuardBlocks ||
          std::abs(p.z - pos.z) > kPointGuardBlocks) {
        continue;
      }
      if (role == static_cast<size_t>(Role::Redstone)) return false;
      other = true;
    }
  }
  return other;
}

bool Bot::overMe(int x, int z) const {
  // The column is under the bot's box, or so near that a block set on it would be in it.
  return std::max(std::fabs(x + 0.5 - x_), std::fabs(z + 0.5 - z_)) < 1.31;
}

double Bot::eyeDistance(double x, double y, double z) const {
  double dx = x - x_;
  double dy = y - (y_ + kEye);
  double dz = z - z_;
  return std::sqrt(dx * dx + dy * dy + dz * dz);
}

bool Bot::clearSight(double x, double y, double z) const {
  // Every block the line from the eyes to the point passes through, but the one the point
  // is in, has to be air: the server looks along the same line for what a bucket is used on.
  double ex = x_;
  double ey = y_ + kEye;
  double ez = z_;
  double dist = eyeDistance(x, y, z);
  int steps = std::max(1, static_cast<int>(dist / 0.1));
  int tx = static_cast<int>(std::floor(x));
  int ty = static_cast<int>(std::floor(y));
  int tz = static_cast<int>(std::floor(z));
  for (int i = 1; i < steps; i++) {
    double t = static_cast<double>(i) / steps;
    int bx = static_cast<int>(std::floor(ex + (x - ex) * t));
    int by = static_cast<int>(std::floor(ey + (y - ey) * t));
    int bz = static_cast<int>(std::floor(ez + (z - ez) * t));
    if (bx == tx && by == ty && bz == tz) continue;
    if (!isAir(world_.block(bx, by, bz))) return false;
  }
  return true;
}

void Bot::faceTo(double x, double z) {
  double dx = x - x_;
  double dz = z - z_;
  if (dx == 0.0 && dz == 0.0) return;
  yaw_ = static_cast<float>(std::atan2(-dx, dz) * 180.0 / kPi);
}

// ----- starting an action -----

void Bot::beginDig(const BlockPos& pos, Role role, ActKind kind) {
  act_ = Act{};
  act_.kind = kind;
  act_.role = role;
  act_.pos = pos;
  act_.result = pos;
  act_.before = world_.block(pos);
  act_.startTick = ticks_;
  act_.face = kFaceUp;
  // In creative, and for a block with no hardness, the start is the whole of it.
  int dig = creative_ ? 0 : std::max(0, handDigTicks(act_.before));
  act_.seq = nextSeq();
  send(pid(SbPlay::PLAYER_ACTION), playerActionBody(kActionStartDestroy, pos, act_.face, act_.seq));
  // The server counts the ticks from the start to the stop, and one more.
  if (dig > 0) act_.stopTick = ticks_ + dig + 1;
  act_.deadline = ticks_ + dig + kActTimeoutTicks;
  activityCounters().sent[static_cast<size_t>(role)].fetch_add(1, std::memory_order_relaxed);
  faceTo(pos.x + 0.5, pos.z + 0.5);
}

bool Bot::beginEscapeDig(const BlockPos& pos, int face, int most) {
  uint16_t s = world_.block(pos);
  if (s == kUnknownState || !(stateFlags(s) & gen::kCollides)) return false;
  int dig = creative_ ? 0 : handDigTicks(s);
  if (dig < 0 || dig > most) return false;
  act_ = Act{};
  act_.kind = ActKind::Dig;
  act_.role = role_;
  act_.escape = true;
  act_.pos = pos;
  act_.result = pos;
  act_.before = s;
  act_.startTick = ticks_;
  act_.face = face;
  act_.seq = nextSeq();
  send(pid(SbPlay::PLAYER_ACTION), playerActionBody(kActionStartDestroy, pos, act_.face, act_.seq));
  if (dig > 0) act_.stopTick = ticks_ + dig + 1;
  act_.deadline = ticks_ + dig + kActTimeoutTicks;
  activityCounters().escapes.fetch_add(1, std::memory_order_relaxed);
  faceTo(pos.x + 0.5, pos.z + 0.5);
  return true;
}

void Bot::digOut() {
  heldHops_ = 0;
  // The block over the bot's head, when it is one a hand can break.
  BlockPos lid{static_cast<int>(std::floor(x_)), static_cast<int>(std::floor(y_ + 1.99)), static_cast<int>(std::floor(z_))};
  if (!beginEscapeDig(lid, kFaceDown, kMaxEscapeDigTicks)) return;
  // More than one block deep: the next one goes after one more hop, not three.
  heldHops_ = kHeldHops - 1;
}

void Bot::beginUseOn(ActKind kind, Role role, const BlockPos& pos, int face, const BlockPos& result, float cy) {
  act_ = Act{};
  act_.kind = kind;
  act_.role = role;
  act_.pos = pos;
  act_.result = result;
  act_.before = world_.block(result);
  act_.startTick = ticks_;
  act_.face = face;
  act_.seq = nextSeq();
  act_.deadline = ticks_ + kActTimeoutTicks;
  send(pid(SbPlay::USE_ITEM_ON), useItemOnBody(pos, face, 0.5f, cy, 0.5f, act_.seq));
  activityCounters().sent[static_cast<size_t>(role)].fetch_add(1, std::memory_order_relaxed);
  faceTo(pos.x + 0.5, pos.z + 0.5);
}

void Bot::beginPour(const BlockPos& ground, bool lava, bool scoopAfter) {
  act_ = Act{};
  act_.kind = ActKind::Pour;
  act_.role = Role::Fluids;
  act_.pos = ground;
  act_.result = BlockPos{ground.x, ground.y + 1, ground.z};
  act_.before = world_.block(act_.result);
  act_.startTick = ticks_;
  act_.scoopAfter = scoopAfter;
  act_.lava = lava;
  act_.seq = nextSeq();
  act_.deadline = ticks_ + kActTimeoutTicks;
  float yaw = 0;
  float pitch = 0;
  // The middle of the ground block's top face.
  lookAt(x_, y_ + kEye, z_, ground.x + 0.5, ground.y + 1.0, ground.z + 0.5, yaw, pitch);
  yaw_ = yaw;
  send(pid(SbPlay::USE_ITEM), useItemBody(act_.seq, yaw, pitch));
  activityCounters().sent[static_cast<size_t>(Role::Fluids)].fetch_add(1, std::memory_order_relaxed);
}

void Bot::beginScoop(const BlockPos& source, bool lava) {
  Act next;
  next.kind = ActKind::Scoop;
  next.role = Role::Fluids;
  next.pos = source;
  next.result = source;
  next.before = world_.block(source);
  next.startTick = ticks_;
  next.lava = lava;
  next.seq = nextSeq();
  next.deadline = ticks_ + kActTimeoutTicks;
  act_ = next;
  float yaw = 0;
  float pitch = 0;
  lookAt(x_, y_ + kEye, z_, source.x + 0.5, source.y + 0.4, source.z + 0.5, yaw, pitch);
  yaw_ = yaw;
  send(pid(SbPlay::USE_ITEM), useItemBody(act_.seq, yaw, pitch));
  activityCounters().sent[static_cast<size_t>(Role::Fluids)].fetch_add(1, std::memory_order_relaxed);
}

Bot::Try Bot::startBlocks() {
  bool place = placeNext_;
  int slot = -1;
  if (place) {
    slot = findHotbarCube();
    if (slot < 0) {
      // Nothing to build with: dig next time, which is how a bot comes by blocks.
      placeNext_ = false;
      return Try::NoItem;
    }
  }
  int bx = static_cast<int>(std::floor(x_));
  int bz = static_cast<int>(std::floor(z_));
  auto level = static_cast<int>(std::lround(y_));
  BlockPos pick;
  int seen = 0;
  for (int dx = -3; dx <= 3; dx++) {
    for (int dz = -3; dz <= 3; dz++) {
      int cx = bx + dx;
      int cz = bz + dz;
      if (overMe(cx, cz) || !inBounds(cx + 0.5, cz + 0.5)) continue;
      int f = 0;
      if (!world_.feet(cx, cz, f) || std::abs(f - level) > 2) continue;
      BlockPos top{cx, f - 1, cz};
      if (eyeDistance(cx + 0.5, f - 0.5, cz + 0.5) > kReach || guarded(top)) continue;
      uint16_t s = world_.block(top);
      uint16_t above = world_.block(cx, f, cz);
      if (s == kUnknownState || above == kUnknownState) continue;
      uint16_t flags = stateFlags(s);
      if (!(flags & gen::kFull) || (flags & gen::kBlockEntity)) continue;
      if (place) {
        if (!isAir(above)) continue;
      } else {
        int dig = handDigTicks(s);
        if (dig < 0 || dig > kMaxDigTicks) continue;
        if (stateFlags(above) & (gen::kCollides | gen::kFluid)) continue;
      }
      // One of the candidates, each as likely as the next.
      seen++;
      if (rng_.rangeInt(1, seen) == 1) pick = top;
    }
  }
  if (seen == 0) return Try::NoTarget;
  if (place) {
    selectSlot(slot);
    beginUseOn(ActKind::Place, Role::Blocks, pick, kFaceUp, BlockPos{pick.x, pick.y + 1, pick.z}, 1.0f);
  } else {
    beginDig(pick, Role::Blocks, ActKind::Dig);
  }
  placeNext_ = !place;
  return Try::Started;
}

Bot::Try Bot::startFluids() {
  const Ids& known = ids();
  int water = findHotbar(known.itemWaterBucket);
  int lava = findHotbar(known.itemLavaBucket);
  int empty = findHotbar(known.itemBucket);
  if (water < 0 && lava < 0 && empty < 0) return Try::NoItem;
  int bx = static_cast<int>(std::floor(x_));
  int bz = static_cast<int>(std::floor(z_));
  auto level = static_cast<int>(std::lround(y_));
  if (water >= 0 || lava >= 0) {
    BlockPos pick;
    int seen = 0;
    for (int dx = -3; dx <= 3; dx++) {
      for (int dz = -3; dz <= 3; dz++) {
        int cx = bx + dx;
        int cz = bz + dz;
        // Two blocks off at least: the fluid is not poured at the bot's own feet.
        if (std::max(std::fabs(cx + 0.5 - x_), std::fabs(cz + 0.5 - z_)) < 2.0 || !inBounds(cx + 0.5, cz + 0.5)) continue;
        int f = 0;
        if (!world_.feet(cx, cz, f) || std::abs(f - level) > 1) continue;
        BlockPos top{cx, f - 1, cz};
        if (eyeDistance(cx + 0.5, f, cz + 0.5) > kReach || guarded(top)) continue;
        uint16_t s = world_.block(top);
        if (s == kUnknownState || !(stateFlags(s) & gen::kFull)) continue;
        if (!isAir(world_.block(cx, f, cz)) || !clearSight(cx + 0.5, f, cz + 0.5)) continue;
        seen++;
        if (rng_.rangeInt(1, seen) == 1) pick = top;
      }
    }
    if (seen > 0) {
      bool useLava = lava >= 0 && (water < 0 || (rng_.next() & 1));
      selectSlot(useLava ? lava : water);
      beginPour(pick, useLava, rng_.unit() >= shared_->flowShare);
      return Try::Started;
    }
    if (empty < 0) return Try::NoTarget;
  }
  // An empty bucket: a source in reach, the sea or what an earlier pour left.
  BlockPos pick;
  bool pickLava = false;
  int seen = 0;
  for (int dx = -3; dx <= 3; dx++) {
    for (int dz = -3; dz <= 3; dz++) {
      for (int dy = -2; dy <= 1; dy++) {
        BlockPos at{bx + dx, level + dy, bz + dz};
        if (!inBounds(at.x + 0.5, at.z + 0.5) || guarded(at)) continue;
        uint16_t s = world_.block(at);
        if (s == kUnknownState || !(stateFlags(s) & gen::kSource)) continue;
        if (std::find(left_.begin(), left_.begin() + static_cast<long>(leftCount_), at) != left_.begin() + static_cast<long>(leftCount_)) continue;
        if (eyeDistance(at.x + 0.5, at.y + 0.4, at.z + 0.5) > kReach || !clearSight(at.x + 0.5, at.y + 0.4, at.z + 0.5)) continue;
        seen++;
        if (rng_.rangeInt(1, seen) == 1) {
          pick = at;
          pickLava = blockOfState(s) == known.lavaBlock;
        }
      }
    }
  }
  if (seen == 0) return Try::NoTarget;
  selectSlot(empty);
  beginScoop(pick, pickLava);
  return Try::Started;
}

Bot::Try Bot::startRedstone() {
  const Ids& known = ids();
  const std::vector<BlockPos>& points = shared_->points[static_cast<size_t>(Role::Redstone)];
  if (pointsGen_ != shared_->pointsGen) {
    pointsGen_ = shared_->pointsGen;
    pointUsed_.assign(points.size(), -1000000);
  }
  int bx = static_cast<int>(std::floor(x_));
  int bz = static_cast<int>(std::floor(z_));
  auto level = static_cast<int>(std::lround(y_));

  // What can be thrown: the operator's points in reach, and the levers and buttons seen.
  BlockPos toggle;
  int toggles = 0;
  int point = -1;
  for (size_t i = 0; i < points.size(); i++) {
    const BlockPos& p = points[i];
    if (eyeDistance(p.x + 0.5, p.y + 0.5, p.z + 0.5) > kReach || !inBounds(p.x + 0.5, p.z + 0.5)) continue;
    // The one this bot used longest ago.
    if (point < 0 || pointUsed_[i] < pointUsed_[static_cast<size_t>(point)]) point = static_cast<int>(i);
  }
  BlockPos wire;
  int wires = 0;
  for (int dx = -4; dx <= 4; dx++) {
    for (int dz = -4; dz <= 4; dz++) {
      for (int dy = -2; dy <= 3; dy++) {
        BlockPos at{bx + dx, level + dy, bz + dz};
        uint16_t s = world_.block(at);
        if (s == kUnknownState || isAir(s)) continue;
        int b = blockOfState(s);
        if (b < 0 || !inBounds(at.x + 0.5, at.z + 0.5)) continue;
        bool redstonePart = b == known.leverBlock || known.button[static_cast<size_t>(b)] || b == known.wireBlock;
        if (redstonePart && keptFromRedstone(at)) continue;
        if (b == known.leverBlock || known.button[static_cast<size_t>(b)]) {
          if (eyeDistance(at.x + 0.5, at.y + 0.5, at.z + 0.5) > kReach) continue;
          toggles++;
          if (rng_.rangeInt(1, toggles) == 1) toggle = at;
        } else if (b == known.wireBlock) {
          wires++;
          if (rng_.rangeInt(1, wires) == 1) wire = at;
        }
      }
    }
  }
  bool canUndust = haveDust_ && blockOfState(world_.block(dust_)) == known.wireBlock &&
                   eyeDistance(dust_.x + 0.5, dust_.y + 0.5, dust_.z + 0.5) <= kReach;
  // A place for dust: beside a wire that is there, on a whole block, in the air.
  BlockPos dustOn;
  bool canDust = false;
  if (wires > 0 && !canUndust) {
    static const int kSide[4][2] = {{1, 0}, {-1, 0}, {0, 1}, {0, -1}};
    int from = rng_.rangeInt(0, 3);
    for (int i = 0; i < 4 && !canDust; i++) {
      const int* side = kSide[(from + i) % 4];
      BlockPos at{wire.x + side[0], wire.y, wire.z + side[1]};
      BlockPos below{at.x, at.y - 1, at.z};
      uint16_t under = world_.block(below);
      if (overMe(at.x, at.z) || !inBounds(at.x + 0.5, at.z + 0.5) || !isAir(world_.block(at))) continue;
      if (keptFromRedstone(at)) continue;
      if (under == kUnknownState || !(stateFlags(under) & gen::kFull)) continue;
      if (eyeDistance(at.x + 0.5, at.y, at.z + 0.5) > kReach) continue;
      dustOn = below;
      canDust = true;
    }
  }
  int options = (point >= 0 ? 1 : 0) + (toggles > 0 ? 1 : 0) + (canUndust ? 1 : 0) + (canDust ? 1 : 0);
  if (options == 0) return Try::NoTarget;
  int choice = rng_.rangeInt(1, options);
  if (point >= 0 && --choice == 0) {
    int hand = findFreeHand();
    if (hand < 0) return Try::NoItem;
    selectSlot(hand);
    const BlockPos& p = points[static_cast<size_t>(point)];
    pointUsed_[static_cast<size_t>(point)] = ticks_;
    beginUseOn(ActKind::Toggle, Role::Redstone, p, kFaceUp, p, 0.5f);
    return Try::Started;
  }
  if (toggles > 0 && --choice == 0) {
    int hand = findFreeHand();
    if (hand < 0) return Try::NoItem;
    selectSlot(hand);
    beginUseOn(ActKind::Toggle, Role::Redstone, toggle, kFaceUp, toggle, 0.5f);
    return Try::Started;
  }
  if (canUndust && --choice == 0) {
    haveDust_ = false;
    beginDig(dust_, Role::Redstone, ActKind::Undust);
    return Try::Started;
  }
  int slot = findHotbar(known.itemRedstone);
  if (slot < 0) return Try::NoItem;
  selectSlot(slot);
  beginUseOn(ActKind::Dust, Role::Redstone, dustOn, kFaceUp, BlockPos{dustOn.x, dustOn.y + 1, dustOn.z}, 1.0f);
  return Try::Started;
}

Bot::Try Bot::startMobs() {
  int32_t best = -1;
  double bestDist = 1e9;
  bool any = false;
  for (const auto& kv : ents_) {
    const Ent& e = kv.second;
    double ex = e.fx / kFixed;
    double ey = e.fy / kFixed + gen::kEntities[e.type].height * 0.5;
    double ez = e.fz / kFixed;
    if (!inBounds(ex, ez)) continue;
    if (std::hypot(ex - x_, ez - z_) <= kMobSeekBlocks) any = true;
    double d = eyeDistance(ex, ey, ez);
    if (d < bestDist) {
      bestDist = d;
      best = kv.first;
    }
  }
  if (best < 0 || bestDist > kHitReach) return any ? Try::Wait : Try::NoTarget;
  const Ent& e = ents_[best];
  faceTo(e.fx / kFixed, e.fz / kFixed);
  act_ = Act{};
  act_.kind = ActKind::Hit;
  act_.role = Role::Mobs;
  act_.entity = best;
  // For the bot's line: the kind of mob, and the distance in hundredths of a block.
  act_.result = BlockPos{e.type, static_cast<int>(std::lround(bestDist * 100.0)), 0};
  act_.pos = BlockPos{static_cast<int>(std::floor(e.fx / kFixed)), static_cast<int>(std::floor(e.fy / kFixed)), static_cast<int>(std::floor(e.fz / kFixed))};
  act_.from = BlockPos{static_cast<int>(std::floor(x_)), static_cast<int>(std::floor(y_ + 1e-6)), static_cast<int>(std::floor(z_))};
  act_.startTick = ticks_;
  act_.deadline = ticks_ + kHurtWaitTicks;
  // The hit first: the swing that follows it resets how hard the next one lands.
  send(pid(SbPlay::ATTACK), attackBody(best));
  sendEmpty(pid(SbPlay::PUNCH));
  goalOn_ = false;
  activityCounters().sent[static_cast<size_t>(Role::Mobs)].fetch_add(1, std::memory_order_relaxed);
  return Try::Started;
}

Bot::Try Bot::startItems() {
  // The next slot of the hotbar that holds something, so the hand changes as the bot goes.
  int slot = -1;
  for (int i = 1; i <= 9; i++) {
    int at = (held_ + i) % 9;
    if (inv_[static_cast<size_t>(at)].count > 0 && inv_[static_cast<size_t>(at)].item >= 0) {
      slot = at;
      break;
    }
  }
  if (slot < 0) return Try::NoItem;
  selectSlot(slot);
  act_ = Act{};
  act_.kind = ActKind::Drop;
  act_.role = Role::Items;
  act_.startTick = ticks_;
  act_.deadline = ticks_ + kDropWaitTicks;
  // One item of the stack in the hand. The server takes it without telling the bot's inventory.
  send(pid(SbPlay::PLAYER_ACTION), playerActionBody(kActionDropItem, BlockPos{0, 0, 0}, kFaceDown, 0));
  Stack& s = inv_[static_cast<size_t>(slot)];
  if (--s.count <= 0) s = Stack{};
  activityCounters().sent[static_cast<size_t>(Role::Items)].fetch_add(1, std::memory_order_relaxed);
  return Try::Started;
}

Bot::Try Bot::tryStart() {
  switch (role_) {
    case Role::Blocks:
      // Digging while the feet are not on the ground is five times slower on the server.
      if (!saidOnGround_) return Try::Wait;
      return startBlocks();
    case Role::Fluids:
      return startFluids();
    case Role::Redstone:
      return startRedstone();
    case Role::Mobs:
      return startMobs();
    case Role::Items:
      return startItems();
    case Role::Idle:
      break;
  }
  return Try::NoTarget;
}

// ----- settling an action -----

void Bot::settleAct() {
  uint16_t now = world_.block(act_.result);
  bool known = now != kUnknownState;
  uint16_t flags = known ? stateFlags(now) : static_cast<uint16_t>(0);
  switch (act_.kind) {
    case ActKind::Dig:
    case ActKind::Undust:
      if (known && now != act_.before && !(flags & gen::kCollides) && blockOfState(now) != blockOfState(act_.before)) {
        // Gone. Before the bot said it was broken, somebody else broke it.
        finishAct(act_.stopTick < 0);
        return;
      }
      if (act_.stopTick >= 0) {
        if (ticks_ < act_.stopTick) return;
        act_.seq = nextSeq();
        act_.stopTick = -1;
        send(pid(SbPlay::PLAYER_ACTION), playerActionBody(kActionStopDestroy, act_.pos, act_.face, act_.seq));
        return;
      }
      break;
    case ActKind::Place:
    case ActKind::Dust:
      // The stack in the hand is one smaller: the server says so itself.
      if (known && now != act_.before && !(flags & gen::kAir)) {
        finishAct(true);
        return;
      }
      break;
    case ActKind::Pour:
      if (known && (flags & gen::kFluid)) {
        finishAct(true);
        return;
      }
      break;
    case ActKind::Scoop:
      if (act_.seq == 0) {
        // Waiting to take up what the bot poured: once it has run, with the bucket empty again.
        if (ticks_ > act_.deadline) {
          act_ = Act{};
          return;
        }
        if (ticks_ < act_.startTick || inv_[static_cast<size_t>(held_)].item != ids().itemBucket) return;
        beginScoop(act_.result, act_.lava);
        return;
      }
      if (known && !(flags & gen::kSource)) {
        finishAct(true);
        return;
      }
      break;
    case ActKind::Toggle:
      if (act_.before != kUnknownState) {
        if (known && now != act_.before) {
          finishAct(true);
          return;
        }
      } else if (act_.told && acked_ >= act_.seq) {
        // A block the bot does not keep: the server took the click and sent the block again.
        finishAct(true);
        return;
      }
      break;
    case ActKind::Hit:
    case ActKind::Drop:
    case ActKind::None:
      break;
  }
  if (act_.seq > 0 && acked_ >= act_.seq) {
    if (act_.ackTick < 0) act_.ackTick = ticks_;
    if (ticks_ - act_.ackTick > kAckGraceTicks) {
      finishAct(false);
      return;
    }
  }
  if (ticks_ > act_.deadline) finishAct(false);
}

void Bot::updateGoal() {
  goalCheckTick_ = ticks_ + kGoalCheckTicks;
  const Ids& known = ids();
  bool items = role_ == Role::Items;
  // A mob only when a hit is due; an item whenever one lies near that can be picked up.
  if (!items && ticks_ < actNextTick_) return;
  double best = items ? kItemSeekBlocks : kMobSeekBlocks;
  int32_t pick = -1;
  for (const auto& kv : ents_) {
    const Ent& e = kv.second;
    if (items != (e.type == known.entityItem)) continue;
    if (items && ticks_ - e.seenTick < kItemPickupTicks) continue;
    double ex = e.fx / kFixed;
    double ez = e.fz / kFixed;
    if (!inBounds(ex, ez) || std::fabs(e.fy / kFixed - y_) > 3.0) continue;
    double d = std::hypot(ex - x_, ez - z_);
    if (d < best) {
      best = d;
      pick = kv.first;
    }
  }
  if (pick < 0) return;
  const Ent& e = ents_[pick];
  if (items && best < 0.5) {
    // Standing on it and it is still there: the inventory has no room for it, or the server leaves it lying
    // because the bot's record is not saved or would be too big with it (it then says so: toldInPlay). Leave it.
    ents_.erase(pick);
    goalOn_ = false;
    return;
  }
  goalOn_ = true;
  goalX_ = e.fx / kFixed;
  goalZ_ = e.fz / kFixed;
  goalUntilTick_ = ticks_ + kGoalTicks;
}

void Bot::tickActivity() {
  syncRole();
  if (!groundStand()) {
    // Flying (a rally, an altitude): the activities wait.
    if (act_.kind != ActKind::None) abortAct();
    goalOn_ = false;
    return;
  }
  if (act_.kind != ActKind::None) {
    settleAct();
    return;
  }
  // Put back at one spot again and again: the way out (bot_hazards.cpp) has the hands.
  if (stuckStage_ != 0) return;
  // Three hops and still in the same place: something is over the bot's head.
  if (heldHops_ >= kHeldHops) {
    digOut();
    return;
  }
  if (role_ == Role::Idle) return;
  if (tracksEntities() && ticks_ >= goalCheckTick_) updateGoal();
  if (ticks_ < actNextTick_) return;
  // Only from a rest: not while rising, falling, hopping or being put back.
  if (!atRest_ || liftTicks_ > 0 || coverTicks_ > 0 || jumpUnstick_ > 0 || wanderSettle_ > 0) return;
  ActivityCounters& c = activityCounters();
  switch (tryStart()) {
    case Try::Started:
      scheduleNext(false);
      // A hit and a drop do not hold the bot; what holds it runs to its end first.
      return;
    case Try::NoItem:
      c.skippedNoItem.fetch_add(1, std::memory_order_relaxed);
      scheduleNext(false);
      return;
    case Try::NoTarget:
    case Try::Wait:
      // Nothing in reach yet. Look again shortly, and give the turn up after an interval.
      if (actGiveUpTick_ < 0) {
        actGiveUpTick_ = ticks_ + static_cast<int>(1200.0 / std::max(0.1, shared_->actionsPerMinute));
      }
      if (ticks_ >= actGiveUpTick_) {
        c.skippedNoTarget.fetch_add(1, std::memory_order_relaxed);
        scheduleNext(false);
      } else {
        scheduleNext(true);
      }
      return;
  }
}

}  // namespace ckmc
