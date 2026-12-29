// MSVC regression tests for cpp/include/adlivelink/client.hpp
// Build from a temporary directory with:
//   cl /nologo /std:c++20 /EHsc /O2 /W4 /utf-8 test_client.cpp /Fe:test_client.exe /link ws2_32.lib

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>

// Pre-include standard headers before exposing Client's private test surface.
#include <algorithm>
#include <array>
#include <atomic>
#include <chrono>
#include <cmath>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <functional>
#include <future>
#include <iomanip>
#include <iostream>
#include <iterator>
#include <limits>
#include <list>
#include <locale>
#include <mutex>
#include <optional>
#include <sstream>
#include <stdexcept>
#include <string>
#include <string_view>
#include <thread>
#include <unordered_map>
#include <utility>
#include <vector>

#define private public
#include "adlivelink/client.hpp"
#undef private

namespace {

int g_checks = 0;
int g_failures = 0;

#define CHECK(cond)                                                                                       \
    do {                                                                                                  \
        ++g_checks;                                                                                       \
        if (!(cond)) {                                                                                    \
            ++g_failures;                                                                                 \
            std::cerr << "  CHECK FAILED at line " << __LINE__ << ": " #cond << std::endl;                \
        }                                                                                                 \
    } while (0)

#define REQUIRE(cond)                                                                                     \
    do {                                                                                                  \
        ++g_checks;                                                                                       \
        if (!(cond)) {                                                                                    \
            ++g_failures;                                                                                 \
            throw std::runtime_error(std::string("REQUIRE failed at line ") + std::to_string(__LINE__) +  \
                                     ": " #cond);                                                         \
        }                                                                                                 \
    } while (0)

using adlivelink::Client;
using adlivelink::Mat4;
using adlivelink::MeshData;
using adlivelink::SceneState;
using adlivelink::SessionInfo;
namespace detail = adlivelink::detail;

bool wait_until(const std::function<bool()>& pred, int timeout_ms) {
    const auto deadline = std::chrono::steady_clock::now() + std::chrono::milliseconds(timeout_ms);
    while (std::chrono::steady_clock::now() < deadline) {
        if (pred()) return true;
        std::this_thread::sleep_for(std::chrono::milliseconds(5));
    }
    return pred();
}

bool send_all(SOCKET s, const std::string& text) {
    const char* p = text.data();
    size_t left = text.size();
    while (left > 0) {
        const int n = ::send(s, p, static_cast<int>(left), 0);
        if (n <= 0) return false;
        p += n;
        left -= static_cast<size_t>(n);
    }
    return true;
}

bool recv_line(SOCKET s, std::string& line) {
    line.clear();
    char ch = 0;
    while (line.size() < (1u << 20)) {
        const int n = ::recv(s, &ch, 1, 0);
        if (n <= 0) return false;
        if (ch == '\n') return true;
        line.push_back(ch);
    }
    return false;
}

struct TcpPair {
    SOCKET client = INVALID_SOCKET;
    SOCKET peer = INVALID_SOCKET;

    TcpPair() {
        SOCKET listener = ::socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
        REQUIRE(listener != INVALID_SOCKET);
        sockaddr_in addr{};
        addr.sin_family = AF_INET;
        addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        addr.sin_port = 0;
        REQUIRE(::bind(listener, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) == 0);
        REQUIRE(::listen(listener, 4) == 0);
        int len = sizeof(addr);
        REQUIRE(::getsockname(listener, reinterpret_cast<sockaddr*>(&addr), &len) == 0);

        client = ::socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
        REQUIRE(client != INVALID_SOCKET);
        REQUIRE(::connect(client, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) == 0);
        peer = ::accept(listener, nullptr, nullptr);
        REQUIRE(peer != INVALID_SOCKET);
        closesocket(listener);

        DWORD timeout_ms = 2000;
        setsockopt(client, SOL_SOCKET, SO_RCVTIMEO, reinterpret_cast<const char*>(&timeout_ms), sizeof(timeout_ms));
        setsockopt(peer, SOL_SOCKET, SO_RCVTIMEO, reinterpret_cast<const char*>(&timeout_ms), sizeof(timeout_ms));
        BOOL nodelay = TRUE;
        setsockopt(client, IPPROTO_TCP, TCP_NODELAY, reinterpret_cast<const char*>(&nodelay), sizeof(nodelay));
        setsockopt(peer, IPPROTO_TCP, TCP_NODELAY, reinterpret_cast<const char*>(&nodelay), sizeof(nodelay));
    }

    ~TcpPair() {
        if (client != INVALID_SOCKET) closesocket(client);
        if (peer != INVALID_SOCKET) closesocket(peer);
    }

    TcpPair(const TcpPair&) = delete;
    TcpPair& operator=(const TcpPair&) = delete;
};

// Minimal loopback server supporting sequential or concurrent connections.
class FakeServer {
public:
    using Handler = std::function<void(SOCKET, int, std::atomic<bool>&)>;

    explicit FakeServer(Handler handler) : handler_(std::move(handler)) {
        listen_sock_ = ::socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
        REQUIRE(listen_sock_ != INVALID_SOCKET);
        sockaddr_in addr{};
        addr.sin_family = AF_INET;
        addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
        addr.sin_port = 0;
        REQUIRE(::bind(listen_sock_, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) == 0);
        REQUIRE(::listen(listen_sock_, 16) == 0);
        int len = sizeof(addr);
        REQUIRE(::getsockname(listen_sock_, reinterpret_cast<sockaddr*>(&addr), &len) == 0);
        port_ = ntohs(addr.sin_port);

        accept_thread_ = std::thread([this]() {
            while (!stopping_.load(std::memory_order_acquire)) {
                SOCKET c = ::accept(listen_sock_, nullptr, nullptr);
                if (c == INVALID_SOCKET) break;
                DWORD rcv_ms = 5000;
                DWORD snd_ms = 1000;
                setsockopt(c, SOL_SOCKET, SO_RCVTIMEO, reinterpret_cast<const char*>(&rcv_ms), sizeof(rcv_ms));
                setsockopt(c, SOL_SOCKET, SO_SNDTIMEO, reinterpret_cast<const char*>(&snd_ms), sizeof(snd_ms));
                BOOL nodelay = TRUE;
                setsockopt(c, IPPROTO_TCP, TCP_NODELAY, reinterpret_cast<const char*>(&nodelay), sizeof(nodelay));
                const int id = accept_count_.fetch_add(1, std::memory_order_acq_rel) + 1;
                {
                    std::lock_guard lock(mutex_);
                    clients_.push_back(c);
                }
                workers_.emplace_back([this, c, id]() {
                    try {
                        handler_(c, id, stopping_);
                    } catch (...) {
                    }
                    {
                        std::lock_guard lock(mutex_);
                        clients_.erase(std::remove(clients_.begin(), clients_.end(), c), clients_.end());
                    }
                    closesocket(c);
                });
            }
        });
    }

    ~FakeServer() {
        stopping_.store(true, std::memory_order_release);
        if (listen_sock_ != INVALID_SOCKET) {
            closesocket(listen_sock_);
            listen_sock_ = INVALID_SOCKET;
        }
        {
            std::lock_guard lock(mutex_);
            for (SOCKET s : clients_) shutdown(s, SD_BOTH);
        }
        if (accept_thread_.joinable()) accept_thread_.join();
        for (auto& w : workers_) {
            if (w.joinable()) w.join();
        }
    }

    uint16_t port() const noexcept { return port_; }
    int accept_count() const noexcept { return accept_count_.load(std::memory_order_acquire); }

private:
    Handler handler_;
    SOCKET listen_sock_ = INVALID_SOCKET;
    uint16_t port_ = 0;
    std::atomic<bool> stopping_{false};
    std::atomic<int> accept_count_{0};
    std::mutex mutex_;
    std::vector<SOCKET> clients_;
    std::thread accept_thread_;
    std::vector<std::thread> workers_;
};

struct TempMapping {
    std::string name;
    HANDLE handle = nullptr;
    void* address = nullptr;
    size_t size = 0;

    TempMapping(size_t bytes, const std::string& tag) : size(bytes) {
        name = "adll-cpp-test-" + std::to_string(GetCurrentProcessId()) + "-" + tag + "-" +
               std::to_string(GetTickCount64()) + "-" + std::to_string(++seq);
        const DWORD hi = static_cast<DWORD>((static_cast<uint64_t>(bytes) >> 32) & 0xFFFFFFFFULL);
        const DWORD lo = static_cast<DWORD>(bytes & 0xFFFFFFFFULL);
        handle = CreateFileMappingA(INVALID_HANDLE_VALUE, nullptr, PAGE_READWRITE, hi, lo, name.c_str());
        REQUIRE(handle != nullptr);
        address = MapViewOfFile(handle, FILE_MAP_ALL_ACCESS, 0, 0, bytes);
        REQUIRE(address != nullptr);
        std::memset(address, 0, bytes);
    }

    ~TempMapping() {
        if (address) UnmapViewOfFile(address);
        if (handle) CloseHandle(handle);
    }

    static inline int seq = 0;
};

struct SessionFile {
    std::string parent;
    std::string dir;
    std::string path;
    bool created_parent = false;
    bool created_dir = false;

    SessionFile(uint16_t port, double started_at) {
        char tmp[MAX_PATH]{};
        GetTempPathA(MAX_PATH, tmp);
        parent = std::string(tmp) + "adev-live-link";
        dir = parent + "\\sessions";
        if (GetFileAttributesA(parent.c_str()) == INVALID_FILE_ATTRIBUTES) {
            REQUIRE(CreateDirectoryA(parent.c_str(), nullptr) != 0);
            created_parent = true;
        }
        if (GetFileAttributesA(dir.c_str()) == INVALID_FILE_ATTRIBUTES) {
            REQUIRE(CreateDirectoryA(dir.c_str(), nullptr) != 0);
            created_dir = true;
        }
        path = dir + "\\adll-cpp-test-" + std::to_string(GetCurrentProcessId()) + "-" +
               std::to_string(GetTickCount64()) + ".json";
        std::ostringstream json;
        json << "{\"pid\":" << GetCurrentProcessId() << ",\"host\":\"127.0.0.1\",\"port\":" << port
             << ",\"shared_memory\":\"\",\"blend_file\":\"\",\"blend_name\":\"\",\"scene_name\":\"\","
             << "\"started_at\":" << std::fixed << std::setprecision(3) << started_at << "}";
        std::ofstream f(path, std::ios::binary | std::ios::trunc);
        f << json.str();
        f.close();
        REQUIRE(GetFileAttributesA(path.c_str()) != INVALID_FILE_ATTRIBUTES);
    }

    ~SessionFile() {
        DeleteFileA(path.c_str());
        if (created_dir) RemoveDirectoryA(dir.c_str());
        if (created_parent) RemoveDirectoryA(parent.c_str());
    }
};

bool parse_object_str_impl(std::string_view sv, detail::ParsedMessage& msg) {
    const char* p = sv.data();
    const char* end = sv.data() + sv.size();
    const bool ok = detail::parse_json_object(p, end, msg);
    detail::skip_ws(p, end);
    return ok && p == end;
}

// Literal overload keeps string_view backing storage in static storage duration.
bool parse_object_str(const char* s, detail::ParsedMessage& msg) {
    return parse_object_str_impl(std::string_view(s), msg);
}

bool parse_object_str(const std::string& s, detail::ParsedMessage& msg) {
    return parse_object_str_impl(std::string_view(s), msg);
}

void test_json_parser_strictness_and_isolation() {
    {
        detail::ParsedMessage msg{};
        REQUIRE(parse_object_str("{\"event\":\"WORLD_UPDATE\",\"strength\":0.3,"
                                 "\"extra\":{\"event\":\"MESH_DELETE\",\"strength\":9.0,"
                                 "\"mesh_uuid\":\"evil\",\"vertex_count\":999},"
                                 "\"more\":[{\"size\":123,\"event\":\"LIGHT_DELETE\"}]}", msg));
        CHECK(msg.event == "WORLD_UPDATE");
        CHECK(std::abs(msg.strength - 0.3) < 1e-12);
        CHECK(msg.mesh_uuid.empty());
        CHECK(msg.vertex_count == 0);
    }

    // Whitelisted protocol nested objects (mesh, camera, dof) still populate their fields,
    // while unknown sub-objects inside them do not pollute sibling fields.
    {
        detail::ParsedMessage msg{};
        REQUIRE(parse_object_str("{\"event\":\"MESH_UPDATE\",\"mesh_uuid\":\"m1\","
                                 "\"mesh\":{\"vertex_count\":4,\"index_count\":6,\"coordinates_bytes\":48,"
                                 "\"unknown_inner\":{\"vertex_count\":999}},"
                                 "\"camera\":{\"camera_type\":\"ORTHO\",\"lens_mm\":35.5,"
                                 "\"dof\":{\"use_dof\":true,\"focus_distance\":7.25,\"aperture_fstop\":4.0}},"
                                 "\"shared_memory\":{\"name\":\"ring-name\",\"offset\":64,\"size\":512,"
                                 "\"total_size\":65536,\"mailbox\":false,\"generation\":3},"
                                 "\"size\":2.5}", msg));
        CHECK(msg.event == "MESH_UPDATE");
        CHECK(msg.vertex_count == 4);
        CHECK(msg.index_count == 6);
        CHECK(msg.coordinates_bytes == 48);
        CHECK(msg.has_camera_obj);
        CHECK(msg.camera_type == "ORTHO");
        CHECK(std::abs(msg.lens_mm - 35.5) < 1e-12);
        CHECK(msg.use_dof);
        CHECK(std::abs(msg.focus_distance - 7.25) < 1e-12);
        CHECK(msg.has_shm_region);
        CHECK(msg.shm_offset == 64);
        CHECK(msg.shm_size == 512);
        CHECK(msg.shm_total_size == 65536);
        CHECK(msg.shm_generation == 3 && msg.has_shm_generation);
        // Top-level business "size" (e.g. LIGHT_UPDATE size) stays separate from shm_size.
        CHECK(msg.size == 2 && msg.has_size_float && std::abs(msg.size_float - 2.5) < 1e-12);
        CHECK(msg.shm_name == "ring-name");
    }

    // Top-level "size" in LIGHT_UPDATE must not clobber shared_memory.size and vice versa.
    {
        detail::ParsedMessage msg{};
        REQUIRE(parse_object_str("{\"event\":\"LIGHT_UPDATE\",\"object_uuid\":\"l1\",\"size\":3.5,"
                                 "\"shared_memory\":{\"name\":\"b\",\"offset\":16,\"size\":128}}", msg));
        CHECK(std::abs(msg.size_float - 3.5) < 1e-12);
        CHECK(msg.shm_size == 128 && msg.shm_offset == 16);
    }

    // Realistic complex JSON produced by json.dumps (escapes, surrogate pair, arrays, result, custom props).
    {
        const std::string json =
            "{\"event\":\"VIEW_UPDATE\",\"source\":\"viewport\",\"projection\":\"PERSP\","
            "\"name\":\"esc \\\"quoted\\\" \\\\ slash \\u4F60\\uD83D\\uDE00\","
            "\"matrix_world\":[1,0,0,0,0,1,0,0,0,0,1,0,0,0,0,1],"
            "\"projection_matrix\":[1,0,0,0,0,1,0,0,0,0,1,0,0,0,0,1],"
            "\"dof\":{\"use_dof\":false,\"focus_distance\":12.5,\"aperture_blades\":6},"
            "\"custom_properties\":{\"adev\":{\"k\":[1,2,{\"z\":null}]},\"s\":\"a,b:c\"},"
            "\"capabilities\":[\"subscriptions\",\"camera_dof\"],\"data_uuid\":null,"
            "\"result\":{\"shared_memory\":{\"offset\":64,\"size\":16},\"ok\":true}}";
        detail::ParsedMessage msg{};
        REQUIRE(parse_object_str(json, msg));
        CHECK(msg.event == "VIEW_UPDATE");
        CHECK(msg.has_matrix && msg.matrix_world[0] == 1.0f);
        CHECK(msg.has_projection_matrix);
        CHECK(!msg.use_dof && std::abs(msg.focus_distance - 12.5) < 1e-12);
        CHECK(msg.aperture_blades == 6);
        CHECK(msg.custom_properties_json.find("\"adev\"") != std::string_view::npos);
        CHECK(msg.has_capabilities && msg.capabilities.size() == 2);
        CHECK(msg.result_json.find("shared_memory") != std::string_view::npos);
        CHECK(detail::json_unescape(std::string_view("esc \\\"quoted\\\" \\\\ slash \\u4F60\\uD83D\\uDE00")) ==
              std::string("esc \"quoted\" \\ slash ") + "\xE4\xBD\xA0\xF0\x9F\x98\x80");
    }

    // Pointer stops right after matching closing brace.
    {
        const std::string s = "{\"event\":\"WORLD_UPDATE\"}  ";
        const char* p = s.data();
        const char* end = p + s.size();
        detail::ParsedMessage msg{};
        CHECK(detail::parse_json_object(p, end, msg));
        CHECK(std::string_view(p, static_cast<size_t>(end - p)) == "  ");
    }

    // Truncated / malformed documents must return false and leave p well-defined.
    const std::vector<std::string> bad = {
        "",
        "{",
        "{\"event\":\"WORLD_UPDATE\"",
        "{\"event\":\"WORLD_UPDATE\",}",
        "{\"event\" \"WORLD_UPDATE\"}",
        "{\"event\":\"WORLD_UPDATE\" \"strength\":0.2}",
        "{\"event\":\"WORLD_UPDATE\",\"strength\":",
        "{\"event\":\"WORLD_UPDATE\",\"strength\":}",
        "{\"name\":\"abc",
        "{\"name\":\"abc\\\"}",
        "{\"name\":\"\\q\"}",
        "{\"name\":\"\\u12\"}",
        "{\"name\":\"\\uZZZZ\"}",
        "{\"name\":\"line\nbreak\"}",
        "{\"strength\":1e}",
        "{\"strength\":01}",
        "{\"strength\":-}",
        "{\"strength\":nan}",
        "{\"use_dof\":tru}",
        "{\"use_dof\":falsehood}",
        "{\"extra\":[1,2}",
        "{\"extra\":[1,]}",
        "{\"shared_memory\":{\"name\":\"x\",\"offset\":-1,\"size\":12}}",
        "{\"shared_memory\":{\"name\":\"x\",\"offset\":0,\"size\":-4}}",
        "{\"shared_memory\":{\"name\":\"x\",\"offset\":-0.5,\"size\":4}}",
        "{\"offset\":-8}",
        "{\"size\":-1}",
        "{\"event\":\"WORLD_UPDATE\"} garbage",
    };
    for (const auto& s : bad) {
        detail::ParsedMessage msg{};
        const char* p = s.data();
        const char* end = s.data() + s.size();
        if (s == "{\"event\":\"WORLD_UPDATE\"} garbage") {
            // parse_json_object stops after '}' by contract; process_message_batch enforces full line.
            CHECK(detail::parse_json_object(p, end, msg));
            continue;
        }
        const bool ok = detail::parse_json_object(p, end, msg);
        CHECK(!ok);
        CHECK(p >= s.data() && p <= end);
    }

    // Deep nesting: no stack overflow, clean false return, both arrays and objects.
    {
        const std::string deep_arr(10000, '[');
        const std::string deep_obj = [&]() {
            std::string s = "{\"event\":\"WORLD_UPDATE\",\"extra\":";
            for (int i = 0; i < 10000; ++i) s += "{\"a\":";
            s += "1";
            for (int i = 0; i < 10000; ++i) s += "}";
            s += "}";
            return s;
        }();
        std::string combined = deep_arr + "1" + std::string(10000, ']');
        const char* p1 = combined.data();
        const char* e1 = p1 + combined.size();
        CHECK(!detail::skip_json_value(p1, e1));

        const char* p2 = deep_obj.data();
        const char* e2 = p2 + deep_obj.size();
        detail::ParsedMessage msg{};
        CHECK(!detail::parse_json_object(p2, e2, msg));

        // Within the limit still works.
        std::string ok_arr(20, '[');
        ok_arr += "42";
        ok_arr += std::string(20, ']');
        const char* po = ok_arr.data();
        CHECK(detail::skip_json_value(po, po + ok_arr.size()));
        CHECK(po == ok_arr.data() + ok_arr.size());
    }
}

void test_mat4_unescape_and_float_formatting() {
    {
        Mat4 m{};
        std::ostringstream s;
        for (int i = 0; i < 16; ++i) {
            if (i) s << ",";
            s << (i * 0.25);
        }
        const std::string text = "[" + s.str() + "]";
        const char* p = text.data();
        CHECK(detail::read_json_mat4(p, text.data() + text.size(), m));
        CHECK(p == text.data() + text.size());
        CHECK(m[3] == 0.75f && m[15] == 3.75f);
    }
    {
        const std::string bad16 = "[1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,null]";
        Mat4 m{};
        const char* p = bad16.data();
        CHECK(!detail::read_json_mat4(p, p + bad16.size(), m));
        const std::string badEarly = "[\"x\",2,3,4,5,6,7,8,9,10,11,12,13,14,15,16]";
        p = badEarly.data();
        CHECK(!detail::read_json_mat4(p, p + badEarly.size(), m));
        const std::string missingEnd = "[1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16";
        p = missingEnd.data();
        CHECK(!detail::read_json_mat4(p, p + missingEnd.size(), m));
        const std::string trailingComma = "[1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,]";
        p = trailingComma.data();
        CHECK(!detail::read_json_mat4(p, p + trailingComma.size(), m));
    }

    CHECK(detail::json_unescape(R"(\uD83D\uDE00)") == "\xF0\x9F\x98\x80");
    CHECK(detail::json_unescape(R"(\uD83D)") == "\xEF\xBF\xBD");
    CHECK(detail::json_unescape(R"(\uDC00)") == "\xEF\xBF\xBD");
    CHECK(detail::json_unescape(R"(\uD83D\u0041)") == std::string("\xEF\xBF\xBD") + "A");
    const std::string invalid_hex = detail::json_unescape(R"(\uZZZZ)");
    CHECK(invalid_hex.find('\0') == std::string::npos);

    const float f1 = 0.123456789f;
    const float f2 = -987.654321f;
    Mat4 mat = adlivelink::identity_mat4();
    mat[0] = f1;
    mat[5] = f2;
    mat[12] = 1.23456789f;

    std::ostringstream plain;
    detail::write_json_mat4(plain, mat);
    Mat4 roundtrip{};
    const std::string plain_str = plain.str();
    const char* p = plain_str.data();
    REQUIRE(detail::read_json_mat4(p, p + plain_str.size(), roundtrip));
    for (size_t i = 0; i < 16; ++i) CHECK(roundtrip[i] == mat[i]);

    // Global C++ locale with comma decimal point must not leak into JSON output.
    struct CommaPunct : std::numpunct<char> {
        char do_decimal_point() const override { return ','; }
    };
    const std::locale previous_locale;
    std::locale::global(std::locale(std::locale::classic(), new CommaPunct));
    struct LocaleGuard {
        std::locale saved;
        ~LocaleGuard() { std::locale::global(saved); }
    } guard{previous_locale};

    {
        std::ostringstream external_plain;
        detail::write_json_mat4(external_plain, mat);
        const std::string txt = external_plain.str();
        const char* tp = txt.data();
        Mat4 parsed{};
        REQUIRE(detail::read_json_mat4(tp, tp + txt.size(), parsed));
        for (size_t i = 0; i < 16; ++i) CHECK(parsed[i] == mat[i]);
    }

    // Also verify public write_material / write_light / write_world / write_camera float output.
    TcpPair pair;
    Client client;
    client.active_sock_ = pair.client;

    adlivelink::MaterialWrite mw;
    mw.material_uuid = "mat-1";
    mw.base_color = adlivelink::Vec4{f1, f2, 0.25f, 1.0f};
    mw.metallic = f1;
    mw.roughness = f2;
    REQUIRE(client.write_material(mw));
    std::string line;
    REQUIRE(recv_line(pair.peer, line));
    {
        detail::ParsedMessage m{};
        REQUIRE(parse_object_str(line, m));
        CHECK(m.has_color && m.color[0] == f1 && m.color[1] == f2);
        CHECK(static_cast<float>(m.metallic) == f1);
        CHECK(static_cast<float>(m.roughness) == f2);
    }

    adlivelink::LightWrite lw;
    lw.object_uuid = "light-1";
    lw.energy = f2;
    lw.size = f1;
    lw.color = adlivelink::Vec3{f1, f2, 0.5f};
    REQUIRE(client.write_light(lw));
    REQUIRE(recv_line(pair.peer, line));
    {
        detail::ParsedMessage m{};
        REQUIRE(parse_object_str(line, m));
        CHECK(static_cast<float>(m.energy) == f2);
        CHECK(std::abs(m.size_float - static_cast<double>(f1)) < 1e-7);
        CHECK(static_cast<float>(m.size_float) == f1);
    }

    adlivelink::WorldWrite ww;
    ww.strength = f1;
    REQUIRE(client.write_world(ww));
    REQUIRE(recv_line(pair.peer, line));
    {
        detail::ParsedMessage m{};
        REQUIRE(parse_object_str(line, m));
        CHECK(static_cast<float>(m.strength) == f1);
    }

    adlivelink::CameraWrite cw;
    cw.object_uuid = "cam-1";
    cw.lens_mm = f1;
    cw.matrix_world = mat;
    REQUIRE(client.write_camera(cw));
    REQUIRE(recv_line(pair.peer, line));
    {
        detail::ParsedMessage m{};
        REQUIRE(parse_object_str(line, m));
        CHECK(static_cast<float>(m.lens_mm) == f1);
        CHECK(m.has_matrix && m.matrix_world[0] == f1 && m.matrix_world[5] == f2);
    }

    client.active_sock_ = INVALID_SOCKET;
}

void test_mailbox_and_shm_bounds() {
    // Public read_shared_memory_mailbox: seqlock + revision policy + overflow-safe bounds.
    TempMapping mb(4096, "pubmb");
    auto* bytes = static_cast<std::byte*>(mb.address);
    uint64_t seq = 12;
    uint64_t payload_size = 64;
    std::memcpy(bytes, &seq, sizeof(seq));
    std::memcpy(bytes + 8, &payload_size, sizeof(payload_size));
    for (size_t i = 0; i < 64; ++i) bytes[64 + i] = static_cast<std::byte>(i);

    std::vector<std::byte> out;
    CHECK(Client::read_shared_memory_mailbox(mb.name, 64, 32, 12, out));
    CHECK(out.size() == 32 && out[31] == static_cast<std::byte>(31));
    CHECK(!Client::read_shared_memory_mailbox(mb.name, 64, 32, 13, out)); // stale
    CHECK(!Client::read_shared_memory_mailbox(mb.name, 64, 32, 10, out)); // newer rejected by default
    CHECK(Client::read_shared_memory_mailbox(mb.name, 64, 32, 10, out, true)); // allow_newer=true

    payload_size = 100000; // header claims huge payload; mapped view size must still bound reads
    std::memcpy(bytes + 8, &payload_size, sizeof(payload_size));
    CHECK(!Client::read_shared_memory_mailbox(mb.name, 4000, 200, 12, out));
    CHECK(!Client::read_shared_memory_mailbox(mb.name, (std::numeric_limits<size_t>::max)() - 8, 32, 12, out));

    payload_size = 16; // smaller than requested slice
    std::memcpy(bytes + 8, &payload_size, sizeof(payload_size));
    CHECK(!Client::read_shared_memory_mailbox(mb.name, 64, 32, 12, out));
    payload_size = 64;
    std::memcpy(bytes + 8, &payload_size, sizeof(payload_size));

    detail::SharedMemoryView view;
    REQUIRE(view.open(mb.name));
    CHECK(view.size_bytes() >= 4096);
    std::array<std::byte, 512> ring_dst{};
    CHECK(!view.read_ring_slice(4000, 200, false, 0, ring_dst.data()));
    CHECK(!view.read_ring_slice((std::numeric_limits<size_t>::max)() - 4, 16, false, 0, ring_dst.data()));
    CHECK(view.read_ring_slice(64, 16, false, 0, ring_dst.data()));

    Client client;
    client.set_auto_request_snapshot(false); // isolate snapshot_requested_ assertions below
    // Set auto_request_snapshot back false; torn recovery requests snapshot via snapshot_requested_.
    client.snapshot_requested_.store(false);
    client.last_torn_recovery_ = std::chrono::steady_clock::now() - std::chrono::seconds(10);

    detail::ParsedMessage good{};
    const std::string good_json =
        "{\"event\":\"MESH_VERTICES_UPDATE\",\"mesh_uuid\":\"m\","
        "\"shared_memory\":{\"name\":\"" + mb.name + "\",\"offset\":64,\"size\":32}}";
    REQUIRE(parse_object_str(good_json, good));
    std::vector<std::byte> payload;
    CHECK(client.read_shm_payload(good, 32, payload));
    CHECK(payload.size() == 32 && payload[0] == std::byte{0});

    // Independent block slice exceeding mapped region fails AND triggers torn recovery.
    detail::ParsedMessage oob{};
    const std::string oob_json =
        "{\"event\":\"MESH_VERTICES_UPDATE\",\"mesh_uuid\":\"m\","
        "\"shared_memory\":{\"name\":\"" + mb.name + "\",\"offset\":4088,\"size\":32}}";
    REQUIRE(parse_object_str(oob_json, oob));
    client.snapshot_requested_.store(false);
    client.last_torn_recovery_ = std::chrono::steady_clock::now() - std::chrono::seconds(10);
    CHECK(!client.read_shm_payload(oob, 16, payload));
    CHECK(client.snapshot_requested_.load());

    // Mailbox descriptor out-of-range offset also triggers recovery.
    seq = 2;
    payload_size = 64;
    std::memcpy(bytes, &seq, sizeof(seq));
    std::memcpy(bytes + 8, &payload_size, sizeof(payload_size));
    detail::ParsedMessage mb_oob{};
    const std::string mb_oob_json =
        "{\"event\":\"MESH_VERTICES_UPDATE\",\"mesh_uuid\":\"m\","
        "\"shared_memory\":{\"name\":\"" + mb.name + "\",\"offset\":4088,\"size\":32,"
        "\"mailbox\":true,\"total_size\":4096,\"revision\":2}}";
    REQUIRE(parse_object_str(mb_oob_json, mb_oob));
    client.snapshot_requested_.store(false);
    client.last_torn_recovery_ = std::chrono::steady_clock::now() - std::chrono::seconds(10);
    CHECK(!client.read_shm_payload(mb_oob, 32, payload));
    CHECK(client.snapshot_requested_.load());
}

void test_scene_state_revisions_and_topics() {
    Client client;
    client.running_.store(true); // allow internal receive-path locks for direct batch invocation

    // clear_scene() (scene reload path) resets scene fields but preserves connection-level info.
    client.scene_.view.source = "camera";
    client.scene_.view.fov_degrees = 99.0f;
    client.scene_.frame = 55;
    client.scene_.protocol_version = 2;
    client.scene_.capabilities = {"subscriptions"};
    client.scene_.meshes["old"] = MeshData{};
    client.scene_.clear_scene();
    CHECK(client.scene_.view.source.empty());
    CHECK(client.scene_.view.fov_degrees == 45.0f);
    CHECK(client.scene_.frame == 0);
    CHECK(client.scene_.protocol_version == 2);
    CHECK(client.scene_.capabilities.size() == 1);
    CHECK(client.scene_.meshes.empty());

    // Disconnect path resets connection-level capabilities as well.
    client.scene_.clear_scene(true);
    CHECK(client.scene_.protocol_version == 0);
    CHECK(client.scene_.capabilities.empty());

    // READY restores capabilities and records shared_memory_size.
    const std::string ready = "{\"event\":\"READY\",\"protocol_version\":2,"
                              "\"shared_memory_size\":8388608,\"capabilities\":[\"subscriptions\",\"native_shader_trees\"]}";
    client.process_message_batch({ready}, INVALID_SOCKET);
    CHECK(client.scene_.protocol_version == 2);
    CHECK(client.scene_.capabilities.size() == 2);
    CHECK(client.scene_.has_capability("native_shader_trees"));
    CHECK(client.ready_shm_size_ == 8388608ULL);

    // SCENE_LOADED on the same TCP connection must clear scene state but keep capabilities
    // and protocol_version because the server does not re-send READY on file load.
    client.scene_.meshes["before_load"] = MeshData{};
    client.scene_.frame = 42;
    client.process_message_batch({"{\"event\":\"SCENE_LOADED\"}"}, INVALID_SOCKET);
    CHECK(client.scene_.meshes.empty());
    CHECK(client.scene_.frame == 0);
    CHECK(client.scene_.protocol_version == 2);
    CHECK(client.scene_.has_capability("subscriptions"));
    CHECK(client.scene_.has_capability("native_shader_trees"));

    // Truncated WORLD_UPDATE lines do not alter scene or fire update callbacks.
    client.scene_.world.strength = 0.77f;
    const uint64_t rev_before_bad = client.scene_.revision;
    const uint64_t world_rev_before = client.scene_.world_revision;
    std::atomic<int> updates{0};
    client.set_on_update([&](uint64_t) { updates.fetch_add(1); });
    const std::string cut1 = "{\"event\":\"WORLD_UPDATE\",\"strength\":";
    const std::string cut2 = "{\"event\":\"WORLD_UPDATE\",\"strength\":0.2";
    client.process_message_batch({cut1, cut2, "{\"event\":\"WORLD_UPDATE\"} trailing"}, INVALID_SOCKET);
    CHECK(client.scene_.world.strength == 0.77f);
    CHECK(client.scene_.revision == rev_before_bad);
    CHECK(client.scene_.world_revision == world_rev_before);
    CHECK(updates.load() == 0);

    // Unknown SCENE_SNAPSHOT_COMPLETE is ignored without bumping scene revision or notifying.
    const std::string snap_done = "{\"event\":\"SCENE_SNAPSHOT_COMPLETE\",\"count\":3}";
    client.process_message_batch({snap_done}, INVALID_SOCKET);
    CHECK(client.scene_.revision == rev_before_bad);
    CHECK(updates.load() == 0);

    // Fine-grained revisions for OBJECT_DELETE and FRAME_CHANGE.
    client.scene_.modifiers["obj-1"].push_back(adlivelink::ModifierData{});
    const uint64_t mod_rev = client.scene_.modifier_revision;
    const uint64_t info_rev = client.scene_.scene_info_revision;
    const std::string del = "{\"event\":\"OBJECT_DELETE\",\"object_uuid\":\"obj-1\"}";
    const std::string frame = "{\"event\":\"FRAME_CHANGE\",\"frame\":42}";
    client.process_message_batch({del, frame}, INVALID_SOCKET);
    CHECK(client.scene_.modifiers.find("obj-1") == client.scene_.modifiers.end());
    CHECK(client.scene_.modifier_revision == mod_rev + 1);
    CHECK(client.scene_.scene_info.frame_current == 42);
    CHECK(client.scene_.frame == 42);
    CHECK(client.scene_.scene_info_revision == info_rev + 1);

    // Only native_shader_trees subscribed: SCENE_LOADED must clear the scene.
    client.scene_.meshes["keep"] = MeshData{};
    client.set_subscriptions({"native_shader_trees"});
    CHECK(client.is_event_subscribed("SCENE_LOADED"));
    CHECK(!client.is_event_subscribed("VIEW_UPDATE"));
    const std::string loaded = "{\"event\":\"SCENE_LOADED\"}";
    client.process_message_batch({loaded}, INVALID_SOCKET);
    CHECK(client.scene_.meshes.empty());

    client.set_on_update({});
    client.running_.store(false);
}

void test_mesh_vertices_clears_normals() {
    TempMapping positions(4096, "verts");
    const float coords[9] = {10.0f, 11.0f, 12.0f, 20.0f, 21.0f, 22.0f, 30.0f, 31.0f, 32.0f};
    std::memcpy(positions.address, coords, sizeof(coords));

    Client client;
    client.running_.store(true);
    auto& mesh = client.scene_.meshes["mesh-a"];
    mesh.mesh_uuid = "mesh-a";
    mesh.positions.assign(9, -1.0f);
    mesh.normals.assign(9, 1.0f);
    mesh.per_corner_normals = true;
    mesh.vertex_revision = 5;
    const uint64_t mesh_rev_before = client.scene_.mesh_revision;

    const std::string json =
        "{\"event\":\"MESH_VERTICES_UPDATE\",\"mesh_uuid\":\"mesh-a\","
        "\"vertex_count\":3,\"coordinates_bytes\":36,"
        "\"size\":3.25,"
        "\"shared_memory\":{\"name\":\"" + positions.name + "\",\"offset\":0,\"size\":36,\"total_size\":4096}}";
    client.process_message_batch({json}, INVALID_SOCKET);

    const auto it = client.scene_.meshes.find("mesh-a");
    REQUIRE(it != client.scene_.meshes.end());
    CHECK(it->second.positions.size() == 9);
    for (int i = 0; i < 9; ++i) CHECK(it->second.positions[static_cast<size_t>(i)] == coords[i]);
    CHECK(it->second.normals.empty());
    CHECK(!it->second.per_corner_normals);
    CHECK(it->second.vertex_revision == 6);
    CHECK(client.scene_.mesh_revision == mesh_rev_before + 1);

    client.running_.store(false);
}

void test_image_pixels_request_id_and_switch_helper() {
    TcpPair pair;
    Client client;
    client.active_sock_ = pair.client;
    REQUIRE(client.read_image_pixels("img-uuid"));
    std::string line;
    REQUIRE(recv_line(pair.peer, line));
    detail::ParsedMessage msg{};
    REQUIRE(parse_object_str(line, msg));
    CHECK(msg.event == "READ_IMAGE_PIXELS");
    CHECK(!msg.request_id.empty());
    CHECK(detail::json_unescape(msg.request_id).size() >= 8);

    const std::string custom = "explicit-req-7";
    REQUIRE(client.read_image_pixels("img-uuid", "rgba8", false, custom));
    REQUIRE(recv_line(pair.peer, line));
    detail::ParsedMessage msg2{};
    REQUIRE(parse_object_str(line, msg2));
    CHECK(msg2.request_id == custom);
    client.active_sock_ = INVALID_SOCKET;

    // Switch target resolution helper: single-session delta wraps to itself, invalid index -> nullopt.
    std::vector<SessionInfo> one(1);
    one[0].pid = 1001;
    one[0].port = 21001;
    CHECK(detail::resolve_switch_target_index(one, 1001, 1, -1).value() == 0);
    CHECK(detail::resolve_switch_target_index(one, 1001, 0, 0).value() == 0);
    CHECK(!detail::resolve_switch_target_index(one, 1001, 0, 999).has_value());
    CHECK(!detail::resolve_switch_target_index({}, 1001, 1, -1).has_value());

    std::vector<SessionInfo> two = one;
    SessionInfo second = one[0];
    second.pid = 1002;
    second.port = 21002;
    two.push_back(second);
    CHECK(detail::resolve_switch_target_index(two, 1001, 1, -1).value() == 1);
    CHECK(detail::resolve_switch_target_index(two, 1001, 0, 99).value_or(999) == 999);
}

void test_external_read_scene_stop_no_deadlock() {
    FakeServer server([](SOCKET s, int, std::atomic<bool>& stopping) {
        if (!send_all(s, "{\"event\":\"READY\",\"protocol_version\":2,\"capabilities\":[]}\n")) return;
        // Keep sending world updates to contend on mutex_ while T1 holds it and calls stop().
        for (int i = 0; i < 20000 && !stopping.load(std::memory_order_acquire); ++i) {
            std::string line = "{\"event\":\"WORLD_UPDATE\",\"strength\":0.25}\n";
            if (!send_all(s, line)) break;
            std::this_thread::sleep_for(std::chrono::milliseconds(1));
        }
        std::string scratch;
        char buf[256];
        while (!stopping.load(std::memory_order_acquire)) {
            const int n = ::recv(s, buf, sizeof(buf), 0);
            if (n <= 0) break;
        }
        (void)scratch;
    });

    Client client;
    client.start(server.port());
    REQUIRE(wait_until([&]() { return client.connected(); }, 3000));
    REQUIRE(wait_until([&]() {
        return client.read_scene([](const SceneState& s) { return s.world.strength == 0.25f; });
    }, 3000));

    auto fut = std::async(std::launch::async, [&client]() {
        return client.read_scene([&client](const SceneState&) -> int {
            client.stop();
            return 7;
        });
    });
    if (fut.wait_for(std::chrono::seconds(3)) != std::future_status::ready) {
        CHECK(false && "read_scene + stop() deadlocked across threads");
        std::_Exit(2); // do not hang the whole test process on deadlock regression failure
    }
    CHECK(fut.get() == 7);
    client.stop(); // external join/cleanup path
    CHECK(!client.thread_.joinable());
}

void test_self_thread_stop_then_start_and_external_restart() {
    FakeServer server([](SOCKET s, int, std::atomic<bool>& stopping) {
        if (!send_all(s, "{\"event\":\"READY\",\"protocol_version\":2,\"capabilities\":[]}\n")) return;
        for (int i = 0; i < 5 && !stopping.load(std::memory_order_acquire); ++i) {
            const std::string line = "{\"event\":\"WORLD_UPDATE\",\"strength\":0.6}\n";
            if (!send_all(s, line)) return;
            std::this_thread::sleep_for(std::chrono::milliseconds(20));
        }
        char buf[256];
        while (!stopping.load(std::memory_order_acquire)) {
            const int n = ::recv(s, buf, sizeof(buf), 0);
            if (n <= 0) break;
        }
    });

    Client client;
    std::atomic<int> update_count{0};
    std::atomic<bool> did_self_stop_start{false};
    client.set_on_update([&](uint64_t) {
        const int prev = update_count.fetch_add(1);
        if (prev == 0) {
            client.stop(); // called on receive thread itself
            CHECK(!client.connected());
            client.start(server.port()); // must be a no-op refusal, never terminate()
            did_self_stop_start.store(true, std::memory_order_release);
        }
    });

    client.start(server.port());
    REQUIRE(wait_until([&]() { return did_self_stop_start.load(std::memory_order_acquire); }, 3000));
    // External stop joins the old receive thread cleanly after callback returns.
    client.stop();
    CHECK(!client.thread_.joinable());
    CHECK(!client.connected());

    // A subsequent external start() starts a fresh receive thread and receives data again.
    client.start(server.port());
    REQUIRE(wait_until([&]() { return client.connected() && server.accept_count() >= 2; }, 3000));
    const int updates_before = update_count.load();
    REQUIRE(wait_until([&]() { return update_count.load() > updates_before || client.scene_.revision > 0; }, 3000));
    client.stop();
}

void test_callback_exceptions_do_not_terminate() {
    FakeServer server([](SOCKET s, int, std::atomic<bool>& stopping) {
        (void)stopping;
        std::string payload = "{\"event\":\"READY\",\"protocol_version\":2,\"capabilities\":[]}\n";
        payload += "{\"event\":\"WRITE_ACK\",\"request_id\":\"r1\",\"ok\":true}\n";
        payload += "{\"event\":\"WORLD_UPDATE\",\"strength\":0.33}\n";
        payload += "{\"event\":\"WORLD_UPDATE\",\"strength\":0.88}\n";
        send_all(s, payload);
        char buf[256];
        while (true) {
            const int n = ::recv(s, buf, sizeof(buf), 0);
            if (n <= 0) break;
        }
    });

    Client client;
    client.set_on_update([](uint64_t) { throw std::runtime_error("test update throw"); });
    client.set_on_write_ack([](const adlivelink::WriteAck&) { throw std::runtime_error("test ack throw"); });
    client.start(server.port());
    REQUIRE(wait_until([&]() {
        return client.read_scene([](const SceneState& s) { return std::abs(s.world.strength - 0.88f) < 1e-6f; });
    }, 3000));
    CHECK(client.connected());
    client.stop();
}

void test_live_switch_noop_keeps_connection_and_scene() {
    FakeServer server([](SOCKET s, int, std::atomic<bool>& stopping) {
        std::string payload = "{\"event\":\"READY\",\"protocol_version\":2,\"capabilities\":[\"subscriptions\"]}\n";
        payload += "{\"event\":\"WORLD_UPDATE\",\"world_uuid\":\"w1\",\"strength\":0.42}\n";
        if (!send_all(s, payload)) return;
        char buf[512];
        while (!stopping.load(std::memory_order_acquire)) {
            const int n = ::recv(s, buf, sizeof(buf), 0);
            if (n == SOCKET_ERROR && WSAGetLastError() == WSAETIMEDOUT) continue;
            if (n <= 0) break;
        }
    });

    SessionFile session_file(server.port(), 9999999999.0);
    REQUIRE(wait_until([&]() {
        const auto s = adlivelink::discover_sessions();
        return std::any_of(s.begin(), s.end(), [&](const SessionInfo& info) { return info.port == server.port(); });
    }, 3000));

    const auto initial_sessions = adlivelink::discover_sessions();
    size_t our_index = 0;
    for (size_t i = 0; i < initial_sessions.size(); ++i) {
        if (initial_sessions[i].port == server.port()) our_index = i;
    }

    Client client;
    client.switch_to(our_index); // select our loopback session on initial target resolution
    client.start(0); // unpinned session-based selection
    REQUIRE(wait_until([&]() {
        return client.connected() && client.active_session().port == server.port() &&
               client.read_scene([](const SceneState& st) { return std::abs(st.world.strength - 0.42f) < 1e-6f; });
    }, 4000));

    const int accepts_initial = server.accept_count();
    const auto sessions_now = adlivelink::discover_sessions();
    size_t cur_index = our_index;
    for (size_t i = 0; i < sessions_now.size(); ++i) {
        if (sessions_now[i].port == server.port()) cur_index = i;
    }
    const uint64_t scene_rev = client.read_scene([](const SceneState& st) { return st.revision; });

    // switch_to(current index) is a no-op.
    client.switch_to(cur_index);
    std::this_thread::sleep_for(std::chrono::milliseconds(550));
    CHECK(client.connected());
    CHECK(server.accept_count() == accepts_initial);
    CHECK(client.read_scene([](const SceneState& st) { return std::abs(st.world.strength - 0.42f) < 1e-6f; }));
    CHECK(client.read_scene([](const SceneState& st) { return st.revision; }) == scene_rev);

    // switch_to(999) out of range is a no-op.
    client.switch_to(999);
    std::this_thread::sleep_for(std::chrono::milliseconds(550));
    CHECK(client.connected());
    CHECK(server.accept_count() == accepts_initial);
    CHECK(client.read_scene([](const SceneState& st) { return st.revision; }) == scene_rev);

    // Single-session switch_next / switch_prev wrap onto the same session -> no reconnect/clear.
    if (sessions_now.size() == 1) {
        client.switch_next();
        std::this_thread::sleep_for(std::chrono::milliseconds(550));
        CHECK(client.connected());
        CHECK(server.accept_count() == accepts_initial);
        CHECK(client.read_scene([](const SceneState& st) { return st.revision; }) == scene_rev);

        client.switch_prev();
        std::this_thread::sleep_for(std::chrono::milliseconds(550));
        CHECK(client.connected());
        CHECK(server.accept_count() == accepts_initial);
        CHECK(client.read_scene([](const SceneState& st) { return st.revision; }) == scene_rev);
    } else {
        std::cout << "  (info) multiple discovered sessions present; single-session switch_next covered by helper unit test" << std::endl;
    }

    client.stop();
}

} // namespace

int main() {
    WSADATA wsa{};
    if (WSAStartup(MAKEWORD(2, 2), &wsa) != 0) {
        std::cerr << "WSAStartup failed" << std::endl;
        return 2;
    }

    struct Case { const char* name; void (*fn)(); };
    const Case cases[] = {
        {"json parser strictness, skip isolation and depth limit", test_json_parser_strictness_and_isolation},
        {"mat4, surrogate unescape and locale-independent float roundtrip", test_mat4_unescape_and_float_formatting},
        {"mailbox/ring/shared-memory revision and mapped bounds", test_mailbox_and_shm_bounds},
        {"scene clear, revisions, truncated drop, topics and snapshot marker", test_scene_state_revisions_and_topics},
        {"MESH_VERTICES_UPDATE clears stale normals", test_mesh_vertices_clears_normals},
        {"read_image_pixels default request_id and switch target helper", test_image_pixels_request_id_and_switch_helper},
        {"external read_scene callback stop() has no cross-thread deadlock", test_external_read_scene_stop_no_deadlock},
        {"receive callback stop()+start() safe and later external restart works", test_self_thread_stop_then_start_and_external_restart},
        {"throwing callbacks never escape thread", test_callback_exceptions_do_not_terminate},
        {"live switch_next/switch_to no-op keeps connection and scene", test_live_switch_noop_keeps_connection_and_scene},
    };

    for (const auto& c : cases) {
        std::cout << "[RUN] " << c.name << std::endl;
        try {
            c.fn();
        } catch (const std::exception& e) {
            ++g_failures;
            std::cerr << "  EXCEPTION in test: " << e.what() << std::endl;
        } catch (...) {
            ++g_failures;
            std::cerr << "  UNKNOWN EXCEPTION in test" << std::endl;
        }
    }

    WSACleanup();
    std::cout << "SUMMARY: checks=" << g_checks << " failures=" << g_failures << std::endl;
    return g_failures == 0 ? 0 : 1;
}
