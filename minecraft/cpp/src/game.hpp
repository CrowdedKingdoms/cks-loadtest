#pragma once

#include "GameIds.hpp"

#include <cstdint>
#include <string_view>
#include <vector>

// What the bot knows of the game's blocks, items and entities: the tables in GameIds.hpp
// (generated from the game by tools/DumpGameIds.java), looked up by the ids the server sends.
namespace ckmc {

// A block state the bot has no data for (outside the part of a chunk it keeps).
inline constexpr uint16_t kUnknownState = 0xFFFF;

// Flags of a block state: gen::kMotion and the rest. 0 for an id the game does not have.
uint16_t stateFlags(uint32_t state);
// Index into gen::kBlocks of the block a state belongs to, or -1.
int blockOfState(uint32_t state);
// Index into gen::kBlocks, gen::kItems, gen::kEntities, gen::kComponents by name, or -1.
int blockByName(std::string_view name);
int itemByName(std::string_view name);
int entityByName(std::string_view name);
int componentByName(std::string_view name);

inline constexpr int kItemCount = static_cast<int>(sizeof(gen::kItems) / sizeof(gen::kItems[0]));
inline constexpr int kEntityCount = static_cast<int>(sizeof(gen::kEntities) / sizeof(gen::kEntities[0]));
inline constexpr int kBlockCount = static_cast<int>(sizeof(gen::kBlocks) / sizeof(gen::kBlocks[0]));
inline constexpr int kComponentCount = static_cast<int>(sizeof(gen::kComponents) / sizeof(gen::kComponents[0]));

// How many ticks a bare hand takes to break a block of this state, standing on the ground:
// 0 breaks at once, -1 cannot be broken (or the state is unknown, air or a fluid).
// The game adds 1/(hardness * 30) of the block each tick, or 1/(hardness * 100) when only
// the right tool drops it. With a tool in the hand the server is done sooner, never later.
int handDigTicks(uint32_t state);

// What a walking player keeps off. The first six are blocks; a drop, deep water and a rise
// are what the ground ahead is. A rise counts only when `rise` sets how high one may be.
enum class Haz : uint8_t { None = 0, Lava = 1, Fire = 2, Magma = 3, Cactus = 4, Berry = 5, PowderSnow = 6, Drop = 7, Water = 8, Rise = 9 };
inline constexpr int kHazKinds = 10;
// The names in the `stats` keys, by kind.
inline constexpr const char* kHazNames[kHazKinds] = {"none", "lava", "fire", "magma", "cactus", "berry", "powder_snow", "drop", "water", "rise"};
// Lava, Fire (fire, soul fire, a campfire), Magma, Cactus, Berry (a sweet berry bush),
// PowderSnow, or None.
Haz hazardOfState(uint32_t state);

// The ids the roles use, found by name once.
struct Ids {
  int air = 0;            // block state
  int waterBlock = -1;    // kBlocks index
  int lavaBlock = -1;
  uint16_t waterSource = 0;  // block state
  uint16_t lavaSource = 0;
  int leverBlock = -1;
  int wireBlock = -1;
  int itemBucket = -1;
  int itemWaterBucket = -1;
  int itemLavaBucket = -1;
  int itemRedstone = -1;
  int entityItem = -1;
  int entityPlayer = -1;
  int entityArmorStand = -1;
  int entityMannequin = -1;
  // By kBlocks index.
  std::vector<bool> button;
  std::vector<bool> container;
  // By data component id: how to step over its value in an item stack. -1: unknown.
  // 0: no bytes. 1: one VarInt. 2: one byte.
  std::vector<int8_t> componentSkip;
};

const Ids& ids();

// The item places a plain block: a whole cube with no block entity, the kind a bot builds with.
bool itemPlacesCube(int item);
// A living thing a bot may hit: not a player, not an armor stand, not a mannequin (the
// mod shows the players of other servers as mannequins made only of packets: a blow at
// one hurts nobody).
bool entityIsMob(int type);

}  // namespace ckmc
