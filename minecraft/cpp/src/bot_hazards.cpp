// What keeps a walking bot alive and moving: it looks at the ground ahead before each
// step and keeps off what a player would (lava, fire, magma, cactus, sweet berries, powder
// snow, a long drop, water it could not get out of), steps back when the world hurts it,
// and knows when the server keeps putting it back at one spot and works its way out.

#include "bot.hpp"

#include "../include/PacketIds.hpp"

#include <algorithm>
#include <cmath>

namespace ckmc {
namespace {

// After a refused step the bot walks another way for this long.
constexpr int kAvoidTicks = 40;
// Refused on every side: it stands this long before it looks again.
constexpr int kHazTurnsMax = 8;
constexpr int kHazHoldTicks = 40;
// Boxed in by drops: for a minute the bot was never more than this many blocks from the
// first drop it met, and met this many or more with no more than kBoxedInGapTicks between
// two (the top of a tree, which the heightmap walks a bot onto; a pillar). A bot at a
// cliff's edge follows it or turns back and gets further than that. The bot then has
// kBoxedInTicks to take a drop of no more than kBoxedInDrop blocks, which costs it health
// and not its life. With `rise` set, a rise it would not go up counts as a drop does (a
// pit, the foot of a wall under a ledge), and it may then go up one of that height.
constexpr int kBoxedInDrops = 4;
constexpr double kBoxedInBlocks = 8.0;
constexpr int kBoxedInAfterTicks = 1200;
constexpr int kBoxedInGapTicks = 400;
constexpr int kBoxedInTicks = 200;
constexpr double kBoxedInDrop = 10.0;
constexpr int kBoxedInFallTicks = 100;
// The trail: a place every few ticks, and how long the bot walks back along it.
constexpr int kTrailTicks = 5;
constexpr int kRetreatTicks = 40;
constexpr double kRetreatStep = 0.2;
// Its own fall hurt it: nothing to step back from.
constexpr int kLandedTicks = 10;
// Held: this many put-backs within this long, none further than kHeldBlocks from the first.
constexpr int kHeldPutBacks = 20;
constexpr int kHeldWindowTicks = 200;
constexpr double kHeldBlocks = 2.0;
// Free: this far from the spot, and left alone for a second.
constexpr double kFreeBlocks = 3.0;
constexpr int kFreeTicks = 20;
// The ways out, in order, and how long each is given.
constexpr int kStageTurn = 1;
constexpr int kStageJump = 2;
constexpr int kStageDig = 3;
constexpr int kStageAsk = 4;
constexpr int kStageJoined = 5;
constexpr int kStuckLegTicks = 30;
constexpr int kStuckLegs = 4;
constexpr int kStuckDigWalkTicks = 40;
constexpr int kStuckDigsPerWay = 4;
constexpr int kMaxStuckDigTicks = 400;
constexpr int kAskTicks = 200;
constexpr int kJoinedTicks = 240;
constexpr int kAskAgainTicks = 600;
constexpr int kJumpTicks = 12;

float yawOf(double dx, double dz) {
  if (dx == 0.0 && dz == 0.0) return -90.f;
  return static_cast<float>(std::atan2(-dx, dz) * 180.0 / kPi);
}

const char* stageName(int stage) {
  switch (stage) {
    case kStageTurn:
      return "turn";
    case kStageJump:
      return "jump";
    case kStageDig:
      return "dig";
    case kStageAsk:
      return "wait";
    case kStageJoined:
      return "rejoin";
    default:
      return "none";
  }
}

}  // namespace

// ----- the ground ahead -----

Haz Bot::lookAhead(double nx, double nz, double feet, double restedAt, bool cover) {
  int f = static_cast<int>(std::floor(feet + 1e-6));
  const CellLook& ahead = lookCell(world_, lookAhead_, static_cast<int>(std::floor(nx)), static_cast<int>(std::floor(nz)), f, blockGen_);
  Haz what = stepHazard(world_, ahead, x_, z_, nx, nz, feet, restedAt, cover, shared_->maxRise);
  if (takingDrop_ && ticks_ - takingDropTick_ > kBoxedInFallTicks) takingDrop_ = false;
  if (takingRise_ && ticks_ - takingRiseTick_ > kBoxedInFallTicks) takingRise_ = false;
  if (what == Haz::Rise && feet - restedAt <= kBoxedInDrop && (takingRise_ || ticks_ < takeDropUntil_)) {
    // Boxed in by rises and drops (a pit, a ledge under a wall): up the one in front, as it
    // goes down a drop it would not else take, and on until it stands on it.
    if (!takingRise_) {
      takingRise_ = true;
      takingRiseTick_ = ticks_;
      takeDropUntil_ = 0;
      dropAreaCount_ = 0;
      say(spec_.name + " boxed in by rises, takes one of " + std::to_string(static_cast<int>(std::lround(feet - restedAt))));
    }
    return Haz::None;
  }
  if (what == Haz::Drop && restedAt - feet <= kBoxedInDrop && (takingDrop_ || ticks_ < takeDropUntil_)) {
    // Boxed in by drops (a treetop, a pillar): down the one in front, which it will
    // survive, and on until it has landed.
    if (!takingDrop_) {
      takingDrop_ = true;
      takingDropTick_ = ticks_;
      takeDropUntil_ = 0;
      dropAreaCount_ = 0;
      say(spec_.name + " boxed in by drops, takes one of " + std::to_string(static_cast<int>(std::lround(restedAt - feet))));
    }
    return Haz::None;
  }
  if (what != Haz::Water) return what;
  // Water over its head and no ground near to climb out on. A bot that is in such water
  // already swims on: it cannot be worse off.
  double here = restedAt != kNotResting ? restedAt : feet;
  const CellLook& now = lookCell(world_, lookHere_, static_cast<int>(std::floor(x_)), static_cast<int>(std::floor(z_)),
                                 static_cast<int>(std::floor(here + 1e-6)), blockGen_);
  return now.deep ? Haz::None : Haz::Water;
}

void Bot::noteDrop() {
  // Somewhere else, or back after a while away: the count starts again here.
  if (dropAreaCount_ == 0 || std::hypot(x_ - dropAreaX_, z_ - dropAreaZ_) > kBoxedInBlocks || ticks_ - dropLastTick_ > kBoxedInGapTicks) {
    dropAreaX_ = x_;
    dropAreaZ_ = z_;
    dropAreaCount_ = 0;
    dropAreaTick_ = ticks_;
  }
  dropLastTick_ = ticks_;
  if (++dropAreaCount_ >= kBoxedInDrops && ticks_ - dropAreaTick_ >= kBoxedInAfterTicks) takeDropUntil_ = ticks_ + kBoxedInTicks;
}

void Bot::refuseStep(Haz what, double dx, double dz) {
  if (hazTurns_ == 0) {
    if (what == Haz::Drop || what == Haz::Rise) noteDrop();
    // One for each time the bot comes up to something, not one for each tick it looks.
    counters().hazAvoided[static_cast<size_t>(what)].fetch_add(1, std::memory_order_relaxed);
    avoidSign_ = (rng_.next() & 1) ? 1.0 : -1.0;
    if (ticks_ - lastHazLogTick_ >= 100) {
      lastHazLogTick_ = ticks_;
      say(spec_.name + " keeps off " + kHazNames[static_cast<size_t>(what)] + " at " + std::to_string(static_cast<int>(std::floor(x_ + dx))) +
          " " + std::to_string(static_cast<int>(std::floor(z_ + dz))));
    }
  }
  hazTurns_++;
  goalOn_ = false;
  if (hazTurns_ > kHazTurnsMax) {
    // Harm on every side: stand a while, then look round again.
    if (what == Haz::Drop || what == Haz::Rise) noteDrop();
    hazHoldTicks_ = kHazHoldTicks;
    hazTurns_ = 1;
    avoidTicks_ = 0;
    return;
  }
  // A quarter turn to one side first, then an eighth more each time that way is no good.
  double turn = hazTurns_ == 1 ? kPi / 2.0 : kPi / 4.0;
  walkHeading(std::atan2(dz, dx) + avoidSign_ * turn, kAvoidTicks);
}

void Bot::walkHeading(double radians, int ticks) {
  avoidHeading_ = radians;
  avoidTicks_ = ticks;
}

void Bot::adoptHeading(double radians) {
  double h = std::fmod(radians, 2.0 * kPi);
  if (h < 0) h += 2.0 * kPi;
  wander_.heading = h;
  wander_.hold = rng_.rangeInt(kWanderHoldMinTicks, kWanderHoldMaxTicks);
  javaWander_.yaw = yawOf(std::cos(h), std::sin(h));
  javaWander_.legTicks = 160 + rng_.rangeInt(0, 239);
}

// ----- stepping back -----

void Bot::noteTrail() {
  if (ticks_ - trailTick_ < kTrailTicks) return;
  // Walked away from where it met drops: it is not boxed in by them.
  if (dropAreaCount_ > 0 && std::hypot(x_ - dropAreaX_, z_ - dropAreaZ_) > kBoxedInBlocks) dropAreaCount_ = 0;
  if (trailCount_ > 0) {
    auto last = static_cast<size_t>((trailAt_ + kTrail - 1) % kTrail);
    if (std::hypot(x_ - trailX_[last], z_ - trailZ_[last]) < 0.5) return;
  }
  trailTick_ = ticks_;
  trailX_[static_cast<size_t>(trailAt_)] = x_;
  trailZ_[static_cast<size_t>(trailAt_)] = z_;
  trailAt_ = (trailAt_ + 1) % kTrail;
  trailCount_ = std::min(trailCount_ + 1, kTrail);
}

void Bot::onHurtByWorld() {
  if (!placed_ || !groundStand() || !shared_->hazardsOn || standsStill()) return;
  if (retreatTicks_ > 0 || stuckStage_ != 0) return;
  if (ticks_ - lastHardLandTick_ <= kLandedTicks) return;
  // Something harmful right here (it was put down in it, or it came to the bot): straight
  // away from it, wherever the bot came from.
  const CellLook& here = lookCell(world_, lookHere_, static_cast<int>(std::floor(x_)), static_cast<int>(std::floor(z_)),
                                  static_cast<int>(std::floor(y_ + 1e-6)), blockGen_);
  if (here.n > 0) {
    double hx = 0;
    double hz = 0;
    for (size_t i = 0; i < static_cast<size_t>(here.n); i++) {
      hx += here.x + here.ox[i] + 0.5;
      hz += here.z + here.oz[i] + 0.5;
    }
    hx /= here.n;
    hz /= here.n;
    // In the middle of it there is no away: the way it is walking is as good as any.
    if (std::hypot(x_ - hx, z_ - hz) > 0.05) walkHeading(std::atan2(z_ - hz, x_ - hx), kRetreatTicks);
    goalOn_ = false;
    if (actHolds()) abortAct();
    counters().hazRetreats.fetch_add(1, std::memory_order_relaxed);
    say(spec_.name + " hurt, steps away");
    return;
  }
  // Nothing the bot can see: back the way it came, where it was not being hurt.
  if (trailCount_ == 0) return;
  retreatTicks_ = kRetreatTicks;
  avoidTicks_ = 0;
  goalOn_ = false;
  if (actHolds()) abortAct();
  counters().hazRetreats.fetch_add(1, std::memory_order_relaxed);
  say(spec_.name + " hurt, steps back");
}

bool Bot::retreatStep(double step, double& dx, double& dz) {
  if (retreatTicks_ <= 0) return false;
  retreatTicks_--;
  while (trailCount_ > 0) {
    auto last = static_cast<size_t>((trailAt_ + kTrail - 1) % kTrail);
    double tx = trailX_[last] - x_;
    double tz = trailZ_[last] - z_;
    double dist = std::hypot(tx, tz);
    if (dist < 0.3) {
      // There: on to the place before it.
      trailAt_ = static_cast<int>(last);
      trailCount_--;
      continue;
    }
    double len = std::min(std::max(step, kRetreatStep), dist);
    dx = tx / dist * len;
    dz = tz / dist * len;
    retreatHeading_ = std::atan2(dz, dx);
    if (retreatTicks_ == 0) adoptHeading(retreatHeading_);
    return true;
  }
  // The trail is used up: on the way it was going back.
  retreatTicks_ = 0;
  adoptHeading(retreatHeading_);
  return false;
}

// ----- held in one place -----

void Bot::notePutBack(double x, double y, double z) {
  lastPutBackTick_ = ticks_;
  if (stuckStage_ != 0) {
    // Moved by someone (the tooling's teleport), or by its own rejoin.
    if (std::hypot(x - heldX_, z - heldZ_) > kFreeBlocks || std::fabs(y - heldY_) > kFreeBlocks) leaveStuck("moved");
    return;
  }
  if (!heldSet_ || ticks_ - heldSinceTick_ > kHeldWindowTicks || std::hypot(x - heldX_, z - heldZ_) > kHeldBlocks ||
      std::fabs(y - heldY_) > kHeldBlocks) {
    heldSet_ = true;
    heldX_ = x;
    heldY_ = y;
    heldZ_ = z;
    heldCount_ = 1;
    heldSinceTick_ = ticks_;
    return;
  }
  if (++heldCount_ >= kHeldPutBacks) enterStuck();
}

void Bot::enterStuck() {
  if (stuckStage_ != 0) return;
  counters().stuckTotal.fetch_add(1, std::memory_order_relaxed);
  counters().stuckNow.fetch_add(1, std::memory_order_relaxed);
  say(spec_.name + " stuck at " + std::to_string(static_cast<int>(std::floor(heldX_))) + " " + std::to_string(static_cast<int>(std::floor(heldY_))) +
      " " + std::to_string(static_cast<int>(std::floor(heldZ_))) + " (" + std::to_string(heldCount_) + " put-backs in " +
      std::to_string(ticks_ - heldSinceTick_) + " ticks)");
  if (act_.kind != ActKind::None) abortAct();
  goalOn_ = false;
  retreatTicks_ = 0;
  stuckRejoined_ = false;
  stuckStage(kStageTurn);
}

void Bot::stuckStage(int stage) {
  stuckStage_ = stage;
  stuckStageTick_ = ticks_;
  stuckStep_ = 0;
  stuckDigs_ = 0;
  stuckWalkUntil_ = 0;
  if (view_) view_->stuck.store(false, std::memory_order_relaxed);
  if (stage == kStageAsk) {
    if (view_) {
      view_->stuckX.store(static_cast<int32_t>(std::floor(x_)), std::memory_order_relaxed);
      view_->stuckY.store(static_cast<int32_t>(std::floor(y_ + 1e-6)), std::memory_order_relaxed);
      view_->stuckZ.store(static_cast<int32_t>(std::floor(z_)), std::memory_order_relaxed);
      view_->stuck.store(true, std::memory_order_release);
    }
    say(spec_.name + " stuck: asks to be moved from " + std::to_string(static_cast<int>(std::floor(x_))) + " " +
        std::to_string(static_cast<int>(std::floor(y_ + 1e-6))) + " " + std::to_string(static_cast<int>(std::floor(z_))));
  } else if (stage != 0) {
    say(spec_.name + " stuck: " + stageName(stage));
  }
}

void Bot::leaveStuck(const char* how) {
  if (stuckStage_ == 0) return;
  stuckStage_ = 0;
  heldSet_ = false;
  stuckRejoined_ = false;
  if (view_) view_->stuck.store(false, std::memory_order_relaxed);
  counters().stuckNow.fetch_sub(1, std::memory_order_relaxed);
  say(spec_.name + " free: " + how);
}

bool Bot::digToward(int dxCell, int dzCell) {
  if (stuckDigs_ >= kStuckDigsPerWay) return false;
  int bx = static_cast<int>(std::floor(x_));
  int by = static_cast<int>(std::floor(y_ + 1e-6));
  int bz = static_cast<int>(std::floor(z_));
  // The block over its head, then the two it would walk through.
  const BlockPos want[3] = {{bx, by + 2, bz}, {bx + dxCell, by + 1, bz + dzCell}, {bx + dxCell, by, bz + dzCell}};
  const int face[3] = {kFaceDown, kFaceUp, kFaceUp};
  for (int i = 0; i < 3; i++) {
    if (beginEscapeDig(want[i], face[i], kMaxStuckDigTicks)) {
      stuckDigs_++;
      return true;
    }
  }
  return false;
}

bool Bot::tickStuck() {
  if (stuckStage_ == 0) return false;
  if ((std::hypot(x_ - heldX_, z_ - heldZ_) > kFreeBlocks || std::fabs(y_ - heldY_) > kFreeBlocks) &&
      ticks_ - lastPutBackTick_ > kFreeTicks) {
    leaveStuck(stageName(stuckStage_));
    return false;
  }
  int in = ticks_ - stuckStageTick_;
  switch (stuckStage_) {
    case kStageTurn:
    case kStageJump: {
      // Four ways, a quarter turn apart, the first one back the way it came.
      int leg = in / kStuckLegTicks;
      if (leg >= kStuckLegs) {
        stuckStage(stuckStage_ == kStageTurn ? kStageJump : kStageDig);
        return false;
      }
      if (leg + 1 > stuckStep_) {
        stuckStep_ = leg + 1;
        if (leg == 0) stuckHeading_ = (avoidTicks_ > 0 ? avoidHeading_ : std::atan2(heldZ_ - z_, heldX_ - x_)) + kPi;
        else stuckHeading_ += kPi / 2.0;
        walkHeading(stuckHeading_, kStuckLegTicks);
        if (stuckStage_ == kStageJump) jumpUnstick_ = kJumpTicks;
      }
      return false;
    }
    case kStageDig: {
      if (act_.kind != ActKind::None) return true;
      if (ticks_ < stuckWalkUntil_) return false;
      static const int kDx[4] = {1, 0, -1, 0};
      static const int kDz[4] = {0, 1, 0, -1};
      if (stuckStep_ >= 4) {
        stuckStage(kStageAsk);
        return true;
      }
      if (digToward(kDx[stuckStep_], kDz[stuckStep_])) return true;
      // Nothing more to break that way: walk it.
      walkHeading(std::atan2(static_cast<double>(kDz[stuckStep_]), static_cast<double>(kDx[stuckStep_])), kStuckDigWalkTicks);
      stuckWalkUntil_ = ticks_ + kStuckDigWalkTicks;
      stuckStep_++;
      stuckDigs_ = 0;
      return false;
    }
    case kStageAsk:
      // Stands, sending what a player standing still sends, so that it can be moved.
      if (!stuckRejoined_ && in >= kAskTicks) {
        // Nobody moved it: a fresh login, which sends the bot the world as it is now.
        stuckRejoined_ = true;
        stuckStage(kStageJoined);
        lost("stuck");
        return true;
      }
      if (stuckRejoined_ && in >= kAskAgainTicks) stuckStage(kStageTurn);
      return true;
    case kStageJoined:
      if (in >= kJoinedTicks) {
        stuckStage(kStageAsk);
        return true;
      }
      return false;
    default:
      return false;
  }
}

}  // namespace ckmc
