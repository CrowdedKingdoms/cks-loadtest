#include "world.hpp"

#include <algorithm>
#include <climits>
#include <cstdlib>

namespace ckmc {
namespace {

int floorDiv16(int v) { return v >= 0 ? v / 16 : -((15 - v) / 16); }

size_t longsFor(int bits, int entries) {
  auto per = static_cast<size_t>(64 / bits);
  return (static_cast<size_t>(entries) + per - 1) / per;
}

// Block states of one section. Fills `out` when it is wanted, steps over them otherwise.
bool readStates(Reader& in, Section* out) {
  int bits = in.u8();
  if (!in.ok) return false;
  if (bits == 0) {
    uint32_t id = in.var();
    if (out) {
      out->bits = 0;
      out->single = static_cast<uint16_t>(id);
    }
    return in.ok;
  }
  // 1 to 4 bits are sent as 4 with a palette, 5 to 8 with a palette, more as state ids.
  bool palette = bits <= 8;
  if (bits < 4) bits = 4;
  if (bits > 32) return false;
  if (palette) {
    uint32_t n = in.var();
    if (!in.ok || n > 256) return false;
    if (out) out->palette.reserve(n);
    for (uint32_t i = 0; i < n; i++) {
      uint32_t id = in.var();
      if (out) out->palette.push_back(static_cast<uint16_t>(id));
    }
    if (!in.ok) return false;
  }
  size_t longs = longsFor(bits, 4096);
  if (in.left() < longs * 8) {
    in.ok = false;
    return false;
  }
  if (!out) return in.skip(longs * 8);
  out->bits = static_cast<uint8_t>(bits);
  out->data.resize(longs);
  for (size_t i = 0; i < longs; i++) out->data[i] = static_cast<uint64_t>(in.i64());
  return in.ok;
}

// The biomes of one section: 64 entries, a palette up to 3 bits.
bool skipBiomes(Reader& in) {
  int bits = in.u8();
  if (!in.ok) return false;
  if (bits == 0) {
    in.var();
    return in.ok;
  }
  if (bits > 32) return false;
  if (bits <= 3) {
    uint32_t n = in.var();
    if (!in.ok || n > 64) return false;
    for (uint32_t i = 0; i < n; i++) in.var();
  }
  return in.skip(longsFor(bits, 64) * 8);
}

}  // namespace

uint32_t Section::raw(int index) const {
  auto per = static_cast<size_t>(64 / bits);
  auto i = static_cast<size_t>(index);
  uint64_t mask = (1ULL << bits) - 1ULL;
  return static_cast<uint32_t>((data[i / per] >> ((i % per) * bits)) & mask);
}

void Section::put(int index, uint32_t value) {
  auto per = static_cast<size_t>(64 / bits);
  auto i = static_cast<size_t>(index);
  uint64_t mask = (1ULL << bits) - 1ULL;
  size_t shift = (i % per) * bits;
  uint64_t& cell = data[i / per];
  cell = (cell & ~(mask << shift)) | ((static_cast<uint64_t>(value) & mask) << shift);
}

uint16_t Section::get(int index) const {
  if (bits == 0) return single;
  if (index < 0 || index >= 4096 || data.empty()) return kUnknownState;
  uint32_t v = raw(index);
  if (palette.empty()) return static_cast<uint16_t>(v);
  return v < palette.size() ? palette[v] : kUnknownState;
}

void Section::set(int index, uint16_t state) {
  if (index < 0 || index >= 4096) return;
  if (bits == 0) {
    if (state == single) return;
    palette = {single, state};
    bits = 4;
    data.assign(longsFor(4, 4096), 0);
    put(index, 1);
    return;
  }
  if (palette.empty()) {
    put(index, state);
    return;
  }
  for (size_t i = 0; i < palette.size(); i++) {
    if (palette[i] == state) {
      put(index, static_cast<uint32_t>(i));
      return;
    }
  }
  if (palette.size() < (static_cast<size_t>(1) << bits)) {
    palette.push_back(state);
    put(index, static_cast<uint32_t>(palette.size() - 1));
    return;
  }
  // The palette is full: one more bit, or state ids once it would pass 8.
  std::vector<uint32_t> all(4096);
  for (int i = 0; i < 4096; i++) all[static_cast<size_t>(i)] = raw(i);
  if (bits < 8) {
    bits = static_cast<uint8_t>(bits + 1);
    data.assign(longsFor(bits, 4096), 0);
    for (int i = 0; i < 4096; i++) put(i, all[static_cast<size_t>(i)]);
    palette.push_back(state);
    put(index, static_cast<uint32_t>(palette.size() - 1));
    return;
  }
  std::vector<uint16_t> was;
  was.swap(palette);
  bits = 16;
  data.assign(longsFor(16, 4096), 0);
  for (int i = 0; i < 4096; i++) {
    uint32_t v = all[static_cast<size_t>(i)];
    put(i, v < was.size() ? was[v] : 0);
  }
  put(index, state);
}

size_t Section::bytes() const { return sizeof(Section) + palette.capacity() * 2 + data.capacity() * 8; }

void World::setMinY(int minY) {
  if (minY == minY_) return;
  minY_ = minY;
  clear();
}

void World::clear() {
  chunks_.clear();
  lastChunk_ = nullptr;
}

size_t World::bytes() const {
  size_t total = 0;
  for (const auto& kv : chunks_) {
    total += sizeof(Chunk) + 48;
    for (const Section& s : kv.second.sections) total += s.bytes();
  }
  return total;
}

bool World::addChunk(const uint8_t* body, size_t len) {
  Reader in(body, len);
  int cx = in.i32();
  int cz = in.i32();
  uint32_t maps = in.var();
  if (!in.ok || maps > 16) return false;
  Chunk chunk;
  chunk.feet.fill(kNoColumn);
  bool found = false;
  for (uint32_t i = 0; i < maps && in.ok; i++) {
    uint32_t type = in.var();
    uint32_t n = in.var();
    if (!in.ok || n > 64) return false;
    if (type == static_cast<uint32_t>(kMotionBlockingId) && n == static_cast<uint32_t>(kHeightmapLongs)) {
      uint64_t packed[kHeightmapLongs];
      for (int j = 0; j < kHeightmapLongs; j++) packed[j] = static_cast<uint64_t>(in.i64());
      if (!in.ok) return false;
      for (int c = 0; c < kHeightmapColumns; c++) {
        int feetY = 0;
        // motionColumnFeet counts from the overworld's lowest Y.
        if (motionColumnFeet(packed, kHeightmapLongs, c & 15, c >> 4, feetY)) {
          chunk.feet[static_cast<size_t>(c)] = static_cast<int16_t>(feetY - kOverworldMinY + minY_);
        }
      }
      found = true;
    } else {
      in.skip(static_cast<size_t>(n) * 8);
    }
  }
  if (!in.ok || !found) return false;

  int lo = INT_MAX;
  int hi = INT_MIN;
  for (int16_t f : chunk.feet) {
    if (f == kNoColumn) continue;
    lo = std::min(lo, static_cast<int>(f));
    hi = std::max(hi, static_cast<int>(f));
  }
  uint32_t size = in.var();
  if (in.ok && size <= in.left() && lo <= hi) {
    // A column's first free Y is one above its top block.
    int first = std::max(0, floorDiv16(lo - 1 - kKeepBelowSurface - minY_));
    int last = floorDiv16(hi + kKeepAboveSurface - minY_);
    if (last - first + 1 > kMaxKeptSections) first = last - kMaxKeptSections + 1;
    Reader sections(in.p + in.r, size);
    chunk.first = first;
    for (int i = 0; i <= last && sections.left() >= 5; i++) {
      sections.i16();  // blocks that are not air
      sections.i16();  // blocks with a fluid
      Section section;
      bool keep = i >= first;
      if (!readStates(sections, keep ? &section : nullptr) || !skipBiomes(sections)) break;
      if (keep) chunk.sections.push_back(std::move(section));
    }
  }
  uint64_t key = chunkKey(cx, cz);
  chunks_[key] = std::move(chunk);
  lastChunk_ = nullptr;
  return true;
}

void World::forget(uint64_t chunkKeyValue) {
  chunks_.erase(chunkKeyValue);
  lastChunk_ = nullptr;
}

void World::prune(int cx, int cz, int keep) {
  for (auto it = chunks_.begin(); it != chunks_.end();) {
    int kx = static_cast<int32_t>(static_cast<uint32_t>(it->first));
    int kz = static_cast<int32_t>(static_cast<uint32_t>(it->first >> 32));
    if (std::abs(kx - cx) > keep || std::abs(kz - cz) > keep) it = chunks_.erase(it);
    else ++it;
  }
  lastChunk_ = nullptr;
}

const World::Chunk* World::find(int x, int z) const {
  uint64_t key = chunkKey(floorDiv16(x), floorDiv16(z));
  if (lastChunk_ && lastKey_ == key) return lastChunk_;
  auto it = chunks_.find(key);
  if (it == chunks_.end()) return nullptr;
  lastChunk_ = &it->second;
  lastKey_ = key;
  return lastChunk_;
}

bool World::feet(int x, int z, int& y) const {
  const Chunk* chunk = find(x, z);
  if (!chunk) return false;
  int16_t f = chunk->feet[static_cast<size_t>((x & 15) + (z & 15) * 16)];
  if (f == kNoColumn) return false;
  y = f;
  return true;
}

void World::lowerFeet(int x, int z, int to) {
  auto it = chunks_.find(chunkKey(floorDiv16(x), floorDiv16(z)));
  if (it == chunks_.end()) return;
  int16_t& f = it->second.feet[static_cast<size_t>((x & 15) + (z & 15) * 16)];
  if (f != kNoColumn && f > to) f = static_cast<int16_t>(to);
}

uint16_t World::blockIn(const Chunk& chunk, int x, int y, int z) const {
  int rel = y - minY_;
  if (rel < 0) return kUnknownState;
  int section = rel / 16 - chunk.first;
  if (section < 0 || section >= static_cast<int>(chunk.sections.size())) return kUnknownState;
  return chunk.sections[static_cast<size_t>(section)].get(((rel & 15) << 8) | ((z & 15) << 4) | (x & 15));
}

uint16_t World::block(int x, int y, int z) const {
  const Chunk* chunk = find(x, z);
  return chunk ? blockIn(*chunk, x, y, z) : kUnknownState;
}

bool World::setBlock(int x, int y, int z, uint32_t state) {
  auto it = chunks_.find(chunkKey(floorDiv16(x), floorDiv16(z)));
  if (it == chunks_.end()) return false;
  Chunk& chunk = it->second;
  int rel = y - minY_;
  if (rel >= 0) {
    int section = rel / 16 - chunk.first;
    if (section >= 0 && section < static_cast<int>(chunk.sections.size()) && state < static_cast<uint32_t>(kUnknownState)) {
      chunk.sections[static_cast<size_t>(section)].set(((rel & 15) << 8) | ((z & 15) << 4) | (x & 15),
                                                       static_cast<uint16_t>(state));
    }
  }
  int16_t& f = chunk.feet[static_cast<size_t>((x & 15) + (z & 15) * 16)];
  if (stateFlags(state) & gen::kMotion) {
    if (f == kNoColumn || y + 1 > f) f = static_cast<int16_t>(y + 1);
  } else if (f != kNoColumn && y == f - 1) {
    // The top block went. The next one the heightmap counts is the new top; below what
    // the bot keeps, the first block it cannot see is taken for it.
    int below = y - 1;
    for (;; below--) {
      uint16_t s = blockIn(chunk, x, below, z);
      if (s == kUnknownState || (stateFlags(s) & gen::kMotion)) break;
    }
    f = static_cast<int16_t>(below + 1);
  }
  return true;
}

}  // namespace ckmc
