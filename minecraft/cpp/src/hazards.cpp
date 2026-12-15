#include "hazards.hpp"

#include <algorithm>
#include <cmath>

namespace ckmc {
namespace {
// Half a player's width, as the server measures what it stands on.
constexpr double kReach = 0.3 - 1e-5;
}  // namespace

Haz columnHazard(const World& world, int x, int z, int feet) {
  auto at = [&](int y) {
    uint16_t s = world.block(x, y, z);
    return s == kUnknownState ? Haz::None : hazardOfState(s);
  };
  int top = 0;
  if (world.feet(x, z, top) && top - 1 >= feet - 1 - kHazBelow && top - 1 <= feet + kHazAbove) {
    // What the column ends in (lava, magma, a cactus, powder snow), and what stands on
    // that without being ground (fire, a bush).
    Haz h = at(top - 1);
    if (h != Haz::None) return h;
    h = at(top);
    if (h != Haz::None) return h;
  }
  // What is at the feet and the head whatever the column's top is: lava running down a
  // wall, a cactus taller than the walker.
  for (int y = feet - 1; y <= feet + kHazAbove; y++) {
    Haz h = at(y);
    if (h != Haz::None) return h;
  }
  return Haz::None;
}

bool deepWater(const World& world, int x, int z, int feet) {
  int water = ids().waterBlock;
  for (int y = feet - 1; y >= feet - 2; y--) {
    uint16_t s = world.block(x, y, z);
    if (s == kUnknownState || blockOfState(s) != water) return false;
  }
  return true;
}

bool shoreNear(const World& world, int x, int z, int feet) {
  for (int dz = -kShoreBlocks; dz <= kShoreBlocks; dz++) {
    for (int dx = -kShoreBlocks; dx <= kShoreBlocks; dx++) {
      int top = 0;
      if (!world.feet(x + dx, z + dz, top)) continue;
      // Ground a swimmer gets onto: at the surface, or one block over it.
      if (top > feet + 1 || top < feet) continue;
      uint16_t s = world.block(x + dx, top - 1, z + dz);
      if (s == kUnknownState || (stateFlags(s) & gen::kFluid)) continue;
      if (hazardOfState(s) != Haz::None) continue;
      return true;
    }
  }
  return false;
}

bool overFluid(const World& world, double x, double z, double feet) {
  auto level = static_cast<int>(feet);
  bool any = false;
  for (double dx : {-kReach, kReach}) {
    for (double dz : {-kReach, kReach}) {
      int bx = static_cast<int>(std::floor(x + dx));
      int bz = static_cast<int>(std::floor(z + dz));
      int y = 0;
      if (!world.feet(bx, bz, y) || y != level) continue;
      uint16_t top = world.block(bx, y - 1, bz);
      if (top == kUnknownState || !(stateFlags(top) & gen::kFluid)) return false;
      any = true;
    }
  }
  return any;
}

const CellLook& lookCell(const World& world, CellLook& slot, int cx, int cz, int feet, uint32_t gen) {
  if (slot.set && slot.x == cx && slot.z == cz && slot.feet == feet && slot.gen == gen) return slot;
  slot.set = true;
  slot.x = cx;
  slot.z = cz;
  slot.feet = feet;
  slot.gen = gen;
  slot.n = 0;
  slot.deep = false;
  for (int oz = -1; oz <= 1; oz++) {
    for (int ox = -1; ox <= 1; ox++) {
      Haz h = columnHazard(world, cx + ox, cz + oz, feet);
      if (h == Haz::None) continue;
      auto i = static_cast<size_t>(slot.n++);
      slot.ox[i] = static_cast<int8_t>(ox);
      slot.oz[i] = static_cast<int8_t>(oz);
      slot.kind[i] = h;
    }
  }
  int top = 0;
  if (world.feet(cx, cz, top) && top == feet && deepWater(world, cx, cz, feet)) slot.deep = !shoreNear(world, cx, cz, feet);
  return slot;
}

Haz stepHazard(const World& world, const CellLook& ahead, double x, double z, double nx, double nz, double feet, double restedAt, bool cover,
               double maxRise) {
  if (ahead.n > 0) {
    // How far the walker's box is from a column: 0 when it is over it.
    auto gap = [&](double px, double pz, size_t i) {
      double hx = ahead.x + ahead.ox[i];
      double hz = ahead.z + ahead.oz[i];
      double gx = std::max({hx - (px + kReach), (px - kReach) - (hx + 1.0), 0.0});
      double gz = std::max({hz - (pz + kReach), (pz - kReach) - (hz + 1.0), 0.0});
      return std::hypot(gx, gz);
    };
    double nearNew = 1e9;
    double nearOld = 1e9;
    Haz nearest = Haz::None;
    Haz onto = Haz::None;
    bool inItNow = false;
    for (size_t i = 0; i < static_cast<size_t>(ahead.n); i++) {
      double after = gap(nx, nz, i);
      double before = gap(x, z, i);
      if (before <= 0.0) inItNow = true;
      if (after <= 0.0 && onto == Haz::None) onto = ahead.kind[i];
      if (after < nearNew) {
        nearNew = after;
        nearest = ahead.kind[i];
      }
      nearOld = std::min(nearOld, before);
    }
    // Standing in it already (it spawned there, the lava came to it): any step is the way
    // out. Otherwise never onto it, and never nearer to it than the walker is now.
    if (!inItNow) {
      if (onto != Haz::None) return onto;
      if (nearNew < nearOld - 1e-9) return nearest;
    }
  }
  if (cover) return Haz::None;
  if (restedAt != kNoStand && restedAt - feet > kMaxDrop + 1e-6) return Haz::Drop;
  if (maxRise > 0.0 && restedAt != kNoStand && feet - restedAt > maxRise + 1e-6) return Haz::Rise;
  if (ahead.deep && overFluid(world, nx, nz, feet)) return Haz::Water;
  return Haz::None;
}

}  // namespace ckmc
