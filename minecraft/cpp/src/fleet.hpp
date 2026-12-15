#pragma once

#include "bot.hpp"
#include "logic.hpp"

#include <atomic>
#include <cstddef>
#include <cstdint>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

namespace ckmc {

// Worker threads, each with its own wait loop. Adds are round-robin so one process holds
// many TCP clients. A bot belongs to one worker for its whole life.
//
// After start() every method except stop() may be called from any thread. None of them
// waits for a worker: a change is a message in the worker's inbox, and a read is from
// atomics the workers publish.
class Fleet {
 public:
  explicit Fleet(int threads);
  ~Fleet();

  void start();
  void stop();
  void add(BotSpec spec);
  void stopBot(const std::string& name);
  void stopAll();

  // The wander box of every bot that has none of its own, now and later.
  void setBounds(const WanderBox& box);
  // Wander speed for every bot. Off gives each bot its own speed back.
  void setSpeed(bool on, double bps);
  // Absolute feet Y for every bot. Off goes back to the clearance above the last server Y.
  void setAltitude(bool on, double y);
  void setGrid(const Grid& grid);
  // The share of the bots given each role, for the bots there are and the ones to come.
  void setActivity(const ActivitySpec& spec);
  // Actions a bot starts in a minute.
  void setActivityRate(double perMinute);
  // The share of the fluids poured that are left to flow.
  void setActivityFlow(double share);
  // How many times a bot that has never been in the world connects again. 0: it ends.
  void setConnectRetries(int most);
  // A bot told the shared world is full joins again after so many seconds. 0: it stops, and is counted as told.
  void setFullRetry(int seconds);
  // Whether walking bots keep off lava, fire, long drops and the rest.
  void setHazards(bool on);
  // With hazards on: how many blocks up a walking bot goes in one step. 0: any height.
  void setRise(double blocks);
  // `rejoin-rate`, `second-rate`: times a bot a minute leaves and joins again, and opens a second window of its
  // account. 0: never. `rejoin-at`: the address both join at; port 0: where the bot was added.
  void setRejoinRate(double perMinute);
  void setSecondRate(double perMinute);
  void setRejoinAt(const std::string& host, int port);
  // `handoff-margin`: how many blocks past a line of the grid a server hands a player on (8 unless set).
  void setHandoffMargin(double blocks);
  // `giveup-share`: the share of the bots that leave whose first join is given up before it is in the world.
  void setGiveUpShare(double share);
  // `leave-at-handing`: the share of a bot's handings on at which it takes the leave it has coming.
  void setLeaveAtHanding(double share);
  // `carried-ignore`: the items (gen::kItems indexes) left out when what a bot carries is compared across a leave.
  void setCarriedIgnore(const std::vector<int32_t>& items);
  // The block coordinates a role is given. An empty list takes them away.
  void setActivityPoints(Role role, std::vector<BlockPos> points);
  // Sends the first `count` bots in play (in the order they were added; all when count < 0)
  // to the point. Returns how many were picked.
  size_t rally(double x, double z, double radius, long count);
  void unrally();

  // Counts by phase and the process totals. Reading it resets the tick maximum.
  FleetStats stats();
  // The `list` reply, without the newline. Throws std::runtime_error on an unknown phase.
  std::string list(const std::string& phase, size_t cap = kListCap);

  // Bots added, and how many of those are closed.
  int started() const;
  int finished() const;

  static constexpr size_t kListCap = 64 * 1024;
  // Closed bots remembered by name. Older ones stay in the counts only.
  static constexpr size_t kKeepClosed = 4096;

 private:
  struct Worker;
  void pruneLocked();

  int threads_;
  std::atomic<bool> run_{false};
  std::atomic<int> next_{0};
  std::vector<std::unique_ptr<Worker>> workers_;
  std::vector<std::thread> threadsPool_;

  // The registry. Only control threads and main take this mutex. A worker never does:
  // it writes the atomics of the views it was handed.
  mutable std::mutex viewsMu_;
  std::vector<std::shared_ptr<BotView>> views_;
  uint64_t nextSeq_ = 1;
  uint64_t closedDropped_ = 0;
  size_t pruneAt_ = 2 * kKeepClosed;
};

}  // namespace ckmc
