#pragma once

#include "game.hpp"
#include "world.hpp"

#include <array>
#include <cstdint>

// The ground ahead of a walking bot, read from the blocks it keeps: what a player would
// not step onto or beside, a drop too long to walk off, water with no way out.
namespace ckmc {

// A drop of more than this many blocks is not walked off.
inline constexpr double kMaxDrop = 3.0;
// `rise`: ground more than so many blocks over where the walker stands is not gone up onto.
// 0, unless set: any rise is. With no limit the ground lets a walker up everywhere and down
// only where a drop is short, and over an hour the walkers of a grid end on its high ground
// (2026-12-01: 348 of 462 ended more than five blocks higher than they began, 31 lower).
inline constexpr double kNoRiseLimit = 0.0;
// A harmful block counts when it is this far under the feet at the end of a step (a pool
// at the foot of a bank) or this far over them (at the head).
inline constexpr int kHazBelow = 3;
inline constexpr int kHazAbove = 1;
// How far a walker looks from deep water for ground it could climb out on.
inline constexpr int kShoreBlocks = 6;
// The height a walker stands at when it does not stand.
inline constexpr double kNoStand = -1e9;

// What stands in and around one block column that a walker keeps off: looked up once for
// the column a step ends in, and again when a block near the walker changes.
struct CellLook {
  bool set = false;
  int x = 0;
  int z = 0;
  int feet = 0;
  uint32_t gen = 0;
  // The harmful columns among the nine: where (-1, 0 or 1 from the middle), and what.
  int n = 0;
  std::array<int8_t, 9> ox{};
  std::array<int8_t, 9> oz{};
  std::array<Haz, 9> kind{};
  // The middle column is water over a player's head with no ground near to climb out on.
  bool deep = false;
};

// Lava, fire, magma, a cactus, a sweet berry bush or powder snow in the column at (x, z),
// from kHazBelow under `feet` to kHazAbove over it. None when there is none, or the bot
// keeps none of those blocks.
Haz columnHazard(const World& world, int x, int z, int feet);
// The two blocks under `feet` in the column are water.
bool deepWater(const World& world, int x, int z, int feet);
// Ground at the water's surface or one block over it within kShoreBlocks of the column.
bool shoreNear(const World& world, int x, int z, int feet);
// Every column under a walker's box at (x, z), standing at `feet`, ends in a fluid.
bool overFluid(const World& world, double x, double z, double feet);
// Fills `slot` for the column (cx, cz) and the eight around it. `gen` is the caller's
// count of block changes: the same column, feet and count are not looked up again.
const CellLook& lookCell(const World& world, CellLook& slot, int cx, int cz, int feet, uint32_t gen);
// What a step from (x, z) to (nx, nz) walks onto or towards, the walker standing at `feet`
// at its end. `ahead` is the look at the column the step ends in. `restedAt`: the height
// it stands at now, or kNoStand. `cover`: it walks under a roof at the server's height,
// where the heightmap says nothing of a drop or of water.
// `maxRise`: how far over `restedAt` the ground at the step's end may be; kNoRiseLimit: any height.
// None: the way is clear, or the step leads out of what the walker already stands in.
// Water: deep water with no way out (the caller lets a walker that is in such water go on).
Haz stepHazard(const World& world, const CellLook& ahead, double x, double z, double nx, double nz, double feet, double restedAt, bool cover,
               double maxRise = kNoRiseLimit);

}  // namespace ckmc
