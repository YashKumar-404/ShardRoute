#pragma once

#include <arpa/inet.h>
#include <algorithm>
#include <array>
#include <atomic>
#include <charconv>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <mutex>
#include <string>
#include <string_view>
#include <unordered_map>
#include <vector>

namespace api {
using View = std::string_view;

struct Config {
    unsigned node = 0, nodes = 1, limit = 100, window_ms = 1000, max_keys = 65536;
    bool sliding = false;
    const char* bind_ip = "127.0.0.1";

    static Config environment() {
        auto read = [](const char* name, unsigned fallback, unsigned min, unsigned max) {
            const char* v = std::getenv(name);
            if (!v) return fallback;
            unsigned n = 0;
            const char* end = v + std::strlen(v);
            auto [p, ec] = std::from_chars(v, end, n);
            if (ec != std::errc{} || p != end || n < min || n > max) {
                std::fprintf(stderr, "%s must be in %u..%u\n", name, min, max);
                std::exit(2);
            }
            return n;
        };
        Config c;
        c.nodes = read("SR_NODES", 1, 1, 256);
        c.node = read("SR_NODE", 0, 0, c.nodes - 1);
        c.limit = read("SR_LIMIT", 100, 1, 10000);
        c.window_ms = read("SR_WINDOW_MS", 1000, 1, 86400000);
        c.max_keys = read("SR_MAX_KEYS", 65536, 1, 1000000);
        if (auto* ip = std::getenv("SR_BIND")) c.bind_ip = ip;
        if (auto* policy = std::getenv("SR_POLICY")) {
            c.sliding = View(policy) == "sliding";
            if (!c.sliding && View(policy) != "token") {
                std::fprintf(stderr, "SR_POLICY must be token or sliding\n");
                std::exit(2);
            }
        }
        if (c.sliding && uint64_t(c.limit) * c.max_keys > 16000000) {
            std::fprintf(stderr, "Sliding mode requires SR_LIMIT * SR_MAX_KEYS <= 16000000\n");
            std::exit(2);
        }
        return c;
    }
};

// Versioned SplitMix64 mapping. Hashes select partitions, never key equality.
inline uint64_t mix(uint64_t x) {
    x += 0x9e3779b97f4a7c15ULL;
    x = (x ^ (x >> 30)) * 0xbf58476d1ce4e5b9ULL;
    x = (x ^ (x >> 27)) * 0x94d049bb133111ebULL;
    return x ^ (x >> 31);
}
inline unsigned shard(uint64_t id) { return mix(id) & 255; }

struct Key {
    enum Kind { User, IPv4, IPv6 } kind = User;
    uint64_t hi = 0, lo = 0;
    bool operator==(const Key&) const = default;
    uint64_t hash() const {
        if (kind == User) return mix(lo);
        return mix(lo ^ mix(hi) ^ uint64_t(kind));
    }
};

inline bool user_id(View digits, uint64_t& id) {
    if (digits.empty() || (digits.size() > 1 && digits.front() == '0')) return false;
    auto [end, err] = std::from_chars(digits.data(), digits.data() + digits.size(), id);
    return err == std::errc{} && end == digits.data() + digits.size();
}

inline bool parse_key(View path, Key& key) {
    if (path.starts_with("user/")) return user_id(path.substr(5), key.lo);
    if (!path.starts_with("ip/")) return false;
    path.remove_prefix(3);
    if (path.empty() || path.size() >= INET6_ADDRSTRLEN) return false;
    char ip[INET6_ADDRSTRLEN]{};
    std::memcpy(ip, path.data(), path.size());
    in6_addr bytes{};
    if (inet_pton(AF_INET, ip, bytes.s6_addr + 12) == 1) {
        key.kind = Key::IPv4;
    } else if (inet_pton(AF_INET6, ip, &bytes) == 1) {
        key.kind = IN6_IS_ADDR_V4MAPPED(&bytes) ? Key::IPv4 : Key::IPv6;
    } else return false;
    for (int i = key.kind == Key::IPv4 ? 12 : 0; i < 16; ++i) {
        auto& word = i < 8 ? key.hi : key.lo;
        word = (word << 8) | bytes.s6_addr[i];
    }
    return true;
}

struct Decision {
    bool allowed;
    unsigned remaining;
    uint64_t reset_ms, retry_ms;
};

inline uint64_t now_us() {
    using namespace std::chrono;
    return duration_cast<microseconds>(steady_clock::now().time_since_epoch()).count();
}

struct Bucket {
    uint64_t last = 0, credit = 0;
    std::vector<uint64_t> events;
    unsigned first = 0, count = 0;

    // One token costs window_us units. Integer arithmetic preserves fractional
    // refill across denied requests. Cap elapsed time before multiplying.
    Decision take(const Config& cfg, uint64_t now, uint64_t window_us) {
        const auto elapsed = std::min(now - last, window_us);
        last = now;
        if (!cfg.sliding) {
            const uint64_t capacity = window_us * cfg.limit;
            credit = std::min(capacity, credit + elapsed * cfg.limit);
            const bool ok = credit >= window_us;
            if (ok) credit -= window_us;
            const auto units_ms = 1000ULL * cfg.limit;
            auto ms = [&](uint64_t units) { return (units + units_ms - 1) / units_ms; };
            return {ok, unsigned(credit / window_us), ms(capacity - credit),
                    ok ? 0 : ms(window_us - credit)};
        }
        // Exact rolling window (now - window, now]. Only accepted events count.
        if (elapsed == window_us) count = first = 0;
        while (count && now - events[first] >= window_us) {
            first = (first + 1) % cfg.limit;
            --count;
        }
        const bool ok = count < cfg.limit;
        if (ok) {
            events[(first + count) % cfg.limit] = now;
            ++count;
        }
        auto remaining_ms = [&](unsigned offset) {
            return (events[(first + offset) % cfg.limit] + window_us - now + 999) / 1000;
        };
        return {ok, cfg.limit - count, remaining_ms(count - 1), ok ? 0 : remaining_ms(0)};
    }
};

struct Hash {
    size_t operator()(const Key& key) const { return key.hash() >> 8; }
};

struct alignas(64) Partition {
    std::mutex lock;
    std::unordered_map<Key, Bucket, Hash> keys;
    uint64_t allowed = 0, denied = 0, full = 0, expired = 0;
};

class Limiter {
    std::array<Partition, 256> partitions;
    std::atomic<unsigned> active{0};

public:
    const Config cfg;
    const uint64_t window;
    explicit Limiter(Config config) : cfg(config), window(uint64_t(cfg.window_ms) * 1000) {}

    // The caller has checked ownership. Never evict a live quota to admit a new key.
    bool check(unsigned slot, const Key& key, Decision& decision) {
        auto& part = partitions[slot];
        std::lock_guard guard(part.lock);
        auto it = part.keys.find(key);
        if (it == part.keys.end()) {
            if (active.fetch_add(1, std::memory_order_relaxed) >= cfg.max_keys) {
                active.fetch_sub(1, std::memory_order_relaxed);
                ++part.full;
                return false;
            }
            auto& b = part.keys[key];
            b.credit = window * cfg.limit;
            if (cfg.sliding) b.events.resize(cfg.limit);
            decision = b.take(cfg, now_us(), window);
        } else {
            decision = it->second.take(cfg, now_us(), window);
        }
        ++(decision.allowed ? part.allowed : part.denied);
        return true;
    }

    // Exactly one worker sweeps per process. A full idle window always restores
    // an entire quota under either policy, making removal safe.
    void expire() {
        for (auto& part : partitions) {
            std::lock_guard guard(part.lock);
            const auto now = now_us();
            const auto n = std::erase_if(part.keys, [&](const auto& e) {
                return now - e.second.last >= window;
            });
            if (n) {
                part.expired += n;
                active.fetch_sub(n, std::memory_order_relaxed);
            }
        }
    }

    std::string stats() {
        uint64_t allowed = 0, denied = 0, full = 0, expired = 0, keys = 0;
        for (auto& part : partitions) {
            std::lock_guard guard(part.lock);
            allowed += part.allowed;
            denied += part.denied;
            full += part.full;
            expired += part.expired;
            keys += part.keys.size();
        }
        using std::to_string;
        return "{\"node\":" + to_string(cfg.node) + ",\"nodes\":" + to_string(cfg.nodes) +
            ",\"policy\":\"" + (cfg.sliding ? "sliding" : "token") +
            "\",\"limit\":" + to_string(cfg.limit) + ",\"window_ms\":" + to_string(cfg.window_ms) +
            ",\"keys\":" + to_string(keys) + ",\"max_keys\":" + to_string(cfg.max_keys) +
            ",\"allowed\":" + to_string(allowed) + ",\"denied\":" + to_string(denied) +
            ",\"full\":" + to_string(full) + ",\"expired\":" + to_string(expired) + "}";
    }
};
} // namespace api
