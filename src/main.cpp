#include "http.hpp"

#include <arpa/inet.h>
#include <netinet/tcp.h>
#include <sys/epoll.h>
#include <unistd.h>

#include <array>
#include <atomic>
#include <cerrno>
#include <chrono>
#include <csignal>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <thread>
#include <unordered_map>
#include <vector>

using Clock = std::chrono::steady_clock;
using namespace std::chrono_literals;
static_assert(std::atomic<bool>::is_always_lock_free);
static std::atomic<bool> stopping = false;
static void stop(int) { stopping = true; }

static int checked(int n, const char* op) {
    if (n < 0) {
        std::perror(op);
        std::exit(1);
    }
    return n;
}

static int listen_on(int port, const char* ip) {
    const int fd = checked(socket(AF_INET, SOCK_STREAM | SOCK_NONBLOCK | SOCK_CLOEXEC, 0), "socket");
    int yes = 1;
    checked(setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &yes, sizeof yes), "reuseaddr");
    sockaddr_in address{};
    address.sin_family = AF_INET;
    address.sin_port = htons(port);
    if (inet_pton(AF_INET, ip, &address.sin_addr) != 1) {
        std::fprintf(stderr, "SR_BIND must be an IPv4 address\n");
        std::exit(2);
    }
    checked(bind(fd, reinterpret_cast<sockaddr*>(&address), sizeof address), "bind");
    checked(listen(fd, 512), "listen");
    return fd;
}

struct Connection {
    std::array<char, 16384> input;
    size_t used = 0, sent = 0;
    std::string output;
    bool closing = false;
    Clock::time_point active = Clock::now();

    // Process all complete requests from one read, preserving an incomplete tail.
    // At most one read's worth of responses can wait for a slow consumer.
    bool read_batch(int fd, api::Limiter& limiter) {
        const auto n = recv(fd, input.data() + used, input.size() - used, 0);
        if (n <= 0) return n < 0 && (errno == EAGAIN || errno == EINTR);
        used += n;
        std::string_view pending(input.data(), used);
        while (!pending.empty()) {
            const auto pos = pending.find("\r\n\r\n");
            if (pos == pending.npos && pending.size() < api::max_header) break;
            if (pos == pending.npos || pos + 4 > api::max_header) {
                api::response(output, "431 Request Header Fields Too Large",
                              R"({"error":"header_too_large"})", true);
                closing = true;
                break;
            }
            closing = api::handle(pending.substr(0, pos + 4), output, limiter);
            if (closing) break;
            pending.remove_prefix(pos + 4);
        }
        if (!closing && pending.size() != used) {
            used = pending.size();
            if (used) std::memmove(input.data(), pending.data(), used);
        }
        return true;
    }

    bool flush(int fd) {
        while (sent < output.size()) {
            const ssize_t n = send(fd, output.data() + sent, output.size() - sent, MSG_NOSIGNAL);
            if (n < 0 && errno == EINTR) continue;
            if (n <= 0) return n < 0 && errno == EAGAIN;
            sent += n;
        }
        output.clear();
        sent = 0;
        return !closing;
    }
};

static bool watch(int poller, int fd, int op, uint32_t events) {
    epoll_event event{};
    event.events = events;
    event.data.fd = fd;
    return epoll_ctl(poller, op, fd, &event) == 0;
}

// Workers share a listener and the quota map. Each has its own epoll and connections.
static void serve(int listener, api::Limiter& limiter, bool sweep) {
    int poller = checked(epoll_create1(EPOLL_CLOEXEC), "epoll_create1");
    if (!watch(poller, listener, EPOLL_CTL_ADD, EPOLLIN)) checked(-1, "epoll_ctl");
    std::unordered_map<int, Connection> clients;
    epoll_event ready[128];
    auto next_sweep = Clock::now() + 1s;
    while (!stopping) {
        const int count = epoll_wait(poller, ready, 128, 200);
        if (count < 0 && errno == EINTR) continue;
        checked(count, "epoll_wait");
        auto now = Clock::now();
        for (int i = 0; i < count; ++i) {
            int fd = ready[i].data.fd;
            if (fd == listener) {
                for (int j = 0; j < 32; ++j) {
                    int client = accept4(fd, nullptr, nullptr, SOCK_NONBLOCK | SOCK_CLOEXEC);
                    if (client < 0) break;
                    int yes = 1;
                    if (clients.size() >= 512 ||
                        setsockopt(client, IPPROTO_TCP, TCP_NODELAY, &yes, sizeof yes) ||
                        !watch(poller, client, EPOLL_CTL_ADD, EPOLLIN)) {
                        close(client);
                        continue;
                    }
                    clients.try_emplace(client);
                }
                continue;
            }
            auto it = clients.find(fd);
            if (it == clients.end()) continue;
            auto& c = it->second;
            c.active = now;
            const bool writing = !c.output.empty();
            bool ok = !(ready[i].events & EPOLLERR);
            if (ok && !writing) ok = c.read_batch(fd, limiter);
            if (ok && !c.output.empty()) ok = c.flush(fd);
            // Stop reading until pending bytes have drained. Level triggering
            // handles any unread input when switching back to EPOLLIN.
            const bool blocked = !c.output.empty();
            if (ok && writing != blocked)
                ok = watch(poller, fd, EPOLL_CTL_MOD, blocked ? EPOLLOUT : EPOLLIN);
            if (!ok) {
                close(fd);
                clients.erase(it);
            }
        }
        if (now >= next_sweep) {
            for (auto it = clients.begin(); it != clients.end();) {
                if (now - it->second.active >= 30s) {
                    close(it->first);
                    it = clients.erase(it);
                } else ++it;
            }
            if (sweep) limiter.expire();
            next_sweep = now + 1s;
        }
    }
    for (const auto& entry : clients) close(entry.first);
    close(listener);
    close(poller);
}

static int parse(char* arg, int high) {
    int n;
    char* end = arg + std::strlen(arg);
    const auto [ptr, ec] = std::from_chars(arg, end, n);
    if (ec != std::errc{} || ptr != end || n < 1 || n > high) {
        std::fprintf(stderr, "Expected an integer in 1..%d\n", high);
        std::exit(2);
    }
    return n;
}

int main(int argc, char** argv) {
    if (argc > 3) {
        std::fprintf(stderr, "Usage: shardroute [port=8080] [workers=4]\n");
        return 2;
    }
    const int port = argc > 1 ? parse(argv[1], 65535) : 8080;
    const int workers = argc > 2 ? parse(argv[2], 32) : 4;
    std::signal(SIGTERM, stop);
    std::signal(SIGINT, stop);
    api::Limiter limiter(api::Config::environment());
    const auto& cfg = limiter.cfg;
    const int listener = listen_on(port, cfg.bind_ip);
    std::vector<std::thread> pool;
    for (int i = 0; i < workers; ++i)
        pool.emplace_back(serve, checked(dup(listener), "dup"), std::ref(limiter), i == 0);
    close(listener);
    std::fprintf(stderr, "ShardRoute http://%s:%d node %u/%u, %d workers, %s, %u per %u ms\n",
                 cfg.bind_ip, port, cfg.node, cfg.nodes, workers, cfg.sliding ? "sliding" : "token",
                 cfg.limit, cfg.window_ms);
    for (auto& thread : pool) thread.join();
}
