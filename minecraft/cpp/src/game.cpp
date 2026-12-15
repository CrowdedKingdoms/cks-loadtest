#include "game.hpp"

#include <cmath>
#include <string>
#include <unordered_map>

namespace ckmc {
namespace {

struct Tables {
  std::vector<uint16_t> flags;
  std::vector<int16_t> block;
  // By kBlocks index.
  std::vector<uint8_t> hazard;
  std::unordered_map<std::string_view, int> blocks;
  std::unordered_map<std::string_view, int> items;
  std::unordered_map<std::string_view, int> entities;
  std::unordered_map<std::string_view, int> components;
  Ids ids;

  Tables() {
    flags.assign(static_cast<size_t>(gen::kBlockStates), 0);
    size_t runs = sizeof(gen::kStateRuns) / sizeof(gen::kStateRuns[0]);
    for (size_t i = 0; i < runs; i++) {
      size_t from = gen::kStateRuns[i].first;
      size_t to = i + 1 < runs ? gen::kStateRuns[i + 1].first : static_cast<size_t>(gen::kBlockStates);
      for (size_t s = from; s < to && s < flags.size(); s++) flags[s] = gen::kStateRuns[i].flags;
    }
    block.assign(static_cast<size_t>(gen::kBlockStates), -1);
    for (int b = 0; b < kBlockCount; b++) {
      const gen::BlockRow& row = gen::kBlocks[b];
      blocks.emplace(row.name, b);
      for (size_t s = row.first; s < static_cast<size_t>(row.first) + row.count && s < block.size(); s++) {
        block[s] = static_cast<int16_t>(b);
      }
    }
    for (int i = 0; i < kItemCount; i++) items.emplace(gen::kItems[i].name, i);
    for (int i = 0; i < kEntityCount; i++) entities.emplace(gen::kEntities[i].name, i);
    for (int i = 0; i < kComponentCount; i++) components.emplace(gen::kComponents[i], i);

    auto find = [](const std::unordered_map<std::string_view, int>& map, std::string_view name) {
      auto it = map.find(name);
      return it == map.end() ? -1 : it->second;
    };
    ids.air = 0;
    ids.waterBlock = find(blocks, "water");
    ids.lavaBlock = find(blocks, "lava");
    // A fluid block's first state is level 0, the source.
    if (ids.waterBlock >= 0) ids.waterSource = gen::kBlocks[ids.waterBlock].normal;
    if (ids.lavaBlock >= 0) ids.lavaSource = gen::kBlocks[ids.lavaBlock].normal;
    ids.leverBlock = find(blocks, "lever");
    ids.wireBlock = find(blocks, "redstone_wire");
    ids.itemBucket = find(items, "bucket");
    ids.itemWaterBucket = find(items, "water_bucket");
    ids.itemLavaBucket = find(items, "lava_bucket");
    ids.itemRedstone = find(items, "redstone");
    ids.entityItem = find(entities, "item");
    ids.entityPlayer = find(entities, "player");
    ids.entityArmorStand = find(entities, "armor_stand");
    ids.entityMannequin = find(entities, "mannequin");
    ids.button.assign(static_cast<size_t>(kBlockCount), false);
    ids.container.assign(static_cast<size_t>(kBlockCount), false);
    for (int b = 0; b < kBlockCount; b++) {
      std::string_view name = gen::kBlocks[b].name;
      if (name.size() > 7 && name.substr(name.size() - 7) == "_button") ids.button[static_cast<size_t>(b)] = true;
      if (name == "chest" || name == "barrel") ids.container[static_cast<size_t>(b)] = true;
    }
    hazard.assign(static_cast<size_t>(kBlockCount), 0);
    auto harm = [&](std::string_view name, Haz kind) {
      int b = find(blocks, name);
      if (b >= 0) hazard[static_cast<size_t>(b)] = static_cast<uint8_t>(kind);
    };
    harm("lava", Haz::Lava);
    harm("fire", Haz::Fire);
    harm("soul_fire", Haz::Fire);
    harm("campfire", Haz::Fire);
    harm("soul_campfire", Haz::Fire);
    harm("magma_block", Haz::Magma);
    harm("cactus", Haz::Cactus);
    harm("sweet_berry_bush", Haz::Berry);
    harm("powder_snow", Haz::PowderSnow);
    ids.componentSkip.assign(static_cast<size_t>(kComponentCount), -1);
    auto skip = [&](std::string_view name, int8_t how) {
      int id = find(components, name);
      if (id >= 0) ids.componentSkip[static_cast<size_t>(id)] = how;
    };
    // Their network forms in the game: a VarInt, nothing, or a boolean.
    skip("max_stack_size", 1);
    skip("max_damage", 1);
    skip("damage", 1);
    skip("repair_cost", 1);
    skip("unbreakable", 0);
    skip("creative_slot_lock", 0);
    skip("glider", 0);
    skip("enchantment_glint_override", 2);
  }
};

const Tables& tables() {
  static const Tables all;
  return all;
}

}  // namespace

uint16_t stateFlags(uint32_t state) {
  const Tables& t = tables();
  return state < t.flags.size() ? t.flags[state] : static_cast<uint16_t>(0);
}

int blockOfState(uint32_t state) {
  const Tables& t = tables();
  return state < t.block.size() ? t.block[state] : -1;
}

Haz hazardOfState(uint32_t state) {
  const Tables& t = tables();
  if (state >= t.block.size()) return Haz::None;
  int16_t b = t.block[state];
  return b < 0 ? Haz::None : static_cast<Haz>(t.hazard[static_cast<size_t>(b)]);
}

namespace {
int lookup(const std::unordered_map<std::string_view, int>& map, std::string_view name) {
  auto it = map.find(name);
  return it == map.end() ? -1 : it->second;
}
}  // namespace

int blockByName(std::string_view name) { return lookup(tables().blocks, name); }
int itemByName(std::string_view name) { return lookup(tables().items, name); }
int entityByName(std::string_view name) { return lookup(tables().entities, name); }
int componentByName(std::string_view name) { return lookup(tables().components, name); }

int handDigTicks(uint32_t state) {
  int b = blockOfState(state);
  if (b < 0) return -1;
  uint16_t flags = stateFlags(state);
  if (flags & (gen::kAir | gen::kFluid)) return -1;
  const gen::BlockRow& row = gen::kBlocks[b];
  if (row.hardness < 0.f) return -1;
  if (row.hardness == 0.f) return 0;
  // Hardness is a float in the game (0.2 is a little more than 0.2): leaves are 6 ticks, not 7.
  double ticks = static_cast<double>(row.hardness) * (row.tool ? 100.0 : 30.0);
  if (ticks <= 1.0) return 0;
  return static_cast<int>(std::ceil(ticks - 1e-4));
}

const Ids& ids() { return tables().ids; }

bool itemPlacesCube(int item) {
  if (item < 0 || item >= kItemCount) return false;
  int b = gen::kItems[item].block;
  if (b < 0 || b >= kBlockCount) return false;
  uint16_t flags = stateFlags(gen::kBlocks[b].normal);
  return (flags & gen::kFull) != 0 && (flags & gen::kBlockEntity) == 0;
}

bool entityIsMob(int type) {
  if (type < 0 || type >= kEntityCount) return false;
  const Ids& i = ids();
  return gen::kEntities[type].living && type != i.entityPlayer && type != i.entityArmorStand && type != i.entityMannequin;
}

}  // namespace ckmc
