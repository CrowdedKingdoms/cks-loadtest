// Activities: the parts with no socket, then each role against a scripted server.
// Included by protocol_test.cpp, after its helpers.

static uint16_t stateOf(const char* block) {
  int b = blockByName(block);
  if (b < 0) fail(std::string("no block ") + block);
  return gen::kBlocks[b].normal;
}

static int itemOf(const char* item) {
  int i = itemByName(item);
  if (i < 0) fail(std::string("no item ") + item);
  return i;
}

static void testGameTables() {
  check(gen::kGameProtocol == kProtocolVersion, "game ids are for protocol " + std::to_string(gen::kGameProtocol));
  check(stateFlags(0) & gen::kAir, "state 0 is air");
  const Ids& k = ids();
  check(k.waterBlock >= 0 && k.lavaBlock >= 0 && k.leverBlock >= 0 && k.wireBlock >= 0, "blocks by name");
  check((stateFlags(k.waterSource) & (gen::kFluid | gen::kSource | gen::kMotion)) == (gen::kFluid | gen::kSource | gen::kMotion),
        "a water source is a fluid, a source, and in the heightmap");
  check((stateFlags(k.waterSource + 3) & gen::kSource) == 0 && (stateFlags(k.waterSource + 3) & gen::kFluid),
        "flowing water is a fluid and not a source");
  check(blockOfState(k.lavaSource) == k.lavaBlock, "lava's first state");
  uint16_t stone = stateOf("stone");
  check((stateFlags(stone) & (gen::kFull | gen::kCollides | gen::kMotion)) == (gen::kFull | gen::kCollides | gen::kMotion), "stone is a cube");
  check((stateFlags(stateOf("short_grass")) & (gen::kCollides | gen::kMotion)) == 0, "grass has no collision box");
  check(stateFlags(stateOf("short_grass")) & gen::kReplaceable, "grass can be built into");
  uint16_t snow = gen::kBlocks[blockByName("snow")].first;
  check((stateFlags(snow) & gen::kCollides) == 0 && (stateFlags(snow + 1) & gen::kCollides) && !(stateFlags(snow + 1) & gen::kMotion),
        "snow two layers deep collides and is not in the heightmap");
  check(stateFlags(stateOf("oak_fence")) & gen::kTall, "a fence is more than a block high");
  check(stateFlags(stateOf("chest")) & gen::kBlockEntity, "a chest has a block entity");
  check(k.button[static_cast<size_t>(blockByName("stone_button"))] && k.button[static_cast<size_t>(blockByName("oak_button"))] &&
            !k.button[static_cast<size_t>(k.leverBlock)],
        "buttons by name");
  // A bare hand: 1/(hardness * 30) a tick, or 1/(hardness * 100) when only a tool drops it.
  check(handDigTicks(stateOf("dirt")) == 15, "dirt takes " + std::to_string(handDigTicks(stateOf("dirt"))) + " ticks");
  check(handDigTicks(stone) == 150, "stone takes " + std::to_string(handDigTicks(stone)) + " ticks");
  check(handDigTicks(stateOf("oak_leaves")) == 6, "leaves take " + std::to_string(handDigTicks(stateOf("oak_leaves"))) + " ticks");
  check(handDigTicks(stateOf("bedrock")) == -1 && handDigTicks(0) == -1 && handDigTicks(k.waterSource) == -1, "what cannot be dug");
  check(handDigTicks(stateOf("redstone_wire")) == 0 && handDigTicks(stateOf("short_grass")) == 0, "what breaks at once");
  check(k.itemBucket >= 0 && k.itemWaterBucket >= 0 && k.itemLavaBucket >= 0 && k.itemRedstone >= 0, "items by name");
  check(itemPlacesCube(itemOf("cobblestone")) && itemPlacesCube(itemOf("dirt")), "cobblestone places a cube");
  check(!itemPlacesCube(itemOf("lever")) && !itemPlacesCube(itemOf("chest")) && !itemPlacesCube(k.itemWaterBucket) &&
            !itemPlacesCube(itemOf("stick")),
        "what does not place a cube");
  check(entityIsMob(entityByName("cow")) && entityIsMob(entityByName("zombie")), "mobs");
  check(!entityIsMob(k.entityPlayer) && !entityIsMob(k.entityItem) && !entityIsMob(k.entityArmorStand) && !entityIsMob(k.entityMannequin) &&
            !entityIsMob(entityByName("arrow")) && !entityIsMob(-1) && !entityIsMob(99999),
        "not mobs");
}

static void testActivitySpec() {
  ActivitySpec spec = parseActivity("blocks=0.25,fluids=0.05,redstone=0.05,mobs=0.15,items=0.10");
  check(spec.on && spec.share[static_cast<size_t>(Role::Blocks)] == 0.25 && spec.share[static_cast<size_t>(Role::Items)] == 0.10, "spec shares");
  check(!parseActivity("off").on, "activity off");
  check(!parseActivity("blocks=0").on, "all shares 0 is off");
  for (const char* bad : {"", "blocks", "blocks=", "blocks=x", "digging=0.5", "blocks=1.5", "blocks=-0.1", "blocks=0.6,mobs=0.6"}) {
    bool threw = false;
    try {
      parseActivity(bad);
    } catch (const std::exception&) {
      threw = true;
    }
    check(threw, std::string("activity took a bad spec: ") + bad);
  }
  // Bots 1 to N split by the shares, whatever N.
  for (int n : {20, 250, 3000}) {
    std::array<int, kRoles> counts{};
    for (int i = 1; i <= n; i++) counts[static_cast<size_t>(roleFor("Load" + std::to_string(i), spec))]++;
    const double want[kRoles] = {0.40, 0.25, 0.05, 0.05, 0.15, 0.10};
    for (int r = 0; r < kRoles; r++) {
      double off = std::fabs(counts[static_cast<size_t>(r)] - want[r] * n);
      check(off <= 3.0, std::to_string(n) + " bots: " + std::to_string(counts[static_cast<size_t>(r)]) + " are " +
                            roleName(static_cast<Role>(r)) + ", " + std::to_string(want[r] * n) + " wanted");
    }
  }
  // The same in another run of numbers, as a second generator's bots are.
  std::array<int, kRoles> later{};
  for (int i = 2501; i <= 2750; i++) later[static_cast<size_t>(roleFor("Load" + std::to_string(i), spec))]++;
  check(std::abs(later[static_cast<size_t>(Role::Blocks)] - 62) <= 3 && std::abs(later[static_cast<size_t>(Role::Mobs)] - 37) <= 3,
        "bots 2501 to 2750: " + std::to_string(later[1]) + " blocks, " + std::to_string(later[4]) + " mobs");
  check(roleFor("Load17", spec) == roleFor("Load17", spec), "the same name has the same role");
  check(roleFor("Load17", parseActivity("off")) == Role::Idle, "off: everyone idle");
  check(roleFor("Load17", parseActivity("mobs=1")) == Role::Mobs && roleFor("Steve", parseActivity("mobs=1")) == Role::Mobs, "a share of 1 is everyone");
  // Names with no number go by their hash.
  int blocks = 0;
  for (int i = 0; i < 2000; i++) {
    std::string name = "bot";
    for (int v = i; v > 0 || name.size() == 3; v /= 26) name += static_cast<char>('a' + v % 26);
    if (roleFor(name, parseActivity("blocks=0.5")) == Role::Blocks) blocks++;
  }
  check(blocks > 900 && blocks < 1100, "names with no number: " + std::to_string(blocks) + " of 2000 are blocks at a share of 0.5");

  std::vector<BlockPos> points = parsePoints("1990,64,-55;2010,70,3;");
  check(points.size() == 2 && points[0] == (BlockPos{1990, 64, -55}) && points[1] == (BlockPos{2010, 70, 3}), "points");
  for (const char* bad : {"", "1,2", "1,2,x", "1,2,3,4", ";"}) {
    bool threw = false;
    try {
      parsePoints(bad);
    } catch (const std::exception&) {
      threw = true;
    }
    check(threw, std::string("points took: ") + bad);
  }
}

static void testActionBodies() {
  // BlockPos as a long: x in the top 26 bits, z in the next 26, y in the low 12.
  for (BlockPos pos : {BlockPos{0, 0, 0}, BlockPos{1990, 64, -55}, BlockPos{-30000000, -64, 29999999}, BlockPos{-1, 319, -1}}) {
    check(unpackBlockPos(packBlockPos(pos)) == pos, "block pos round trip");
  }
  check(packBlockPos(BlockPos{1, 2, 3}) == ((1LL << 38) | (3LL << 12) | 2LL), "block pos bits");

  // START_DESTROY_BLOCK at (1990, 64, -55), top face, sequence 5.
  std::vector<uint8_t> dig = playerActionBody(kActionStartDestroy, BlockPos{1990, 64, -55}, kFaceUp, 5);
  Reader in(dig.data(), dig.size());
  check(in.var() == 0, "player action: start is 0");
  check(unpackBlockPos(in.i64()) == (BlockPos{1990, 64, -55}), "player action: the block");
  check(in.u8() == 1 && in.var() == 5 && in.ok && in.left() == 0, "player action: face as a byte, then the sequence");
  check(playerActionBody(kActionStopDestroy, BlockPos{}, kFaceUp, 1)[0] == 3 && playerActionBody(kActionAbortDestroy, BlockPos{}, kFaceUp, 1)[0] == 2 &&
            playerActionBody(kActionDropItem, BlockPos{}, kFaceDown, 0)[0] == 5 && playerActionBody(kActionDropAll, BlockPos{}, kFaceDown, 0)[0] == 4,
        "player action: abort 2, stop 3, drop all 4, drop one 5");

  std::vector<uint8_t> use = useItemOnBody(BlockPos{7, 63, 9}, kFaceUp, 0.5f, 1.0f, 0.5f, 300);
  Reader u(use.data(), use.size());
  check(u.var() == 0, "use item on: the main hand");
  check(unpackBlockPos(u.i64()) == (BlockPos{7, 63, 9}), "use item on: the block");
  check(u.var() == 1, "use item on: the face as a VarInt");
  check(u.f32() == 0.5f && u.f32() == 1.0f && u.f32() == 0.5f, "use item on: where on the block");
  check(u.u8() == 0 && u.u8() == 0, "use item on: not inside, not at the world border");
  check(u.var() == 300 && u.ok && u.left() == 0, "use item on: the sequence, two bytes for 300");

  std::vector<uint8_t> bucket = useItemBody(7, -90.f, 45.f);
  Reader b(bucket.data(), bucket.size());
  check(b.var() == 0 && b.var() == 7 && b.f32() == -90.f && b.f32() == 45.f && b.ok && b.left() == 0, "use item: hand, sequence, yaw, pitch");
  check(attackBody(300) == (std::vector<uint8_t>{0xAC, 0x02}), "attack: the entity id");
  check(carriedItemBody(4) == (std::vector<uint8_t>{0x00, 0x04}), "carried item: a short");

  // Looking from eyes at (0, 65.62, 0): east is yaw -90, south 0, and down is a positive pitch.
  float yaw = 0;
  float pitch = 0;
  lookAt(0, 65.62, 0, 3, 65.62, 0, yaw, pitch);
  check(std::fabs(yaw + 90.f) < 1e-4f && std::fabs(pitch) < 1e-4f, "look east");
  lookAt(0, 65.62, 0, 0, 65.62, 3, yaw, pitch);
  check(std::fabs(yaw) < 1e-4f, "look south");
  lookAt(0, 65.62, 0, 0, 62.62, 3, yaw, pitch);
  check(std::fabs(pitch - 45.f) < 1e-4f, "look down 45 degrees");
}

static void wStack(Buf& out, int item, int count) {
  if (count <= 0 || item < 0) {
    out.wVar(0);
    return;
  }
  out.wVar(static_cast<uint32_t>(count));
  out.wVar(static_cast<uint32_t>(item));
  out.wVar(0);
  out.wVar(0);
}

static void testStacks() {
  Buf wire;
  wStack(wire, -1, 0);
  wStack(wire, itemOf("cobblestone"), 64);
  // An iron pickaxe that has been used: one changed component, damage, a VarInt.
  wire.wVar(1);
  wire.wVar(static_cast<uint32_t>(itemOf("iron_pickaxe")));
  wire.wVar(1);
  wire.wVar(0);
  wire.wVar(static_cast<uint32_t>(componentByName("damage")));
  wire.wVar(200);
  wStack(wire, itemOf("stick"), 3);
  Reader in(wire.b.data(), wire.b.size());
  Stack s;
  check(readStack(in, s) && s.item == -1 && s.count == 0, "an empty stack");
  check(readStack(in, s) && s.item == itemOf("cobblestone") && s.count == 64, "a plain stack");
  check(readStack(in, s) && s.item == itemOf("iron_pickaxe") && s.count == 1, "a stack with damage");
  check(readStack(in, s) && s.item == itemOf("stick") && s.count == 3 && in.left() == 0, "the stack after it");

  // A named item: the name's form is not one the bot steps over. It still knows the item.
  Buf named;
  named.wVar(1);
  named.wVar(static_cast<uint32_t>(itemOf("stick")));
  named.wVar(1);
  named.wVar(0);
  named.wVar(static_cast<uint32_t>(componentByName("custom_name")));
  named.wU8(8);
  Reader n(named.b.data(), named.b.size());
  check(!readStack(n, s) && s.item == itemOf("stick") && s.count == 1, "a stack with a component the bot cannot read");

  check(menuSlotToInventory(36) == 0 && menuSlotToInventory(44) == 8 && menuSlotToInventory(9) == 9 && menuSlotToInventory(35) == 35 &&
            menuSlotToInventory(45) == 40 && menuSlotToInventory(0) == -1 && menuSlotToInventory(46) == -1,
        "menu slots to inventory slots");
}

// ----- a chunk with blocks, as the server sends it -----

// One section's block states: a single value, a palette of 4 to 8 bits, or state ids.
static void wSection(Buf& out, const std::array<uint16_t, 4096>& blocks) {
  std::vector<uint16_t> palette;
  int notAir = 0;
  for (uint16_t s : blocks) {
    if (s != 0) notAir++;
    if (std::find(palette.begin(), palette.end(), s) == palette.end()) palette.push_back(s);
  }
  out.wU16(static_cast<uint16_t>(notAir));
  out.wU16(0);
  if (palette.size() == 1) {
    out.wU8(0);
    out.wVar(palette[0]);
  } else {
    int bits = 4;
    while ((static_cast<size_t>(1) << bits) < palette.size()) bits++;
    bool direct = bits > 8;
    if (direct) bits = 16;
    out.wU8(static_cast<uint8_t>(bits));
    if (!direct) {
      out.wVar(static_cast<uint32_t>(palette.size()));
      for (uint16_t s : palette) out.wVar(s);
    }
    int per = 64 / bits;
    uint64_t cell = 0;
    for (int i = 0; i < 4096; i++) {
      uint64_t v = direct ? blocks[static_cast<size_t>(i)]
                          : static_cast<uint64_t>(std::find(palette.begin(), palette.end(), blocks[static_cast<size_t>(i)]) - palette.begin());
      cell |= v << ((i % per) * bits);
      if (i % per == per - 1 || i == 4095) {
        out.wI64(static_cast<int64_t>(cell));
        cell = 0;
      }
    }
  }
  // Biomes: one value.
  out.wU8(0);
  out.wVar(0);
}

// A flat world: stone to y 62, `top` at y 63, air above, with the blocks `set` puts in.
// `set` is called for the two sections around the surface with the section's lowest Y.
struct ChunkPlan {
  uint16_t top = 0;
  std::function<void(int cx, int cz, int baseY, std::array<uint16_t, 4096>& blocks)> set;
  // The first free Y of a column when it is not 64.
  std::function<int(int x, int z)> feet;
};

static int sectionIndex(int x, int y, int z) { return ((y & 15) << 8) | ((z & 15) << 4) | (x & 15); }

static Buf blockChunk(int cx, int cz, const ChunkPlan& plan) {
  uint16_t stone = stateOf("stone");
  uint64_t heights[kHeightmapLongs] = {};
  for (int lz = 0; lz < 16; lz++) {
    for (int lx = 0; lx < 16; lx++) {
      int feetY = plan.feet ? plan.feet(cx * 16 + lx, cz * 16 + lz) : 64;
      packColumn(heights, lx, lz, feetY - kOverworldMinY);
    }
  }
  Buf sections;
  for (int i = 0; i < 24; i++) {
    int baseY = kOverworldMinY + i * 16;
    std::array<uint16_t, 4096> blocks;
    blocks.fill(baseY < 64 ? stone : static_cast<uint16_t>(0));
    if (baseY == 48) {
      for (int lz = 0; lz < 16; lz++) {
        for (int lx = 0; lx < 16; lx++) blocks[static_cast<size_t>(sectionIndex(lx, 63, lz))] = plan.top;
      }
    }
    if ((baseY == 48 || baseY == 64) && plan.set) plan.set(cx, cz, baseY, blocks);
    wSection(sections, blocks);
  }
  Buf body;
  body.wI32(cx);
  body.wI32(cz);
  body.wVar(1);
  body.wVar(static_cast<uint32_t>(kMotionBlockingId));
  body.wVar(static_cast<uint32_t>(kHeightmapLongs));
  for (int i = 0; i < kHeightmapLongs; i++) body.wI64(static_cast<int64_t>(heights[i]));
  body.wVar(static_cast<uint32_t>(sections.b.size()));
  body.wRaw(sections.b.data(), sections.b.size());
  body.wVar(0);  // block entities
  return body;
}

static void testWorld() {
  uint16_t stone = stateOf("stone");
  uint16_t dirt = stateOf("dirt");
  uint16_t lever = stateOf("lever");
  ChunkPlan plan;
  plan.top = dirt;
  plan.set = [&](int, int, int baseY, std::array<uint16_t, 4096>& blocks) {
    if (baseY == 64) blocks[static_cast<size_t>(sectionIndex(5, 64, 6))] = lever;
  };
  World world;
  Buf chunk = blockChunk(2, -1, plan);
  check(world.addChunk(chunk.b.data(), chunk.b.size()) && world.chunks() == 1, "world: the chunk was not read");
  int x = 2 * 16;
  int z = -16;
  int feet = 0;
  check(world.feet(x + 5, z + 6, feet) && feet == 64, "world: the heightmap");
  check(world.block(x + 5, 63, z + 6) == dirt && world.block(x + 5, 62, z + 6) == stone, "world: the ground");
  check(world.block(x + 5, 64, z + 6) == lever && world.block(x + 6, 64, z + 6) == 0, "world: the lever and the air beside it");
  check(world.block(x + 5, 48, z + 6) == stone, "world: the foot of the kept section");
  // Only the sections around the surface are kept.
  check(world.block(x + 5, 47, z + 6) == kUnknownState && world.block(x + 5, 80, z + 6) == kUnknownState &&
            world.block(x + 5, 200, z + 6) == kUnknownState && world.block(x + 5, -70, z + 6) == kUnknownState,
        "world: far below and far above the surface nothing is kept");
  check(world.block(x + 16, 63, z) == kUnknownState && !world.feet(x - 1, z, feet), "world: the next chunk is not there");
  check(world.bytes() < 8 * 1024, "world: a flat chunk takes " + std::to_string(world.bytes()) + " bytes");

  // A block set on the ground raises the column; taking it off lowers it again.
  uint16_t cobble = stateOf("cobblestone");
  check(world.setBlock(x + 8, 64, z + 8, cobble) && world.block(x + 8, 64, z + 8) == cobble, "world: a block placed");
  check(world.feet(x + 8, z + 8, feet) && feet == 65, "world: the column rose to " + std::to_string(feet));
  world.setBlock(x + 8, 64, z + 8, 0);
  check(world.feet(x + 8, z + 8, feet) && feet == 64, "world: the column came back to " + std::to_string(feet));
  // Digging down: the column follows as far as the bot keeps blocks.
  world.setBlock(x + 8, 63, z + 8, 0);
  world.setBlock(x + 8, 62, z + 8, 0);
  check(world.feet(x + 8, z + 8, feet) && feet == 62, "world: two blocks dug, the column is at " + std::to_string(feet));
  // A plant on the ground does not raise it; water does.
  world.setBlock(x + 3, 64, z + 3, stateOf("short_grass"));
  check(world.feet(x + 3, z + 3, feet) && feet == 64, "world: grass is not ground");
  world.setBlock(x + 3, 64, z + 3, ids().waterSource);
  check(world.feet(x + 3, z + 3, feet) && feet == 65, "world: water is in the heightmap");
  // More kinds of block than a palette holds: 4 bits, then 5, then state ids.
  for (int i = 0; i < 300; i++) world.setBlock(x + (i % 16), 70 + i / 256, z + ((i / 16) % 16), static_cast<uint32_t>(1000 + i));
  bool all = true;
  for (int i = 0; i < 300; i++) all = all && world.block(x + (i % 16), 70 + i / 256, z + ((i / 16) % 16)) == 1000 + i;
  check(all, "world: 300 kinds of block in one section");
  check(world.block(x + 5, 64, z + 6) == lever && world.block(x + 0, 79, z + 0) == 0, "world: the rest of that section is as it was");
  // The server stood a player lower.
  world.lowerFeet(x + 1, z + 1, 63);
  check(world.feet(x + 1, z + 1, feet) && feet == 63, "world: a lowered column");
  // Another dimension: the heightmap counts from its own lowest Y.
  World nether;
  nether.setMinY(0);
  check(nether.addChunk(chunk.b.data(), chunk.b.size()) && nether.feet(x, z, feet) && feet == 128, "world: a chunk of a dimension that starts at 0");
  world.forget(chunkKey(2, -1));
  check(world.chunks() == 0 && world.block(x + 5, 63, z + 6) == kUnknownState, "world: forgotten");

  // A hill: the kept sections follow the surface, six at the most.
  ChunkPlan hill;
  hill.top = dirt;
  hill.feet = [](int hx, int) { return 64 + (hx & 15) * 12; };
  World high;
  Buf tall = blockChunk(0, 0, hill);
  check(high.addChunk(tall.b.data(), tall.b.size()), "world: the hill was not read");
  check(high.block(15, 240, 0) != kUnknownState && high.block(0, 63, 0) == kUnknownState, "world: on a tall chunk the top is kept, not the foot");

  // A body cut short is not kept as blocks, and cannot be read past its end.
  for (size_t cut : {size_t{0}, size_t{7}, size_t{200}, chunk.b.size() / 2, chunk.b.size() - 3}) {
    World part;
    part.addChunk(chunk.b.data(), cut);
    part.block(x + 5, 63, z + 6);
  }
}

// ----- against a scripted server -----

struct Sent {
  int id = -1;
  std::vector<uint8_t> body;
};

struct ActionPeer {
  Peer p;
  int entityId = 900;
  std::vector<Move> moves;
  // The ends of the bot's ticks seen: it sends one a tick, and a position only when it moved.
  size_t ticks = 0;
};

static void sendBlock(Peer& p, const BlockPos& pos, uint32_t state) {
  Buf b;
  b.wI64(packBlockPos(pos));
  b.wVar(state);
  sendPacket(p, pid(CbPlay::BLOCK_UPDATE), b);
}

static void wVarLong(Buf& out, uint64_t v) {
  while (v >= 0x80) {
    out.wU8(static_cast<uint8_t>((v & 0x7F) | 0x80));
    v >>= 7;
  }
  out.wU8(static_cast<uint8_t>(v));
}

// The same change as one entry of a section update.
static void sendSectionBlock(Peer& p, const BlockPos& pos, uint32_t state) {
  Buf b;
  auto sx = static_cast<uint64_t>(static_cast<int64_t>(pos.x >> 4)) & 0x3FFFFFULL;
  auto sz = static_cast<uint64_t>(static_cast<int64_t>(pos.z >> 4)) & 0x3FFFFFULL;
  auto sy = static_cast<uint64_t>(static_cast<int64_t>(pos.y >> 4)) & 0xFFFFFULL;
  b.wI64(static_cast<int64_t>((sx << 42) | (sz << 20) | sy));
  b.wVar(1);
  wVarLong(b, (static_cast<uint64_t>(state) << 12) | static_cast<uint64_t>(((pos.x & 15) << 8) | ((pos.z & 15) << 4) | (pos.y & 15)));
  sendPacket(p, pid(CbPlay::SECTION_BLOCKS_UPDATE), b);
}

static void sendAck(Peer& p, int sequence) {
  Buf b;
  b.wVar(static_cast<uint32_t>(sequence));
  sendPacket(p, pid(CbPlay::BLOCK_CHANGED_ACK), b);
}

// The player's own menu: 46 slots, the hotbar from slot 36.
static void sendInventory(Peer& p, const std::vector<std::pair<int, int>>& hotbar) {
  Buf b;
  b.wVar(0);
  b.wVar(1);
  b.wVar(46);
  for (int slot = 0; slot < 46; slot++) {
    size_t at = static_cast<size_t>(slot - 36);
    if (slot >= 36 && at < hotbar.size()) wStack(b, hotbar[at].first, hotbar[at].second);
    else wStack(b, -1, 0);
  }
  wStack(b, -1, 0);
  sendPacket(p, pid(CbPlay::CONTAINER_SET_CONTENT), b);
}

static void sendHotbarSlot(Peer& p, int hotbar, int item, int count) {
  Buf b;
  b.wVar(0);
  b.wVar(2);
  b.wU16(static_cast<uint16_t>(36 + hotbar));
  wStack(b, item, count);
  sendPacket(p, pid(CbPlay::CONTAINER_SET_SLOT), b);
}

static void sendEntity(Peer& p, int id, int type, double x, double y, double z) {
  Buf b;
  b.wVar(static_cast<uint32_t>(id));
  for (int i = 0; i < 16; i++) b.wU8(static_cast<uint8_t>(id + i));
  b.wVar(static_cast<uint32_t>(type));
  b.wF64(x);
  b.wF64(y);
  b.wF64(z);
  // Movement, angles and data follow in the game's packet; the bot reads none of them.
  b.wU8(0);
  b.wU8(0);
  b.wU8(0);
  b.wU8(0);
  b.wVar(0);
  sendPacket(p, pid(CbPlay::ADD_ENTITY), b);
}

// The game's damage event: who was hurt, the kind of damage, who caused it and what struck
// (entity ids plus one, 0 for nobody), and no place.
static void sendDamage(Peer& p, int hurt, int cause) {
  Buf b;
  b.wVar(static_cast<uint32_t>(hurt));
  b.wVar(0);
  b.wVar(static_cast<uint32_t>(cause + 1));
  b.wVar(static_cast<uint32_t>(cause + 1));
  b.wU8(0);
  sendPacket(p, pid(CbPlay::DAMAGE_EVENT), b);
}

// One bot on a flat world of nine chunks around (8.5, 64, 8.5), hardly moving, in a box
// of 12 by 12 blocks. Returns once the bot stands.
static void joinFlat(Fleet& fleet, int port, int lst, ActionPeer& a, const std::string& name, const ChunkPlan& plan,
                     const std::vector<std::pair<int, int>>& hotbar, double bps = 0.05) {
  BotSpec spec;
  spec.name = name;
  spec.host = "127.0.0.1";
  spec.port = port;
  spec.path = "wander";
  spec.waypoints = "2.5,2.5,14.5,14.5";
  spec.bps = bps;
  spec.clearance = 8;
  spec.maxSeconds = 300;
  spec.logPath = "/dev/null";
  fleet.add(spec);
  a.p.fd = acceptWithin(lst, kPatienceMs);
  if (a.p.fd < 0) fail(name + ": no connection");
  JoinOptions o;
  o.x = 8.5;
  o.y = 64.0;
  o.z = 8.5;
  o.entityId = a.entityId;
  joinWorld(a.p, o);
  for (int cx = -1; cx <= 1; cx++) {
    for (int cz = -1; cz <= 1; cz++) sendPacket(a.p, pid(CbPlay::LEVEL_CHUNK_WITH_LIGHT), blockChunk(cx, cz, plan));
  }
  if (!hotbar.empty()) sendInventory(a.p, hotbar);
  bool stands = false;
  collect(a.p, kPatienceMs, [&](int id, Buf& body) {
    Move m;
    if (isMove(id) && readMove(body, m) && !m.airborne) stands = true;
    return stands;
  });
  check(stands, name + ": the bot did not stand");
}

// The next packet of one of `ids` the bot sends, within `ms`. The moves it sends meanwhile
// are kept. False when none came.
static bool nextAction(ActionPeer& a, const std::vector<int>& ids, int ms, Sent& out) {
  bool got = false;
  collect(a.p, ms, [&](int id, Buf& body) {
    Move m;
    if (isMove(id) && readMove(body, m)) a.moves.push_back(m);
    if (id == pid(SbPlay::CLIENT_TICK_END)) a.ticks++;
    if (std::find(ids.begin(), ids.end(), id) == ids.end()) return false;
    out.id = id;
    out.body = body.b;
    got = true;
    return true;
  });
  return got;
}

struct Counts {
  std::array<uint64_t, kRoles> sent{};
  std::array<uint64_t, kRoles> ok{};
  std::array<uint64_t, kRoles> refused{};
  uint64_t noItem = 0;
  uint64_t noTarget = 0;
  uint64_t picked = 0;
};

static Counts countsNow() {
  ActivityCounters& c = activityCounters();
  Counts n;
  for (size_t r = 0; r < static_cast<size_t>(kRoles); r++) {
    n.sent[r] = c.sent[r].load();
    n.ok[r] = c.ok[r].load();
    n.refused[r] = c.refused[r].load();
  }
  n.noItem = c.skippedNoItem.load();
  n.noTarget = c.skippedNoTarget.load();
  n.picked = c.picked.load();
  return n;
}

// Where the bot stood when it last moved, for what is in its reach.
static void checkReach(const ActionPeer& a, const BlockPos& pos, const std::string& what) {
  check(!a.moves.empty(), what + ": no move seen");
  const Move& at = a.moves.back();
  double dx = pos.x + 0.5 - at.x;
  double dz = pos.z + 0.5 - at.z;
  double dy = pos.y + 0.5 - (at.y + 1.62);
  check(std::sqrt(dx * dx + dy * dy + dz * dz) <= 4.5, what + ": out of reach");
  check(pos.x + 0.5 >= 2.5 && pos.x + 0.5 <= 14.5 && pos.z + 0.5 >= 2.5 && pos.z + 0.5 <= 14.5, what + ": outside the bot's box");
}

static void checkNotUnder(const ActionPeer& a, const BlockPos& pos, const std::string& what) {
  const Move& at = a.moves.back();
  check(std::max(std::fabs(pos.x + 0.5 - at.x), std::fabs(pos.z + 0.5 - at.z)) >= 1.3, what + ": under the bot's own feet");
}

// blocks: dig with the timing of a bare hand, build on a face, alternate, and take the
// server's word when it refuses.
static void testBlocksRole() {
  int port = 0;
  int lst = listenEphemeral(port);
  Fleet fleet(1);
  fleet.start();
  fleet.setActivityRate(600);
  uint16_t dirt = stateOf("dirt");
  uint16_t cobble = stateOf("cobblestone");
  ChunkPlan plan;
  plan.top = dirt;
  ActionPeer a;
  joinFlat(fleet, port, lst, a, "Dig1", plan, {{itemOf("cobblestone"), 2}});
  Counts before = countsNow();
  // The role comes once the bot stands: it applies to a bot that is already in the world.
  fleet.setActivity(parseActivity("blocks=1"));

  // 1. A dig: start, then stop no sooner than dirt takes by hand.
  Sent s;
  check(nextAction(a, {pid(SbPlay::PLAYER_ACTION), pid(SbPlay::USE_ITEM_ON)}, kPatienceMs, s) && s.id == pid(SbPlay::PLAYER_ACTION),
        "blocks: the first action is not a dig");
  Reader start(s.body.data(), s.body.size());
  check(start.var() == static_cast<uint32_t>(kActionStartDestroy), "blocks: the dig does not start with START_DESTROY_BLOCK");
  BlockPos dug = unpackBlockPos(start.i64());
  check(start.u8() == kFaceUp && start.var() == 1 && start.ok, "blocks: the first sequence is 1, on the top face");
  check(dug.y == 63, "blocks: dug at y " + std::to_string(dug.y) + ", not the top block");
  checkReach(a, dug, "blocks: the dig");
  checkNotUnder(a, dug, "blocks: the dig");
  sendAck(a.p, 1);
  size_t movesAtStart = a.moves.size();
  size_t ticksAtStart = a.ticks;
  check(nextAction(a, {pid(SbPlay::PLAYER_ACTION), pid(SbPlay::USE_ITEM_ON)}, kPatienceMs, s) && s.id == pid(SbPlay::PLAYER_ACTION),
        "blocks: no stop after the start");
  Reader stop(s.body.data(), s.body.size());
  check(stop.var() == static_cast<uint32_t>(kActionStopDestroy), "blocks: the second action is not STOP_DESTROY_BLOCK");
  check(unpackBlockPos(stop.i64()) == dug && stop.u8() == kFaceUp && stop.var() == 2, "blocks: the stop names the same block, sequence 2");
  // Dirt is 15 ticks by hand.
  size_t ticksDigging = a.ticks - ticksAtStart;
  check(ticksDigging >= 15, "blocks: the stop came " + std::to_string(ticksDigging) + " ticks after the start, dirt takes 15");
  for (size_t i = std::max<size_t>(movesAtStart, 1); i < a.moves.size(); i++) {
    check(std::hypot(a.moves[i].x - a.moves[i - 1].x, a.moves[i].z - a.moves[i - 1].z) < 1e-9, "blocks: the bot walked while it dug");
  }
  // Standing at its work it says where it is once a second, as the game does: not every tick.
  check(a.moves.size() - movesAtStart <= 2, "blocks: " + std::to_string(a.moves.size() - movesAtStart) + " positions sent in " +
                                              std::to_string(ticksDigging) + " ticks of standing");
  sendBlock(a.p, dug, 0);
  sendAck(a.p, 2);

  // 2. A block set on a face, from the hotbar.
  check(nextAction(a, {pid(SbPlay::PLAYER_ACTION), pid(SbPlay::USE_ITEM_ON)}, kPatienceMs, s) && s.id == pid(SbPlay::USE_ITEM_ON),
        "blocks: after a dig the bot does not build");
  check(countsNow().ok[1] - before.ok[1] == 1, "blocks: the dig was not counted ok");
  Reader use(s.body.data(), s.body.size());
  check(use.var() == 0, "blocks: not the main hand");
  BlockPos on = unpackBlockPos(use.i64());
  check(use.var() == static_cast<uint32_t>(kFaceUp), "blocks: not on the top face");
  check(use.f32() == 0.5f && use.f32() == 1.0f && use.f32() == 0.5f && use.u8() == 0 && use.u8() == 0, "blocks: the click is not on the middle of the top face");
  check(use.var() == 3 && use.ok && use.left() == 0, "blocks: the sequence goes on from the dig");
  check(on.y == 63 && on != dug, "blocks: built on a block that is not there");
  checkReach(a, on, "blocks: the build");
  checkNotUnder(a, on, "blocks: the build");
  BlockPos placed{on.x, 64, on.z};
  // As a section update, which the server sends when several blocks of a section change.
  sendSectionBlock(a.p, placed, cobble);
  sendHotbarSlot(a.p, 0, itemOf("cobblestone"), 1);
  sendAck(a.p, 3);

  // 3. The next dig is refused: the server sends the block back and acknowledges.
  check(nextAction(a, {pid(SbPlay::PLAYER_ACTION), pid(SbPlay::USE_ITEM_ON)}, kPatienceMs, s) && s.id == pid(SbPlay::PLAYER_ACTION),
        "blocks: after a build the bot does not dig");
  check(countsNow().ok[1] - before.ok[1] == 2, "blocks: the build was not counted ok");
  Reader again(s.body.data(), s.body.size());
  again.var();
  BlockPos refusedAt = unpackBlockPos(again.i64());
  again.u8();
  uint32_t seq = again.var();
  check(seq == 4, "blocks: sequence " + std::to_string(seq));
  check(refusedAt != placed && (refusedAt.x != dug.x || refusedAt.z != dug.z || refusedAt.y == 62), "blocks: the bot's view of the ground did not follow the server");
  check(nextAction(a, {pid(SbPlay::PLAYER_ACTION)}, kPatienceMs, s), "blocks: no stop for the second dig");
  uint16_t still = refusedAt.y == 63 ? dirt : stateOf("stone");
  sendBlock(a.p, refusedAt, still);
  sendAck(a.p, 5);
  waitFor([&] { return countsNow().refused[1] - before.refused[1] == 1; }, kPatienceMs, "blocks: a refused dig counted");
  Counts after = countsNow();
  check(after.ok[1] - before.ok[1] == 2, "blocks: a refused dig counted ok");

  // 4. With the last cobblestone gone the build is skipped and counted, and the bot digs on.
  sendHotbarSlot(a.p, 0, -1, 0);
  uint64_t noItem = countsNow().noItem;
  int digs = 0;
  auto until = now() + std::chrono::seconds(8);
  while (now() < until && (countsNow().noItem == noItem || digs < 2)) {
    if (!nextAction(a, {pid(SbPlay::PLAYER_ACTION), pid(SbPlay::USE_ITEM_ON)}, 2000, s)) continue;
    check(s.id == pid(SbPlay::PLAYER_ACTION), "blocks: built with nothing in the hotbar");
    Reader r(s.body.data(), s.body.size());
    uint32_t action = r.var();
    BlockPos pos = unpackBlockPos(r.i64());
    r.u8();
    uint32_t q = r.var();
    if (action == static_cast<uint32_t>(kActionStartDestroy)) digs++;
    if (action == static_cast<uint32_t>(kActionStopDestroy)) {
      sendBlock(a.p, pos, 0);
      sendAck(a.p, static_cast<int>(q));
    }
  }
  check(countsNow().noItem > noItem, "blocks: a build with no block was not counted as skipped");
  check(digs >= 2, "blocks: with no block to build with the bot stopped digging");
  after = countsNow();
  check(after.sent[1] - before.sent[1] == after.ok[1] - before.ok[1] + after.refused[1] - before.refused[1] ||
            after.sent[1] - before.sent[1] == after.ok[1] - before.ok[1] + after.refused[1] - before.refused[1] + 1,
        "blocks: sent is not ok plus refused plus the one under way");

  // 5. Flying: an altitude takes the bot off the ground and the activities wait.
  fleet.setAltitude(true, 80.0);
  bool acted = false;
  bool flew = false;
  // What was under way is dropped; give that a moment.
  collect(a.p, 500, [&](int, Buf&) { return false; });
  collect(a.p, 2500, [&](int id, Buf& body) {
    if (id == pid(SbPlay::USE_ITEM_ON) || id == pid(SbPlay::USE_ITEM)) acted = true;
    if (id == pid(SbPlay::PLAYER_ACTION) && !body.b.empty() && body.b[0] == kActionStartDestroy) acted = true;
    Move m;
    if (isMove(id) && readMove(body, m) && m.y > 70) flew = true;
    return false;
  });
  check(flew, "blocks: the bot did not rise to the altitude");
  check(!acted, "blocks: the bot acted while it flew");

  fleet.stopAll();
  fleet.stop();
  ::close(a.p.fd);
  ::close(lst);
}

// fluids: pour from a bucket by looking at a block, take it up again, and leave a share to flow.
static void testFluidsRole() {
  int port = 0;
  int lst = listenEphemeral(port);
  Fleet fleet(1);
  fleet.start();
  fleet.setActivityRate(600);
  fleet.setActivityFlow(0.0);
  ChunkPlan plan;
  plan.top = stateOf("dirt");
  ActionPeer a;
  const Ids& k = ids();
  joinFlat(fleet, port, lst, a, "Wet1", plan, {{itemOf("cobblestone"), 8}, {k.itemWaterBucket, 1}});
  Counts before = countsNow();
  // The role comes once the bot stands: it applies to a bot that is already in the world.
  fleet.setActivity(parseActivity("fluids=1"));

  // The bucket is in the second slot: the bot takes it in hand, then uses it.
  Sent s;
  check(nextAction(a, {pid(SbPlay::SET_CARRIED_ITEM), pid(SbPlay::USE_ITEM)}, kPatienceMs, s) && s.id == pid(SbPlay::SET_CARRIED_ITEM) &&
            s.body == (std::vector<uint8_t>{0, 1}),
        "fluids: the bucket was not taken in hand first");
  check(nextAction(a, {pid(SbPlay::USE_ITEM), pid(SbPlay::USE_ITEM_ON)}, kPatienceMs, s) && s.id == pid(SbPlay::USE_ITEM), "fluids: no use of the bucket");
  Reader use(s.body.data(), s.body.size());
  check(use.var() == 0 && use.var() == 1, "fluids: main hand, sequence 1");
  float yaw = use.f32();
  float pitch = use.f32();
  check(use.ok && use.left() == 0 && pitch > 10.f && pitch < 89.f, "fluids: the bot does not look down at the ground, pitch " + std::to_string(pitch));
  // Where that look meets the ground at y 64, from eyes 1.62 above the bot's feet.
  const Move& at = a.moves.back();
  double reach = 1.62 / std::tan(pitch * kPi / 180.0);
  double tx = at.x - std::sin(yaw * kPi / 180.0) * reach;
  double tz = at.z + std::cos(yaw * kPi / 180.0) * reach;
  BlockPos poured{static_cast<int>(std::floor(tx)), 64, static_cast<int>(std::floor(tz))};
  check(std::fabs(tx - (poured.x + 0.5)) < 0.02 && std::fabs(tz - (poured.z + 0.5)) < 0.02,
        "fluids: the look does not meet the middle of a block's top, " + std::to_string(tx) + " " + std::to_string(tz));
  check(std::max(std::fabs(poured.x + 0.5 - at.x), std::fabs(poured.z + 0.5 - at.z)) >= 2.0, "fluids: poured at the bot's own feet");
  checkReach(a, poured, "fluids: the pour");
  sendBlock(a.p, poured, k.waterSource);
  sendHotbarSlot(a.p, 1, k.itemBucket, 1);
  sendAck(a.p, 1);

  // It runs a second, then the bot takes it up: the empty bucket, looking into the source.
  size_t ticksAtPour = a.ticks;
  check(nextAction(a, {pid(SbPlay::USE_ITEM), pid(SbPlay::USE_ITEM_ON), pid(SbPlay::PLAYER_ACTION)}, kPatienceMs, s) && s.id == pid(SbPlay::USE_ITEM),
        "fluids: the bot did not take the water up");
  check(a.ticks - ticksAtPour >= 19, "fluids: taken up after " + std::to_string(a.ticks - ticksAtPour) + " ticks, not 20");
  check(countsNow().ok[2] - before.ok[2] == 1, "fluids: the pour was not counted ok");
  Reader scoop(s.body.data(), s.body.size());
  check(scoop.var() == 0 && scoop.var() == 2, "fluids: sequence 2");
  float yaw2 = scoop.f32();
  float pitch2 = scoop.f32();
  const Move& at2 = a.moves.back();
  double reach2 = (1.62 - 0.4) / std::tan(pitch2 * kPi / 180.0);
  double sx = at2.x - std::sin(yaw2 * kPi / 180.0) * reach2;
  double sz = at2.z + std::cos(yaw2 * kPi / 180.0) * reach2;
  check(std::fabs(sx - (poured.x + 0.5)) < 0.02 && std::fabs(sz - (poured.z + 0.5)) < 0.02, "fluids: the bot does not look into the water it poured");
  sendBlock(a.p, poured, 0);
  sendHotbarSlot(a.p, 1, k.itemWaterBucket, 1);
  sendAck(a.p, 2);
  waitFor([&] { return countsNow().ok[2] - before.ok[2] == 2; }, kPatienceMs, "fluids: the water taken up counted ok");

  // Every pour left to flow: the bot does not take this one up, here or later, and with
  // its bucket empty and no other water in reach it has nothing to do.
  fleet.setActivityFlow(1.0);
  check(nextAction(a, {pid(SbPlay::USE_ITEM)}, kPatienceMs, s), "fluids: no second pour");
  Reader third(s.body.data(), s.body.size());
  third.var();
  uint32_t seq3 = third.var();
  float yaw3 = third.f32();
  float pitch3 = third.f32();
  const Move& at3 = a.moves.back();
  double reach3 = 1.62 / std::tan(pitch3 * kPi / 180.0);
  BlockPos left{static_cast<int>(std::floor(at3.x - std::sin(yaw3 * kPi / 180.0) * reach3)), 64,
                static_cast<int>(std::floor(at3.z + std::cos(yaw3 * kPi / 180.0) * reach3))};
  sendBlock(a.p, left, k.waterSource);
  sendHotbarSlot(a.p, 1, k.itemBucket, 1);
  sendAck(a.p, static_cast<int>(seq3));
  waitFor([&] { return countsNow().ok[2] - before.ok[2] == 3; }, kPatienceMs, "fluids: the pour left to flow counted ok");
  bool usedAgain = false;
  collect(a.p, 2500, [&](int id, Buf&) {
    if (id == pid(SbPlay::USE_ITEM)) usedAgain = true;
    return false;
  });
  check(!usedAgain, "fluids: the bot took up water it had left to flow");
  // Water somebody else left, two blocks from the bot: that it takes.
  const Move& at4 = a.moves.back();
  BlockPos other{static_cast<int>(std::floor(at4.x)) + (left.x > at4.x ? -2 : 2), 64, static_cast<int>(std::floor(at4.z))};
  sendBlock(a.p, other, k.waterSource);
  check(nextAction(a, {pid(SbPlay::USE_ITEM)}, kPatienceMs, s), "fluids: an empty bucket and water in reach, and the bot did not fill it");
  Reader fourth(s.body.data(), s.body.size());
  fourth.var();
  uint32_t seq4 = fourth.var();
  sendBlock(a.p, other, 0);
  sendHotbarSlot(a.p, 1, k.itemWaterBucket, 1);
  sendAck(a.p, static_cast<int>(seq4));
  waitFor([&] { return countsNow().ok[2] - before.ok[2] == 4; }, kPatienceMs, "fluids: a filled bucket counted ok");

  // No bucket at all: skipped, and counted.
  sendHotbarSlot(a.p, 1, -1, 0);
  uint64_t noItem = countsNow().noItem;
  waitFor([&] { return countsNow().noItem > noItem; }, kPatienceMs, "fluids: no bucket counted as skipped");

  fleet.stopAll();
  fleet.stop();
  ::close(a.p.fd);
  ::close(lst);
}

// redstone: a lever it has seen, a point the operator named, dust beside dust.
static void testRedstoneRole() {
  int port = 0;
  int lst = listenEphemeral(port);
  Fleet fleet(1);
  fleet.start();
  fleet.setActivityRate(600);
  uint16_t lever = stateOf("lever");
  uint16_t wire = stateOf("redstone_wire");
  const BlockPos leverAt{10, 64, 8};
  ChunkPlan plan;
  plan.top = stateOf("dirt");
  plan.set = [&](int cx, int cz, int baseY, std::array<uint16_t, 4096>& blocks) {
    if (cx == 0 && cz == 0 && baseY == 64) blocks[static_cast<size_t>(sectionIndex(leverAt.x, leverAt.y, leverAt.z))] = lever;
  };
  ActionPeer a;
  const Ids& k = ids();
  // Blocks in the first two slots: a hand that would build on what it clicks.
  joinFlat(fleet, port, lst, a, "Red1", plan, {{itemOf("cobblestone"), 8}, {k.itemRedstone, 8}});
  Counts before = countsNow();
  // The role comes once the bot stands: it applies to a bot that is already in the world.
  fleet.setActivity(parseActivity("redstone=1"));

  // The lever: with an empty hand, so nothing is built on it.
  Sent s;
  check(nextAction(a, {pid(SbPlay::SET_CARRIED_ITEM), pid(SbPlay::USE_ITEM_ON)}, kPatienceMs, s) && s.id == pid(SbPlay::SET_CARRIED_ITEM),
        "redstone: the bot clicked with a block in its hand");
  int hand = (s.body[0] << 8) | s.body[1];
  check(hand >= 2 && hand <= 8, "redstone: took slot " + std::to_string(hand) + " in hand, which is not empty");
  check(nextAction(a, {pid(SbPlay::USE_ITEM_ON), pid(SbPlay::PLAYER_ACTION)}, kPatienceMs, s) && s.id == pid(SbPlay::USE_ITEM_ON), "redstone: no click");
  Reader use(s.body.data(), s.body.size());
  use.var();
  check(unpackBlockPos(use.i64()) == leverAt, "redstone: the click is not on the lever");
  use.var();
  check(use.f32() == 0.5f && use.f32() == 0.5f && use.f32() == 0.5f, "redstone: the click is not in the lever's block");
  use.u8();
  use.u8();
  uint32_t seq = use.var();
  // The lever thrown: its state changes. The server sends the block and the one above.
  sendBlock(a.p, leverAt, static_cast<uint32_t>(lever + 1));
  sendBlock(a.p, BlockPos{leverAt.x, leverAt.y + 1, leverAt.z}, 0);
  sendAck(a.p, static_cast<int>(seq));
  waitFor([&] { return countsNow().ok[3] - before.ok[3] == 1; }, kPatienceMs, "redstone: a thrown lever counted ok");

  // A click the server does nothing with: the same state comes back.
  check(nextAction(a, {pid(SbPlay::USE_ITEM_ON)}, kPatienceMs, s), "redstone: no second click");
  Reader second(s.body.data(), s.body.size());
  second.var();
  second.i64();
  second.var();
  second.skip(14);
  uint32_t seq2 = second.var();
  sendBlock(a.p, leverAt, static_cast<uint32_t>(lever + 1));
  sendAck(a.p, static_cast<int>(seq2));
  waitFor([&] { return countsNow().refused[3] - before.refused[3] == 1; }, kPatienceMs, "redstone: a click that changed nothing counted refused");

  // The lever goes, and the operator names a block: the one under the bot, which is in
  // reach wherever in its box the bot is by now. The bot clicks it.
  sendBlock(a.p, leverAt, 0);
  const BlockPos point{8, 63, 8};
  fleet.setActivityPoints(Role::Redstone, {point});
  BlockPos clicked{0, -999, 0};
  uint32_t seq3 = 0;
  for (int i = 0; i < 20 && clicked != point; i++) {
    check(nextAction(a, {pid(SbPlay::USE_ITEM_ON)}, kPatienceMs, s), "redstone: no click on the point");
    Reader r(s.body.data(), s.body.size());
    r.var();
    clicked = unpackBlockPos(r.i64());
    r.var();
    r.skip(14);
    seq3 = r.var();
    // A last click on the lever that has gone: nothing changes.
    if (clicked != point) sendAck(a.p, static_cast<int>(seq3));
  }
  check(clicked == point, "redstone: the bot never clicked the operator's point");
  Counts mid = countsNow();
  sendBlock(a.p, point, stateOf("cobblestone"));
  sendAck(a.p, static_cast<int>(seq3));
  waitFor([&] { return countsNow().ok[3] - mid.ok[3] >= 1; }, kPatienceMs, "redstone: the point counted ok");
  fleet.setActivityPoints(Role::Redstone, {});
  // The clicks on it that were on their way are answered as nothing changed.
  collect(a.p, 300, [&](int id, Buf& body) {
    if (id != pid(SbPlay::USE_ITEM_ON)) return false;
    Reader r(body.b.data(), body.b.size());
    r.var();
    r.i64();
    r.var();
    r.skip(14);
    sendAck(a.p, static_cast<int>(r.var()));
    return false;
  });

  // Dust beside dust: the bot takes the redstone in hand and lays it on the block beside a wire.
  const BlockPos wireAt{6, 64, 9};
  sendBlock(a.p, wireAt, wire);
  BlockPos laidOn;
  uint32_t seq4 = 0;
  bool took = false;
  for (int i = 0; i < 40; i++) {
    check(nextAction(a, {pid(SbPlay::USE_ITEM_ON), pid(SbPlay::SET_CARRIED_ITEM)}, kPatienceMs, s), "redstone: no dust laid");
    if (s.id == pid(SbPlay::SET_CARRIED_ITEM)) {
      took = s.body == (std::vector<uint8_t>{0, 1});
      continue;
    }
    Reader r(s.body.data(), s.body.size());
    r.var();
    laidOn = unpackBlockPos(r.i64());
    uint32_t face = r.var();
    r.skip(14);
    seq4 = r.var();
    check(face == static_cast<uint32_t>(kFaceUp), "redstone: dust not laid on a top face");
    break;
  }
  check(took, "redstone: the redstone was not taken in hand");
  check(laidOn.y == 63 && std::abs(laidOn.x - wireAt.x) + std::abs(laidOn.z - wireAt.z) == 1, "redstone: the dust is not beside the wire");
  BlockPos dust{laidOn.x, 64, laidOn.z};
  Counts beforeDust = countsNow();
  sendBlock(a.p, dust, wire);
  sendAck(a.p, static_cast<int>(seq4));
  waitFor([&] { return countsNow().ok[3] - beforeDust.ok[3] == 1; }, kPatienceMs, "redstone: laid dust counted ok");
  // And takes its own dust up again: wire breaks at once, so the start is the whole of it.
  bool undug = false;
  for (int i = 0; i < 40 && !undug; i++) {
    check(nextAction(a, {pid(SbPlay::USE_ITEM_ON), pid(SbPlay::PLAYER_ACTION)}, kPatienceMs, s), "redstone: the bot's dust was never taken up");
    Reader r(s.body.data(), s.body.size());
    if (s.id == pid(SbPlay::USE_ITEM_ON)) {
      // More dust, beside what is there now. Refuse it.
      r.var();
      BlockPos on = unpackBlockPos(r.i64());
      r.var();
      r.skip(14);
      uint32_t q = r.var();
      sendBlock(a.p, BlockPos{on.x, on.y + 1, on.z}, 0);
      sendAck(a.p, static_cast<int>(q));
      continue;
    }
    uint32_t action = r.var();
    BlockPos pos = unpackBlockPos(r.i64());
    r.u8();
    uint32_t q = r.var();
    check(action == static_cast<uint32_t>(kActionStartDestroy) && pos == dust, "redstone: the bot broke something that is not its dust");
    sendBlock(a.p, dust, 0);
    sendAck(a.p, static_cast<int>(q));
    undug = true;
  }
  check(undug, "redstone: the bot's dust was never taken up");

  // A wire that another role's point guards (a stage that is not for the redstone role) gets no dust beside it.
  fleet.setActivityPoints(Role::Blocks, {wireAt});
  // What was on its way when the point was named is answered as refused.
  collect(a.p, 1500, [&](int id, Buf& body) {
    if (id != pid(SbPlay::USE_ITEM_ON)) return false;
    Reader r(body.b.data(), body.b.size());
    r.var();
    BlockPos on = unpackBlockPos(r.i64());
    r.var();
    r.skip(14);
    uint32_t q = r.var();
    sendBlock(a.p, BlockPos{on.x, on.y + 1, on.z}, 0);
    sendAck(a.p, static_cast<int>(q));
    return false;
  });
  bool laidLate = false;
  collect(a.p, 1500, [&](int id, Buf&) {
    if (id == pid(SbPlay::USE_ITEM_ON)) laidLate = true;
    return false;
  });
  check(!laidLate, "redstone: dust was laid beside a wire another role's point guards");
  // With a redstone point there as well the stage is the redstone role's again.
  fleet.setActivityPoints(Role::Redstone, {point});
  check(nextAction(a, {pid(SbPlay::USE_ITEM_ON)}, kPatienceMs, s), "redstone: nothing used where a redstone point stands beside the guard");
  fleet.setActivityPoints(Role::Redstone, {});
  fleet.setActivityPoints(Role::Blocks, {});

  fleet.stopAll();
  fleet.stop();
  ::close(a.p.fd);
  ::close(lst);
}

// mobs: the nearest living thing that is not a player, hit and then swung at.
static void testMobsRole() {
  int port = 0;
  int lst = listenEphemeral(port);
  Fleet fleet(1);
  fleet.start();
  fleet.setActivityRate(600);
  ChunkPlan plan;
  plan.top = stateOf("dirt");
  ActionPeer a;
  joinFlat(fleet, port, lst, a, "Hit1", plan, {});
  Counts before = countsNow();
  // The role comes once the bot stands: it applies to a bot that is already in the world.
  fleet.setActivity(parseActivity("mobs=1"));
  const Ids& k = ids();
  int cow = entityByName("cow");
  // The bot follows mobs from the moment it has the role, not before.
  waitFor([&] { return journalCount("Hit1 role mobs") == 1; }, kPatienceMs, "mobs: the role line");
  // A player and an item right beside the bot, a cow two blocks off, another far away.
  sendEntity(a.p, 70, k.entityPlayer, 9.0, 64.0, 8.5);
  sendEntity(a.p, 71, k.entityItem, 8.5, 64.0, 9.0);
  sendEntity(a.p, 72, entityByName("armor_stand"), 8.0, 64.0, 8.5);
  // Another server's player as the mod shows them: a mannequin, nearer than any cow.
  sendEntity(a.p, 73, entityByName("mannequin"), 8.5, 64.0, 8.0);
  sendEntity(a.p, 77, cow, 10.5, 64.0, 8.5);
  sendEntity(a.p, 78, cow, 40.5, 64.0, 8.5);

  Sent s;
  check(nextAction(a, {pid(SbPlay::ATTACK), pid(SbPlay::PUNCH)}, kPatienceMs, s) && s.id == pid(SbPlay::ATTACK), "mobs: the swing came before the hit");
  check(s.body == attackBody(77), "mobs: the bot hit something that is not the cow beside it");
  check(nextAction(a, {pid(SbPlay::ATTACK), pid(SbPlay::PUNCH)}, kPatienceMs, s) && s.id == pid(SbPlay::PUNCH) && s.body.empty(), "mobs: no swing after the hit");
  // The cow is hurt, and the server says this bot did it.
  sendDamage(a.p, 77, a.entityId);
  waitFor([&] { return countsNow().ok[4] - before.ok[4] == 1; }, kPatienceMs, "mobs: a hurt cow counted ok");

  // The next hit lands on nothing the server tells of: refused after a second.
  check(nextAction(a, {pid(SbPlay::ATTACK)}, kPatienceMs, s) && s.body == attackBody(77), "mobs: no second hit");
  waitFor([&] { return countsNow().refused[4] - before.refused[4] == 1; }, kPatienceMs, "mobs: a hit with no hurt counted refused");

  // The one after: the cow is hurt in that second, but not by this bot (another player's
  // hit, a fall), and something else is hurt by it. Neither is this hit landing.
  check(nextAction(a, {pid(SbPlay::ATTACK)}, kPatienceMs, s) && s.body == attackBody(77), "mobs: no third hit");
  sendDamage(a.p, 77, 4242);
  sendDamage(a.p, 77, -1);
  sendDamage(a.p, 78, a.entityId);
  Buf tilt;
  tilt.wVar(77);
  tilt.wF32(0.f);
  sendPacket(a.p, pid(CbPlay::HURT_ANIMATION), tilt);
  waitFor([&] { return countsNow().refused[4] - before.refused[4] == 2; }, kPatienceMs, "mobs: a cow somebody else hurt counted refused");
  check(countsNow().ok[4] - before.ok[4] == 1, "mobs: a cow somebody else hurt counted ok");

  // The cow walks 30 blocks east, in steps as the server sends them: out of reach, no more hits.
  for (int i = 0; i < 16; i++) {
    Buf move;
    move.wVar(77);
    if (i % 2 == 0) {
      move.wVar(1);  // on the ground, one delta
      move.wU16(static_cast<uint16_t>(8191));
      move.wU16(0);
      move.wU16(0);
    } else {
      move.wVar(1 | (2 << 1));  // two steps
      for (int step = 0; step < 2; step++) {
        move.wVar(1);
        move.wU16(static_cast<uint16_t>(4096));
        move.wU16(0);
        move.wU16(0);
      }
    }
    if (i % 2 == 1) {
      move.wU8(0);
      move.wU8(0);
    }
    sendPacket(a.p, pid(i % 2 == 0 ? CbPlay::MOVE_ENTITY_POS : CbPlay::MOVE_ENTITY_POS_ROT), move);
  }
  // A marker the bot answers once it has read the moves.
  Buf keep;
  keep.wI64(5150);
  sendPacket(a.p, pid(CbPlay::KEEP_ALIVE), keep);
  bool marked = false;
  bool hitAfter = false;
  collect(a.p, 2500, [&](int id, Buf& body) {
    if (id == pid(SbPlay::KEEP_ALIVE) && body.rI64() == 5150) marked = true;
    else if (id == pid(SbPlay::ATTACK) && marked) hitAfter = true;
    return false;
  });
  check(marked && !hitAfter, "mobs: the bot hit a cow that had walked away");
  // It comes back by a position sync, and is hit again; then it is removed.
  Buf sync;
  sync.wVar(77);
  sync.wVar(0);
  sync.wF64(9.5);
  sync.wF64(64.0);
  sync.wF64(9.5);
  sync.wF32(0.f);
  sync.wF32(0.f);
  sync.wU8(1);
  sendPacket(a.p, pid(CbPlay::ENTITY_POSITION_SYNC), sync);
  check(nextAction(a, {pid(SbPlay::ATTACK)}, kPatienceMs, s) && s.body == attackBody(77), "mobs: the cow came back and was not hit");
  Buf gone;
  gone.wVar(2);
  gone.wVar(77);
  gone.wVar(78);
  sendPacket(a.p, pid(CbPlay::REMOVE_ENTITIES), gone);
  sendPacket(a.p, pid(CbPlay::KEEP_ALIVE), keep);
  marked = false;
  hitAfter = false;
  collect(a.p, 2500, [&](int id, Buf& body) {
    if (id == pid(SbPlay::KEEP_ALIVE) && body.rI64() == 5150) marked = true;
    else if (id == pid(SbPlay::ATTACK) && marked) hitAfter = true;
    return false;
  });
  check(marked && !hitAfter, "mobs: the bot hit a cow that was gone, or a player, an item or an armor stand");

  fleet.stopAll();
  fleet.stop();
  ::close(a.p.fd);
  ::close(lst);
}

// items: change the hand, drop one item, walk over it and pick it up.
static void testItemsRole() {
  int port = 0;
  int lst = listenEphemeral(port);
  Fleet fleet(1);
  fleet.start();
  fleet.setActivityRate(60);
  ChunkPlan plan;
  plan.top = stateOf("dirt");
  ActionPeer a;
  joinFlat(fleet, port, lst, a, "Drop1", plan, {{itemOf("cobblestone"), 5}, {-1, 0}, {itemOf("stick"), 3}}, 2.0);
  Counts before = countsNow();
  // The role comes once the bot stands: it applies to a bot that is already in the world.
  fleet.setActivity(parseActivity("items=1"));
  const Ids& k = ids();

  waitFor([&] { return journalCount("Drop1 role items") == 1; }, kPatienceMs, "items: the role line");
  // The next slot that holds something is the third: taken in hand, then one item dropped.
  Sent s;
  check(nextAction(a, {pid(SbPlay::SET_CARRIED_ITEM), pid(SbPlay::PLAYER_ACTION)}, kPatienceMs, s) && s.id == pid(SbPlay::SET_CARRIED_ITEM) &&
            s.body == (std::vector<uint8_t>{0, 2}),
        "items: the hand did not change to the next slot that holds something");
  check(nextAction(a, {pid(SbPlay::SET_CARRIED_ITEM), pid(SbPlay::PLAYER_ACTION)}, kPatienceMs, s) && s.id == pid(SbPlay::PLAYER_ACTION), "items: no drop");
  check(s.body == playerActionBody(kActionDropItem, BlockPos{0, 0, 0}, kFaceDown, 0), "items: the drop is not DROP_ITEM with no block and sequence 0");
  // The item appears at the bot's eyes and lands two blocks ahead.
  const Move& at = a.moves.back();
  sendEntity(a.p, 500, k.entityItem, at.x, at.y + 1.3, at.z);
  waitFor([&] { return countsNow().ok[5] - before.ok[5] == 1; }, kPatienceMs, "items: a dropped item counted ok");
  // It lands two blocks from the bot, toward the middle of its box.
  double toX = 8.5 - at.x;
  double toZ = 8.5 - at.z;
  double far = std::hypot(toX, toZ);
  double goalX = far < 0.5 ? at.x + 2.0 : at.x + toX / far * 2.0;
  double goalZ = far < 0.5 ? at.z : at.z + toZ / far * 2.0;
  Buf land;
  land.wVar(500);
  land.wVar(0);
  land.wF64(goalX);
  land.wF64(64.0);
  land.wF64(goalZ);
  land.wF32(0.f);
  land.wF32(0.f);
  land.wU8(1);
  sendPacket(a.p, pid(CbPlay::ENTITY_POSITION_SYNC), land);

  // The second drop is from the first slot (the hand goes round), and nothing appears: refused.
  check(nextAction(a, {pid(SbPlay::SET_CARRIED_ITEM)}, kPatienceMs, s) && s.body == (std::vector<uint8_t>{0, 0}), "items: the hand did not go round");
  waitFor([&] { return countsNow().refused[5] - before.refused[5] >= 1; }, kPatienceMs, "items: a drop with no item on the ground counted refused");

  // Two seconds after it was dropped the item can be picked up: the bot walks to it,
  // faster than its crawl would ever take it there.
  bool reached = false;
  collect(a.p, kPatienceMs, [&](int id, Buf& body) {
    Move m;
    if (isMove(id) && readMove(body, m) && std::hypot(m.x - goalX, m.z - goalZ) < 1.0) reached = true;
    return reached;
  });
  check(reached, "items: the bot did not walk over the item it dropped");
  Buf take;
  take.wVar(500);
  take.wVar(static_cast<uint32_t>(a.entityId));
  take.wVar(1);
  sendPacket(a.p, pid(CbPlay::TAKE_ITEM_ENTITY), take);
  waitFor([&] { return countsNow().picked - before.picked == 1; }, kPatienceMs, "items: a picked up item counted");

  // Nothing in the hotbar: skipped, and counted.
  for (int slot = 0; slot < 3; slot++) sendHotbarSlot(a.p, slot, -1, 0);
  uint64_t noItem = countsNow().noItem;
  waitFor([&] { return countsNow().noItem > noItem; }, kPatienceMs, "items: an empty hotbar counted as skipped");

  fleet.stopAll();
  fleet.stop();
  ::close(a.p.fd);
  ::close(lst);
}

// 400 bots, each on a world with blocks, an inventory and a cow, every role in use at the
// highest rate: the tick pass stays under the tick.
// The system chat packet: a text component, then whether it goes above the hotbar. `styled` sends the words as a
// compound with a colour, as a server's chat line is; else as a literal.
static void sendSystemChat(Peer& p, const std::string& words, bool overlay, bool styled = false) {
  Buf b;
  auto str = [&](const std::string& s) {
    b.wU16(static_cast<uint16_t>(s.size()));
    b.wRaw(reinterpret_cast<const uint8_t*>(s.data()), s.size());
  };
  if (styled) {
    b.wU8(10);
    b.wU8(8);
    str("text");
    str(words);
    b.wU8(8);
    str("color");
    str("yellow");
    b.wU8(0);
  } else {
    b.wU8(8);
    str(words);
  }
  b.wBool(overlay);
  sendPacket(p, pid(CbPlay::SYSTEM_CHAT), b);
}

// What a CrowdyCraft server tells a player whose record is not saved, word for word (its cluster/UnsavedRecord).
static void testToldInPlayWords() {
  check(readToldInPlay("You carry too much to save: 1,184 KB, and the limit is 1,024 KB. Written books weigh the most. Until your things are saved, "
                       "you can't use chests, place blocks, pick anything up, or cross to another server, and nobody can pick up what you throw. "
                       "Throw things down until the chat says your things are saved. Once they are saved, anyone can pick up what you threw.") == ToldPlay::TooBig,
        "told in play: the record is too big");
  check(readToldInPlay("You carry too much. Throw things down first.") == ToldPlay::TooMuch, "told in play: stopped, too much");
  check(readToldInPlay("You carry too much. Get off, or throw things down first.") == ToldPlay::TooMuch, "told in play: stopped, too much, riding");
  check(readToldInPlay("You carry too much to pick that up. Throw things down first.") == ToldPlay::TakeRefused, "told in play: a thing left lying");
  check(readToldInPlay("You carry too much to pick that up. Get off, or throw things down first.") == ToldPlay::TakeRefused, "told in play: a thing left lying, riding");
  check(readToldInPlay("Your things could not be saved just now, so nothing moved. Try again in a moment.") == ToldPlay::Unsaved, "told in play: not saved just now");
  check(readToldInPlay("Your things are saved again.") == ToldPlay::SavedAgain, "told in play: saved again");
  // An arrival not yet claimed in CK (cks-minecraft-mod PR 135, merged 2026-12-07): the server's own words.
  check(readToldInPlay("You are still crossing to this server, so nothing moved. Try again in a moment.") == ToldPlay::StillCrossing, "told in play: still crossing");
  check(readToldInPlay("CrowdyCraft: load accounts build only near the ground, inside the cluster.") == ToldPlay::OutsideBox, "told in play: the build box");
  // A stop in words the client was not taught is counted as one it does not know, not passed over: a new line of
  // the mod's is seen in `stats` and `look`, and is then given its own name here.
  check(readToldInPlay("Something new happened, so nothing moved. Try again in a moment.") == ToldPlay::StopUnknown, "told in play: any stop not known");
  check(readToldInPlay("<Load2> I stood still, so nothing moved. Sorry.") == ToldPlay::Other, "told in play: a player's chat is not the server's stop");
  for (const char* other : {"", "Load2 joined the game", "multiplayer.player.joined", "This opens your ender chest only while you carry too much to save. Use an ender chest block.",
                            "<Load2> You carry too much. Throw things down first.", "The shared world is full right now."}) {
    check(readToldInPlay(other) == ToldPlay::Other, std::string("told in play: none of them: ") + other);
  }
}

// A bot the server stops because its record is not saved: the refusal is counted as refused, as before, and
// as one the bot was told about; a refusal with no words before it is not. What it is told is counted by kind.
static void testToldInPlay() {
  int port = 0;
  int lst = listenEphemeral(port);
  Fleet fleet(1);
  fleet.start();
  fleet.setActivityRate(600);
  uint16_t dirt = stateOf("dirt");
  ChunkPlan plan;
  plan.top = dirt;
  ActionPeer a;
  joinFlat(fleet, port, lst, a, "Heavy1", plan, {{itemOf("cobblestone"), 2}});
  Counts before = countsNow();
  Counters& c = counters();
  uint64_t tooBig0 = c.toldTooBig.load(), tooMuch0 = c.toldTooMuch.load(), take0 = c.toldTakeRefused.load(), unsaved0 = c.toldUnsaved.load(),
           again0 = c.toldSavedAgain.load(), told0 = c.actRefusedTold.load();
  fleet.setActivity(parseActivity("blocks=1"));

  // 1. A dig the server refuses and says nothing about: refused, and not one the bot was told about.
  Sent s;
  check(nextAction(a, {pid(SbPlay::PLAYER_ACTION), pid(SbPlay::USE_ITEM_ON)}, kPatienceMs, s) && s.id == pid(SbPlay::PLAYER_ACTION), "told in play: no dig");
  Reader start(s.body.data(), s.body.size());
  start.var();
  BlockPos dug = unpackBlockPos(start.i64());
  sendAck(a.p, 1);
  check(nextAction(a, {pid(SbPlay::PLAYER_ACTION)}, kPatienceMs, s), "told in play: no stop for the dig");
  sendBlock(a.p, dug, dirt);
  sendAck(a.p, 2);
  waitFor([&] { return countsNow().refused[1] - before.refused[1] == 1; }, kPatienceMs, "told in play: a dig refused with no words");
  check(c.actRefusedTold.load() == told0, "told in play: a refusal with no words counted as told");

  // 2. The record is found too big: the chat line, as the server styles it. Nothing is stopped by it.
  sendSystemChat(a.p, "You carry too much to save: 1,184 KB, and the limit is 1,024 KB. Written books weigh the most. Until your things are saved, "
                      "you can't use chests, place blocks, pick anything up, or cross to another server, and nobody can pick up what you throw. "
                      "Throw things down until the chat says your things are saved. Once they are saved, anyone can pick up what you threw.", false, true);
  waitFor([&] { return c.toldTooBig.load() - tooBig0 == 1; }, kPatienceMs, "told in play: the chat line that the record is too big");

  // 3. A build the server does not make, with the words above the hotbar: refused, and told.
  for (int tries = 0; tries < 4; tries++) {
    check(nextAction(a, {pid(SbPlay::PLAYER_ACTION), pid(SbPlay::USE_ITEM_ON)}, kPatienceMs, s), "told in play: no action after the chat line");
    if (s.id == pid(SbPlay::USE_ITEM_ON)) break;
    // A dig comes first when the turn is a dig's: let it be, and settle it as made.
    Reader dig(s.body.data(), s.body.size());
    uint32_t action = dig.var();
    BlockPos at = unpackBlockPos(dig.i64());
    dig.u8();
    uint32_t seq = dig.var();
    if (action == static_cast<uint32_t>(kActionStopDestroy)) sendBlock(a.p, at, 0);
    sendAck(a.p, static_cast<int>(seq));
  }
  check(s.id == pid(SbPlay::USE_ITEM_ON), "told in play: the bot does not build");
  Reader use(s.body.data(), s.body.size());
  use.var();
  BlockPos on = unpackBlockPos(use.i64());
  use.var();
  use.f32();
  use.f32();
  use.f32();
  use.u8();
  use.u8();
  uint32_t useSeq = use.var();
  uint64_t refusedBefore = countsNow().refused[1];
  sendSystemChat(a.p, "You carry too much. Throw things down first.", true);
  sendBlock(a.p, BlockPos{on.x, on.y + 1, on.z}, 0);
  sendAck(a.p, static_cast<int>(useSeq));
  waitFor([&] { return countsNow().refused[1] - refusedBefore == 1; }, kPatienceMs, "told in play: the build refused");
  waitFor([&] { return c.actRefusedTold.load() - told0 == 1; }, kPatienceMs, "told in play: the refused build counted as told");
  check(c.toldTooMuch.load() - tooMuch0 == 1, "told in play: the words above the hotbar counted");

  // 4. The other words, and words that are none of them.
  sendSystemChat(a.p, "You carry too much to pick that up. Throw things down first.", true);
  sendSystemChat(a.p, "Your things could not be saved just now, so nothing moved. Try again in a moment.", true);
  sendSystemChat(a.p, "Load2 joined the game", false, true);
  uint64_t box0 = c.toldOutsideBox.load();
  sendSystemChat(a.p, "CrowdyCraft: load accounts build only near the ground, inside the cluster.", true);
  sendSystemChat(a.p, "Your things are saved again.", false, true);
  waitFor([&] { return c.toldSavedAgain.load() - again0 == 1; }, kPatienceMs, "told in play: saved again");
  check(c.toldOutsideBox.load() - box0 == 1, "told in play: the build box's words counted once: " + formatStats(fleet.stats()));
  check(c.toldTakeRefused.load() - take0 == 1 && c.toldUnsaved.load() - unsaved0 == 1 && c.toldTooBig.load() - tooBig0 == 1 && c.toldTooMuch.load() - tooMuch0 == 1,
        "told in play: each kind counted once: " + formatStats(fleet.stats()));
  fleet.stopAll();
  fleet.stop();
  ::close(a.p.fd);
  ::close(lst);
}

static void testFourHundredActive() {
  const int kBots = 400;
  int port = 0;
  int lst = listenEphemeral(port);
  std::atomic<bool> serving{true};
  std::atomic<int> joined{0};
  // Connections on which the bot has hit a mob. Only a mobs bot does.
  std::atomic<int> hitters{0};
  std::vector<std::thread> peers;
  ChunkPlan plan;
  plan.top = stateOf("dirt");
  uint16_t lever = stateOf("lever");
  uint16_t wire = stateOf("redstone_wire");
  plan.set = [&](int, int, int baseY, std::array<uint16_t, 4096>& blocks) {
    if (baseY != 64) return;
    for (int i = 0; i < 16; i += 4) {
      blocks[static_cast<size_t>(sectionIndex(i, 64, (i * 5) & 15))] = lever;
      blocks[static_cast<size_t>(sectionIndex((i + 2) & 15, 64, (i * 3 + 1) & 15))] = wire;
    }
  };
  plan.feet = [](int, int) { return 64; };
  // Every bot gets the same 25 chunks: built once.
  std::vector<std::vector<uint8_t>> chunkFrames;
  for (int cx = -2; cx <= 2; cx++) {
    for (int cz = -2; cz <= 2; cz++) chunkFrames.push_back(encodeFrame(256, pid(CbPlay::LEVEL_CHUNK_WITH_LIGHT), blockChunk(cx, cz, plan)));
  }
  const Ids& k = ids();
  int cow = entityByName("cow");
  std::thread acceptor([&] {
    while (serving.load() && static_cast<int>(peers.size()) < kBots) {
      int fd = acceptWithin(lst, 100);
      if (fd < 0) continue;
      int index = static_cast<int>(peers.size());
      peers.emplace_back([fd, index, &serving, &joined, &hitters, &chunkFrames, &k, cow] {
        Peer p;
        p.fd = fd;
        JoinOptions o;
        o.x = 8.5;
        o.y = 64.0;
        o.z = 8.5;
        o.entityId = 1000 + index;
        joinWorld(p, o);
        for (const auto& frame : chunkFrames) sendAll(fd, frame);
        sendInventory(p, {{itemByName("cobblestone"), 64}, {k.itemWaterBucket, 1}, {k.itemRedstone, 64}, {itemByName("stick"), 64}});
        for (int i = 0; i < 6; i++) sendEntity(p, 5000 + i, cow, 4.5 + i * 2, 64.0, 6.5 + i);
        for (int i = 0; i < 6; i++) sendEntity(p, 6000 + i, k.entityItem, 5.5 + i * 2, 64.0, 10.5 - i);
        joined.fetch_add(1);
        // Reads what the bot sends, for the one packet that says a mob was hit.
        setRecvTimeout(fd, 200);
        bool hit = false;
        while (serving.load()) {
          std::vector<uint8_t> packet;
          if (readFrame(fd, p.acc, p.compression, packet)) {
            Buf body;
            if (!hit && packetIdOf(packet, body) == pid(SbPlay::ATTACK)) {
              hit = true;
              hitters.fetch_add(1);
            }
            continue;
          }
          // Nothing for 200 ms, or the bot is gone.
          uint8_t probe;
          ssize_t n = ::recv(fd, &probe, 1, MSG_PEEK);
          if (n == 0) break;
          if (n < 0 && errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR) break;
        }
        ::close(fd);
      });
    }
  });

  Counts before = countsNow();
  Fleet fleet(2);
  fleet.start();
  fleet.setBounds(parseBounds({"-20", "-20", "36", "36"}));
  fleet.setActivityRate(600);
  ActivitySpec roles = parseActivity("blocks=0.2,fluids=0.2,redstone=0.2,mobs=0.2,items=0.2");
  fleet.setActivity(roles);
  int mobsBots = 0;
  for (int i = 0; i < kBots; i++) {
    BotSpec spec;
    spec.name = "Act" + std::to_string(i + 1);
    if (roleFor(spec.name, roles) == Role::Mobs) mobsBots++;
    spec.host = "127.0.0.1";
    spec.port = port;
    spec.path = "wander";
    spec.bps = 4;
    spec.clearance = 8;
    spec.maxSeconds = 120;
    spec.logPath = "/dev/null";
    fleet.add(std::move(spec));
    if (i % 20 == 19) std::this_thread::sleep_for(std::chrono::milliseconds(20));
  }
  waitFor([&] { return fleet.stats().placed == static_cast<uint64_t>(kBots) && joined.load() == kBots; }, 120000, "400 active bots placed");
  std::this_thread::sleep_for(std::chrono::seconds(1));
  long rss = selfRssKb();
  fleet.stats();  // start a fresh tick maximum
  std::this_thread::sleep_for(std::chrono::seconds(4));
  FleetStats stats = fleet.stats();
  Counts after = countsNow();
  uint64_t sent = 0;
  for (size_t r = 1; r < static_cast<size_t>(kRoles); r++) {
    check(after.sent[r] > before.sent[r], std::string("400 active bots: no ") + roleName(static_cast<Role>(r)) + " action in 5 s");
    sent += after.sent[r] - before.sent[r];
  }
  // Every mobs bot was sent six cows with its join, one of them where it stands: every one
  // of them has hit a cow by now. (This test used to pass when any bot had, which was the
  // few whose first tick happened to fall inside their join.)
  check(mobsBots >= 60 && mobsBots <= 100, "400 active bots: " + std::to_string(mobsBots) + " mobs bots of 400 at a share of 0.2");
  check(hitters.load() == mobsBots,
        "400 active bots: " + std::to_string(hitters.load()) + " of " + std::to_string(mobsBots) + " mobs bots hit a cow in 5 s");
  std::cout << "protocol_test: 400 bots with every role at 600 actions a minute, 4 s: tick_ms_max=" << stats.tickMsMax << " actions=" << sent
            << " VmRSS_kB=" << rss << "\n";
  check(stats.placed == static_cast<uint64_t>(kBots), "400 active bots: " + formatStats(stats));
  check(stats.tickMsMax < 50, "400 active bots: a tick pass took " + std::to_string(stats.tickMsMax) + " ms");

  fleet.stopAll();
  waitFor([&] { return fleet.stats().closed == static_cast<uint64_t>(kBots); }, 60000, "400 active bots stopped");
  serving.store(false);
  acceptor.join();
  for (auto& t : peers) t.join();
  fleet.stop();
  ::close(lst);
}
