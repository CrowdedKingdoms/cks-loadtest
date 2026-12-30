#include "Provisioner.hpp"

#include <cstdio>
#include <ctime>
#include <fstream>
#include <mutex>
#include <thread>

namespace lt {

namespace {

constexpr const char* LOGIN_MUTATION = R"(
mutation Login($input: LoginUserInput!) {
  login(loginUserInput: $input) { token gameTokenId user { userId } }
})";

constexpr const char* REGISTER_MUTATION = R"(
mutation Register($input: RegisterUserInput!) {
  register(registerUserInput: $input) { token gameTokenId user { userId } }
})";

constexpr const char* MINT_MUTATION = R"(
mutation Mint($input: MintAppTokenInput!) {
  mintAppToken(input: $input) { token gameTokenId appId expiresAt applicationApiUrl }
})";

// ck-api v2.35.0+ refuses a gameplay token (LEGAL_ACCEPTANCE_REQUIRED) until the account
// has the current terms and the age-of-majority attestation stored.
constexpr const char* CONSENTS_MUTATION = R"(
mutation Consents {
  recordPlayerConsents(acceptLegal: true, attestAgeOfMajority: true)
})";

// ck-api refuses a gameplay token (AGE_REQUIRED) until the account has a birth date and
// a country. The derived accounts are adults in the US, the same answers the SDKs' e2e
// suites give.
constexpr const char* RECORD_AGE_MUTATION = R"(
mutation RecordAge {
  recordPlayerAge(input: { birthDate: "1990-01-01", country: "US" }) { userId }
})";

// The refresh names the Buddy the client is on so the API authorizes the NEW token
// there; `authorizedServer` set means "keep your session, switch tokens", null means
// "re-place" (the node is gone, draining, Full or not local to the app).
constexpr const char* REFRESH_MUTATION = R"(
mutation Refresh($currentServer: CurrentServerInput) {
  refreshAppToken(currentServer: $currentServer) {
    token gameTokenId appId expiresAt applicationApiUrl
    authorizedServer { ip4 clientPort }
  }
})";

// For an API older than ck-api v1.83.7, which has neither the argument nor the field.
constexpr const char* LEGACY_REFRESH_MUTATION = R"(
mutation Refresh {
  refreshAppToken { token gameTokenId appId expiresAt applicationApiUrl }
})";

// Request only fields that exist on ServerStatus: an invalid field fails the
// whole query and the Buddy session is never installed.
constexpr const char* ASSIGN_QUERY = R"(
query Assign {
  serverWithLeastClients { serverId ip4 clientPort status clients }
})";

// Read-only, but with an important side effect for UDP clients: the Game API
// mirrors this user's app entitlements into the game database and grants the
// app's open-by-default grid access — without it Buddy rejects spatial
// traffic with UNAUTHORIZED even for entitled users.
constexpr const char* SET_REPLAY_LOGGING_MUTATION = R"(
mutation SetReplayLogging($appId: BigInt!, $on: Boolean!) {
  updateApp(appId: $appId, input: { replayLoggingEnabled: $on }) { appId replayLoggingEnabled }
})";

constexpr const char* READ_REPLAY_LOGGING_QUERY = R"(
query ReplayLogging($appId: BigInt!) {
  app(appId: $appId) { appId replayLoggingEnabled }
})";

constexpr const char* BOOTSTRAP_QUERY = R"(
query Bootstrap($appId: BigInt!) {
  gameClientBootstrap(appId: $appId) { appId maxReplicationDistance }
})";

/// Retry transport-level failures with backoff; GraphQL-level errors are
/// returned to the caller immediately (they are deterministic).
nlohmann::json requestWithRetry(GraphQLClient& client, const std::string& query,
                                const nlohmann::json& variables,
                                const std::string& bearer,
                                std::atomic<bool>* stop = nullptr,
                                const std::vector<std::string>& extraHeaders = {}) {
    int attempts = 0;
    for (;;) {
        try {
            return client.request(query, variables, bearer, extraHeaders);
        } catch (const GraphQLError& e) {
            if (!e.isTransport() || ++attempts >= 3 ||
                (stop && stop->load())) {
                throw;
            }
            std::this_thread::sleep_for(std::chrono::milliseconds(500 * attempts));
        }
    }
}

} // namespace

std::chrono::system_clock::time_point parseIso8601Utc(const std::string& iso,
                                                      int fallbackSec) {
    std::tm tm{};
    int year, mon, day, hour, min;
    double sec = 0;
    if (std::sscanf(iso.c_str(), "%d-%d-%dT%d:%d:%lf", &year, &mon, &day, &hour,
                    &min, &sec) == 6) {
        tm.tm_year = year - 1900;
        tm.tm_mon = mon - 1;
        tm.tm_mday = day;
        tm.tm_hour = hour;
        tm.tm_min = min;
        tm.tm_sec = static_cast<int>(sec);
        time_t t = timegm(&tm);
        if (t != static_cast<time_t>(-1)) {
            return std::chrono::system_clock::from_time_t(t) +
                   std::chrono::milliseconds(
                       static_cast<int>((sec - static_cast<int>(sec)) * 1000));
        }
    }
    return std::chrono::system_clock::now() + std::chrono::seconds(fallbackSec);
}

/// Load a pre-minted session roster.
///
/// THE ORIGIN IS CHECKED, and that is the whole reason the file records one. A
/// session minted against one tier is a syntactically valid bearer token that
/// means nothing on another, so a roster carried between tiers produces
/// authentication failures that read like a broken tier rather than like a
/// misplaced file. Refusing here costs one comparison; diagnosing it later
/// costs an afternoon.
///
/// A MISSING FILE IS A REFUSAL, never an empty roster. "Could not read the
/// roster" and "the roster covers nobody" would otherwise be the same
/// observation, and the second silently signs every client in -- which is
/// exactly the cost the roster exists to avoid.
Provisioner::Provisioner(const Config& config) : config_(config) {
    if (config_.rosterFile.empty()) return;

    std::ifstream f(config_.rosterFile);
    if (!f) {
        throw GraphQLError("cannot open LT_ROSTER_FILE '" + config_.rosterFile +
                               "'. A roster that cannot be read is a refusal, "
                               "not an empty roster: continuing would sign "
                               "every client in and quietly measure bcrypt.",
                           "", false);
    }
    nlohmann::json doc;
    try {
        f >> doc;
    } catch (const std::exception& e) {
        throw GraphQLError("LT_ROSTER_FILE '" + config_.rosterFile +
                               "' is not valid JSON: " + e.what(),
                           "", false);
    }

    // The roster names the origin it was minted against. Compare on the base
    // URL the harness was pointed at, trailing slash insensitively.
    auto trimSlash = [](std::string s) {
        while (!s.empty() && s.back() == '/') s.pop_back();
        return s;
    };
    if (doc.contains("origin") && doc["origin"].is_string()) {
        std::string rosterOrigin = trimSlash(doc["origin"].get<std::string>());
        std::string ours = trimSlash(config_.managementApiUrl);
        if (rosterOrigin != ours) {
            throw GraphQLError(
                "LT_ROSTER_FILE was minted against '" + rosterOrigin +
                    "' but this run targets '" + ours +
                    "'. A session is only valid on the origin that issued it; "
                    "re-provision the roster for this origin rather than "
                    "pointing the harness at the other one.",
                "", false);
        }
    }

    // Two roster kinds. The default holds identity SESSIONS (login output); an
    // "app-token" roster holds the app token itself plus its gameTokenId, minted by
    // a privileged tool outside this repo directly in the tier's database, and the
    // game API origin the harness should dial (mintAppToken used to return it).
    // This harness never mints such a roster and holds no credential that could;
    // it only reads the file it is handed.
    rosterKindAppToken_ = doc.value("kind", std::string("session")) == "app-token";
    if (rosterKindAppToken_ && doc.contains("gameApiUrl") && doc["gameApiUrl"].is_string())
        rosterGameApiUrl_ = trimSlash(doc["gameApiUrl"].get<std::string>());

    for (const auto& entry : doc.value("sessions", nlohmann::json::array())) {
        if (!entry.contains("index") || !entry.contains("token")) continue;
        int idx = entry["index"].get<int>();
        std::string token = entry["token"].get<std::string>();
        if (token.empty()) continue;
        if (entry.contains("email") && entry["email"].is_string()) {
            rosterEmails_[idx] = entry["email"].get<std::string>();
        }
        if (rosterKindAppToken_) {
            RosterAppToken at;
            at.token = std::move(token);
            if (entry.contains("gameTokenId") && entry["gameTokenId"].is_string())
                at.gameTokenId = std::stoll(entry["gameTokenId"].get<std::string>());
            if (entry.contains("expiresAt") && entry["expiresAt"].is_string())
                at.expiresAt = parseIso8601Utc(entry["expiresAt"].get<std::string>());
            if (at.token.size() != 64 || at.gameTokenId == 0) continue;
            rosterAppTokens_[idx] = std::move(at);
            roster_[idx] = "app-token";  // presence marker for the coverage count
            continue;
        }
        roster_[idx] = std::move(token);
    }
}

bool Provisioner::rosterAppToken(int index, const std::string& email, RosterAppToken& out) const {
    auto it = rosterAppTokens_.find(index);
    if (it == rosterAppTokens_.end()) return false;
    auto e = rosterEmails_.find(index);
    if (e != rosterEmails_.end() && e->second != email) {
        throw GraphQLError(
            "LT_ROSTER_FILE entry " + std::to_string(index) + " is for '" +
                e->second + "' but this run derives '" + email +
                "' from LT_EMAIL/LT_EMAIL_PATTERN. The roster belongs to a "
                "different bot population; regenerate it or fix the pattern.",
            "", false);
    }
    out = it->second;
    return true;
}

std::string Provisioner::rosterSession(int index, const std::string& email) const {
    auto it = roster_.find(index);
    if (it == roster_.end()) return "";
    // A roster entry whose email disagrees with the pattern this run derives is
    // a roster for a different population. Using it would authenticate as
    // somebody else and report success, so it is a refusal.
    auto e = rosterEmails_.find(index);
    if (e != rosterEmails_.end() && e->second != email) {
        throw GraphQLError(
            "LT_ROSTER_FILE entry " + std::to_string(index) + " is for '" +
                e->second + "' but this run derives '" + email +
                "' from LT_EMAIL/LT_EMAIL_PATTERN. The roster belongs to a "
                "different bot population; regenerate it or fix the pattern.",
            "", false);
    }
    return it->second;
}

std::string Provisioner::signIn(GraphQLClient& mgmt, const std::string& email) {
    nlohmann::json creds = {{"email", email}, {"password", config_.password}};

    // 1. Existing account: plain login.
    try {
        auto data = requestWithRetry(mgmt, LOGIN_MUTATION, {{"input", creds}}, "");
        return data["login"]["token"].get<std::string>();
    } catch (const GraphQLError& e) {
        if (e.isTransport()) throw;
        // Fall through: most likely the account does not exist yet.
    }

    // 2. First run: register (a fresh password-only account gets a session
    //    immediately). Dev and test are staff-only: there a new account needs
    //    the provisioning token, which also spares it the email confirmation
    //    that ck-api v2.65.0 asks of a new account before its first app token.
    std::vector<std::string> registerHeaders;
    if (!config_.provisioningToken.empty()) {
        registerHeaders.push_back("X-CK-Provisioning-Token: " + config_.provisioningToken);
    }
    try {
        auto data = requestWithRetry(mgmt, REGISTER_MUTATION, {{"input", creds}}, "",
                                     nullptr, registerHeaders);
        return data["register"]["token"].get<std::string>();
    } catch (const GraphQLError& e) {
        if (e.isTransport()) throw;
        // CONFLICT: account exists (e.g. created concurrently, or it exists
        // with a different password / another sign-in method). Try login once
        // more; if that also fails, surface an actionable error.
    }

    try {
        auto data = requestWithRetry(mgmt, LOGIN_MUTATION, {{"input", creds}}, "");
        return data["login"]["token"].get<std::string>();
    } catch (const GraphQLError& e) {
        if (e.isTransport()) throw;
        throw GraphQLError(
            "cannot sign in as '" + email +
                "': the account exists but this password is rejected (" +
                e.what() +
                "). Derived load-test accounts must be password accounts created "
                "by this tool; pick a different LT_EMAIL_PATTERN or fix "
                "LT_PASSWORD.",
            e.code(), false);
    }
}

void Provisioner::setReplayLogging(bool on) {
    GraphQLClient mgmt(config_.managementApiUrl, config_.tlsInsecure);
    std::string session;
    try {
        auto data = requestWithRetry(
            mgmt, LOGIN_MUTATION,
            {{"input", {{"email", config_.email}, {"password", config_.password}}}}, "");
        session = data["login"]["token"].get<std::string>();
    } catch (const GraphQLError& e) {
        if (e.isTransport()) throw;
        throw GraphQLError("cannot sign in as the base account '" + config_.email +
                               "' to set replay logging (" + e.what() + ")",
                           e.code(), false);
    }
    try {
        auto data = requestWithRetry(
            mgmt, SET_REPLAY_LOGGING_MUTATION,
            {{"appId", std::to_string(config_.appId)}, {"on", on}}, session);
        if (data["updateApp"]["replayLoggingEnabled"].get<bool>() != on) {
            throw GraphQLError("updateApp answered replayLoggingEnabled=" +
                                   std::string(on ? "false" : "true") + " after setting it " +
                                   (on ? "on" : "off"),
                               "", false);
        }
    } catch (const GraphQLError& e) {
        if (e.isTransport()) throw;
        std::string hint;
        if (e.code() == "INPUT_LOG_FUNDS_NEEDED")
            hint = ": fund the app's organization wallet, or run with LT_REPLAY_LOGGING=leave";
        else if (e.code() == "FORBIDDEN" || e.code() == "SCOPE_MISSING")
            hint = ": the base account needs manage_apps on the app";
        throw GraphQLError(std::string("cannot set replay logging ") + (on ? "on" : "off") +
                               " for app " + std::to_string(config_.appId) + " (" + e.what() +
                               ")" + hint,
                           e.code(), false);
    }
}

std::optional<bool> Provisioner::readReplayLogging() {
    GraphQLClient mgmt(config_.managementApiUrl, config_.tlsInsecure);
    try {
        auto login = requestWithRetry(
            mgmt, LOGIN_MUTATION,
            {{"input", {{"email", config_.email}, {"password", config_.password}}}}, "");
        auto data = requestWithRetry(mgmt, READ_REPLAY_LOGGING_QUERY,
                                     {{"appId", std::to_string(config_.appId)}},
                                     login["login"]["token"].get<std::string>());
        const auto& app = data["app"];
        if (app.is_object() && app["replayLoggingEnabled"].is_boolean())
            return app["replayLoggingEnabled"].get<bool>();
        std::fprintf(stderr, "warning: app %lld answered no replayLoggingEnabled\n",
                     static_cast<long long>(config_.appId));
    } catch (const std::exception& e) {
        std::fprintf(stderr, "warning: cannot read app %lld's replay logging as '%s' (%s)\n",
                     static_cast<long long>(config_.appId), config_.email.c_str(), e.what());
    }
    return std::nullopt;
}

void Provisioner::mintAppToken(GraphQLClient& mgmt, ClientCredentials& c) {
    nlohmann::json vars = {{"input", {{"appId", std::to_string(config_.appId)}}}};
    nlohmann::json data;
    try {
        // The derived accounts are this tool's own, so it answers the mint's two
        // account refusals itself and mints again: the stored consents
        // (LEGAL_ACCEPTANCE_REQUIRED) and the birth date and country (AGE_REQUIRED).
        // Asked only on the refusal: an account that has them already pays nothing,
        // and an API older than a gate never refuses that way.
        for (int attempt = 0;; ++attempt) {
            try {
                data = requestWithRetry(mgmt, MINT_MUTATION, vars, c.sessionToken);
                break;
            } catch (const GraphQLError& e) {
                if (e.isTransport() || attempt >= 2) throw;
                if (e.code() == "LEGAL_ACCEPTANCE_REQUIRED") {
                    requestWithRetry(mgmt, CONSENTS_MUTATION, nlohmann::json::object(),
                                     c.sessionToken);
                } else if (e.code() == "AGE_REQUIRED") {
                    requestWithRetry(mgmt, RECORD_AGE_MUTATION, nlohmann::json::object(),
                                     c.sessionToken);
                } else {
                    throw;
                }
            }
        }
    } catch (const GraphQLError& e) {
        if (!e.isTransport() && e.code() == "FORBIDDEN") {
            throw GraphQLError(
                "mintAppToken(appId=" + std::to_string(config_.appId) +
                    ") was FORBIDDEN for '" + c.email +
                    "'. The load tester does not manage entitlements: grant the "
                    "derived load-test accounts access to the app (they follow "
                    "your LT_EMAIL_PATTERN) before running.",
                e.code(), false);
        }
        throw;
    }
    const auto& mint = data["mintAppToken"];
    c.appToken = mint["token"].get<std::string>();
    c.gameTokenId = std::stoll(mint["gameTokenId"].get<std::string>());
    c.tokenExpiresAt = parseIso8601Utc(mint["expiresAt"].get<std::string>());
    if (!config_.gameApiUrl.empty()) {
        c.gameApiUrl = config_.gameApiUrl;
    } else if (mint.contains("applicationApiUrl") && mint["applicationApiUrl"].is_string()) {
        c.gameApiUrl = mint["applicationApiUrl"].get<std::string>();
    }
    if (c.gameApiUrl.empty()) {
        throw GraphQLError(
            "mintAppToken returned no applicationApiUrl for app " +
                std::to_string(config_.appId) +
                " and LT_GAME_API_URL is not set. Set LT_GAME_API_URL to your "
                "app's Game API base URL.",
            "", false);
    }
    if (c.appToken.size() != 64) {
        throw GraphQLError("unexpected app token length " +
                               std::to_string(c.appToken.size()) +
                               " (expected 64 characters)",
                           "", false);
    }
}

void Provisioner::bootstrapGameClient(ClientCredentials& c) {
    GraphQLClient game(c.gameApiUrl, config_.tlsInsecure);
    nlohmann::json vars = {{"appId", std::to_string(config_.appId)}};
    requestWithRetry(game, BOOTSTRAP_QUERY, vars, c.appToken);
}

void Provisioner::assignServer(ClientCredentials& c) {
    GraphQLClient game(c.gameApiUrl, config_.tlsInsecure);
    auto data = requestWithRetry(game, ASSIGN_QUERY, nlohmann::json::object(),
                                 c.appToken);
    const auto& server = data["serverWithLeastClients"];
    c.serverIp4 = server["ip4"].get<std::string>();
    c.serverPort = static_cast<uint16_t>(server["clientPort"].get<int>());
    c.udpReadyAt = std::chrono::steady_clock::now() +
                   std::chrono::milliseconds(config_.sessionSettleMs);
}

bool Provisioner::refreshToken(GraphQLClient& mgmt, ClientCredentials& c) {
    nlohmann::json data;
    if (!legacyRefresh_.load(std::memory_order_relaxed) && !c.serverIp4.empty()) {
        nlohmann::json vars = {{"currentServer",
                                {{"ip4", c.serverIp4}, {"clientPort", c.serverPort}}}};
        try {
            data = requestWithRetry(mgmt, REFRESH_MUTATION, vars, c.appToken);
        } catch (const GraphQLError& e) {
            // An API that does not know `currentServer` rejects the DOCUMENT, not
            // the call; remember that once and use the old shape from then on.
            const std::string what = e.what();
            if (e.isTransport() || what.find("currentServer") == std::string::npos) throw;
            legacyRefresh_.store(true, std::memory_order_relaxed);
            std::fprintf(stderr, "[control] the API predates refreshAppToken(currentServer); "
                                 "every refresh will re-place (reassignments == refreshes)\n");
        }
    }
    if (data.is_null()) {
        data = requestWithRetry(mgmt, LEGACY_REFRESH_MUTATION, nlohmann::json::object(),
                                c.appToken);
    }
    const auto& fresh = data["refreshAppToken"];
    c.appToken = fresh["token"].get<std::string>();
    c.gameTokenId = std::stoll(fresh["gameTokenId"].get<std::string>());
    c.tokenExpiresAt = parseIso8601Utc(fresh["expiresAt"].get<std::string>());
    if (fresh.contains("authorizedServer") && !fresh["authorizedServer"].is_null()) {
        // The NEW token is installed on the node the client is on. Keep the socket
        // target; give the datagram the same settle the first placement gets.
        const auto& srv = fresh["authorizedServer"];
        c.serverIp4 = srv["ip4"].get<std::string>();
        c.serverPort = static_cast<uint16_t>(srv["clientPort"].get<int>());
        c.udpReadyAt = std::chrono::steady_clock::now() +
                       std::chrono::milliseconds(config_.sessionSettleMs);
        return true;
    }
    // No session anywhere for the new gameTokenId; the caller must re-place.
    return false;
}

std::vector<ClientCredentials> Provisioner::provisionRange(int globalStart,
                                                           int count,
                                                           std::atomic<bool>& stop) {
    if (count <= 0) return {};

    // Roster keys are GLOBAL indices so one file can be copied to every VM.
    if (!config_.rosterFile.empty()) {
        int covered = 0;
        for (int i = 0; i < count; ++i) {
            if (roster_.count(globalStart + i)) ++covered;
        }
        std::printf("[provision] roster: %d of %d client(s) in [%d, %d) have a "
                    "pre-minted session (%d entr%s in %s)\n",
                    covered, count, globalStart, globalStart + count, rosterSize(),
                    rosterSize() == 1 ? "y" : "ies", config_.rosterFile.c_str());
        if (covered < count && config_.rosterRequired) {
            std::fprintf(stderr,
                         "[provision] FATAL: LT_ROSTER_REQUIRED is set and the "
                         "roster covers %d of %d clients in [%d, %d). The remaining "
                         "%d would each cost a bcrypt sign-in inside the process "
                         "you are timing. Re-provision the roster for this range, "
                         "or unset LT_ROSTER_REQUIRED to accept the cost.\n",
                         covered, count, globalStart, globalStart + count,
                         count - covered);
            return {};
        }
    }
    std::vector<ClientCredentials> out(static_cast<size_t>(count));
    std::atomic<int> nextOffset{0};
    std::atomic<int> completed{0};
    std::atomic<bool> failed{false};
    std::mutex logMutex;
    std::string firstError;

    auto workerFn = [&]() {
        GraphQLClient mgmt(config_.managementApiUrl, config_.tlsInsecure);
        for (;;) {
            int off = nextOffset.fetch_add(1);
            if (off >= count || failed.load() || stop.load()) return;
            const int global = globalStart + off;
            ClientCredentials c;
            c.index = global;
            c.email = config_.derivedEmail(global);
            try {
                RosterAppToken pre;
                if (rosterKindAppToken_ && rosterAppToken(global, c.email, pre)) {
                    // Pre-minted app token: no session, no login, no mintAppToken.
                    // The remaining cost per client is the two game-API reads
                    // (bootstrap mirror + placement), which is the point.
                    c.appToken = pre.token;
                    c.gameTokenId = pre.gameTokenId;
                    c.tokenExpiresAt = pre.expiresAt;
                    c.gameApiUrl = !config_.gameApiUrl.empty() ? config_.gameApiUrl : rosterGameApiUrl_;
                    if (c.gameApiUrl.empty()) {
                        throw GraphQLError(
                            "an app-token roster names no gameApiUrl and LT_GAME_API_URL is not set; "
                            "the harness needs the app's datacenter origin to place clients.",
                            "", false);
                    }
                    signIns_.reused.fetch_add(1, std::memory_order_relaxed);
                    bootstrapGameClient(c);
                    assignServer(c);
                    out[static_cast<size_t>(off)] = std::move(c);
                    int doneNow = completed.fetch_add(1) + 1;
                    if (doneNow % 50 == 0 || doneNow == count) {
                        std::lock_guard<std::mutex> lock(logMutex);
                        std::printf("[provision] %d/%d clients ready (global [%d, %d))\n",
                                    doneNow, count, globalStart, globalStart + count);
                        std::fflush(stdout);
                    }
                    continue;
                }
                c.sessionToken = rosterSession(global, c.email);
                if (!c.sessionToken.empty()) {
                    signIns_.reused.fetch_add(1, std::memory_order_relaxed);
                } else {
                    c.sessionToken = signIn(mgmt, c.email);
                    // Which counter this lands in is the difference between a
                    // cost paid before the clock started and one inside the
                    // steady state.
                    if (runStarted_.load(std::memory_order_relaxed)) {
                        signIns_.mintedMidRun.fetch_add(1, std::memory_order_relaxed);
                    } else {
                        signIns_.mintedProvisioning.fetch_add(
                            1, std::memory_order_relaxed);
                    }
                }
                mintAppToken(mgmt, c);
                bootstrapGameClient(c);
                assignServer(c);
            } catch (const std::exception& e) {
                std::lock_guard<std::mutex> lock(logMutex);
                if (!failed.exchange(true)) firstError = e.what();
                return;
            }
            out[static_cast<size_t>(off)] = std::move(c);
            int done = completed.fetch_add(1) + 1;
            if (done % 50 == 0 || done == count) {
                std::lock_guard<std::mutex> lock(logMutex);
                std::printf("[provision] %d/%d clients ready (global [%d, %d))\n",
                            done, count, globalStart, globalStart + count);
                std::fflush(stdout);
            }
        }
    };

    int threadCount = std::min(config_.provisionConcurrency, count);
    std::vector<std::thread> threads;
    threads.reserve(static_cast<size_t>(threadCount));
    for (int t = 0; t < threadCount; ++t) threads.emplace_back(workerFn);
    for (auto& t : threads) t.join();

    if (stop.load()) {
        std::printf("[provision] aborted by signal\n");
        return {};
    }
    if (failed.load()) {
        std::fprintf(stderr, "[provision] FATAL: %s\n", firstError.c_str());
        return {};
    }
    return out;
}

} // namespace lt
