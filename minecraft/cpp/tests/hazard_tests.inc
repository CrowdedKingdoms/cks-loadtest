// Tests of what keeps a walking bot alive and moving: the look at the ground ahead, the
// step back when the world hurts it, the way out of a spot the server keeps putting it
// back at, what a bot that stands still sends, and the first connect made again.
// Included by protocol_test.cpp after activity_tests.inc, whose helpers it uses.

// ---------------------------------------------------------------------------------------
// The ground ahead: no sockets.

static void addChunks(World& world, const ChunkPlan& plan, int cx0, int cx1, int cz0, int cz1) {
  for (int cx = cx0; cx <= cx1; cx++) {
    for (int cz = cz0; cz <= cz1; cz++) {
      Buf chunk = blockChunk(cx, cz, plan);
      check(world.addChunk(chunk.b.data(), chunk.b.size()), "hazards: a chunk was not read");
    }
  }
}

// A step from (x, z) to (nx, nz) on a world where the walker stands at 64.
static Haz stepOn(const World& world, double x, double z, double nx, double nz, double feet = 64, double restedAt = 64, bool cover = false,
                  double maxRise = kNoRiseLimit) {
  CellLook look;
  lookCell(world, look, static_cast<int>(std::floor(nx)), static_cast<int>(std::floor(nz)), static_cast<int>(feet), 0);
  return stepHazard(world, look, x, z, nx, nz, feet, restedAt, cover, maxRise);
}

static void testHazardLooks() {
  uint16_t lava = ids().lavaSource;
  uint16_t water = ids().waterSource;
  uint16_t fire = stateOf("fire");
  uint16_t magma = stateOf("magma_block");
  uint16_t cactus = stateOf("cactus");
  uint16_t berry = stateOf("sweet_berry_bush");
  uint16_t snow = stateOf("powder_snow");
  check(hazardOfState(lava) == Haz::Lava && hazardOfState(fire) == Haz::Fire && hazardOfState(stateOf("soul_fire")) == Haz::Fire &&
            hazardOfState(stateOf("campfire")) == Haz::Fire && hazardOfState(magma) == Haz::Magma && hazardOfState(cactus) == Haz::Cactus &&
            hazardOfState(berry) == Haz::Berry && hazardOfState(snow) == Haz::PowderSnow,
        "hazards: the harmful blocks");
  check(hazardOfState(water) == Haz::None && hazardOfState(stateOf("dirt")) == Haz::None && hazardOfState(0) == Haz::None &&
            hazardOfState(kUnknownState) == Haz::None,
        "hazards: water, dirt, air and a block the bot does not keep are not harmful");
  for (int kind = 0; kind < kHazKinds; kind++) {
    check(std::string(kHazNames[kind]) == kHazardNames[kind], "hazards: the names in the stats keys");
  }

  // Chunk (0, 0): one of each in the middle of flat ground, a pit six deep and a ledge
  // three down. Chunks (1, 0) and (2, 0): water three deep from edge to edge.
  ChunkPlan plan;
  plan.top = stateOf("dirt");
  plan.set = [&](int cx, int cz, int baseY, std::array<uint16_t, 4096>& blocks) {
    auto put = [&](int x, int y, int z, uint16_t state) { blocks[static_cast<size_t>(sectionIndex(x, y, z))] = state; };
    if (cz != 0) return;
    if (cx == 0 && baseY == 48) {
      put(4, 63, 4, lava);
      put(4, 63, 12, magma);
      put(8, 63, 12, snow);
      for (int y = 58; y <= 63; y++) {
        for (int x = 12; x <= 13; x++) {
          for (int z = 3; z <= 5; z++) put(x, y, z, 0);
        }
      }
      for (int y = 61; y <= 63; y++) put(12, y, 8, 0);
      // Lava at the foot of a bank three blocks down, and a block further down.
      for (int y = 61; y <= 63; y++) put(1, y, 8, 0);
      put(1, 60, 8, lava);
      for (int y = 60; y <= 63; y++) put(1, y, 12, 0);
      put(1, 59, 12, lava);
    }
    if (cx == 0 && baseY == 64) {
      put(4, 64, 8, fire);
      put(8, 64, 4, cactus);
      put(8, 64, 8, berry);
    }
    if ((cx == 1 || cx == 2) && baseY == 48) {
      for (int x = 0; x < 16; x++) {
        for (int z = 0; z < 16; z++) {
          for (int y = 61; y <= 63; y++) put(x, y, z, water);
        }
      }
    }
  };
  plan.feet = [](int x, int z) {
    if (x == 8 && z == 4) return 65;
    if (x >= 12 && x <= 13 && z >= 3 && z <= 5) return 58;
    if (x == 12 && z == 8) return 61;
    if (x == 1 && z == 8) return 61;
    if (x == 1 && z == 12) return 60;
    return 64;
  };
  World world;
  addChunks(world, plan, 0, 2, 0, 0);

  struct Case {
    int x;
    int z;
    Haz kind;
  };
  const Case cases[] = {{4, 4, Haz::Lava}, {4, 8, Haz::Fire}, {4, 12, Haz::Magma}, {8, 4, Haz::Cactus}, {8, 8, Haz::Berry}, {8, 12, Haz::PowderSnow}};
  for (const Case& c : cases) {
    std::string what = std::string("hazards: ") + kHazNames[static_cast<size_t>(c.kind)];
    check(columnHazard(world, c.x, c.z, 64) == c.kind, what + " is not seen in its column");
    check(columnHazard(world, c.x + 1, c.z, 64) == Haz::None, what + " is seen in the column beside it");
    double zc = c.z + 0.5;
    // Two columns off, walking towards it: the step that enters the column beside it.
    check(stepOn(world, c.x + 2.25, zc, c.x + 2.05, zc) == Haz::None, what + ": a step two columns off was refused");
    check(stepOn(world, c.x + 2.05, zc, c.x + 1.85, zc) == c.kind, what + ": the step beside it was taken");
    // Diagonally too.
    check(stepOn(world, c.x + 2.05, c.z + 2.05, c.x + 1.9, c.z + 1.9) == c.kind, what + ": the step beside its corner was taken");
    // Beside it already (put there, or it came): along it and away are free, nearer is not.
    check(stepOn(world, c.x + 1.5, zc, c.x + 1.7, zc) == Haz::None, what + ": the step away was refused");
    check(stepOn(world, c.x + 1.5, zc, c.x + 1.5, zc + 0.2) == Haz::None, what + ": the step along it was refused");
    check(stepOn(world, c.x + 1.5, zc, c.x + 1.3, zc) == c.kind, what + ": the step nearer was taken");
    check(stepOn(world, c.x + 1.31, zc, c.x + 1.25, zc) == c.kind, what + ": the step onto it was taken");
    // In it: any step is the way out.
    check(stepOn(world, c.x + 0.5, zc, c.x + 0.7, zc) == Haz::None && stepOn(world, c.x + 0.5, zc, c.x + 0.4, zc) == Haz::None,
          what + ": a walker in it may not step");
    // With no block data there is nothing to see: the bot walks as it did.
    World bare;
    check(stepOn(bare, c.x + 2.05, zc, c.x + 1.85, zc) == Haz::None, what + ": seen in a world with no blocks");
  }
  // A pool at the foot of a bank counts down to three blocks under the feet, no further.
  check(stepOn(world, 3.05, 8.5, 2.85, 8.5) == Haz::Lava, "hazards: lava three blocks down beside the step was not seen");
  check(stepOn(world, 3.05, 12.5, 2.85, 12.5) == Haz::None, "hazards: lava four blocks down beside the step was seen");

  // A drop: more than three blocks is not walked off, three is, and a falling walker is not asked.
  check(stepOn(world, 11.5, 4.5, 12.5, 4.5, 58, 64) == Haz::Drop, "hazards: a drop of six was walked off");
  check(stepOn(world, 11.5, 8.5, 12.5, 8.5, 61, 64) == Haz::None, "hazards: a drop of three was refused");
  check(stepOn(world, 11.5, 4.5, 12.5, 4.5, 58, kNoStand) == Haz::None, "hazards: a walker in the air was refused a drop");
  check(stepOn(world, 11.5, 4.5, 12.5, 4.5, 64, 58) == Haz::None, "hazards: a step up was refused");

  // A rise, when `rise` sets one: more than that many blocks up is not gone up onto, that many
  // is, a walker in the air is not asked, and a drop is still a drop.
  check(stepOn(world, 12.5, 4.5, 11.5, 4.5, 64, 58, false, 3.0) == Haz::Rise, "hazards: a rise of six was gone up with rise 3");
  check(stepOn(world, 12.5, 8.5, 11.5, 8.5, 64, 61, false, 3.0) == Haz::None, "hazards: a rise of three was refused with rise 3");
  check(stepOn(world, 12.5, 4.5, 11.5, 4.5, 64, 58, false, 6.0) == Haz::None, "hazards: a rise of six was refused with rise 6");
  check(stepOn(world, 12.5, 4.5, 11.5, 4.5, 64, kNoStand, false, 3.0) == Haz::None, "hazards: a walker in the air was refused a rise");
  check(stepOn(world, 11.5, 4.5, 12.5, 4.5, 58, 64, false, 3.0) == Haz::Drop, "hazards: a drop of six was walked off with rise 3");

  // Water: three deep from x 16 to 47. Near the bank the walker can come out; in the
  // middle, 14 blocks from it, it cannot.
  check(deepWater(world, 20, 8, 64) && !deepWater(world, 8, 8, 64), "hazards: deep water");
  check(shoreNear(world, 20, 8, 64) && !shoreNear(world, 30, 8, 64), "hazards: the bank is near x 20 and not near x 30");
  check(overFluid(world, 20.5, 8.5, 64) && !overFluid(world, 15.9, 8.5, 64) && !overFluid(world, 8.5, 8.5, 64), "hazards: over water");
  check(stepOn(world, 15.5, 8.5, 16.5, 8.5) == Haz::None && stepOn(world, 20.5, 8.5, 21.5, 8.5) == Haz::None,
        "hazards: water with the bank near was refused");
  check(stepOn(world, 22.4, 8.5, 22.6, 8.5) == Haz::Water, "hazards: water with no way out was waded into");
  check(stepOn(world, 22.4, 8.5, 22.6, 8.5, 64, 64, true) == Haz::None, "hazards: under a roof the heightmap is not asked about water");

  // A look is kept for the same column, feet and count of block changes, and made again
  // when the count moves.
  CellLook look;
  check(lookCell(world, look, 5, 4, 64, 7).n == 1 && look.kind[0] == Haz::Lava && look.ox[0] == -1 && look.oz[0] == 0, "hazards: the look beside the lava");
  world.setBlock(4, 63, 4, stateOf("stone"));
  check(lookCell(world, look, 5, 4, 64, 7).n == 1, "hazards: a look was made again with no block change counted");
  check(lookCell(world, look, 5, 4, 64, 8).n == 0, "hazards: the lava set over is still seen");
  world.setBlock(5, 64, 5, fire);
  check(lookCell(world, look, 5, 4, 64, 9).n == 1 && look.kind[0] == Haz::Fire && look.oz[0] == 1, "hazards: fire lit beside the walker");
}

// ---------------------------------------------------------------------------------------
// Scripted servers.

// One bot on nine chunks of `plan` around the origin, placed at (x, y, z). Returns once
// it has sent a position from the ground (or at once, with `wait` false).
static void joinAt(Fleet& fleet, int port, int lst, ActionPeer& a, BotSpec spec, const ChunkPlan& plan, double x, double y, double z,
                   bool wait = true) {
  spec.host = "127.0.0.1";
  spec.port = port;
  spec.clearance = 8;
  if (spec.maxSeconds < 300) spec.maxSeconds = 300;
  spec.logPath = "/dev/null";
  std::string name = spec.name;
  fleet.add(std::move(spec));
  a.p.fd = acceptWithin(lst, kPatienceMs);
  if (a.p.fd < 0) fail(name + ": no connection");
  JoinOptions o;
  o.x = x;
  o.y = y;
  o.z = z;
  o.entityId = a.entityId;
  joinWorld(a.p, o);
  for (int cx = -1; cx <= 1; cx++) {
    for (int cz = -1; cz <= 1; cz++) sendPacket(a.p, pid(CbPlay::LEVEL_CHUNK_WITH_LIGHT), blockChunk(cx, cz, plan));
  }
  if (!wait) return;
  bool stands = false;
  collect(a.p, kPatienceMs, [&](int id, Buf& body) {
    Move m;
    if (isMove(id) && readMove(body, m) && !m.airborne) stands = true;
    return stands;
  });
  check(stands, name + ": the bot did not stand");
}

// Item 1 of the flake: the mobs a server sends in the same burst as the join, which is
// all in the bot's socket before its first tick, are followed.
static void testEarlyEntities() {
  int port = 0;
  int lst = listenEphemeral(port);
  Fleet fleet(1);
  fleet.start();
  fleet.setActivityRate(600);
  fleet.setActivity(parseActivity("mobs=1"));
  ChunkPlan plan;
  plan.top = stateOf("dirt");
  // Built before the bot is added, and sent in one write behind the join: nothing of the
  // scripted server's own work lies between the bot's first packet and its mobs.
  std::vector<uint8_t> burst;
  auto append = [&](int id, const Buf& body) {
    std::vector<uint8_t> frame = encodeFrame(256, id, body);
    burst.insert(burst.end(), frame.begin(), frame.end());
  };
  for (int cx = -1; cx <= 1; cx++) {
    for (int cz = -1; cz <= 1; cz++) append(pid(CbPlay::LEVEL_CHUNK_WITH_LIGHT), blockChunk(cx, cz, plan));
  }
  {
    Buf b;
    b.wVar(77);
    for (int i = 0; i < 16; i++) b.wU8(static_cast<uint8_t>(77 + i));
    b.wVar(static_cast<uint32_t>(entityByName("cow")));
    b.wF64(9.5);
    b.wF64(64.0);
    b.wF64(8.5);
    b.wU8(0);
    b.wU8(0);
    b.wU8(0);
    b.wU8(0);
    b.wVar(0);
    append(pid(CbPlay::ADD_ENTITY), b);
  }
  for (int round = 0; round < 5; round++) {
    BotSpec spec;
    spec.name = "Early" + std::to_string(round + 1);
    spec.host = "127.0.0.1";
    spec.port = port;
    spec.path = "wander";
    spec.waypoints = "2.5,2.5,14.5,14.5";
    spec.bps = 0.05;
    spec.maxSeconds = 300;
    spec.logPath = "/dev/null";
    ActionPeer a;
    fleet.add(spec);
    a.p.fd = acceptWithin(lst, kPatienceMs);
    if (a.p.fd < 0) fail("early: no connection");
    JoinOptions o;
    o.x = 8.5;
    o.y = 64.0;
    o.z = 8.5;
    o.entityId = a.entityId;
    joinWorld(a.p, o);
    check(a.p.compression == 256, "early: the frames were built for another compression threshold");
    sendAll(a.p.fd, burst);
    Sent s;
    check(nextAction(a, {pid(SbPlay::ATTACK)}, 5000, s) && s.body == attackBody(77),
          "early: " + spec.name + " did not hit the cow that came with its join");
    fleet.stopBot(spec.name);
    ::close(a.p.fd);
  }
  fleet.stop();
  ::close(lst);
}

// A bot walking at four blocks a second for 12 s in a 12 x 12 box with lava, fire, a
// cactus, magma, berries, powder snow and a pit in it never steps onto any of them and
// never goes down the pit.
static void testHazardWalk() {
  Counters& c = counters();
  uint64_t avoided0 = 0;
  for (auto& n : c.hazAvoided) avoided0 += n.load();
  int port = 0;
  int lst = listenEphemeral(port);
  Fleet fleet(1);
  fleet.start();
  struct Spot {
    int x;
    int z;
  };
  // The harmful columns, and the pit (three by three, six deep).
  const std::vector<Spot> harm = {{11, 3}, {12, 3}, {11, 4}, {12, 4}, {4, 12}, {4, 4}, {12, 8}, {8, 13}, {3, 8}};
  auto inPit = [](int x, int z) { return x >= 11 && x <= 13 && z >= 11 && z <= 13; };
  ChunkPlan plan;
  plan.top = stateOf("dirt");
  plan.set = [&](int cx, int cz, int baseY, std::array<uint16_t, 4096>& blocks) {
    if (cx != 0 || cz != 0) return;
    auto put = [&](int x, int y, int z, uint16_t state) { blocks[static_cast<size_t>(sectionIndex(x, y, z))] = state; };
    if (baseY == 48) {
      for (int x = 11; x <= 12; x++) {
        for (int z = 3; z <= 4; z++) put(x, 63, z, ids().lavaSource);
      }
      put(12, 63, 8, stateOf("magma_block"));
      put(3, 63, 8, stateOf("powder_snow"));
      for (int x = 11; x <= 13; x++) {
        for (int z = 11; z <= 13; z++) {
          for (int y = 58; y <= 63; y++) put(x, y, z, 0);
        }
      }
    } else {
      put(4, 64, 12, stateOf("fire"));
      put(4, 64, 4, stateOf("cactus"));
      put(8, 64, 13, stateOf("sweet_berry_bush"));
    }
  };
  plan.feet = [&](int x, int z) {
    if (x == 4 && z == 4) return 65;
    return inPit(x, z) ? 58 : 64;
  };
  BotSpec spec;
  spec.name = "Wary1";
  spec.path = "wander";
  spec.waypoints = "1.5,1.5,14.5,14.5";
  spec.bps = 4;
  ActionPeer a;
  joinAt(fleet, port, lst, a, spec, plan, 8.5, 64.0, 8.5);
  int moves = 0;
  double lowest = 1000;
  std::string stepped;
  collect(a.p, 12000, [&](int id, Buf& body) {
    Move m;
    if (!isMove(id) || !readMove(body, m)) return false;
    moves++;
    lowest = std::min(lowest, m.y);
    for (const Spot& h : harm) {
      // The bot's box over the column.
      if (m.x + 0.3 > h.x && m.x - 0.3 < h.x + 1 && m.z + 0.3 > h.z && m.z - 0.3 < h.z + 1 && stepped.empty()) {
        stepped = "at " + std::to_string(m.x) + " " + std::to_string(m.z) + " over the column " + std::to_string(h.x) + " " + std::to_string(h.z);
      }
    }
    return false;
  });
  check(moves > 150, "hazard walk: " + std::to_string(moves) + " positions in 12 s: the bot hardly walked");
  check(stepped.empty(), "hazard walk: the bot stepped onto something harmful, " + stepped);
  check(lowest > 63.9, "hazard walk: the bot went down the pit, to y " + std::to_string(lowest));
  uint64_t avoided = 0;
  for (auto& n : c.hazAvoided) avoided += n.load();
  check(avoided > avoided0, "hazard walk: nothing was counted as kept off");
  check(journalHasPrefix("Wary1 keeps off "), "hazard walk: no line says what the bot kept off");
  FleetStats stats = fleet.stats();
  uint64_t inStats = 0;
  for (uint64_t n : stats.hazAvoided) inStats += n;
  // (Another test's bot may meet a drop between the two readings.)
  check(inStats >= avoided, "hazard walk: stats does not give the counts");

  // The same walk with `hazards off`: the bot steps onto them as it used to.
  fleet.setHazards(false);
  bool onto = false;
  collect(a.p, 30000, [&](int id, Buf& body) {
    Move m;
    if (!isMove(id) || !readMove(body, m)) return false;
    for (const Spot& h : harm) {
      if (m.x + 0.3 > h.x && m.x - 0.3 < h.x + 1 && m.z + 0.3 > h.z && m.z - 0.3 < h.z + 1) onto = true;
    }
    if (m.y < 60) onto = true;
    return onto;
  });
  check(onto, "hazard walk: with hazards off the bot still kept off everything for 30 s");
  fleet.stopAll();
  ::close(a.p.fd);
  fleet.stop();
  ::close(lst);
}

// The world hurts the bot (a damage event about itself that names nobody, or less health
// with no event): it walks back the way it came. A mob's blow does not move it.
static void testHurtStepsBack() {
  Counters& c = counters();
  uint64_t retreats0 = c.hazRetreats.load();
  int port = 0;
  int lst = listenEphemeral(port);
  Fleet fleet(1);
  fleet.start();
  ChunkPlan plan;
  plan.top = stateOf("dirt");
  BotSpec spec;
  spec.name = "Ouch1";
  spec.path = "wander";
  spec.waypoints = "-14.5,-14.5,30.5,30.5";
  spec.bps = 2;
  ActionPeer a;
  joinAt(fleet, port, lst, a, spec, plan, 8.5, 64.0, 8.5);
  // Lets it walk a while, and keeps where it has been. `far`: how far it is, at most, from
  // every place it was at more than a block of walking ago.
  std::vector<Move> path;
  auto walk = [&](int ms) {
    collect(a.p, ms, [&](int id, Buf& body) {
      Move m;
      if (isMove(id) && readMove(body, m)) path.push_back(m);
      return false;
    });
  };
  auto backBy = [&](size_t hurtAt) {
    // How near the bot came, after it was hurt, to where it was 15 positions before.
    const Move& was = path[hurtAt - 15];
    double best = 1e9;
    for (size_t i = hurtAt; i < path.size(); i++) best = std::min(best, std::hypot(path[i].x - was.x, path[i].z - was.z));
    return best;
  };
  walk(2500);
  check(path.size() > 30, "hurt: the bot did not walk");
  // A mob's blow: somebody is named. The bot goes on.
  size_t at = path.size();
  sendDamage(a.p, a.entityId, 4242);
  walk(1500);
  check(c.hazRetreats.load() == retreats0, "hurt: the bot stepped back from a mob's blow");
  check(backBy(at) > 1.0, "hurt: the bot went back after a mob's blow");
  // The world's: nobody is named.
  at = path.size();
  sendDamage(a.p, a.entityId, -1);
  walk(2500);
  check(c.hazRetreats.load() == retreats0 + 1, "hurt: a hurt from the world was not counted as a step back");
  check(journalCount("Ouch1 hurt, steps back") == 1, "hurt: no line for the step back");
  check(backBy(at) < 0.45, "hurt: the bot did not walk back the way it came, nearest " + std::to_string(backBy(at)));
  // Less health and no damage event at all, as a server that sends none of those to the
  // player itself: the same.
  walk(1500);
  at = path.size();
  Buf health;
  health.wF32(14.f);
  health.wVar(20);
  health.wF32(5.f);
  sendPacket(a.p, pid(CbPlay::SET_HEALTH), health);
  walk(2500);
  check(c.hazRetreats.load() == retreats0 + 2, "hurt: less health with no event was not counted as a step back");
  check(backBy(at) < 0.45, "hurt: the bot did not walk back after losing health, nearest " + std::to_string(backBy(at)));
  // Its own landing from a fall is not something to step back from: more health, then less
  // right after a put-back down a cliff, covered by the walk test's pit when it is off.
  check(fleet.stats().hazRetreats == c.hazRetreats.load(), "hurt: stats does not give haz_retreats");
  fleet.stopAll();
  ::close(a.p.fd);
  fleet.stop();
  ::close(lst);
}

// The heightmap walks a bot up onto whatever is highest, a treetop among them, and it
// will not walk off a drop: on a small top it would stand for good. After a minute in
// which every drop it met was in one place it takes one it survives. A top too high for
// that keeps it.
static void testBoxedIn() {
  int port = 0;
  int lst = listenEphemeral(port);
  Fleet fleet(1);
  fleet.start();
  for (int height : {6, 16}) {
    ChunkPlan plan;
    plan.top = stateOf("dirt");
    uint16_t dirt = stateOf("dirt");
    auto onTop = [](int x, int z) { return x >= 7 && x <= 9 && z >= 7 && z <= 9; };
    plan.set = [&](int cx, int cz, int baseY, std::array<uint16_t, 4096>& blocks) {
      if (cx != 0 || cz != 0 || baseY != 64) return;
      for (int x = 7; x <= 9; x++) {
        for (int z = 7; z <= 9; z++) {
          for (int y = 64; y < 64 + height; y++) blocks[static_cast<size_t>(sectionIndex(x, y, z))] = dirt;
        }
      }
    };
    plan.feet = [&](int x, int z) { return onTop(x, z) ? 64 + height : 64; };
    BotSpec spec;
    spec.name = height == 6 ? "Top1" : "Top2";
    spec.path = "wander";
    spec.waypoints = "-14.5,-14.5,30.5,30.5";
    spec.bps = 4;
    ActionPeer a;
    joinAt(fleet, port, lst, a, spec, plan, 8.5, 64.0 + height, 8.5);
    bool down = false;
    double lowest = 1000;
    auto began = now();
    collect(a.p, height == 6 ? 100000 : 15000, [&](int id, Buf& body) {
      Move m;
      if (isMove(id) && readMove(body, m)) {
        lowest = std::min(lowest, m.y);
        if (m.y < 64.5) down = true;
      }
      return down;
    });
    if (height == 6) {
      check(down, "boxed in: the bot stayed on a top six blocks up, lowest y " + std::to_string(lowest));
      check(journalCount("Top1 boxed in by drops, takes one of 6") == 1, "boxed in: no line for the drop the bot took");
      check(secondsSince(began) >= 55, "boxed in: the bot went off its top after " + std::to_string(secondsSince(began)) + " s: a minute is how long it is held first");
    } else {
      check(!down && lowest > 79.9, "boxed in: the bot went off a top 16 blocks up, to y " + std::to_string(lowest));
      check(!journalHasPrefix("Top2 boxed in"), "boxed in: the bot took a drop of 16");
    }
    fleet.stopBot(spec.name);
    ::close(a.p.fd);
  }
  fleet.stop();
  ::close(lst);
}

// With `rise 3` a bot goes up no more than three blocks in a step, as it walks off no drop of
// more. In a pit six deep it would stand for good: after a minute in which every rise it met
// was in one place it goes up one, as it goes down a drop. A pit too deep for that keeps it.
static void testBoxedInPit() {
  int port = 0;
  int lst = listenEphemeral(port);
  Fleet fleet(1);
  fleet.start();
  fleet.setRise(3.0);
  for (int depth : {6, 16}) {
    ChunkPlan plan;
    plan.top = stateOf("dirt");
    auto inPit = [](int x, int z) { return x >= 7 && x <= 9 && z >= 7 && z <= 9; };
    plan.set = [&](int cx, int cz, int baseY, std::array<uint16_t, 4096>& blocks) {
      if (cx != 0 || cz != 0 || baseY != 48) return;
      for (int x = 7; x <= 9; x++) {
        for (int z = 7; z <= 9; z++) {
          for (int y = 64 - depth; y < 64; y++) blocks[static_cast<size_t>(sectionIndex(x, y, z))] = 0;
        }
      }
    };
    plan.feet = [&](int x, int z) { return inPit(x, z) ? 64 - depth : 64; };
    BotSpec spec;
    spec.name = depth == 6 ? "Pit1" : "Pit2";
    spec.path = "wander";
    spec.waypoints = "-14.5,-14.5,30.5,30.5";
    spec.bps = 4;
    ActionPeer a;
    joinAt(fleet, port, lst, a, spec, plan, 8.5, 64.0 - depth, 8.5);
    bool out = false;
    double highest = -1000;
    auto began = now();
    collect(a.p, depth == 6 ? 100000 : 15000, [&](int id, Buf& body) {
      Move m;
      if (isMove(id) && readMove(body, m)) {
        highest = std::max(highest, m.y);
        if (m.y > 63.5) out = true;
      }
      return out;
    });
    if (depth == 6) {
      check(out, "boxed in a pit: the bot stayed in a pit six deep, highest y " + std::to_string(highest));
      check(journalCount("Pit1 boxed in by rises, takes one of 6") == 1, "boxed in a pit: no line for the rise the bot took");
      check(secondsSince(began) >= 55, "boxed in a pit: the bot left its pit after " + std::to_string(secondsSince(began)) + " s: a minute is how long it is held first");
      check(counters().hazAvoided[static_cast<size_t>(Haz::Rise)].load() >= 4, "boxed in a pit: the rises it kept off were not counted");
    } else {
      // It hops where it stands when nothing lets it on (a block and a quarter): it is not out until it is near the top.
      check(!out && highest < 52.0, "boxed in a pit: the bot left a pit 16 deep, to y " + std::to_string(highest));
      check(!journalHasPrefix("Pit2 boxed in"), "boxed in a pit: the bot took a rise of 16");
    }
    fleet.stopBot(spec.name);
    ::close(a.p.fd);
  }
  fleet.stop();
  ::close(lst);
}

// What the bot says with a block action: the action, the block, the sequence.
static bool readAction(const Buf& body, uint32_t& action, BlockPos& pos, int& seq) {
  Reader in(body.b.data(), body.b.size());
  action = in.var();
  pos = unpackBlockPos(in.i64());
  in.u8();
  seq = static_cast<int>(in.var());
  return in.ok;
}

// Walled in, as two bots of a cloud run stood for an hour: a cell one block wide with
// walls two high and a lid. The scripted server puts the bot back at every move that
// ends inside a block, the way the game does. The bot finds it is held, turns, hops, and
// then breaks its way out through the lid and the east wall.
static void testStuckDigsOut() {
  int port = 0;
  int lst = listenEphemeral(port);
  Fleet fleet(1);
  fleet.start();
  std::vector<BlockPos> solid;
  for (int x = 7; x <= 9; x++) {
    for (int z = 7; z <= 9; z++) {
      if (x == 8 && z == 8) continue;
      solid.push_back({x, 64, z});
      solid.push_back({x, 65, z});
    }
  }
  solid.push_back({8, 66, 8});
  ChunkPlan plan;
  plan.top = stateOf("dirt");
  uint16_t dirt = stateOf("dirt");
  plan.set = [&](int cx, int cz, int baseY, std::array<uint16_t, 4096>& blocks) {
    if (cx != 0 || cz != 0 || baseY != 64) return;
    for (const BlockPos& b : solid) blocks[static_cast<size_t>(sectionIndex(b.x, b.y, b.z))] = dirt;
  };
  plan.feet = [](int x, int z) {
    if (x == 8 && z == 8) return 67;
    return x >= 7 && x <= 9 && z >= 7 && z <= 9 ? 66 : 64;
  };
  BotSpec spec;
  spec.name = "Pit1";
  spec.path = "wander";
  spec.waypoints = "-14.5,-14.5,30.5,30.5";
  spec.bps = 4;
  ActionPeer a;
  joinAt(fleet, port, lst, a, spec, plan, 8.5, 64.0, 8.5, false);
  uint32_t teleport = 100;
  int putBacks = 0;
  int dug = 0;
  bool out = false;
  collect(a.p, 90000, [&](int id, Buf& body) {
    Move m;
    if (isMove(id) && readMove(body, m)) {
      bool inside = false;
      for (const BlockPos& b : solid) {
        if (m.x + 0.3 > b.x && m.x - 0.3 < b.x + 1 && m.z + 0.3 > b.z && m.z - 0.3 < b.z + 1 && m.y + 1.8 > b.y && m.y < b.y + 1) inside = true;
      }
      if (inside) {
        putBacks++;
        sendPacket(a.p, pid(CbPlay::PLAYER_POSITION), positionBody(teleport++, 8.5, 64.0, 8.5));
      } else if (std::hypot(m.x - 8.5, m.z - 8.5) > 4.5) {
        out = true;
      }
    }
    if (id == pid(SbPlay::PLAYER_ACTION)) {
      uint32_t action = 0;
      BlockPos pos;
      int seq = 0;
      if (readAction(body, action, pos, seq)) {
        auto it = std::find(solid.begin(), solid.end(), pos);
        if (action == static_cast<uint32_t>(kActionStopDestroy) && it != solid.end()) {
          solid.erase(it);
          dug++;
          sendBlock(a.p, pos, 0);
        }
        sendAck(a.p, seq);
      }
    }
    return out;
  });
  check(putBacks >= 20, "stuck: the scripted server put the bot back " + std::to_string(putBacks) + " times");
  check(out, "stuck: the bot did not get out of the cell (" + std::to_string(dug) + " blocks dug, " + std::to_string(putBacks) + " put-backs)");
  check(dug >= 2 && dug <= 6, "stuck: the bot broke " + std::to_string(dug) + " blocks to get out");
  check(journalHasPrefix("Pit1 stuck at 8 64 8 ("), "stuck: no line for the bot being held");
  check(journalCount("Pit1 stuck: turn") == 1 && journalCount("Pit1 stuck: jump") == 1 && journalCount("Pit1 stuck: dig") == 1,
        "stuck: the ways out were not tried in order");
  waitFor([&] { return journalCount("Pit1 free: dig") == 1; }, kPatienceMs, "stuck: the bot is out and does not say it is free");
  check(fleet.list("stuck") == "ok", "stuck: a bot that dug itself out is listed as asking to be moved");
  fleet.stopAll();
  ::close(a.p.fd);
  fleet.stop();
  ::close(lst);
}

// Held where there is nothing to break: the scripted server puts the bot back at every
// move away from its spot. It turns, hops, finds nothing to dig, then stands and asks to
// be moved: `list stuck` names it and where, and it sends what a standing player sends.
// Nobody moves it, so it joins again; then the tooling's teleport frees it.
static void testStuckAsks() {
  int port = 0;
  int lst = listenEphemeral(port);
  Fleet fleet(1);
  fleet.start();
  ChunkPlan plan;
  plan.top = stateOf("dirt");
  BotSpec spec;
  spec.name = "Held1";
  spec.path = "wander";
  spec.waypoints = "-14.5,-14.5,30.5,30.5";
  spec.bps = 4;
  ActionPeer a;
  joinAt(fleet, port, lst, a, spec, plan, 8.5, 64.0, 8.5);
  uint32_t teleport = 100;
  int putBacks = 0;
  auto hold = [&](int ms, const std::function<bool()>& done) {
    auto next = now();
    collect(a.p, ms, [&](int id, Buf& body) {
      Move m;
      if (isMove(id) && readMove(body, m) && (std::hypot(m.x - 8.5, m.z - 8.5) > 0.05 || std::fabs(m.y - 64.0) > 0.05)) {
        putBacks++;
        sendPacket(a.p, pid(CbPlay::PLAYER_POSITION), positionBody(teleport++, 8.5, 64.0, 8.5));
      }
      if (id == pid(SbPlay::PLAYER_ACTION)) {
        uint32_t action = 0;
        BlockPos pos;
        int seq = 0;
        if (readAction(body, action, pos, seq)) sendAck(a.p, seq);
      }
      // The journal is a file: looked at ten times a second, not at every packet.
      if (now() < next) return false;
      next = now() + std::chrono::milliseconds(100);
      return done();
    });
  };
  hold(60000, [&] { return fleet.list("stuck") != "ok"; });
  check(fleet.list("stuck") == "ok Held1:8;64;8", "stuck: list stuck is '" + fleet.list("stuck") + "'");
  check(journalCount("Held1 stuck: turn") == 1 && journalCount("Held1 stuck: jump") == 1 && journalCount("Held1 stuck: dig") == 1 &&
            journalCount("Held1 stuck: asks to be moved from 8 64 8") == 1,
        "stuck: the ways out were not tried in order before the bot asked");
  FleetStats stats = fleet.stats();
  check(stats.stuckNow >= 1 && stats.stuckTotal >= 1, "stuck: stats has stuck_now " + std::to_string(stats.stuckNow));
  // Waiting to be moved it stands: a position a second, the end of every tick.
  int moves = 0;
  int ticks = 0;
  int putBacksBefore = putBacks;
  collect(a.p, 4000, [&](int id, Buf&) {
    if (isMove(id)) moves++;
    if (id == pid(SbPlay::CLIENT_TICK_END)) ticks++;
    return false;
  });
  check(ticks >= 60 && moves <= 6, "stuck: waiting to be moved the bot sent " + std::to_string(moves) + " positions in " + std::to_string(ticks) + " ticks");
  check(putBacks == putBacksBefore, "stuck: the bot walked while it waited to be moved");
  // Ten seconds on nobody has moved it: a fresh login.
  ActionPeer b;
  b.p.fd = acceptWithin(lst, kPatienceMs);
  check(b.p.fd >= 0, "stuck: the bot did not join again");
  check(journalCount("Held1 rejoin 1 after: stuck") == 1, "stuck: no rejoin line");
  ::close(a.p.fd);
  JoinOptions o;
  o.x = 8.5;
  o.y = 64.0;
  o.z = 8.5;
  o.entityId = b.entityId;
  joinWorld(b.p, o);
  for (int cx = -1; cx <= 1; cx++) {
    for (int cz = -1; cz <= 1; cz++) sendPacket(b.p, pid(CbPlay::LEVEL_CHUNK_WITH_LIGHT), blockChunk(cx, cz, plan));
  }
  check(fleet.stats().stuckNow >= 1, "stuck: a rejoin alone freed the bot");
  // The tooling moves it: a teleport well away from the spot.
  bool moved = false;
  collect(b.p, kPatienceMs, [&](int id, Buf& body) {
    Move m;
    if (isMove(id) && readMove(body, m) && !moved) {
      moved = true;
      sendPacket(b.p, pid(CbPlay::PLAYER_POSITION), positionBody(900, 24.5, 64.0, 24.5));
    }
    return moved && id == pid(SbPlay::ACCEPT_TELEPORTATION);
  });
  waitFor([&] { return journalCount("Held1 free: moved") == 1; }, kPatienceMs, "stuck: a teleport away did not free the bot");
  check(fleet.list("stuck") == "ok", "stuck: a freed bot is still listed");
  fleet.stopAll();
  ::close(b.p.fd);
  fleet.stop();
  ::close(lst);
}

// What the bot sends in `ms`, by packet.
struct Tally {
  int pos = 0;
  int posRot = 0;
  int rot = 0;
  int status = 0;
  int tickEnd = 0;
  int other = 0;
  std::vector<Move> at;
};

static Tally tally(Peer& p, int ms) {
  Tally t;
  collect(p, ms, [&](int id, Buf& body) {
    Move m;
    if (id == pid(SbPlay::MOVE_PLAYER_POS)) {
      t.pos++;
      if (readMove(body, m)) t.at.push_back(m);
    } else if (id == pid(SbPlay::MOVE_PLAYER_POS_ROT)) {
      t.posRot++;
      if (readMove(body, m)) t.at.push_back(m);
    } else if (id == pid(SbPlay::MOVE_PLAYER_ROT)) {
      t.rot++;
    } else if (id == pid(SbPlay::MOVE_PLAYER_STATUS_ONLY)) {
      t.status++;
    } else if (id == pid(SbPlay::CLIENT_TICK_END)) {
      t.tickEnd++;
    } else if (id != pid(SbPlay::KEEP_ALIVE) && id != pid(SbPlay::ACCEPT_TELEPORTATION)) {
      t.other++;
    }
    return false;
  });
  return t;
}

static std::string show(const Tally& t) {
  return std::to_string(t.pos) + " positions, " + std::to_string(t.posRot) + " with a heading, " + std::to_string(t.rot) + " headings, " +
         std::to_string(t.status) + " on-ground flags, " + std::to_string(t.tickEnd) + " tick ends, " + std::to_string(t.other) + " others";
}

// A bot that stands sends what the game's own player sends standing still: the end of
// every tick, and its position once in twenty ticks. path=stand, and a wander bot at speed 0.
static void testIdle() {
  int port = 0;
  int lst = listenEphemeral(port);
  Fleet fleet(1);
  fleet.start();
  ChunkPlan plan;
  plan.top = stateOf("dirt");
  BotSpec spec;
  spec.name = "Idle1";
  spec.path = "stand";
  spec.bps = 4;
  ActionPeer a;
  // Placed two blocks up: it comes down onto the ground first, as a player would.
  joinAt(fleet, port, lst, a, spec, plan, 8.5, 66.0, 8.5);
  tally(a.p, 1000);
  Tally t = tally(a.p, 4000);
  check(t.tickEnd >= 70 && t.tickEnd <= 90, "idle: " + show(t) + " in 4 s");
  check(t.pos >= 3 && t.pos <= 5, "idle: " + show(t) + " in 4 s: a position once in 20 ticks is 4");
  check(t.posRot == 0 && t.rot == 0 && t.status == 0 && t.other == 0, "idle: " + show(t) + " in 4 s");
  for (const Move& m : t.at) {
    check(std::fabs(m.x - 8.5) < 1e-9 && std::fabs(m.z - 8.5) < 1e-9 && std::fabs(m.y - 64.0) < 1e-6 && !m.airborne,
          "idle: the bot is not standing where it came down");
  }
  // Put somewhere else it answers, says where it is in full once, and stands there.
  sendPacket(a.p, pid(CbPlay::PLAYER_POSITION), positionBody(41, 4.5, 64.0, 4.5));
  bool accepted = false;
  bool full = false;
  collect(a.p, kPatienceMs, [&](int id, Buf& body) {
    Move m;
    if (id == pid(SbPlay::ACCEPT_TELEPORTATION)) accepted = true;
    if (id == pid(SbPlay::MOVE_PLAYER_POS_ROT) && readMove(body, m) && accepted && std::fabs(m.x - 4.5) < 1e-9 && std::fabs(m.z - 4.5) < 1e-9) full = true;
    return full;
  });
  check(accepted && full, "idle: no answer and full position after a teleport");
  tally(a.p, 500);
  t = tally(a.p, 2000);
  check(t.pos >= 1 && t.pos <= 3 && t.posRot == 0 && t.other == 0, "idle: after a teleport, " + show(t) + " in 2 s");
  check(journalCount("Idle1 wander unstick") == 0 && !journalHasPrefix("Idle1 stuck"), "idle: a standing bot was taken for a held one");

  // A wander bot walks, stands at speed 0, and walks again when its speed comes back.
  BotSpec walker;
  walker.name = "Idle2";
  walker.path = "wander";
  walker.waypoints = "-14.5,-14.5,30.5,30.5";
  walker.bps = 4;
  ActionPeer b;
  joinAt(fleet, port, lst, b, walker, plan, 8.5, 64.0, 8.5);
  t = tally(b.p, 1500);
  check(t.pos + t.posRot >= 20, "idle: the wander bot does not walk: " + show(t) + " in 1.5 s");
  fleet.setSpeed(true, 0);
  tally(b.p, 500);
  t = tally(b.p, 3000);
  check(t.tickEnd >= 50 && t.pos >= 2 && t.pos <= 4 && t.posRot == 0 && t.rot == 0 && t.other == 0, "idle: at speed 0, " + show(t) + " in 3 s");
  fleet.setSpeed(false, 0);
  t = tally(b.p, 1500);
  check(t.pos + t.posRot >= 20, "idle: the wander bot did not walk again: " + show(t) + " in 1.5 s");
  fleet.stopAll();
  ::close(a.p.fd);
  ::close(b.p.fd);
  fleet.stop();
  ::close(lst);
}

// A server that is still coming up closes the first logins. The bot connects again after
// 2 s and then 4 s (each 25% either way), counted as connect retries and not as rejoins.
static void testConnectRetry() {
  Counters& c = counters();
  uint64_t retries0 = c.connectRetries.load();
  uint64_t rejoins0 = c.rejoins.load();
  int port = 0;
  int lst = listenEphemeral(port);
  Fleet fleet(1);
  fleet.start();
  BotSpec spec;
  spec.name = "Retry1";
  spec.host = "127.0.0.1";
  spec.port = port;
  spec.path = "wander";
  spec.bps = 2;
  spec.maxSeconds = 120;
  spec.logPath = "/dev/null";
  auto added = now();
  fleet.add(spec);
  // The first connection is closed as it arrives, the second after the handshake.
  int first = acceptWithin(lst, kPatienceMs);
  check(first >= 0, "retry: no first connection");
  ::close(first);
  int second = acceptWithin(lst, kPatienceMs);
  double secondAfter = secondsSince(added);
  check(second >= 0, "retry: the bot did not connect again");
  check(secondAfter >= 1.4 && secondAfter <= 3.5, "retry: the second connect came after " + std::to_string(secondAfter) + " s");
  Peer p2;
  p2.fd = second;
  int id = 0;
  Buf body;
  setRecvTimeout(second, 2000);
  check(nextPacket(p2, id, body), "retry: nothing sent on the second connection");
  auto closed = now();
  ::close(second);
  Peer p;
  p.fd = acceptWithin(lst, kPatienceMs);
  double thirdAfter = secondsSince(closed);
  check(p.fd >= 0, "retry: the bot did not connect a third time");
  check(thirdAfter >= 2.9 && thirdAfter <= 6.0, "retry: the third connect came " + std::to_string(thirdAfter) + " s after the second was closed");
  JoinOptions o;
  o.x = 8.5;
  o.y = 64.0;
  o.z = 8.5;
  joinWorld(p, o);
  check(p.nextState == 2, "retry: the login state is " + std::to_string(p.nextState));
  waitFor([&] { return fleet.stats().placed == 1; }, kPatienceMs, "retry: the bot is not in the world");
  check(c.connectRetries.load() - retries0 == 2 && c.rejoins.load() == rejoins0, "retry: two connect retries and no rejoin are not what was counted");
  check(fleet.stats().connectRetries == c.connectRetries.load(), "retry: stats does not give connect_retries");
  check(journalHasPrefix("Retry1 connect retry 1 after: ") && journalHasPrefix("Retry1 connect retry 2 after: "), "retry: no lines for the retries");
  check(!journalHasPrefix("Retry1 closed"), "retry: the bot closed");

  // With none allowed the bot ends at once, as it used to.
  fleet.setConnectRetries(0);
  BotSpec last = spec;
  last.name = "Retry2";
  fleet.add(last);
  int refused = acceptWithin(lst, kPatienceMs);
  check(refused >= 0, "retry: no connection from the second bot");
  ::close(refused);
  waitFor([&] { return fleet.stats().closed == 1; }, kPatienceMs, "retry: with no retries the bot did not close");
  check(journalHasPrefix("Retry2 closed: ") && !journalHasPrefix("Retry2 connect retry"), "retry: with no retries the bot tried again");
  fleet.stopAll();
  ::close(p.fd);
  fleet.stop();
  ::close(lst);
}

static void testHazardsSection() {
  // The two held bots take half a minute each of waiting: they run beside the rest.
  Counters& c = counters();
  uint64_t stuck0 = c.stuckTotal.load();
  std::thread digs(testStuckDigsOut);
  std::thread asks(testStuckAsks);
  std::thread tops(testBoxedIn);
  std::thread pits(testBoxedInPit);
  testEarlyEntities();
  testHazardWalk();
  testHurtStepsBack();
  testIdle();
  testConnectRetry();
  digs.join();
  asks.join();
  tops.join();
  pits.join();
  check(c.stuckTotal.load() - stuck0 == 2, "stuck: stuck_total went up by " + std::to_string(c.stuckTotal.load() - stuck0) + ", not 2");
  check(c.stuckNow.load() == 0, "stuck: stuck_now is " + std::to_string(c.stuckNow.load()) + " with every bot free");
}
