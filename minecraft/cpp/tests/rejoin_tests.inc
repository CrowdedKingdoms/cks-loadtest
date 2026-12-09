// Leaving and joining again (`rejoin-rate`), and a second window of the same account (`second-rate`).
// Included by protocol_test.cpp.

static void testLeaveLogic() {
  // A third each: the moment, and how long the bot stays away.
  check(leavePlan(0.0, 0.0).moment == LeaveMoment::Standing && leavePlan(0.0, 0.0).awayTicks == 0, "leave: standing, at once");
  check(leavePlan(0.34, 0.34).moment == LeaveMoment::Crossing && leavePlan(0.34, 0.34).awayTicks == 20, "leave: after a crossing, one second");
  check(leavePlan(0.99, 0.99).moment == LeaveMoment::SetDown && leavePlan(0.99, 0.99).awayTicks == 100, "leave: after it set something down, five seconds");
  check(leavePlan(1.0, 1.0).moment == LeaveMoment::SetDown && leavePlan(-1.0, -1.0).awayTicks == 0, "leave: the ends are held");
  check(leavePlan(0.5, 0.0).moment == LeaveMoment::Crossing, "leave: the middle third is after a crossing");
  // `leave-at-handing`: a share of a bot's handings on, for a bot that leaves at all, with no leave armed and no
  // second window open.
  check(!takesHandingOn(0.0, 0.0, true, false, false), "leave at handing: off unless set");
  check(takesHandingOn(0.25, 0.24, true, false, false) && !takesHandingOn(0.25, 0.25, true, false, false), "leave at handing: that share");
  check(takesHandingOn(1.0, 0.999, true, false, false), "leave at handing: every one");
  check(!takesHandingOn(1.0, 0.0, false, false, false), "leave at handing: not a bot that does not leave");
  check(!takesHandingOn(1.0, 0.0, true, true, false), "leave at handing: not with a leave armed");
  check(!takesHandingOn(1.0, 0.0, true, false, true), "leave at handing: not with a second window open");
  int moments[3] = {0, 0, 0};
  int aways[3] = {0, 0, 0};
  Rng rng(seedFromName("leave"));
  for (int i = 0; i < 3000; i++) {
    LeavePlan plan = leavePlan(rng.unit(), rng.unit());
    moments[static_cast<int>(plan.moment)]++;
    aways[plan.awayTicks == 0 ? 0 : plan.awayTicks == 20 ? 1 : 2]++;
  }
  for (int i = 0; i < 3; i++) {
    check(moments[i] > 850 && moments[i] < 1150, "leave: a third of the moments each, got " + std::to_string(moments[i]));
    check(aways[i] > 850 && aways[i] < 1150, "leave: a third of the times away each, got " + std::to_string(aways[i]));
  }
  // 0.2 a minute is one every five minutes: 6000 ticks, half to one and a half of it.
  check(leaveIntervalTicks(0.2, 0.0, false) == 3000 && leaveIntervalTicks(0.2, 0.5, false) == 6000 && leaveIntervalTicks(0.2, 1.0, false) == 9000,
        "leave: half to one and a half times the mean");
  check(leaveIntervalTicks(0.2, 0.0, true) == 600 && leaveIntervalTicks(0.2, 1.0, true) == 9000, "leave: the first, a tenth to one and a half");
  check(leaveIntervalTicks(60.0, 0.0, true) == 20 && leaveIntervalTicks(60.0, 0.5, false) == 20, "leave: never under a second");
  check(joinTimeBucket(0) == 0 && joinTimeBucket(1000) == 0 && joinTimeBucket(1001) == 1 && joinTimeBucket(2000) == 1 && joinTimeBucket(5000) == 2 &&
            joinTimeBucket(15000) == 3 && joinTimeBucket(30000) == 4 && joinTimeBucket(30001) == 5,
        "leave: the counts of how long a join took");
  // The server that has a bot: it is handed on eight blocks past the line, not at it, and not when it turns back.
  Grid grid = parseGrid({"0", "0", "100", "3", "1"});
  check(pastCell(grid, 0, 50, 50) == 0 && pastCell(grid, 0, 100, 50) == 0 && pastCell(grid, 0, 107.5, 50) == 7.5 && pastCell(grid, 1, 92, 50) == 8 &&
            pastCell(grid, 0, 50, 112) == 12 && pastCell(grid, -1, 500, 500) == 0 && pastCell(Grid{}, 0, 500, 500) == 0,
        "leave: how far a place is outside a cell");
  HomeTracker home;
  int from = -1;
  check(!home.update(grid, 95, 50, 8, from) && home.cell == 0, "leave: the cell a bot is first seen in has it");
  check(!home.update(grid, 101, 50, 8, from) && !home.update(grid, 107.9, 50, 8, from) && home.cell == 0, "leave: over the line and not yet eight blocks past it");
  check(!home.update(grid, 99, 50, 8, from) && !home.update(grid, 104, 50, 8, from) && home.cell == 0, "leave: turned back and over again: still the first server's");
  check(home.update(grid, 108, 50, 8, from) && from == 0 && home.cell == 1, "leave: eight blocks past the line it is handed on");
  check(!home.update(grid, 109, 50, 8, from) && !home.update(grid, 95, 50, 8, from) && home.cell == 1, "leave: back over the line, the second server keeps it");
  check(home.update(grid, 92, 50, 8, from) && from == 1 && home.cell == 0, "leave: and eight blocks back it is handed back");
  check(!home.update(grid, -50, 50, 8, from) && home.cell == 0, "leave: outside the grid changes nothing");
  HomeTracker atLine;
  check(!atLine.update(grid, 95, 50, 0, from) && atLine.update(grid, 100.5, 50, 0, from) && atLine.cell == 1, "leave: with no margin, at the line");
  // What a bot carries across a leave.
  const int cobble = itemByName("cobblestone");
  const int emerald = itemByName("emerald");
  const int bucket = itemByName("bucket");
  const int water = itemByName("water_bucket");
  std::map<int32_t, int64_t> then = {{cobble, 40}, {emerald, 16}, {water, 1}};
  check(compareCarried(then, then, false) == Carried::Same && compareCarried({}, {}, true) == Carried::Same, "carried: the same");
  check(compareCarried(then, {{cobble, 39}, {emerald, 16}, {water, 1}}, true) == Carried::UnderWay, "carried: the block it had just set down was taken");
  check(compareCarried(then, {{cobble, 40}, {emerald, 16}, {bucket, 1}}, true) == Carried::UnderWay, "carried: the bucket it had just poured is an empty one");
  check(compareCarried(then, {{cobble, 39}, {emerald, 16}, {water, 1}}, false) == Carried::Differs, "carried: one less with nothing under way differs");
  check(compareCarried(then, {{cobble, 38}, {emerald, 16}, {water, 1}}, true) == Carried::Differs, "carried: two less differs, under way or not");
  check(compareCarried(then, {{cobble, 39}, {emerald, 15}, {bucket, 1}}, true) == Carried::Differs, "carried: three items differing differs");
  check(compareCarried(then, {{cobble, 40}, {emerald, 17}, {water, 1}}, false) == Carried::Differs && compareCarried(then, {{cobble, 40}, {water, 1}}, false) == Carried::Differs,
        "carried: a thing gained and a thing gone differ");
  std::string said = carriedDifference(then, {{cobble, 64}, {emerald, 15}, {water, 1}});
  check(said.find("cobblestone 40 to 64") != std::string::npos && said.find("emerald 16 to 15") != std::string::npos && said.find("water_bucket") == std::string::npos,
        "carried: the difference in words: " + said);
  check(carriedDifference(then, {{cobble, 40}, {emerald, 16}}) == "water_bucket 1 to 0", "carried: a thing that is gone: " + carriedDifference(then, {{cobble, 40}, {emerald, 16}}));
  // A bucket is one thing, full or empty.
  const int lava = itemByName("lava_bucket");
  std::map<int32_t, int64_t> full = then;
  std::map<int32_t, int64_t> poured = {{cobble, 40}, {emerald, 16}, {bucket, 1}};
  bucketsAsOne(full, bucket, water, lava);
  bucketsAsOne(poured, bucket, water, lava);
  check(full == poured && full.count(water) == 0 && full[bucket] == 1 && compareCarried(full, poured, false) == Carried::Same,
        "carried: a bucket poured is the same bucket, with nothing under way too");
  std::map<int32_t, int64_t> three = {{water, 1}, {lava, 1}, {bucket, 1}};
  bucketsAsOne(three, bucket, water, lava);
  check(three.size() == 1 && three[bucket] == 3, "carried: three buckets, two of them full, are three buckets");
  std::map<int32_t, int64_t> none = {{cobble, 40}, {emerald, 16}};
  check(compareCarried(full, none, false) == Carried::Differs && carriedDifference(full, none, bucket) == "bucket (full or empty) 1 to 0",
        "carried: a bucket that is gone differs, and is named as either: " + carriedDifference(full, none, bucket));
  std::map<int32_t, int64_t> unknown = then;
  bucketsAsOne(unknown, -1, water, lava);
  check(unknown == then, "carried: with the bucket's item not known nothing is folded");
  // The fifth soak's one line that differed (2026-12-08, "bucket 1 to 0"): the kit's water and lava buckets are left
  // out; the bot left holding the bucket it had emptied, and the server's kit made that slot a water bucket again
  // as it joined. Left out the old way (the two full ones alone) it differs; now it is the same.
  const std::vector<int32_t> kit = {cobble, water, lava};
  std::map<int32_t, int64_t> left = {{cobble, 51}, {emerald, 16}, {lava, 1}, {bucket, 1}};
  std::map<int32_t, int64_t> back = {{cobble, 64}, {emerald, 16}, {lava, 1}, {water, 1}};
  std::map<int32_t, int64_t> oldLeft = left, oldBack = back;
  for (int32_t item : kit) {
    oldLeft.erase(item);
    oldBack.erase(item);
  }
  check(compareCarried(oldLeft, oldBack, false) == Carried::Differs && carriedDifference(oldLeft, oldBack) == "bucket 1 to 0",
        "carried: the fifth soak's line, as it was read: " + carriedDifference(oldLeft, oldBack));
  for (std::map<int32_t, int64_t>* carried : {&left, &back}) {
    bucketsAsOne(*carried, bucket, water, lava);
    leaveOutOfCarried(*carried, kit, bucket, water, lava);
  }
  check(left == back && left.size() == 1 && left[emerald] == 16 && compareCarried(left, back, false) == Carried::Same,
        "carried: with a kit's buckets left out, every bucket is, and that leave is the same");
  std::map<int32_t, int64_t> noKit = {{cobble, 40}, {emerald, 16}, {bucket, 1}};
  leaveOutOfCarried(noKit, {cobble}, bucket, water, lava);
  check(noKit.size() == 2 && noKit[bucket] == 1, "carried: where no bucket is left out, buckets are compared");
  check(readToldAway("multiplayer.disconnect.duplicate_login").what == Told::OtherLogin &&
            readToldAway("You logged in from another location").what == Told::OtherLogin,
        "told: logged in from another location");
  check(readToldAway("You are not white-listed on this server!").what == Told::Other, "told: words this client does not know");

  // The control lines.
  Fleet fleet(1);
  fleet.start();
  ControlHandler handler(fleet);
  std::string buf = "rejoin-rate 0.2\nrejoin-rate off\nrejoin-rate 0\nrejoin-rate 61\nrejoin-rate\n"
                    "second-rate 0.02\nsecond-rate off\nsecond-rate fast\n"
                    "rejoin-at 127.0.0.1 25565\nrejoin-at off\nrejoin-at 127.0.0.1\nrejoin-at 127.0.0.1 0\nrejoin-at 127.0.0.1 70000\n"
                    "handoff-margin 8\nhandoff-margin 0\nhandoff-margin 65\n"
                    "giveup-share 0.25\ngiveup-share 0\ngiveup-share 1.5\ngiveup-share\n"
                    "leave-at-handing 0.25\nleave-at-handing 0\nleave-at-handing 1.5\nleave-at-handing\n"
                    "carried-ignore cobblestone,minecraft:water_bucket\ncarried-ignore off\ncarried-ignore cobblestone,nosuchthing\n";
  std::string out;
  handler.feed(buf, out);
  std::vector<std::string> replies = takeLines(out);
  std::vector<std::string> want = {"ok", "ok", "err rejoin-rate is 0.01 to 60 a minute, or off", "err rejoin-rate is 0.01 to 60 a minute, or off",
                                   "err rejoin-rate needs times a bot a minute, 0.01 to 60, or off",
                                   "ok", "ok", "err bad number fast",
                                   "ok", "ok", "err rejoin-at needs host port, or off", "err rejoin-at port is 1 to 65535", "err rejoin-at port is 1 to 65535",
                                   "ok", "ok", "err handoff-margin is 0 to 64 blocks",
                                   "ok", "ok", "err giveup-share is 0 to 1", "err giveup-share needs a share, 0 to 1",
                                   "ok", "ok", "err leave-at-handing is 0 to 1", "err leave-at-handing needs a share, 0 to 1",
                                   "ok items=2", "ok items=0", "err carried-ignore: no item called nosuchthing"};
  check(replies.size() == want.size(), "leave: control replies, got " + std::to_string(replies.size()));
  for (size_t i = 0; i < want.size() && i < replies.size(); i++) {
    check(replies[i] == want[i], "leave: control reply " + std::to_string(i) + " is '" + replies[i] + "', want '" + want[i] + "'");
  }
  fleet.stop();
}

// True when the bot closed the connection within `ms`: what it sent before is read and dropped.
static bool closedByBot(int fd, int ms) {
  auto deadline = now() + std::chrono::milliseconds(ms);
  setRecvTimeout(fd, 100);
  uint8_t tmp[4096];
  while (now() < deadline) {
    ssize_t n = ::recv(fd, tmp, sizeof(tmp), 0);
    if (n == 0) return true;
    if (n < 0 && errno != EAGAIN && errno != EWOULDBLOCK && errno != EINTR) return true;
  }
  return false;
}

// A text component that is a translation key and nothing else, as the game's own disconnects are.
static Buf translatedText(const std::string& key) {
  Buf text;
  text.wU8(10);
  text.wU8(8);
  const std::string name = "translate";
  text.wU16(static_cast<uint16_t>(name.size()));
  text.wRaw(reinterpret_cast<const uint8_t*>(name.data()), name.size());
  text.wU16(static_cast<uint16_t>(key.size()));
  text.wRaw(reinterpret_cast<const uint8_t*>(key.data()), key.size());
  text.wU8(0);
  return text;
}

static int flown(Peer& p, int want) {
  int moves = 0;
  collect(p, kPatienceMs, [&](int id, Buf&) {
    if (isMove(id)) moves++;
    return moves >= want;
  });
  return moves;
}

// A bot in play closes its connection by itself and joins again at the address `rejoin-at` names; turned away
// with words on the way, it joins again as a player would, and the whole is one rejoin; one that never gets back
// is counted as failed, with its last line.
static void testLeaveAndJoinAgain() {
  int portA = 0;
  int portB = 0;
  int lstA = listenEphemeral(portA);
  int lstB = listenEphemeral(portB);
  Fleet fleet(1);
  fleet.start();
  fleet.setRejoinAt("127.0.0.1", portB);
  FleetStats before = fleet.stats();
  BotSpec spec;
  spec.name = "Lv1";
  spec.host = "127.0.0.1";
  spec.port = portA;
  spec.path = "wander";
  spec.bps = 2;
  spec.clearance = 8;
  spec.maxSeconds = 300;
  spec.logPath = "/dev/null";
  fleet.add(spec);

  Peer a;
  a.fd = acceptWithin(lstA, kPatienceMs);
  if (a.fd < 0) fail("leave: no first connection");
  JoinOptions first;
  first.storeKey = "ck:test";
  first.storeValue = "from-a";
  joinWorld(a, first);
  check(flown(a, 3) >= 3, "leave: the bot did not play on A");
  check(fleet.stats().rejoinAsked == before.rejoinAsked, "leave: no bot leaves with no rate set");

  // Once a second: the bot leaves within a second and a half. It closes the connection and says nothing first.
  fleet.setRejoinRate(60);
  check(closedByBot(a.fd, kPatienceMs), "leave: the bot did not close its connection");
  ::close(a.fd);
  Peer b;
  b.fd = acceptWithin(lstB, kPatienceMs);
  if (b.fd < 0) fail("leave: the bot did not join again at the address rejoin-at names");
  fleet.setRejoinRate(0);
  check(journalHasPrefix("Lv1 leaves (standing): joins again "), "leave: the leaving line");
  FleetStats away = fleet.stats();
  check(away.rejoinAsked - before.rejoinAsked == 1 && away.rejoinMoment[0] - before.rejoinMoment[0] == 1 && away.rejoinAway == 1 &&
            away.rejoinIn == before.rejoinIn,
        "leave: asked and away: " + formatStats(away));
  // The server it joins again at is not done with its game from before: it reads the words and joins again.
  turnAway(b, "Your game from before is still being saved on this server. Join again in a moment.");
  ::close(b.fd);
  Peer again;
  again.fd = acceptWithin(lstB, kPatienceMs);
  if (again.fd < 0) fail("leave: turned away, the bot did not join again");
  JoinOptions second;
  second.askKey = "ck:test";
  joinWorld(again, second);
  check(again.nextState == 2 && again.port == portB, "leave: a fresh login at the address rejoin-at names");
  check(!second.cookiePresent, "leave: a game that joins again carries no cookies");
  waitFor([&] { return journalHasPrefix("Lv1 in play again "); }, kPatienceMs, "leave: back in play");
  check(flown(again, 3) >= 3, "leave: the bot did not play after it was back");
  FleetStats back = fleet.stats();
  check(back.rejoinAsked - before.rejoinAsked == 1 && back.rejoinIn - before.rejoinIn == 1 && back.rejoinAway == 0 &&
            back.rejoinFailed == before.rejoinFailed && back.rejoinTold - before.rejoinTold == 1 &&
            back.toldEarlierSaving - before.toldEarlierSaving == 1,
        "leave: back in play, turned away once on the way: " + formatStats(back));
  uint64_t backMs = back.rejoinBackMs - before.rejoinBackMs;
  uint64_t joinMs = back.rejoinJoinMs - before.rejoinJoinMs;
  // Turned away once: two seconds less a quarter before the second try, at the least.
  check(backMs >= joinMs && joinMs >= 1400 && backMs < 60000, "leave: the times, " + std::to_string(backMs) + " ms and " + std::to_string(joinMs) + " ms");
  check(back.rejoinBackMsMax >= backMs && back.rejoinJoinMsMax >= joinMs, "leave: the longest");
  uint64_t counted = 0;
  for (size_t i = 0; i < 6; i++) counted += back.rejoinJoinTime[i] - before.rejoinJoinTime[i];
  check(counted == 1 && back.rejoinJoinTime[static_cast<size_t>(joinTimeBucket(static_cast<int64_t>(joinMs)))] > before.rejoinJoinTime[static_cast<size_t>(joinTimeBucket(static_cast<int64_t>(joinMs)))],
        "leave: how long the join took is counted once, where it belongs");
  check(back.play == 1 && back.placed == 1 && back.closed == 0, "leave: one bot in play: " + formatStats(back));
  // The rate is off: the bot stays.
  check(flown(again, 40) >= 40, "leave: with the rate off the bot plays on");
  check(fleet.stats().rejoinAsked == back.rejoinAsked, "leave: with the rate off no bot leaves");

  // It leaves again, and the server it comes back to asks for what this client cannot do: it ends, and is
  // counted as a bot that never got back.
  fleet.setRejoinRate(60);
  check(closedByBot(again.fd, kPatienceMs), "leave: the bot did not leave a second time");
  ::close(again.fd);
  Peer last;
  last.fd = acceptWithin(lstB, kPatienceMs);
  if (last.fd < 0) fail("leave: the bot did not join again a second time");
  fleet.setRejoinRate(0);
  setRecvTimeout(last.fd, kPatienceMs);
  std::vector<uint8_t> packet;
  if (!readFrame(last.fd, last.acc, -1, packet)) fail("leave: handshake");
  if (!readFrame(last.fd, last.acc, -1, packet)) fail("leave: hello");
  sendAll(last.fd, encodeFrame(-1, pid(CbLogin::HELLO), Buf{}));
  waitFor([&] { return journalHasPrefix("Lv1 never got back after it left (standing): encryption requested"); }, kPatienceMs, "leave: never got back");
  FleetStats ended = fleet.stats();
  check(ended.rejoinAsked - before.rejoinAsked == 2 && ended.rejoinIn - before.rejoinIn == 1 && ended.rejoinFailed - before.rejoinFailed == 1 &&
            ended.rejoinAway == 0 && ended.closed == 1,
        "leave: one that never got back: " + formatStats(ended));

  fleet.stop();
  ::close(last.fd);
  ::close(lstA);
  ::close(lstB);
}

// A second window of the account while its first game plays: turned away, the first plays on; let in while the
// first is never ended, two games of one account played at once and that is counted as the fault it is; let in
// and the first ended as the game does it, the first joins again once the window is closed; the first ended and
// the window then turned away, neither played, the other fault.
static void testSecondWindow() {
  int portA = 0;
  int portB = 0;
  int lstA = listenEphemeral(portA);
  int lstB = listenEphemeral(portB);
  Fleet fleet(1);
  fleet.start();
  fleet.setRejoinAt("127.0.0.1", portB);
  FleetStats before = fleet.stats();
  BotSpec spec;
  spec.name = "Sw1";
  spec.host = "127.0.0.1";
  spec.port = portA;
  spec.path = "wander";
  spec.bps = 2;
  spec.clearance = 8;
  spec.maxSeconds = 300;
  spec.logPath = "/dev/null";
  fleet.add(spec);
  Peer a;
  a.fd = acceptWithin(lstA, kPatienceMs);
  if (a.fd < 0) fail("second: no first connection");
  JoinOptions first;
  joinWorld(a, first);
  check(flown(a, 3) >= 3, "second: the bot did not play on A");

  // Every bot has a role here: a second window has none all the same, and does nothing.
  fleet.setActivity(parseActivity("items=1"));
  fleet.setSecondRate(60);
  // The first window: turned away. The first game plays on.
  Peer one;
  one.fd = acceptWithin(lstB, kPatienceMs);
  if (one.fd < 0) fail("second: no second window");
  turnAway(one, "Another game of yours is still joining this server. Join again in a moment.");
  waitFor([&] { return journalCount("Sw1 played on: its second window did not get into the world") == 1; }, kPatienceMs,
          "second: turned away, the first played on");
  ::close(one.fd);
  check(journalCount("Sw1 opens a second window") >= 1, "second: the opening line");
  check(journalCount("Sw1#2 turned away: config disconnect Another game of yours is still joining this server. Join again in a moment.") == 1,
        "second: the window's own line, under its own name");
  check(flown(a, 3) >= 3, "second: the first game did not play on");

  // The next: let in, and the first is not ended. Two games of one account at once.
  Peer two;
  two.fd = acceptWithin(lstB, kPatienceMs);
  if (two.fd < 0) fail("second: no second window a second time");
  JoinOptions in;
  joinWorld(two, in);
  check(two.nextState == 2 && two.port == portB, "second: a fresh login at the address rejoin-at names");
  // The window is closed a few seconds after it was in the world.
  check(closedByBot(two.fd, kPatienceMs), "second: the window in the world was not closed");
  ::close(two.fd);
  waitFor([&] { return journalCount("Sw1 played on while its second window was in the world: two games of one account at once") == 1; },
          kPatienceMs, "second: both in the world is said");

  // The next: let in, and the first is ended as the game ends it. The first joins again when the window has closed.
  Peer three;
  three.fd = acceptWithin(lstB, kPatienceMs);
  if (three.fd < 0) fail("second: no second window a third time");
  JoinOptions in3;
  joinWorld(three, in3);
  sendPacket(a, pid(CbPlay::DISCONNECT), translatedText("multiplayer.disconnect.duplicate_login"));
  waitFor([&] { return journalCount("Sw1 ended while its second window was open: play disconnect multiplayer.disconnect.duplicate_login") == 1; },
          kPatienceMs, "second: the first game ended");
  ::close(a.fd);
  // Not before the window is closed: the bot does not put its own second window out.
  pollfd early{};
  early.fd = lstB;
  early.events = POLLIN;
  check(::poll(&early, 1, 500) == 0, "second: the first joined again while its second window was still open");
  check(closedByBot(three.fd, kPatienceMs), "second: the third window was not closed");
  ::close(three.fd);
  Peer backAgain;
  backAgain.fd = acceptWithin(lstB, kPatienceMs);
  if (backAgain.fd < 0) fail("second: the first game did not join again");
  JoinOptions in4;
  joinWorld(backAgain, in4);
  waitFor([&] { return journalHasPrefix("Sw1 in play again "); }, kPatienceMs, "second: the first game back in play");
  check(flown(backAgain, 3) >= 3, "second: the first game did not play after it was back");

  // The last: the first game is ended for the window, and the window is then turned away (the first game's record
  // was not saved in time). For that while neither played, and that is said.
  Peer four;
  four.fd = acceptWithin(lstB, kPatienceMs);
  if (four.fd < 0) fail("second: no second window a fourth time");
  fleet.setSecondRate(0);
  sendPacket(backAgain, pid(CbPlay::DISCONNECT), translatedText("multiplayer.disconnect.duplicate_login"));
  waitFor([&] { return journalCount("Sw1 ended while its second window was open: play disconnect multiplayer.disconnect.duplicate_login") == 2; },
          kPatienceMs, "second: the first game ended a second time");
  ::close(backAgain.fd);
  turnAway(four, "Your game from before is still being saved on this server. Join again in a moment.");
  ::close(four.fd);
  waitFor([&] { return journalCount("Sw1 was ended for its second window, and the window never got into the world: neither played") == 1; },
          kPatienceMs, "second: neither played is said");
  backAgain.fd = acceptWithin(lstB, kPatienceMs);
  if (backAgain.fd < 0) fail("second: the first game did not join again after neither played");
  backAgain.acc.clear();
  backAgain.compression = -1;
  JoinOptions in5;
  joinWorld(backAgain, in5);
  waitFor([&] { return fleet.stats().secondFirstBack - before.secondFirstBack == 2; }, kPatienceMs, "second: the first game back in play a second time");

  FleetStats s = fleet.stats();
  check(s.secondAsked - before.secondAsked == 4 && s.secondPlayed - before.secondPlayed == 2 &&
            s.secondToldStillJoining - before.secondToldStillJoining == 1 && s.secondToldEarlierSaving - before.secondToldEarlierSaving == 1 &&
            s.secondToldOther == before.secondToldOther && s.secondLost == before.secondLost && s.secondEnded == before.secondEnded,
        "second: the windows: " + formatStats(s));
  check(s.secondFirstPlayedOn - before.secondFirstPlayedOn == 1 && s.secondBothPlayed - before.secondBothPlayed == 1 &&
            s.secondFirstEnded - before.secondFirstEnded == 2 && s.secondFirstBack - before.secondFirstBack == 2 &&
            s.secondNeitherPlayed - before.secondNeitherPlayed == 1 && s.secondFirstFailed == before.secondFirstFailed &&
            s.toldOtherLogin - before.toldOtherLogin == 2,
        "second: the first game: " + formatStats(s));
  // A second window is no bot of the fleet's, and the first game's way back is not one of the rejoins.
  check(s.total == 1 && s.play == 1 && s.placed == 1 && s.closed == 0 && s.rejoinAsked == before.rejoinAsked && s.rejoinIn == before.rejoinIn &&
            s.rejoinAway == 0 && s.rejoins == before.rejoins && s.toldStillJoining == before.toldStillJoining &&
            s.toldEarlierSaving == before.toldEarlierSaving,
        "second: the fleet's own counts: " + formatStats(s));
  check(journalHasPrefix("Sw1#2 in the world: closes in "), "second: the window in the world, under its own name");
  check(journalCount("Sw1 role items") == 1 && !journalHasPrefix("Sw1#2 role ") && !journalHasPrefix("Sw1#2 act "), "second: a window has no role and does nothing");
  check(journalCount("Sw1 goes back to its first window: joins again in 1 s") == 2, "second: the way back");

  fleet.stop();
  ::close(backAgain.fd);
  ::close(lstA);
  ::close(lstB);
}

// A bot that leaves gives its first join up before it is in the world and joins again; what it carried when it
// left is compared with the first inventory the server sends it when it is back: the same, and then not the same.
static void testGiveUpAndCarried() {
  int portA = 0;
  int portB = 0;
  int lstA = listenEphemeral(portA);
  int lstB = listenEphemeral(portB);
  Fleet fleet(1);
  fleet.start();
  fleet.setRejoinAt("127.0.0.1", portB);
  FleetStats before = fleet.stats();
  BotSpec spec;
  spec.name = "Gu1";
  spec.host = "127.0.0.1";
  spec.port = portA;
  spec.path = "wander";
  spec.bps = 2;
  spec.clearance = 8;
  spec.maxSeconds = 300;
  spec.logPath = "/dev/null";
  fleet.add(spec);
  const int cobble = itemByName("cobblestone");
  const int emerald = itemByName("emerald");
  Peer a;
  a.fd = acceptWithin(lstA, kPatienceMs);
  if (a.fd < 0) fail("giveup: no first connection");
  JoinOptions first;
  joinWorld(a, first);
  sendInventory(a, {{cobble, 40}, {emerald, 16}});
  check(flown(a, 3) >= 3, "giveup: the bot did not play on A");

  // It leaves, and gives the join up: the server it joins at hears a hello and then nothing.
  fleet.setGiveUpShare(1);
  fleet.setRejoinRate(60);
  check(closedByBot(a.fd, kPatienceMs), "giveup: the bot did not leave");
  ::close(a.fd);
  Peer given;
  given.fd = acceptWithin(lstB, kPatienceMs);
  if (given.fd < 0) fail("giveup: the bot did not begin to join again");
  fleet.setRejoinRate(0);
  fleet.setGiveUpShare(0);
  auto began = now();
  check(closedByBot(given.fd, kPatienceMs), "giveup: the join was not given up");
  check(secondsSince(began) < 5.0, "giveup: given up only after " + std::to_string(secondsSince(began)) + " s");
  ::close(given.fd);
  waitFor([&] { return journalHasPrefix("Gu1 gives up its join "); }, kPatienceMs, "giveup: said in the journal");
  // Half a second to two seconds later it joins again, and carries what it carried.
  Peer back;
  back.fd = acceptWithin(lstB, kPatienceMs);
  if (back.fd < 0) fail("giveup: the bot did not join again after it gave up");
  JoinOptions second;
  joinWorld(back, second);
  sendInventory(back, {{cobble, 40}, {emerald, 16}});
  waitFor([&] { return fleet.stats().carriedSame - before.carriedSame == 1; }, kPatienceMs, "giveup: carried the same");
  waitFor([&] { return fleet.stats().rejoinIn - before.rejoinIn == 1; }, kPatienceMs, "giveup: back in play");
  FleetStats s = fleet.stats();
  check(s.rejoinGivenUp - before.rejoinGivenUp == 1 && s.rejoinAsked - before.rejoinAsked == 1 && s.rejoinFailed == before.rejoinFailed && s.rejoinAway == 0 &&
            s.carriedDiffers == before.carriedDiffers && s.carriedUnderWay == before.carriedUnderWay && s.carriedUnread == before.carriedUnread,
        "giveup: one join given up, one rejoin, the same things: " + formatStats(s));
  check(flown(back, 3) >= 3, "giveup: the bot did not play after it was back");

  // It leaves again and comes back with one emerald less and more cobblestone: said, with the numbers.
  fleet.setRejoinRate(60);
  check(closedByBot(back.fd, kPatienceMs), "giveup: the bot did not leave a second time");
  ::close(back.fd);
  Peer last;
  last.fd = acceptWithin(lstB, kPatienceMs);
  if (last.fd < 0) fail("giveup: the bot did not join again a second time");
  fleet.setRejoinRate(0);
  JoinOptions third;
  joinWorld(last, third);
  sendInventory(last, {{cobble, 64}, {emerald, 15}});
  waitFor([&] { return fleet.stats().carriedDiffers - before.carriedDiffers == 1; }, kPatienceMs, "giveup: carried otherwise");
  std::string line = "Gu1 carries otherwise than when it left (standing): " + carriedDifference({{cobble, 40}, {emerald, 16}}, {{cobble, 64}, {emerald, 15}});
  check(journalCount(line) == 1, "giveup: the line: " + line);
  s = fleet.stats();
  check(s.carriedSame - before.carriedSame == 1 && s.rejoinGivenUp - before.rejoinGivenUp == 1 && s.rejoinIn - before.rejoinIn == 2, "giveup: the counts at the end: " + formatStats(s));

  // The server's kit is topped up as a load account joins: with its items left out, cobblestone back at 64 is no
  // difference, and an emerald fewer still is one.
  fleet.setCarriedIgnore({cobble});
  fleet.setRejoinRate(60);
  check(closedByBot(last.fd, kPatienceMs), "giveup: the bot did not leave a third time");
  ::close(last.fd);
  last.fd = acceptWithin(lstB, kPatienceMs);
  if (last.fd < 0) fail("giveup: the bot did not join again a third time");
  last.acc.clear();
  last.compression = -1;
  JoinOptions fourth;
  joinWorld(last, fourth);
  sendInventory(last, {{cobble, 12}, {emerald, 15}});
  waitFor([&] { return fleet.stats().carriedSame - before.carriedSame == 2; }, kPatienceMs, "giveup: a kit item left out is no difference");
  check(closedByBot(last.fd, kPatienceMs), "giveup: the bot did not leave a fourth time");
  ::close(last.fd);
  last.fd = acceptWithin(lstB, kPatienceMs);
  if (last.fd < 0) fail("giveup: the bot did not join again a fourth time");
  fleet.setRejoinRate(0);
  last.acc.clear();
  last.compression = -1;
  JoinOptions fifth;
  joinWorld(last, fifth);
  sendInventory(last, {{cobble, 64}, {emerald, 14}});
  waitFor([&] { return fleet.stats().carriedDiffers - before.carriedDiffers == 2; }, kPatienceMs, "giveup: an emerald fewer is still a difference");
  check(journalCount("Gu1 carries otherwise than when it left (standing): emerald 15 to 14") == 1, "giveup: the line names only what is compared");

  fleet.stop();
  ::close(last.fd);
  ::close(lstA);
  ::close(lstB);
}
