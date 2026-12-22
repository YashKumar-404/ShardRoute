#pragma once
#include "limiter.hpp"

#include <algorithm>
#include <charconv>
#include <cstdint>
#include <string>
#include <string_view>

namespace api {
constexpr size_t max_header = 8192;

inline bool equals_ci(View value, View lower) {
    if (value.size() != lower.size()) return false;
    for (size_t i = 0; i < value.size(); ++i) {
        char c = value[i];
        if (c >= 'A' && c <= 'Z') c += 'a' - 'A';
        if (c != lower[i]) return false;
    }
    return true;
}

inline bool token(View s) {
    if (s.empty()) return false;
    for (char c : s) {
        if ((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
            (c >= '0' && c <= '9') || View("!#$%&'*+-.^_\x60|~").find(c) != View::npos)
            continue;
        return false;
    }
    return true;
}

inline View trim(View s) {
    while (!s.empty() && (s.front() == ' ' || s.front() == '\t')) s.remove_prefix(1);
    while (!s.empty() && (s.back() == ' ' || s.back() == '\t')) s.remove_suffix(1);
    return s;
}

inline void number(std::string& dst, size_t value) {
    char buf[24];
    auto end = std::to_chars(buf, buf + sizeof buf, value).ptr;
    dst.append(buf, end);
}

inline void response(std::string& out, View status, View body, bool close, bool head = false, bool limit = false, unsigned retry = 0) {
    out += "HTTP/1.1 ";
    out += status;
    out += "\r\nContent-Type: application/json\r\nContent-Length: ";
    number(out, body.size());
    if (limit) out += "\r\nCache-Control: no-store";
    if (retry) {
        out += "\r\nRetry-After: ";
        number(out, retry);
    }
    if (close) out += "\r\nConnection: close";
    if (status.starts_with("405")) out += limit ? "\r\nAllow: POST" : "\r\nAllow: GET, HEAD";
    out += "\r\n\r\n";
    if (!head) out += body;
}

inline void decide(View path, Limiter& limiter, std::string& out, bool close) {
    Key key;
    if (!parse_key(path, key)) {
        response(out, "400 Bad Request", R"({"error":"invalid_key"})", close, false, true);
        return;
    }
    unsigned slot = key.hash() & 255;
    unsigned owner = slot % limiter.cfg.nodes;
    if (owner != limiter.cfg.node) {
        response(out, "421 Misdirected Request",
                 "{\"error\":\"wrong_owner\",\"owner\":" + std::to_string(owner) + "}",
                 close, false, true);
        return;
    }
    Decision decision;
    if (!limiter.check(slot, key, decision)) {
        response(out, "503 Service Unavailable", R"({"error":"capacity"})", close, false, true);
        return;
    }
    // The key is a validated uint64 or an IP literal. Build the hot response
    // in a reusable buffer owned by this worker.
    thread_local std::string body;
    body = decision.allowed ? "{\"allowed\":true" : "{\"allowed\":false";
    body += ",\"key\":\"";
    body += path;
    body += "\",\"node\":";
    number(body, owner);
    body += ",\"limit\":";
    number(body, limiter.cfg.limit);
    body += ",\"remaining\":";
    number(body, decision.remaining);
    body += ",\"reset_in_ms\":";
    number(body, decision.reset_ms);
    body += ",\"retry_after_ms\":";
    number(body, decision.retry_ms);
    body += '}';
    response(out, decision.allowed ? "200 OK" : "429 Too Many Requests", body,
             close, false, true, (decision.retry_ms + 999) / 1000);
}

// Input contains the request line and fields, including the final empty line.
// Return true to close after flushing. Reject body framing we don't consume.
inline bool handle(View input, std::string& out, Limiter& limiter) {
    auto line = [&]() {
        const size_t end = input.find("\r\n");
        View field = input.substr(0, end);
        input.remove_prefix(end + 2);
        return field;
    };
    View request = line();
    const size_t space = request.find(' ');
    View method = request.substr(0, space);
    const bool head = method == "HEAD";
    auto bad = [&]() {
        response(out, "400 Bad Request", R"({"error":"bad_request"})", true, head);
        return true;
    };
    if (space == View::npos || !token(method)) return bad();
    request.remove_prefix(space + 1);
    if (!request.ends_with(" HTTP/1.1")) return bad();
    request.remove_suffix(9);
    if (!request.starts_with('/')) return bad();
    for (unsigned char c : request) if (c <= 32 || c >= 127) return bad();

    bool host = false, length = false, close = false;
    while (input.size() > 2) {
        View field = line();
        const size_t colon = field.find(':');
        View key = field.substr(0, colon);
        if (colon == View::npos || !token(key)) return bad();
        View value = trim(field.substr(colon + 1));
        for (unsigned char c : value) if ((c < 32 && c != '\t') || c == 127) return bad();
        if (equals_ci(key, "host")) {
            if (host || value.empty() || value.find_first_of(" \t,") != View::npos) return bad();
            host = true;
        } else if (equals_ci(key, "content-length")) {
            if (length || value != "0") return bad();
            length = true;
        } else if (equals_ci(key, "transfer-encoding") || equals_ci(key, "expect")) {
            return bad();
        } else if (equals_ci(key, "connection")) {
            while (!value.empty()) {
                const size_t comma = value.find(',');
                if (equals_ci(trim(value.substr(0, comma)), "close")) close = true;
                if (comma == View::npos) break;
                value.remove_prefix(comma + 1);
            }
        }
    }
    if (!host) return bad();
    constexpr View endpoint = "/v1/limit/";
    if (request.starts_with(endpoint)) {
        if (method != "POST") {
            response(out, "405 Method Not Allowed", R"({"error":"method_not_allowed"})",
                     true, head, true);
            return true;
        }
        decide(request.substr(endpoint.size()), limiter, out, close);
        return close;
    }
    if (method != "GET" && !head) {
        response(out, "405 Method Not Allowed", R"({"error":"method_not_allowed"})", true);
        return true;
    }
    if (request == "/healthz") {
        response(out, "200 OK", R"({"ok":true})", close, head);
        return close;
    }
    if (request == "/v1/stats") {
        response(out, "200 OK", limiter.stats(), close, head, true);
        return close;
    }
    constexpr View prefix = "/v1/shard/";
    if (!request.starts_with(prefix)) {
        response(out, "404 Not Found", R"({"error":"not_found"})", close, head);
        return close;
    }
    View digits = request.substr(prefix.size());
    uint64_t id;
    if (!user_id(digits, id)) {
        response(out, "400 Bad Request", R"({"error":"invalid_id"})", close, head);
        return close;
    }

    // IDs stay strings in JSON so JavaScript consumers retain all 64 bits.
    char body[64] = "{\"id\":\"";
    char* p = std::copy(digits.begin(), digits.end(), body + 7);
    constexpr View middle = "\",\"shard\":";
    p = std::copy(middle.begin(), middle.end(), p);
    p = std::to_chars(p, body + sizeof body - 1, shard(id)).ptr;
    *p++ = '}';
    response(out, "200 OK", View(body, p - body), close, head);
    return close;
}
} // namespace api
