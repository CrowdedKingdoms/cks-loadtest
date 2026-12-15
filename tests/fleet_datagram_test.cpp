// A full datagram socket keeps what it could not send, per session, and a
// later read receives those datagrams in order. Nothing in that wait is a drop.

#include "fleet/FakeRealtime.hpp"

#include <sys/socket.h>
#include <unistd.h>

#include <cerrno>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <vector>

namespace {

using namespace lt::fleet;

int g_failures = 0;

void check(bool cond, const char* what) {
    if (!cond) {
        std::fprintf(stderr, "FAIL: %s\n", what);
        ++g_failures;
    } else {
        std::printf("ok: %s\n", what);
    }
}

bool readMark(int fd, uint32_t& mark, int waits) {
    uint8_t buf[2048];
    for (int i = 0; i < waits; ++i) {
        const ssize_t n = recv(fd, buf, sizeof(buf), 0);
        if (n >= 4) {
            mark = static_cast<uint32_t>(buf[0]) | (static_cast<uint32_t>(buf[1]) << 8) |
                   (static_cast<uint32_t>(buf[2]) << 16) | (static_cast<uint32_t>(buf[3]) << 24);
            return true;
        }
        if (n < 0 && errno != EAGAIN && errno != EWOULDBLOCK) return false;
        usleep(2000);
    }
    return false;
}

void testRefusedSendIsDropped() {
    FakeRealtime fake(4242, FakeRealtime::Options{});
    fake.start();
    const FleetSessionInfo info = fake.apiOpenSession(FakeRealtime::ORG_TOKEN);
    std::string error;
    const Connector connect = fake.connector();
    const int fd = connect(info, error);
    check(fd >= 0 && error.empty(), "refused: the session connects");
    if (fd >= 0) close(fd);
    const uint64_t dropped = fake.counters().datagramsOutDropped.load();
    const uint64_t deferred = fake.counters().datagramsOutDeferred.load();
    fake.sendProbe(0, 1);
    fake.sendProbe(0, 2);
    check(fake.counters().datagramsOutDropped.load() == dropped + 2,
          "refused: each datagram is dropped, and the first does not block the second");
    check(fake.counters().datagramsOutDeferred.load() == deferred,
          "refused: a refused send is not kept");
    fake.stop();
}

void testFullSocketKeepsOrder() {
    FakeRealtime fake(4242, FakeRealtime::Options{});
    fake.start();
    const FleetSessionInfo stalled = fake.apiOpenSession(FakeRealtime::ORG_TOKEN);
    const FleetSessionInfo moving = fake.apiOpenSession(FakeRealtime::ORG_TOKEN);
    std::string error;
    const Connector connect = fake.connector();
    const int stalledFd = connect(stalled, error);
    const int movingFd = connect(moving, error);
    check(stalledFd >= 0 && movingFd >= 0, "order: both sessions connect");
    if (stalledFd < 0 || movingFd < 0) {
        fake.stop();
        if (stalledFd >= 0) close(stalledFd);
        if (movingFd >= 0) close(movingFd);
        return;
    }

    // Nobody reads the stalled session. Send until the socket keeps one, then a few more.
    uint32_t stalledCount = 0;
    constexpr uint32_t kLimit = 20000;
    constexpr uint32_t kExtra = 32;
    while (stalledCount < kLimit && fake.counters().datagramsOutDeferred.load() == 0) {
        fake.sendProbe(0, stalledCount);
        ++stalledCount;
    }
    check(fake.counters().datagramsOutDeferred.load() > 0, "order: a full socket keeps a datagram");
    for (uint32_t i = 0; i < kExtra && stalledCount < kLimit; ++i) {
        fake.sendProbe(0, stalledCount);
        ++stalledCount;
    }

    // The other session is not stuck behind the full one.
    constexpr uint32_t kMoving = 5;
    for (uint32_t mark = 0; mark < kMoving; ++mark) fake.sendProbe(1, mark);
    bool movingOk = true;
    for (uint32_t expect = 0; expect < kMoving; ++expect) {
        uint32_t mark = 0;
        if (!readMark(movingFd, mark, 1000) || mark != expect) movingOk = false;
    }
    check(movingOk, "order: the session that is being read is not stopped by the full one");

    bool stalledOk = true;
    for (uint32_t expect = 0; expect < stalledCount; ++expect) {
        uint32_t mark = 0;
        if (!readMark(stalledFd, mark, 2000) || mark != expect) {
            std::fprintf(stderr, "stalled datagram %u arrived as %u\n", expect, mark);
            stalledOk = false;
            break;
        }
    }
    check(stalledOk, "order: after the read, every datagram arrives in the order it was sent");
    check(fake.counters().datagramsOutDropped.load() == 0, "order: a full socket drops nothing");
    check(fake.counters().datagramsOut.load() == stalledCount + kMoving,
          "order: every datagram that was kept is sent once the socket can take it");

    close(stalledFd);
    close(movingFd);
    fake.stop();
}

} // namespace

int main() {
    testRefusedSendIsDropped();
    testFullSocketKeepsOrder();
    if (g_failures) {
        std::fprintf(stderr, "%d test(s) FAILED\n", g_failures);
        return 1;
    }
    std::printf("fleet datagram tests passed\n");
    return 0;
}
