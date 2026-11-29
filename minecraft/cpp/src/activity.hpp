#pragma once

#include "world.hpp"

#include <array>
#include <atomic>
#include <cstdint>
#include <string>
#include <string_view>
#include <vector>

// What a bot does besides walking: its role, the packets of each action, and the counts.
// The parts here need no socket; protocol_test steps them directly.
namespace ckmc {

enum class Role : uint8_t { Idle = 0, Blocks = 1, Fluids = 2, Redstone = 3, Mobs = 4, Items = 5 };
inline constexpr int kRoles = 6;

const char* roleName(Role role);
bool roleByName(std::string_view name, Role& role);

// `activity blocks=0.25,fluids=0.05`: the share of the bots given each role. The rest are idle.
struct ActivitySpec {
  bool on = false;
  std::array<double, kRoles> share{};
};

// "off", or role=share[,role=share...] with each share 0 to 1 and a sum of at most 1.
// Throws std::runtime_error with the reason.
ActivitySpec parseActivity(const std::string& text);

// The role of the bot called `name`. A name that ends in a number (Load17) is placed by
// that number, so that bots 1 to N split by the shares as evenly as N allows; any other
// name by its hash. The same name and spec give the same role in every process.
Role roleFor(std::string_view name, const ActivitySpec& spec);

// "x,y,z;x,y,z;...": whole block coordinates. Throws std::runtime_error.
std::vector<BlockPos> parsePoints(const std::string& text);

// Totals for the life of the process, by role.
struct ActivityCounters {
  std::array<std::atomic<uint64_t>, kRoles> sent{};
  std::array<std::atomic<uint64_t>, kRoles> ok{};
  std::array<std::atomic<uint64_t>, kRoles> refused{};
  std::atomic<uint64_t> skippedNoItem{0};
  std::atomic<uint64_t> skippedNoTarget{0};
  std::atomic<uint64_t> picked{0};
  std::atomic<uint64_t> escapes{0};
};

ActivityCounters& activityCounters();

// ----- packet bodies, as the 26.3 server reads them -----

// ServerboundPlayerActionPacket: the action (VarInt), the block (a long), the face (a
// byte), the sequence (VarInt).
// The actions, in the order the game numbers them (1 is "change destroy direction").
inline constexpr int kActionStartDestroy = 0;
inline constexpr int kActionAbortDestroy = 2;
inline constexpr int kActionStopDestroy = 3;
inline constexpr int kActionDropAll = 4;
inline constexpr int kActionDropItem = 5;
std::vector<uint8_t> playerActionBody(int action, const BlockPos& pos, int face, int sequence);

// Faces: the game's Direction ids.
inline constexpr int kFaceDown = 0;
inline constexpr int kFaceUp = 1;
inline constexpr int kFaceNorth = 2;
inline constexpr int kFaceSouth = 3;
inline constexpr int kFaceWest = 4;
inline constexpr int kFaceEast = 5;

// ServerboundUseItemOnPacket with the main hand: the hand (VarInt 0), the block (a long),
// the face (VarInt), where on the block the click landed (three floats, 0 to 1), inside
// the block (false), at the world border (false), the sequence (VarInt).
std::vector<uint8_t> useItemOnBody(const BlockPos& pos, int face, float cx, float cy, float cz, int sequence);

// ServerboundUseItemPacket with the main hand: the hand, the sequence, yaw, pitch. The
// server turns the player to that yaw and pitch and looks along it for what the item is
// used on (a bucket's fluid, the block a bucket empties onto).
std::vector<uint8_t> useItemBody(int sequence, float yaw, float pitch);

// ServerboundAttackPacket: the entity id.
std::vector<uint8_t> attackBody(int entityId);
// ServerboundSetCarriedItemPacket: the hotbar slot, a short.
std::vector<uint8_t> carriedItemBody(int slot);

// The yaw and pitch (degrees, the game's) that look from an eye at a point.
void lookAt(double eyeX, double eyeY, double eyeZ, double x, double y, double z, float& yaw, float& pitch);

// ----- item stacks -----

struct Stack {
  int32_t item = -1;  // gen::kItems index; -1: empty
  int32_t count = 0;
};

// One optional item stack off the wire: the count, then for a stack that is not empty the
// item and its changed components. False when a component's form is not one the bot can
// step over: the stack's item and count are set, and the reader is past where it can go on.
bool readStack(Reader& in, Stack& out);

// The player inventory's slots, as the game numbers them: 0 to 8 the hotbar, 9 to 35 the
// rest, 36 to 39 armour, 40 the off hand.
inline constexpr int kInventorySlots = 41;
// A slot of the player's own menu (container 0) as an inventory slot, or -1.
int menuSlotToInventory(int menuSlot);

}  // namespace ckmc
