#pragma once

#include "game.hpp"
#include "logic.hpp"

#include <array>
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <string_view>
#include <unordered_map>
#include <vector>

// What one bot keeps of the world around it: every chunk's heightmap, and the blocks of the
// sections around each chunk's surface. Nothing here touches a socket.
namespace ckmc {

// Reads the game's wire types from a packet where it lies. `ok` goes false at the first
// read past the end and stays false.
struct Reader {
  const uint8_t* p;
  size_t n;
  size_t r = 0;
  bool ok = true;

  Reader(const uint8_t* data, size_t len) : p(data), n(len) {}

  size_t left() const { return ok && r <= n ? n - r : 0; }
  bool skip(size_t k) {
    if (!ok || k > n - r) {
      ok = false;
      return false;
    }
    r += k;
    return true;
  }
  uint8_t u8() {
    if (!ok || r >= n) {
      ok = false;
      return 0;
    }
    return p[r++];
  }
  int16_t i16() {
    uint16_t v = static_cast<uint16_t>(u8()) << 8;
    v = static_cast<uint16_t>(v | u8());
    return static_cast<int16_t>(v);
  }
  int32_t i32() {
    uint32_t v = 0;
    for (int i = 0; i < 4; i++) v = (v << 8) | u8();
    return static_cast<int32_t>(v);
  }
  int64_t i64() {
    uint64_t v = 0;
    if (ok && n - r >= 8) {
      for (int i = 0; i < 8; i++) v = (v << 8) | p[r + static_cast<size_t>(i)];
      r += 8;
    } else {
      ok = false;
    }
    return static_cast<int64_t>(v);
  }
  float f32() {
    auto u = static_cast<uint32_t>(i32());
    float v;
    std::memcpy(&v, &u, 4);
    return v;
  }
  double f64() {
    auto u = static_cast<uint64_t>(i64());
    double v;
    std::memcpy(&v, &u, 8);
    return v;
  }
  uint32_t var() {
    uint32_t v = 0;
    for (int shift = 0; shift < 35; shift += 7) {
      uint8_t byte = u8();
      if (!ok) return 0;
      v |= static_cast<uint32_t>(byte & 0x7F) << shift;
      if ((byte & 0x80) == 0) return v;
    }
    ok = false;
    return 0;
  }
  uint64_t varLong() {
    uint64_t v = 0;
    for (int shift = 0; shift < 70; shift += 7) {
      uint8_t byte = u8();
      if (!ok) return 0;
      v |= static_cast<uint64_t>(byte & 0x7F) << shift;
      if ((byte & 0x80) == 0) return v;
    }
    ok = false;
    return 0;
  }
  // A VarInt length and that many bytes.
  std::string_view utf() {
    uint32_t len = var();
    if (!ok || len > n - r) {
      ok = false;
      return {};
    }
    std::string_view out(reinterpret_cast<const char*>(p + r), len);
    r += len;
    return out;
  }
};

struct BlockPos {
  int x = 0;
  int y = 0;
  int z = 0;
  bool operator==(const BlockPos& o) const { return x == o.x && y == o.y && z == o.z; }
  bool operator!=(const BlockPos& o) const { return !(*this == o); }
};

// BlockPos as the game packs it into a long: x in the top 26 bits, z in the next 26, y in
// the low 12.
inline int64_t packBlockPos(const BlockPos& pos) {
  uint64_t x = static_cast<uint64_t>(static_cast<int64_t>(pos.x)) & 0x3FFFFFFULL;
  uint64_t z = static_cast<uint64_t>(static_cast<int64_t>(pos.z)) & 0x3FFFFFFULL;
  uint64_t y = static_cast<uint64_t>(static_cast<int64_t>(pos.y)) & 0xFFFULL;
  return static_cast<int64_t>((x << 38) | (z << 12) | y);
}

inline BlockPos unpackBlockPos(int64_t packed) {
  BlockPos pos;
  pos.x = static_cast<int>(packed >> 38);
  pos.y = static_cast<int>((packed << 52) >> 52);
  pos.z = static_cast<int>((packed << 26) >> 38);
  return pos;
}

// Sections kept below the lowest and above the highest column of a chunk reach at least
// this many blocks past it, and a chunk keeps at most kMaxKeptSections.
inline constexpr int kKeepBelowSurface = 4;
inline constexpr int kKeepAboveSurface = 4;
inline constexpr int kMaxKeptSections = 6;

// One 16 x 16 x 16 section, stored as the server sent it: a palette and packed indices.
struct Section {
  // Bits per block in `data`. 0: every block is `single`. Over 8: `data` holds state ids.
  uint8_t bits = 0;
  uint16_t single = 0;
  std::vector<uint16_t> palette;
  std::vector<uint64_t> data;

  // `index` is (y << 8) | (z << 4) | x, each 0 to 15.
  uint16_t get(int index) const;
  void set(int index, uint16_t state);
  size_t bytes() const;

 private:
  void put(int index, uint32_t value);
  uint32_t raw(int index) const;
};

class World {
 public:
  // The dimension's lowest block Y: -64 in the overworld, 0 in the Nether and the End.
  // A new value forgets every chunk.
  void setMinY(int minY);
  int minY() const { return minY_; }
  void clear();
  size_t chunks() const { return chunks_.size(); }
  // What the kept chunks take, for the memory figures.
  size_t bytes() const;

  // A level-chunk-with-light body, the packet id already removed. Keeps the heightmap and
  // the sections around the surface. False when the body cannot be read.
  bool addChunk(const uint8_t* body, size_t len);
  void forget(uint64_t chunkKeyValue);
  // Drops the chunks more than `keep` chunks from (cx, cz).
  void prune(int cx, int cz, int keep);

  // The first free Y of a column by the MOTION_BLOCKING heightmap. False when the chunk is
  // not kept or the column is empty.
  bool feet(int x, int z, int& y) const;
  // The server stood a player lower than that: the column is at most `to` high.
  void lowerFeet(int x, int z, int to);

  // The state of a block, or kUnknownState when the bot does not keep it.
  uint16_t block(int x, int y, int z) const;
  uint16_t block(const BlockPos& pos) const { return block(pos.x, pos.y, pos.z); }
  // The server says a block changed. Kept when its section is, and the column's first
  // free Y follows it either way. False when the chunk is not kept.
  bool setBlock(int x, int y, int z, uint32_t state);

 private:
  struct Chunk {
    std::array<int16_t, kHeightmapColumns> feet{};
    // Which section of the dimension, counted from its lowest, sections[0] is.
    int first = 0;
    std::vector<Section> sections;
  };

  const Chunk* find(int x, int z) const;
  uint16_t blockIn(const Chunk& chunk, int x, int y, int z) const;

  std::unordered_map<uint64_t, Chunk> chunks_;
  int minY_ = kOverworldMinY;
  // The chunk asked for last. A scan asks for the same one many times.
  mutable const Chunk* lastChunk_ = nullptr;
  mutable uint64_t lastKey_ = 0;
};

}  // namespace ckmc
