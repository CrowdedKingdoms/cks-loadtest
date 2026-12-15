#include "activity.hpp"

#include "buf.hpp"

#include <cmath>
#include <cstdlib>
#include <stdexcept>

namespace ckmc {

const char* roleName(Role role) {
  auto i = static_cast<size_t>(role);
  return i < static_cast<size_t>(kRoles) ? kRoleNames[i] : "idle";
}

bool roleByName(std::string_view name, Role& role) {
  for (int i = 0; i < kRoles; i++) {
    if (name == roleName(static_cast<Role>(i))) {
      role = static_cast<Role>(i);
      return true;
    }
  }
  if (name == "none") {
    role = Role::Idle;
    return true;
  }
  return false;
}

namespace {

double parseShare(const std::string& text) {
  char* end = nullptr;
  double v = std::strtod(text.c_str(), &end);
  if (text.empty() || end == text.c_str() || *end != '\0' || !std::isfinite(v)) throw std::runtime_error("bad share " + text);
  return v;
}

std::vector<std::string> split(const std::string& text, char sep) {
  std::vector<std::string> parts;
  size_t from = 0;
  for (;;) {
    size_t at = text.find(sep, from);
    if (at == std::string::npos) {
      parts.push_back(text.substr(from));
      break;
    }
    parts.push_back(text.substr(from, at - from));
    from = at + 1;
  }
  return parts;
}

}  // namespace

ActivitySpec parseActivity(const std::string& text) {
  ActivitySpec spec;
  if (text == "off") return spec;
  if (text.empty()) throw std::runtime_error("activity needs role=share[,role=share...] or off");
  double sum = 0;
  for (const std::string& part : split(text, ',')) {
    size_t eq = part.find('=');
    if (eq == std::string::npos) throw std::runtime_error("activity needs role=share, got " + part);
    Role role = Role::Idle;
    if (!roleByName(part.substr(0, eq), role)) throw std::runtime_error("unknown role " + part.substr(0, eq));
    double share = parseShare(part.substr(eq + 1));
    if (share < 0.0 || share > 1.0) throw std::runtime_error("a share is 0 to 1");
    if (role == Role::Idle) continue;
    spec.share[static_cast<size_t>(role)] = share;
  }
  for (int i = 1; i < kRoles; i++) sum += spec.share[static_cast<size_t>(i)];
  if (sum > 1.0 + 1e-9) throw std::runtime_error("the shares add up to more than 1");
  spec.on = sum > 0.0;
  return spec;
}

Role roleFor(std::string_view name, const ActivitySpec& spec) {
  if (!spec.on) return Role::Idle;
  // Trailing digits, when there are some and the number is not huge.
  size_t digits = 0;
  while (digits < name.size() && digits < 9 && name[name.size() - 1 - digits] >= '0' && name[name.size() - 1 - digits] <= '9') {
    digits++;
  }
  double u;
  if (digits > 0) {
    uint64_t n = 0;
    for (size_t i = name.size() - digits; i < name.size(); i++) n = n * 10 + static_cast<uint64_t>(name[i] - '0');
    // Multiples of the golden ratio's fraction fill 0 to 1 evenly, whatever run of numbers is in use.
    double v = static_cast<double>(n) * 0.6180339887498949;
    u = v - std::floor(v);
  } else {
    uint64_t h = seedFromName(name);
    h ^= h >> 33;
    h *= 0xFF51AFD7ED558CCDULL;
    h ^= h >> 33;
    u = static_cast<double>(h >> 11) * (1.0 / 9007199254740992.0);
  }
  double edge = 0;
  for (int i = 1; i < kRoles; i++) {
    edge += spec.share[static_cast<size_t>(i)];
    if (u < edge) return static_cast<Role>(i);
  }
  return Role::Idle;
}

std::vector<BlockPos> parsePoints(const std::string& text) {
  std::vector<BlockPos> points;
  for (const std::string& part : split(text, ';')) {
    if (part.empty()) continue;
    std::vector<std::string> c = split(part, ',');
    if (c.size() != 3) throw std::runtime_error("a point is x,y,z, got " + part);
    BlockPos pos;
    int* into[3] = {&pos.x, &pos.y, &pos.z};
    for (int i = 0; i < 3; i++) {
      char* end = nullptr;
      long v = std::strtol(c[static_cast<size_t>(i)].c_str(), &end, 10);
      if (c[static_cast<size_t>(i)].empty() || *end != '\0' || v < -30000000L || v > 30000000L) {
        throw std::runtime_error("bad coordinate " + c[static_cast<size_t>(i)]);
      }
      *into[i] = static_cast<int>(v);
    }
    points.push_back(pos);
  }
  if (points.empty()) throw std::runtime_error("no points");
  return points;
}

ActivityCounters& activityCounters() {
  static ActivityCounters totals;
  return totals;
}

std::vector<uint8_t> playerActionBody(int action, const BlockPos& pos, int face, int sequence) {
  Buf b;
  b.wVar(static_cast<uint32_t>(action));
  b.wI64(packBlockPos(pos));
  b.wU8(static_cast<uint8_t>(face));
  b.wVar(static_cast<uint32_t>(sequence));
  return b.b;
}

std::vector<uint8_t> useItemOnBody(const BlockPos& pos, int face, float cx, float cy, float cz, int sequence) {
  Buf b;
  b.wVar(0);
  b.wI64(packBlockPos(pos));
  b.wVar(static_cast<uint32_t>(face));
  b.wF32(cx);
  b.wF32(cy);
  b.wF32(cz);
  b.wBool(false);
  b.wBool(false);
  b.wVar(static_cast<uint32_t>(sequence));
  return b.b;
}

std::vector<uint8_t> useItemBody(int sequence, float yaw, float pitch) {
  Buf b;
  b.wVar(0);
  b.wVar(static_cast<uint32_t>(sequence));
  b.wF32(yaw);
  b.wF32(pitch);
  return b.b;
}

std::vector<uint8_t> attackBody(int entityId) {
  Buf b;
  b.wVar(static_cast<uint32_t>(entityId));
  return b.b;
}

std::vector<uint8_t> carriedItemBody(int slot) {
  Buf b;
  b.wU16(static_cast<uint16_t>(slot));
  return b.b;
}

void lookAt(double eyeX, double eyeY, double eyeZ, double x, double y, double z, float& yaw, float& pitch) {
  double dx = x - eyeX;
  double dy = y - eyeY;
  double dz = z - eyeZ;
  double flat = std::hypot(dx, dz);
  yaw = static_cast<float>(std::atan2(-dx, dz) * 180.0 / kPi);
  pitch = static_cast<float>(-std::atan2(dy, flat) * 180.0 / kPi);
}

bool readStack(Reader& in, Stack& out) {
  out = {};
  // The count is written as a VarInt of an int; 0 or less is the empty stack.
  auto count = static_cast<int32_t>(in.var());
  if (!in.ok) return false;
  if (count <= 0) return true;
  uint32_t item = in.var();
  uint32_t added = in.var();
  uint32_t removed = in.var();
  if (!in.ok) return false;
  out.item = item < static_cast<uint32_t>(kItemCount) ? static_cast<int32_t>(item) : -1;
  out.count = count;
  const std::vector<int8_t>& how = ids().componentSkip;
  for (uint32_t i = 0; i < added; i++) {
    uint32_t type = in.var();
    if (!in.ok || type >= how.size()) return false;
    switch (how[type]) {
      case 0:
        break;
      case 1:
        in.var();
        break;
      case 2:
        in.u8();
        break;
      default:
        return false;
    }
    if (!in.ok) return false;
  }
  for (uint32_t i = 0; i < removed; i++) in.var();
  return in.ok;
}

int menuSlotToInventory(int menuSlot) {
  if (menuSlot >= 36 && menuSlot <= 44) return menuSlot - 36;
  if (menuSlot >= 9 && menuSlot <= 35) return menuSlot;
  // 5 to 8 are head, chest, legs, feet; the inventory keeps them feet first.
  if (menuSlot >= 5 && menuSlot <= 8) return 39 - (menuSlot - 5);
  if (menuSlot == 45) return 40;
  return -1;
}

}  // namespace ckmc
