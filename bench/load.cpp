// Loopback-only HTTP/1.1 benchmark. Each connection waits for and checks
// every byte of its batch before sending the next one.
#include <arpa/inet.h>
#include <netinet/tcp.h>
#include <unistd.h>

#include <algorithm>
#include <barrier>
#include <cerrno>
#include <charconv>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string_view>
#include <map>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

using Clock = std::chrono::steady_clock;
using namespace std::chrono_literals;
using std::string;
using std::to_string;
using std::vector;

struct Batch { string request; vector<string> keys; };
struct Counts {
    uint64_t allowed = 0, denied = 0;
    uint64_t size() const { return allowed + denied; }
    void add(const Counts& c) { allowed += c.allowed; denied += c.denied; }
};
struct Stats {
    vector<uint64_t> us = vector<uint64_t>(100001);
    vector<uint64_t> bins;
    Counts timed, warmup;
    vector<uint64_t> permits;
    int64_t max_us = 0;
    Clock::time_point end;
};

static void require(bool condition, const char* reason) {
    if (!condition) {
        std::fprintf(stderr, "Benchmark failed: %s\n", reason);
        std::exit(1);
    }
}

// Generate real POSTs routed to each owner. One shared hot key per node
// receives 25% of attempts. The other 75% rotate through per-client IDs.
static unsigned owner(uint64_t id, unsigned nodes) {
    uint64_t z = id + 0x9e3779b97f4a7c15ULL;
    z = (z ^ (z >> 30)) * 0xbf58476d1ce4e5b9ULL;
    z = (z ^ (z >> 27)) * 0x94d049bb133111ebULL;
    return ((z ^ (z >> 31)) & 255) % nodes;
}

static vector<Batch> corpus(int depth, int port, unsigned node, unsigned nodes, int client) {
    vector<Batch> batches(4096 / depth);
    uint64_t id = 100000000 + uint64_t(client) * 10000000;
    uint64_t hot = 1;
    while (owner(hot, nodes) != node) ++hot;
    unsigned index = 0;
    for (auto& b : batches) {
        for (int i = 0; i < depth; ++i) {
            while (owner(id, nodes) != node) ++id;
            string key = "user/" + to_string((index++ % 4 == 0) ? hot : id++);
            b.keys.push_back(key);
            b.request += "POST /v1/limit/" + key + " HTTP/1.1\r\nHost: 127.0.0.1:" +
                         to_string(port) + "\r\nContent-Length: 0\r\n\r\n";
        }
    }
    return batches;
}

struct Reader {
    std::string_view data;
    void expect(std::string_view prefix) {
        require(data.starts_with(prefix), "unexpected response");
        data.remove_prefix(prefix.size());
    }
    unsigned integer() {
        unsigned n;
        auto [p, ec] = std::from_chars(data.data(), data.data() + data.size(), n);
        require(ec == std::errc{}, "invalid number");
        data.remove_prefix(p - data.data());
        return n;
    }
};

// The benchmark profile is 100 per 1000 ms. Check status, order, owner,
// framing and decision invariants even though remaining tokens vary with time.
static Counts verify(const Batch& b, unsigned node, std::string_view bytes) {
    Reader r{bytes};
    Counts result;
    for (const auto& key : b.keys) {
        bool ok = r.data.starts_with("HTTP/1.1 200 OK\r\n");
        r.expect(ok ? "HTTP/1.1 200 OK\r\n" : "HTTP/1.1 429 Too Many Requests\r\n");
        r.expect("Content-Type: application/json\r\nContent-Length: ");
        unsigned len = r.integer();
        r.expect("\r\nCache-Control: no-store\r\n");
        if (!ok) r.expect("Retry-After: 1\r\n");
        r.expect("\r\n");
        auto start = r.data.size();
        r.expect(ok ? "{\"allowed\":true," : "{\"allowed\":false,");
        r.expect("\"key\":\"");
        r.expect(key);
        r.expect("\",\"node\":");
        require(r.integer() == node, "wrong node");
        r.expect(",\"limit\":100,\"remaining\":");
        unsigned remaining = r.integer();
        r.expect(",\"reset_in_ms\":");
        unsigned reset = r.integer();
        r.expect(",\"retry_after_ms\":");
        unsigned retry = r.integer();
        r.expect("}");
        require(start - r.data.size() == len, "wrong Content-Length");
        require(remaining < 100 && reset && reset <= 1000 &&
                (ok ? retry == 0 : remaining == 0 && retry && retry <= reset), "invalid decision");
        ++(ok ? result.allowed : result.denied);
    }
    require(r.data.empty(), "trailing response bytes");
    return result;
}

static Counts transfer(int fd, const Batch& batch, unsigned node, vector<char>& buf) {
    size_t pos = 0;
    while (pos < batch.request.size()) {
        auto n = send(fd, batch.request.data() + pos, batch.request.size() - pos, MSG_NOSIGNAL);
        if (n < 0 && errno == EINTR) continue;
        require(n > 0, "send failed or timed out");
        pos += n;
    }
    pos = 0;
    size_t count = 0;
    // Each response body is one flat JSON object. The validated key alphabet
    // cannot contain braces. The full parser above still checks every boundary.
    while (count < batch.keys.size()) {
        auto n = recv(fd, buf.data() + pos, buf.size() - pos, 0);
        if (n < 0 && errno == EINTR) continue;
        require(n > 0, "response truncated or timed out");
        const char* p = buf.data() + pos;
        const char* end = p + n;
        while (auto* found = static_cast<const char*>(std::memchr(p, '}', end - p))) {
            ++count;
            p = found + 1;
        }
        pos += n;
    }
    return verify(batch, node, {buf.data(), pos});
}

static size_t percentile(const vector<uint64_t>& hist, uint64_t count, uint64_t pct) {
    uint64_t sum = 0;
    for (size_t i = 0; i < hist.size(); ++i) {
        sum += hist[i];
        if (sum * 100 >= count * pct) return i;
    }
    return hist.size() - 1;
}

// Each connection owns its histogram. Only merge when it crosses a one-second
// boundary. A stalled connection may have to publish several empty intervals.
struct Stream {
    struct Frame {
        vector<Counts> nodes;
        vector<uint64_t> hist = vector<uint64_t>(100001);
        int received = 0;
    };
    std::mutex mutex;
    std::map<int, Frame> frames;

    void finish(int second, size_t node, size_t nodes, int connections, int depth,
                Counts decisions, vector<uint64_t>& hist) {
        std::lock_guard guard(mutex);
        auto& f = frames[second];
        f.nodes.resize(nodes);
        f.nodes[node].add(decisions);
        for (size_t i = 0; i < hist.size(); ++i) f.hist[i] += hist[i];
        std::fill(hist.begin(), hist.end(), 0);
        if (++f.received < connections) return;
        Counts total;
        for (const auto& counts : f.nodes) total.add(counts);
        auto batches = total.size() / depth;
        std::printf("{\"second\":%d,\"rps\":%lu,\"allowed\":%lu,\"denied\":%lu,"
                    "\"batch_us\":{\"p50\":%zu,\"p95\":%zu,\"p99\":%zu},\"by_node\":[",
                    second + 1, total.size(), total.allowed, total.denied,
                    percentile(f.hist, batches, 50), percentile(f.hist, batches, 95),
                    percentile(f.hist, batches, 99));
        for (size_t i = 0; i < nodes; ++i) {
            auto c = f.nodes[i];
            std::printf("%s{\"node\":%zu,\"rps\":%lu,\"allowed\":%lu,\"denied\":%lu}",
                        i ? "," : "", i, c.size(), c.allowed, c.denied);
        }
        std::puts("]}");
        std::fflush(stdout);
        frames.erase(second);
    }
};

static int positive(const char* s, int max) {
    int v = 0;
    auto end = s + std::strlen(s);
    auto [p, ec] = std::from_chars(s, end, v);
    require(p == end && ec == std::errc{} && v > 0 && v <= max, "invalid argument");
    return v;
}

int main(int argc, char** argv) {
    const bool live = argc == 6 && std::string_view(argv[5]) == "--stream";
    require(argc == 5 || live, "usage: load PORT[,PORT...] SECONDS CONNECTIONS PIPELINE_DEPTH [--stream]");
    Stream stream;
    vector<int> ports;
    string list = argv[1];
    for (;;) {
        auto comma = list.find(',');
        ports.push_back(positive(list.substr(0, comma).c_str(), 65535));
        if (comma == string::npos) break;
        list.erase(0, comma + 1);
    }
    const int seconds = positive(argv[2], 300);
    const int connections = positive(argv[3], 128), depth = positive(argv[4], 512);
    require(ports.size() <= size_t(connections), "need a connection to every node");
    vector<Stats> stats(connections);
    Clock::time_point warm, start;
    std::barrier connected(connections, [&]() noexcept { warm = Clock::now(); });
    std::barrier warmed(connections, [&]() noexcept { start = Clock::now(); });
    auto client = [&](int index) {
        const unsigned node = index % ports.size();
        const int port = ports[node];
        const auto batches = corpus(depth, port, node, ports.size(), index);
        int fd = socket(AF_INET, SOCK_STREAM, 0);
        require(fd >= 0, "socket");
        int yes = 1;
        timeval timeout{5, 0};
        require(setsockopt(fd, IPPROTO_TCP, TCP_NODELAY, &yes, sizeof yes) == 0 &&
                setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof timeout) == 0 &&
                setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof timeout) == 0, "socket options");
        sockaddr_in address{};
        address.sin_family = AF_INET;
        address.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        address.sin_port = htons(port);
        require(connect(fd, reinterpret_cast<sockaddr*>(&address), sizeof address) == 0,
                "cannot connect on loopback");
        auto& s = stats[index];
        s.bins.resize(seconds);
        s.permits.resize(seconds);
        vector<char> buf(depth * 320);
        size_t next = index * batches.size() / connections;
        auto round_trip = [&]() {
            const Batch& batch = batches[next];
            auto decisions = transfer(fd, batch, node, buf);
            if (++next == batches.size()) next = 0;
            return decisions;
        };
        vector<uint64_t> interval(live ? s.us.size() : 0);
        Counts current;
        int cursor = 0;
        connected.arrive_and_wait();
        while (Clock::now() - warm < 2s) s.warmup.add(round_trip());
        warmed.arrive_and_wait();
        auto stop = start + std::chrono::seconds(seconds);
        s.end = Clock::now();
        while (s.end < stop) {
            const auto before = s.end;
            auto decisions = round_trip();
            s.end = Clock::now();
            auto us = std::chrono::duration_cast<std::chrono::microseconds>(s.end - before).count();
            const size_t bucket = std::min<size_t>(us, s.us.size() - 1);
            ++s.us[bucket];
            s.max_us = std::max<int64_t>(s.max_us, us);
            s.timed.add(decisions);
            const int second = std::min(seconds, int((s.end - start) / 1s));
            if (live) {
                while (cursor < second) {
                    stream.finish(cursor++, node, ports.size(), connections, depth, current, interval);
                    current = {};
                }
                if (second < seconds) {
                    ++interval[bucket];
                    current.add(decisions);
                }
            }
            if (second < seconds) {
                s.bins[second] += decisions.size();
                s.permits[second] += decisions.allowed;
            }
        }
        close(fd);
    };
    vector<std::thread> pool;
    for (int i = 0; i < connections; ++i) pool.emplace_back(client, i);
    for (auto& t : pool) t.join();

    Stats total;
    total.bins.resize(seconds);
    total.permits.resize(seconds);
    vector<Counts> all(ports.size()), timed(ports.size());
    for (int i = 0; i < connections; ++i) {
        auto& s = stats[i];
        auto node = i % ports.size();
        all[node].add(s.warmup);
        all[node].add(s.timed);
        timed[node].add(s.timed);
        total.end = std::max(total.end, s.end);
        total.timed.add(s.timed);
        for (int j = 0; j < seconds; ++j) total.permits[j] += s.permits[j];
        total.max_us = std::max(total.max_us, s.max_us);
        for (size_t i = 0; i < s.us.size(); ++i) total.us[i] += s.us[i];
        for (size_t i = 0; i < s.bins.size(); ++i) total.bins[i] += s.bins[i];
    }
    auto quantile = [&](uint64_t pct) {
        return percentile(total.us, total.timed.size() / depth, pct);
    };
    double elapsed = std::chrono::duration<double>(total.end - start).count();
    std::printf("{\"seconds\":%.6f,\"warmup_seconds\":2,\"connections\":%d,\"pipeline\":%d,"
                "\"allowed\":%lu,\"denied\":%lu,\"verified\":%lu,\"errors\":0,\"rps\":%.2f,"
                "\"batch_us\":{\"p50\":%zu,\"p95\":%zu,\"p99\":%zu,\"max\":%ld},"
                "\"per_second\":[", elapsed, connections, depth, total.timed.allowed,
                total.timed.denied, total.timed.size(),
                total.timed.size() / elapsed, quantile(50), quantile(95), quantile(99), total.max_us);
    for (int i = 0; i < seconds; ++i) std::printf("%s%lu", i ? "," : "", total.bins[i]);
    std::printf("],\"allowed_per_second\":[");
    for (int i = 0; i < seconds; ++i) std::printf("%s%lu", i ? "," : "", total.permits[i]);
    std::printf("],\"by_node\":[");
    for (size_t i = 0; i < ports.size(); ++i) {
        std::printf("%s{\"node\":%zu,\"allowed\":%lu,\"denied\":%lu,"
                    "\"including_warmup\":[%lu,%lu]}", i ? "," : "", i,
                    timed[i].allowed, timed[i].denied, all[i].allowed, all[i].denied);
    }
    std::puts("]}");
}
