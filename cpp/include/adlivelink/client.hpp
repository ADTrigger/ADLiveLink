#pragma once

#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif

#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>

#include <algorithm>
#include <array>
#include <atomic>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <functional>
#include <mutex>
#include <optional>
#include <sstream>
#include <string>
#include <string_view>
#include <thread>
#include <unordered_map>
#include <utility>
#include <vector>

namespace adlivelink {

using Mat4 = std::array<float, 16>; // Row-major 4x4 matrix matching Blender matrix_world
using Vec3 = std::array<float, 3>;
using Vec4 = std::array<float, 4>;

inline constexpr Mat4 identity_mat4() noexcept {
    return {1.0f, 0.0f, 0.0f, 0.0f,
            0.0f, 1.0f, 0.0f, 0.0f,
            0.0f, 0.0f, 1.0f, 0.0f,
            0.0f, 0.0f, 0.0f, 1.0f};
}

struct SessionInfo {
    uint32_t pid = 0;
    std::string host = "127.0.0.1";
    uint16_t port = 8765;
    std::string shared_memory;
    std::string blend_file;
    std::string blend_name;
    std::string scene_name;
    double started_at = 0.0;
};

struct MeshData {
    std::string mesh_uuid;
    std::vector<float> positions;        // V * 3 (x, y, z)
    std::vector<float> normals;          // V * 3 (vertex) or I * 3 (per_corner_normals)
    bool per_corner_normals = false;
    std::vector<uint32_t> indices;       // T * 3 (pre-triangulated vertex indices)
    std::vector<int32_t> material_indices; // T (per-triangle material slot index)
    std::vector<float> uvs;              // L * 2 (u, v) when has_uv == true
    std::vector<uint32_t> triangle_loops; // T * 3 (loop index per triangle corner) when has_uv == true
    bool has_uv = false;
    uint64_t vertex_revision = 0;
    uint64_t topology_revision = 0;
};

struct InstanceData {
    std::string object_uuid;
    std::string source_uuid;
    std::string mesh_uuid;
    std::string object_type;
    std::string name;
    bool is_instance = false;
    std::vector<std::string> material_uuids; // Empty string represents an unassigned slot
    Mat4 matrix_world = identity_mat4();
};

struct MaterialData {
    std::string material_uuid;
    std::string name;
    Vec4 base_color{0.8f, 0.8f, 0.8f, 1.0f};
    float metallic = 0.0f;
    float roughness = 0.5f;
    bool use_nodes = false;
    std::string custom_properties_json; // Raw JSON object string (e.g. "{}" or "{\"adev_mat\":...}")
};

struct MaterialWrite {
    std::string material_uuid;
    std::optional<std::string> name;
    std::optional<Vec4> base_color;
    std::optional<float> metallic;
    std::optional<float> roughness;
    std::optional<bool> use_nodes;
    std::string custom_properties_json; // Optional raw JSON object string, e.g. "{\"key\":\"val\"}"
    bool create_if_missing = false;
    bool echo = false;
    std::string request_id;
};

struct WriteAck {
    std::string request_id;
    std::string command;
    std::string uuid;
    std::string error;
    std::string result_json;  // Raw JSON of the ack "result" field (empty if absent)
    std::string stdout_text;  // Captured stdout from EXEC_PYTHON
    bool ok = false;
};

struct MeshDataWrite {
    std::string mesh_uuid;
    std::optional<std::string> name;
    const float* positions_xyz = nullptr; // V * 3
    size_t vertex_count = 0;
    const uint32_t* indices = nullptr;    // T * 3
    size_t index_count = 0;
    const int32_t* material_indices = nullptr; // Optional T
    const float* uvs = nullptr;                // Optional (T * 3) * 2
    std::string custom_properties_json;
    bool create_if_missing = false;
    bool create_object = false;
    std::string object_uuid;
    std::string object_name;
    std::optional<Mat4> matrix_world;
    bool echo = false;
    std::string request_id;
};

struct ObjectTransformWrite {
    std::string object_uuid;
    std::optional<std::string> name;
    std::optional<Mat4> matrix_world;
    std::optional<std::vector<std::string>> material_uuids;
    std::string custom_properties_json;
    bool echo = false;
    std::string request_id;
};

struct LightWrite {
    std::string object_uuid;
    std::optional<std::string> data_uuid;
    std::optional<std::string> name;
    std::optional<std::string> light_type; // POINT / SUN / SPOT / AREA
    std::optional<Vec3> color;
    std::optional<float> energy;
    std::optional<Mat4> matrix_world;
    std::optional<float> shadow_soft_size;
    std::optional<float> angle;
    std::optional<float> spot_size;
    std::optional<float> spot_blend;
    std::optional<std::string> shape; // SQUARE / RECTANGLE / DISK / ELLIPSE
    std::optional<float> size;
    std::optional<float> size_y;
    std::string custom_properties_json;
    bool create_if_missing = false;
    bool echo = false;
    std::string request_id;
};

struct WorldWrite {
    std::string world_uuid; // Empty targets active scene world
    std::optional<std::string> name;
    std::optional<Vec3> color;
    std::optional<float> strength;
    std::optional<std::string> environment_texture; // Empty string unlinks environment texture
    std::string custom_properties_json;
    bool echo = false;
    std::string request_id;
};

struct CameraWrite {
    std::string object_uuid;
    std::optional<std::string> data_uuid;
    std::optional<std::string> name;
    std::optional<Mat4> matrix_world;
    std::optional<std::string> camera_type; // PERSP / ORTHO / PANO
    std::optional<float> lens_mm;
    std::optional<float> sensor_width_mm;
    std::optional<float> ortho_scale;
    std::optional<float> clip_start;
    std::optional<float> clip_end;
    bool set_active = false;
    std::string custom_properties_json;
    bool create_if_missing = false;
    bool echo = false;
    std::string request_id;
};

struct LightData {
    std::string object_uuid;
    std::string data_uuid;
    std::string name;
    std::string light_type;
    Vec3 color{1.0f, 1.0f, 1.0f};
    float energy = 0.0f;
    Mat4 matrix_world = identity_mat4();
};

struct WorldData {
    std::string world_uuid;
    std::string name;
    Vec3 color{0.05f, 0.05f, 0.05f};
    float strength = 1.0f;
    std::string environment_texture;
};

struct SceneObjectData {
    std::string object_uuid;
    std::string object_type;
    std::string name;
    std::string data_uuid;
    Mat4 matrix_world = identity_mat4();
};

struct ViewState {
    std::string source;
    bool orthographic = false;
    Mat4 matrix_world = identity_mat4();
    float fov_degrees = 45.0f;
    float lens_mm = 50.0f;
    float sensor_width_mm = 36.0f;
    float ortho_scale = 10.0f;
    float clip_start = 0.01f;
    float clip_end = 1000.0f;
};

struct SceneState {
    std::unordered_map<std::string, MeshData> meshes;
    std::unordered_map<std::string, InstanceData> instances;
    std::unordered_map<std::string, MaterialData> materials;
    std::unordered_map<std::string, LightData> lights;
    std::unordered_map<std::string, SceneObjectData> scene_objects;
    WorldData world;
    ViewState view;
    int frame = 0;
    int protocol_version = 0;
    uint64_t revision = 0;
    uint64_t view_revision = 0;
    uint64_t transform_revision = 0;
    uint64_t mesh_revision = 0;
    uint64_t material_revision = 0;
    uint64_t light_revision = 0;
    uint64_t world_revision = 0;
    uint64_t structure_revision = 0;

    void clear_scene() {
        meshes.clear();
        instances.clear();
        materials.clear();
        lights.clear();
        scene_objects.clear();
        world = WorldData{};
        ++revision;
        ++view_revision;
        ++transform_revision;
        ++mesh_revision;
        ++material_revision;
        ++light_revision;
        ++world_revision;
        ++structure_revision;
    }
};

namespace detail {

inline void skip_ws(const char*& p, const char* end) {
    while (p < end && (*p == ' ' || *p == '\t' || *p == '\r' || *p == '\n')) ++p;
}

inline bool read_json_string(const char*& p, const char* end, std::string_view& out) {
    if (p >= end || *p != '"') return false;
    ++p;
    const char* start = p;
    while (p < end) {
        if (*p == '\\' && p + 1 < end) {
            p += 2;
            continue;
        }
        if (*p == '"') {
            out = std::string_view(start, static_cast<size_t>(p - start));
            ++p;
            return true;
        }
        ++p;
    }
    return false;
}

inline void skip_json_value(const char*& p, const char* end) {
    skip_ws(p, end);
    if (p >= end) return;
    if (*p == '"') {
        std::string_view dummy;
        read_json_string(p, end, dummy);
    } else if (*p == '[' || *p == '{') {
        const char open = *p++;
        const char close = (open == '[') ? ']' : '}';
        int depth = 1;
        while (p < end && depth > 0) {
            if (*p == '"') {
                std::string_view dummy;
                read_json_string(p, end, dummy);
                continue;
            }
            if (*p == open) ++depth;
            else if (*p == close) --depth;
            ++p;
        }
    } else {
        while (p < end && *p != ',' && *p != '}' && *p != ']' && *p != ' ' && *p != '\t' && *p != '\r' && *p != '\n') ++p;
    }
}

inline bool read_json_mat4(const char*& p, const char* end, Mat4& out) {
    if (p >= end || *p != '[') return false;
    ++p;
    int idx = 0;
    while (p < end && idx < 16) {
        skip_ws(p, end);
        char* next = nullptr;
        out[static_cast<size_t>(idx++)] = static_cast<float>(std::strtod(p, &next));
        if (next == p) break;
        p = next;
        skip_ws(p, end);
        if (p < end && *p == ',') ++p;
    }
    while (p < end && *p != ']') ++p;
    if (p < end && *p == ']') ++p;
    return idx == 16;
}

inline bool read_json_vec4(const char*& p, const char* end, Vec4& out) {
    if (p >= end || *p != '[') return false;
    ++p;
    out = {0.0f, 0.0f, 0.0f, 1.0f};
    int idx = 0;
    while (p < end && idx < 4) {
        skip_ws(p, end);
        if (p < end && *p == ']') break;
        char* next = nullptr;
        out[static_cast<size_t>(idx++)] = static_cast<float>(std::strtod(p, &next));
        if (next == p) break;
        p = next;
        skip_ws(p, end);
        if (p < end && *p == ',') ++p;
    }
    while (p < end && *p != ']') ++p;
    if (p < end && *p == ']') ++p;
    return idx >= 3;
}

inline bool read_json_string_array(const char*& p, const char* end, std::vector<std::string>& out) {
    if (p >= end || *p != '[') return false;
    ++p;
    out.clear();
    while (p < end) {
        skip_ws(p, end);
        if (p >= end || *p == ']') {
            if (p < end) ++p;
            return true;
        }
        if (*p == '"') {
            std::string_view val;
            if (!read_json_string(p, end, val)) return false;
            out.emplace_back(val);
        } else {
            // null or non-string -> empty slot
            skip_json_value(p, end);
            out.emplace_back();
        }
        skip_ws(p, end);
        if (p < end && *p == ',') ++p;
    }
    return false;
}

inline std::string json_unescape(std::string_view in) {
    std::string out;
    out.reserve(in.size());
    for (size_t i = 0; i < in.size(); ++i) {
        const char c = in[i];
        if (c != '\\' || i + 1 >= in.size()) { out.push_back(c); continue; }
        const char n = in[++i];
        switch (n) {
            case 'n': out.push_back('\n'); break;
            case 't': out.push_back('\t'); break;
            case 'r': out.push_back('\r'); break;
            case 'b': out.push_back('\b'); break;
            case 'f': out.push_back('\f'); break;
            case 'u': {
                if (i + 4 < in.size()) {
                    unsigned cp = static_cast<unsigned>(std::strtoul(std::string(in.substr(i + 1, 4)).c_str(), nullptr, 16));
                    i += 4;
                    if (cp < 0x80) out.push_back(static_cast<char>(cp));
                    else if (cp < 0x800) { out.push_back(static_cast<char>(0xC0 | (cp >> 6))); out.push_back(static_cast<char>(0x80 | (cp & 0x3F))); }
                    else { out.push_back(static_cast<char>(0xE0 | (cp >> 12))); out.push_back(static_cast<char>(0x80 | ((cp >> 6) & 0x3F))); out.push_back(static_cast<char>(0x80 | (cp & 0x3F))); }
                }
                break;
            }
            default: out.push_back(n); break;
        }
    }
    return out;
}

inline void write_json_mat4(std::ostringstream& oss, const Mat4& m) {
    oss << "[";
    for (size_t i = 0; i < 16; ++i) {
        if (i > 0) oss << ",";
        oss << m[i];
    }
    oss << "]";
}

inline std::string json_escape(std::string_view input) {
    std::string out;
    out.reserve(input.size() + 8);
    for (char c : input) {
        switch (c) {
            case '"': out += "\\\""; break;
            case '\\': out += "\\\\"; break;
            case '\b': out += "\\b"; break;
            case '\f': out += "\\f"; break;
            case '\n': out += "\\n"; break;
            case '\r': out += "\\r"; break;
            case '\t': out += "\\t"; break;
            default:
                if (static_cast<unsigned char>(c) < 0x20) {
                    char buf[8];
                    std::snprintf(buf, sizeof(buf), "\\u%04x", static_cast<unsigned char>(c));
                    out += buf;
                } else {
                    out.push_back(c);
                }
                break;
        }
    }
    return out;
}

struct SharedMemoryWriter {
    static constexpr size_t ALIGNMENT = 16;
    HANDLE handle = nullptr;
    void* address = nullptr;
    size_t total_size = 0;
    size_t write_offset = 0;
    uint64_t sequence = 0;
    std::string name;
    std::mutex mutex;

    ~SharedMemoryWriter() { close(); }

    void close() {
        std::lock_guard lock(mutex);
        if (address) {
            UnmapViewOfFile(address);
            address = nullptr;
        }
        if (handle) {
            CloseHandle(handle);
            handle = nullptr;
        }
        total_size = 0;
        write_offset = 0;
        name.clear();
    }

    bool ensure_open(size_t min_size = 32 * 1024 * 1024) {
        std::lock_guard lock(mutex);
        if (address && total_size >= min_size) return true;
        if (address) {
            UnmapViewOfFile(address);
            address = nullptr;
        }
        if (handle) {
            CloseHandle(handle);
            handle = nullptr;
        }
        const size_t alloc_size = std::max(min_size, static_cast<size_t>(32 * 1024 * 1024));
        const DWORD pid = GetCurrentProcessId();
        const uint64_t tick = GetTickCount64();
        name = "ad-live-link-in-" + std::to_string(pid) + "-" + std::to_string(tick) + "-" + std::to_string(++sequence);
        const DWORD hi = static_cast<DWORD>((static_cast<uint64_t>(alloc_size) >> 32) & 0xFFFFFFFFULL);
        const DWORD lo = static_cast<DWORD>(static_cast<uint64_t>(alloc_size) & 0xFFFFFFFFULL);
        handle = CreateFileMappingA(INVALID_HANDLE_VALUE, nullptr, PAGE_READWRITE, hi, lo, name.c_str());
        if (!handle) {
            name.clear();
            return false;
        }
        address = MapViewOfFile(handle, FILE_MAP_ALL_ACCESS, 0, 0, alloc_size);
        if (!address) {
            CloseHandle(handle);
            handle = nullptr;
            name.clear();
            return false;
        }
        total_size = alloc_size;
        write_offset = 0;
        return true;
    }

    bool write(const void* data, size_t size, std::string& out_name, size_t& out_offset, size_t& out_total_size) {
        if (!ensure_open(size)) return false;
        std::lock_guard lock(mutex);
        if (!address || size > total_size) return false;
        const size_t aligned = (size + ALIGNMENT - 1) & ~(ALIGNMENT - 1);
        if (write_offset + aligned > total_size) write_offset = 0;
        out_offset = write_offset;
        write_offset += aligned;
        if (size > 0) {
            std::memcpy(static_cast<std::byte*>(address) + out_offset, data, size);
        }
        out_name = name;
        out_total_size = total_size;
        return true;
    }
};

struct SharedMemoryView {
    HANDLE handle = nullptr;
    const void* address = nullptr;
    std::string name;

    ~SharedMemoryView() { close(); }

    void close() {
        if (address) {
            UnmapViewOfFile(address);
            address = nullptr;
        }
        if (handle) {
            CloseHandle(handle);
            handle = nullptr;
        }
        name.clear();
    }

    bool open(const std::string& new_name) {
        if (name == new_name && address) return true;
        close();
        handle = OpenFileMappingA(FILE_MAP_READ, FALSE, new_name.c_str());
        if (!handle) return false;
        address = MapViewOfFile(handle, FILE_MAP_READ, 0, 0, 0);
        if (!address) {
            close();
            return false;
        }
        name = new_name;
        return true;
    }

    // Verifies after memcpy that the writer has not wrapped around and overwritten [offset, ...).
    bool verify_ring_slice(size_t offset, uint32_t msg_generation) const {
        if (!address) return false;
        std::atomic_thread_fence(std::memory_order_acquire);
        const auto* bytes = static_cast<const std::byte*>(address);
        if (std::memcmp(bytes, "ADLLRING", 8) != 0) {
            return true; // Legacy ring buffer without header
        }
        uint64_t state = 0;
        std::memcpy(&state, bytes + 8, sizeof(uint64_t));
        const uint32_t cur_gen = static_cast<uint32_t>((state >> 32) & 0xFFFFFFFFULL);
        const uint32_t cur_end = static_cast<uint32_t>(state & 0xFFFFFFFFULL);
        if (cur_gen == msg_generation) return true;
        if (cur_gen == static_cast<uint32_t>(msg_generation + 1U) && static_cast<size_t>(cur_end) <= offset) {
            return true;
        }
        return false;
    }
};

struct ParsedMessage {
    std::string_view event;
    std::string_view object_uuid;
    std::string_view source_uuid;
    std::string_view mesh_uuid;
    std::string_view material_uuid;
    std::string_view world_uuid;
    std::string_view data_uuid;
    std::string_view name;
    std::string_view object_type;
    std::string_view light_type;
    std::string_view environment_texture;
    std::string_view shared_memory;
    std::string_view shm_name;
    std::string_view projection;
    std::string_view source;
    std::string_view custom_properties_json;
    std::string_view request_id;
    std::string_view command;
    std::string_view uuid;
    std::string_view error;
    std::string_view result_json;
    std::string_view stdout_text;
    bool ok = false;
    Mat4 matrix_world = identity_mat4();
    bool has_matrix = false;
    Vec4 color{1.0f, 1.0f, 1.0f, 1.0f};
    bool has_color = false;
    std::vector<std::string> material_uuids;
    bool has_material_uuids = false;
    bool is_instance = false;
    bool use_nodes = false;
    bool has_uv = false;
    bool per_corner_normals = false;
    int protocol_version = 0;
    int frame = 0;
    double fov_degrees = 45.0;
    double lens_mm = 50.0;
    double sensor_width_mm = 36.0;
    double ortho_scale = 10.0;
    double clip_start = 0.01;
    double clip_end = 1000.0;
    double metallic = 0.0;
    double roughness = 0.5;
    double energy = 0.0;
    double strength = 1.0;
    size_t offset = 0;
    size_t size = 0;
    size_t shm_total_size = 0;
    uint32_t shm_generation = 0;
    bool has_shm_generation = false;
    size_t vertex_count = 0;
    size_t index_count = 0;
    size_t triangle_count = 0;
    size_t loop_count = 0;
    size_t coordinates_bytes = 0;
    size_t normals_bytes = 0;
    size_t indices_bytes = 0;
    size_t material_indices_bytes = 0;
    size_t uvs_bytes = 0;
    size_t triangle_loops_bytes = 0;
    bool has_shm_region = false;
};

inline void parse_shm_object(const char*& p, const char* end, ParsedMessage& msg) {
    skip_ws(p, end);
    if (p >= end || *p != '{') return;
    ++p;
    while (p < end) {
        skip_ws(p, end);
        if (p >= end || *p == '}') {
            if (p < end) ++p;
            return;
        }
        std::string_view key;
        if (!read_json_string(p, end, key)) return;
        skip_ws(p, end);
        if (p >= end || *p != ':') return;
        ++p;
        skip_ws(p, end);
        if (p >= end) return;
        if (*p == '"') {
            std::string_view val;
            if (!read_json_string(p, end, val)) return;
            if (key == "name") msg.shm_name = val;
        } else if (*p == '-' || *p == '+' || (*p >= '0' && *p <= '9')) {
            char* next = nullptr;
            const double num = std::strtod(p, &next);
            if (next == p) {
                skip_json_value(p, end);
            } else {
                p = next;
                if (key == "offset") { msg.offset = static_cast<size_t>(num); msg.has_shm_region = true; }
                else if (key == "size") msg.size = static_cast<size_t>(num);
                else if (key == "total_size") msg.shm_total_size = static_cast<size_t>(num);
                else if (key == "generation") { msg.shm_generation = static_cast<uint32_t>(num); msg.has_shm_generation = true; }
            }
        } else {
            skip_json_value(p, end);
        }
        skip_ws(p, end);
        if (p < end && *p == ',') ++p;
    }
}

inline void parse_json_object(const char*& p, const char* end, ParsedMessage& msg) {
    skip_ws(p, end);
    if (p >= end || *p != '{') return;
    ++p;
    while (p < end) {
        skip_ws(p, end);
        if (p >= end || *p == '}') {
            if (p < end) ++p;
            return;
        }
        std::string_view key;
        if (!read_json_string(p, end, key)) return;
        skip_ws(p, end);
        if (p >= end || *p != ':') return;
        ++p;
        skip_ws(p, end);
        if (p >= end) return;

        if (key == "result") {
            const char* value_start = p;
            skip_json_value(p, end);
            msg.result_json = std::string_view(value_start, static_cast<size_t>(p - value_start));
            skip_ws(p, end);
            if (p < end && *p == ',') ++p;
            continue;
        }

        if (*p == '{') {
            if (key == "custom_properties") {
                const char* obj_start = p;
                skip_json_value(p, end);
                msg.custom_properties_json = std::string_view(obj_start, static_cast<size_t>(p - obj_start));
            } else if (key == "shared_memory") {
                parse_shm_object(p, end, msg);
            } else {
                parse_json_object(p, end, msg);
            }
        } else if (*p == '[') {
            if (key == "matrix_world") {
                msg.has_matrix = read_json_mat4(p, end, msg.matrix_world);
            } else if (key == "base_color" || key == "color") {
                msg.has_color = read_json_vec4(p, end, msg.color);
            } else if (key == "material_uuids") {
                msg.has_material_uuids = read_json_string_array(p, end, msg.material_uuids);
            } else {
                skip_json_value(p, end);
            }
        } else if (*p == '"') {
            std::string_view val;
            if (!read_json_string(p, end, val)) return;
            if (key == "event") msg.event = val;
            else if (key == "object_uuid") msg.object_uuid = val;
            else if (key == "source_uuid") msg.source_uuid = val;
            else if (key == "mesh_uuid") msg.mesh_uuid = val;
            else if (key == "material_uuid") msg.material_uuid = val;
            else if (key == "world_uuid") msg.world_uuid = val;
            else if (key == "data_uuid") msg.data_uuid = val;
            else if (key == "name") msg.name = val;
            else if (key == "object_type") msg.object_type = val;
            else if (key == "light_type") msg.light_type = val;
            else if (key == "environment_texture") msg.environment_texture = val;
            else if (key == "shared_memory") msg.shared_memory = val;
            else if (key == "projection") msg.projection = val;
            else if (key == "source") msg.source = val;
            else if (key == "request_id") msg.request_id = val;
            else if (key == "command") msg.command = val;
            else if (key == "uuid") msg.uuid = val;
            else if (key == "error") msg.error = val;
            else if (key == "stdout") msg.stdout_text = val;
        } else if (*p == 't' || *p == 'f') {
            const bool val = (*p == 't');
            skip_json_value(p, end);
            if (key == "is_instance") msg.is_instance = val;
            else if (key == "use_nodes") msg.use_nodes = val;
            else if (key == "has_uv") msg.has_uv = val;
            else if (key == "per_corner_normals") msg.per_corner_normals = val;
            else if (key == "ok") msg.ok = val;
        } else if (*p == '-' || *p == '+' || (*p >= '0' && *p <= '9')) {
            char* next = nullptr;
            const double num = std::strtod(p, &next);
            if (next == p) {
                skip_json_value(p, end);
            } else {
                p = next;
                if (key == "protocol_version") msg.protocol_version = static_cast<int>(num);
                else if (key == "frame") msg.frame = static_cast<int>(num);
                else if (key == "fov_degrees") msg.fov_degrees = num;
                else if (key == "lens_mm") msg.lens_mm = num;
                else if (key == "sensor_width_mm") msg.sensor_width_mm = num;
                else if (key == "ortho_scale") msg.ortho_scale = num;
                else if (key == "clip_start") msg.clip_start = num;
                else if (key == "clip_end") msg.clip_end = num;
                else if (key == "metallic") msg.metallic = num;
                else if (key == "roughness") msg.roughness = num;
                else if (key == "energy") msg.energy = num;
                else if (key == "strength") msg.strength = num;
                else if (key == "offset") { msg.offset = static_cast<size_t>(num); msg.has_shm_region = true; }
                else if (key == "size") msg.size = static_cast<size_t>(num);
                else if (key == "vertex_count") msg.vertex_count = static_cast<size_t>(num);
                else if (key == "index_count") msg.index_count = static_cast<size_t>(num);
                else if (key == "triangle_count") msg.triangle_count = static_cast<size_t>(num);
                else if (key == "loop_count") msg.loop_count = static_cast<size_t>(num);
                else if (key == "coordinates_bytes") msg.coordinates_bytes = static_cast<size_t>(num);
                else if (key == "normals_bytes") msg.normals_bytes = static_cast<size_t>(num);
                else if (key == "indices_bytes") msg.indices_bytes = static_cast<size_t>(num);
                else if (key == "material_indices_bytes") msg.material_indices_bytes = static_cast<size_t>(num);
                else if (key == "uvs_bytes") msg.uvs_bytes = static_cast<size_t>(num);
                else if (key == "triangle_loops_bytes") msg.triangle_loops_bytes = static_cast<size_t>(num);
            }
        } else {
            skip_json_value(p, end);
        }

        skip_ws(p, end);
        if (p < end && *p == ',') ++p;
    }
}

inline bool is_pid_alive(uint32_t pid) {
    if (pid == 0) return false;
    HANDLE handle = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, pid);
    if (!handle) return GetLastError() == ERROR_ACCESS_DENIED;
    DWORD exit_code = 0;
    const BOOL ok = GetExitCodeProcess(handle, &exit_code);
    CloseHandle(handle);
    return ok && exit_code == STILL_ACTIVE;
}

inline bool parse_session_json(std::string_view text, SessionInfo& out) {
    const char* p = text.data();
    const char* end = text.data() + text.size();
    skip_ws(p, end);
    if (p >= end || *p != '{') return false;
    ++p;
    while (p < end) {
        skip_ws(p, end);
        if (p >= end || *p == '}') break;
        std::string_view key;
        if (!read_json_string(p, end, key)) return false;
        skip_ws(p, end);
        if (p >= end || *p != ':') return false;
        ++p;
        skip_ws(p, end);
        if (p >= end) return false;
        if (*p == '"') {
            std::string_view val;
            if (!read_json_string(p, end, val)) return false;
            if (key == "host") out.host = std::string(val);
            else if (key == "shared_memory") out.shared_memory = std::string(val);
            else if (key == "blend_file") out.blend_file = std::string(val);
            else if (key == "blend_name") out.blend_name = std::string(val);
            else if (key == "scene_name") out.scene_name = std::string(val);
        } else if (*p == '-' || *p == '+' || (*p >= '0' && *p <= '9')) {
            char* next = nullptr;
            const double num = std::strtod(p, &next);
            if (next == p) skip_json_value(p, end);
            else {
                p = next;
                if (key == "pid") out.pid = static_cast<uint32_t>(num);
                else if (key == "port") out.port = static_cast<uint16_t>(num);
                else if (key == "started_at") out.started_at = num;
            }
        } else {
            skip_json_value(p, end);
        }
        skip_ws(p, end);
        if (p < end && *p == ',') ++p;
    }
    return out.pid != 0 && out.port != 0;
}

} // namespace detail

inline std::vector<SessionInfo> discover_sessions() {
    std::vector<SessionInfo> sessions;
    char temp_path[MAX_PATH]{};
    const DWORD len = GetTempPathA(MAX_PATH, temp_path);
    if (len == 0 || len >= MAX_PATH) return sessions;
    const std::string dir = std::string(temp_path) + "adev-live-link\\sessions";
    const std::string pattern = dir + "\\*.json";
    WIN32_FIND_DATAA fd{};
    HANDLE find = FindFirstFileA(pattern.c_str(), &fd);
    if (find == INVALID_HANDLE_VALUE) return sessions;
    do {
        if (fd.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) continue;
        std::ifstream file(dir + "\\" + fd.cFileName, std::ios::binary);
        if (!file) continue;
        std::string content((std::istreambuf_iterator<char>(file)), std::istreambuf_iterator<char>());
        SessionInfo info;
        if (detail::parse_session_json(content, info) && detail::is_pid_alive(info.pid)) {
            sessions.push_back(std::move(info));
        }
    } while (FindNextFileA(find, &fd));
    FindClose(find);
    std::sort(sessions.begin(), sessions.end(), [](const SessionInfo& a, const SessionInfo& b) {
        if (a.started_at != b.started_at) return a.started_at < b.started_at;
        return a.pid < b.pid;
    });
    return sessions;
}

class Client {
public:
    using UpdateCallback = std::function<void(uint64_t)>;
    using WriteAckCallback = std::function<void(const WriteAck&)>;

    Client() {
        WSADATA wsa{};
        wsa_ok_ = (WSAStartup(MAKEWORD(2, 2), &wsa) == 0);
    }

    ~Client() {
        stop();
        write_shm_.close();
        if (wsa_ok_) WSACleanup();
    }

    Client(const Client&) = delete;
    Client& operator=(const Client&) = delete;

    void set_on_update(UpdateCallback cb) {
        std::lock_guard lock(callback_mutex_);
        on_update_ = std::move(cb);
    }

    void set_on_write_ack(WriteAckCallback cb) {
        std::lock_guard lock(callback_mutex_);
        on_write_ack_ = std::move(cb);
    }

    bool write_material(const MaterialWrite& req) {
        std::ostringstream oss;
        oss << "{\"event\":\"WRITE_MATERIAL_DATA\",\"material_uuid\":\""
            << detail::json_escape(req.material_uuid) << "\"";
        if (req.name.has_value()) {
            oss << ",\"name\":\"" << detail::json_escape(*req.name) << "\"";
        }
        if (req.base_color.has_value()) {
            const auto& c = *req.base_color;
            oss << ",\"base_color\":[" << c[0] << "," << c[1] << "," << c[2] << "," << c[3] << "]";
        }
        if (req.metallic.has_value()) {
            oss << ",\"metallic\":" << *req.metallic;
        }
        if (req.roughness.has_value()) {
            oss << ",\"roughness\":" << *req.roughness;
        }
        if (req.use_nodes.has_value()) {
            oss << ",\"use_nodes\":" << (*req.use_nodes ? "true" : "false");
        }
        if (!req.custom_properties_json.empty()) {
            oss << ",\"custom_properties\":" << req.custom_properties_json;
        }
        if (req.create_if_missing) {
            oss << ",\"create_if_missing\":true";
        }
        if (req.echo) {
            oss << ",\"echo\":true";
        }
        if (!req.request_id.empty()) {
            oss << ",\"request_id\":\"" << detail::json_escape(req.request_id) << "\"";
        }
        oss << "}\n";
        return send_command_line(oss.str());
    }

    bool write_mesh_vertices(
        const std::string& mesh_uuid,
        const float* positions_xyz,
        size_t vertex_count,
        bool update_normals = true,
        bool echo = false,
        const std::string& request_id = {}
    ) {
        if (mesh_uuid.empty() || (vertex_count > 0 && positions_xyz == nullptr)) return false;
        const size_t bytes = vertex_count * 3 * sizeof(float);
        std::string shm_name;
        size_t offset = 0;
        size_t total_size = 0;
        if (bytes > 0) {
            if (!write_shm_.write(positions_xyz, bytes, shm_name, offset, total_size)) return false;
        }
        std::ostringstream oss;
        oss << "{\"event\":\"WRITE_MESH_VERTICES\",\"mesh_uuid\":\""
            << detail::json_escape(mesh_uuid) << "\",\"vertex_count\":" << vertex_count
            << ",\"coordinates_bytes\":" << bytes
            << ",\"update_normals\":" << (update_normals ? "true" : "false")
            << ",\"echo\":" << (echo ? "true" : "false");
        if (bytes > 0) {
            oss << ",\"shared_memory\":{\"name\":\"" << detail::json_escape(shm_name)
                << "\",\"offset\":" << offset << ",\"size\":" << bytes
                << ",\"total_size\":" << total_size << "}";
        }
        if (!request_id.empty()) {
            oss << ",\"request_id\":\"" << detail::json_escape(request_id) << "\"";
        }
        oss << "}\n";
        return send_command_line(oss.str());
    }

    bool write_mesh_data(const MeshDataWrite& req) {
        if (req.mesh_uuid.empty() && !req.create_if_missing) return false;
        if ((req.index_count % 3) != 0) return false;
        if (req.vertex_count > 0 && req.positions_xyz == nullptr) return false;
        if (req.index_count > 0 && req.indices == nullptr) return false;
        const size_t tri_count = req.index_count / 3;
        const size_t co_bytes = req.vertex_count * 3 * sizeof(float);
        const size_t idx_bytes = req.index_count * sizeof(uint32_t);
        const size_t mat_idx_bytes = (req.material_indices != nullptr && tri_count > 0) ? tri_count * sizeof(int32_t) : 0;
        const size_t uv_bytes = (req.uvs != nullptr && req.index_count > 0) ? req.index_count * 2 * sizeof(float) : 0;
        const size_t total_payload = co_bytes + idx_bytes + mat_idx_bytes + uv_bytes;

        std::string shm_name;
        size_t offset = 0;
        size_t total_size = 0;
        if (total_payload > 0) {
            std::vector<std::byte> packed(total_payload);
            size_t pos = 0;
            if (co_bytes > 0) { std::memcpy(packed.data() + pos, req.positions_xyz, co_bytes); pos += co_bytes; }
            if (idx_bytes > 0) { std::memcpy(packed.data() + pos, req.indices, idx_bytes); pos += idx_bytes; }
            if (mat_idx_bytes > 0) { std::memcpy(packed.data() + pos, req.material_indices, mat_idx_bytes); pos += mat_idx_bytes; }
            if (uv_bytes > 0) { std::memcpy(packed.data() + pos, req.uvs, uv_bytes); }
            if (!write_shm_.write(packed.data(), total_payload, shm_name, offset, total_size)) return false;
        }

        std::ostringstream oss;
        oss << "{\"event\":\"WRITE_MESH_DATA\",\"mesh_uuid\":\"" << detail::json_escape(req.mesh_uuid)
            << "\",\"vertex_count\":" << req.vertex_count
            << ",\"index_count\":" << req.index_count
            << ",\"coordinates_bytes\":" << co_bytes
            << ",\"indices_bytes\":" << idx_bytes
            << ",\"material_indices_bytes\":" << mat_idx_bytes
            << ",\"uvs_bytes\":" << uv_bytes;
        if (req.name.has_value()) oss << ",\"name\":\"" << detail::json_escape(*req.name) << "\"";
        if (total_payload > 0) {
            oss << ",\"shared_memory\":{\"name\":\"" << detail::json_escape(shm_name)
                << "\",\"offset\":" << offset << ",\"size\":" << total_payload
                << ",\"total_size\":" << total_size << "}";
        }
        if (!req.custom_properties_json.empty()) oss << ",\"custom_properties\":" << req.custom_properties_json;
        if (req.create_if_missing) oss << ",\"create_if_missing\":true";
        if (req.create_object) oss << ",\"create_object\":true";
        if (!req.object_uuid.empty()) oss << ",\"object_uuid\":\"" << detail::json_escape(req.object_uuid) << "\"";
        if (!req.object_name.empty()) oss << ",\"object_name\":\"" << detail::json_escape(req.object_name) << "\"";
        if (req.matrix_world.has_value()) { oss << ",\"matrix_world\":"; detail::write_json_mat4(oss, *req.matrix_world); }
        if (req.echo) oss << ",\"echo\":true";
        if (!req.request_id.empty()) oss << ",\"request_id\":\"" << detail::json_escape(req.request_id) << "\"";
        oss << "}\n";
        return send_command_line(oss.str());
    }

    bool write_object_transform(const ObjectTransformWrite& req) {
        if (req.object_uuid.empty()) return false;
        std::ostringstream oss;
        oss << "{\"event\":\"WRITE_OBJECT_TRANSFORM\",\"object_uuid\":\"" << detail::json_escape(req.object_uuid) << "\"";
        if (req.name.has_value()) oss << ",\"name\":\"" << detail::json_escape(*req.name) << "\"";
        if (req.matrix_world.has_value()) { oss << ",\"matrix_world\":"; detail::write_json_mat4(oss, *req.matrix_world); }
        if (req.material_uuids.has_value()) {
            oss << ",\"material_uuids\":[";
            for (size_t i = 0; i < req.material_uuids->size(); ++i) {
                if (i > 0) oss << ",";
                const auto& m = (*req.material_uuids)[i];
                if (m.empty()) oss << "null";
                else oss << "\"" << detail::json_escape(m) << "\"";
            }
            oss << "]";
        }
        if (!req.custom_properties_json.empty()) oss << ",\"custom_properties\":" << req.custom_properties_json;
        if (req.echo) oss << ",\"echo\":true";
        if (!req.request_id.empty()) oss << ",\"request_id\":\"" << detail::json_escape(req.request_id) << "\"";
        oss << "}\n";
        return send_command_line(oss.str());
    }

    bool write_light(const LightWrite& req) {
        std::ostringstream oss;
        oss << "{\"event\":\"WRITE_LIGHT_DATA\",\"object_uuid\":\"" << detail::json_escape(req.object_uuid) << "\"";
        if (req.data_uuid.has_value()) oss << ",\"data_uuid\":\"" << detail::json_escape(*req.data_uuid) << "\"";
        if (req.name.has_value()) oss << ",\"name\":\"" << detail::json_escape(*req.name) << "\"";
        if (req.light_type.has_value()) oss << ",\"light_type\":\"" << detail::json_escape(*req.light_type) << "\"";
        if (req.color.has_value()) {
            const auto& c = *req.color;
            oss << ",\"color\":[" << c[0] << "," << c[1] << "," << c[2] << "]";
        }
        if (req.energy.has_value()) oss << ",\"energy\":" << *req.energy;
        if (req.matrix_world.has_value()) { oss << ",\"matrix_world\":"; detail::write_json_mat4(oss, *req.matrix_world); }
        if (req.shadow_soft_size.has_value()) oss << ",\"shadow_soft_size\":" << *req.shadow_soft_size;
        if (req.angle.has_value()) oss << ",\"angle\":" << *req.angle;
        if (req.spot_size.has_value()) oss << ",\"spot_size\":" << *req.spot_size;
        if (req.spot_blend.has_value()) oss << ",\"spot_blend\":" << *req.spot_blend;
        if (req.shape.has_value()) oss << ",\"shape\":\"" << detail::json_escape(*req.shape) << "\"";
        if (req.size.has_value()) oss << ",\"size\":" << *req.size;
        if (req.size_y.has_value()) oss << ",\"size_y\":" << *req.size_y;
        if (!req.custom_properties_json.empty()) oss << ",\"custom_properties\":" << req.custom_properties_json;
        if (req.create_if_missing) oss << ",\"create_if_missing\":true";
        if (req.echo) oss << ",\"echo\":true";
        if (!req.request_id.empty()) oss << ",\"request_id\":\"" << detail::json_escape(req.request_id) << "\"";
        oss << "}\n";
        return send_command_line(oss.str());
    }

    bool write_world(const WorldWrite& req) {
        std::ostringstream oss;
        oss << "{\"event\":\"WRITE_WORLD_DATA\"";
        if (!req.world_uuid.empty()) oss << ",\"world_uuid\":\"" << detail::json_escape(req.world_uuid) << "\"";
        if (req.name.has_value()) oss << ",\"name\":\"" << detail::json_escape(*req.name) << "\"";
        if (req.color.has_value()) {
            const auto& c = *req.color;
            oss << ",\"color\":[" << c[0] << "," << c[1] << "," << c[2] << "]";
        }
        if (req.strength.has_value()) oss << ",\"strength\":" << *req.strength;
        if (req.environment_texture.has_value()) {
            if (req.environment_texture->empty()) oss << ",\"environment_texture\":null";
            else oss << ",\"environment_texture\":\"" << detail::json_escape(*req.environment_texture) << "\"";
        }
        if (!req.custom_properties_json.empty()) oss << ",\"custom_properties\":" << req.custom_properties_json;
        if (req.echo) oss << ",\"echo\":true";
        if (!req.request_id.empty()) oss << ",\"request_id\":\"" << detail::json_escape(req.request_id) << "\"";
        oss << "}\n";
        return send_command_line(oss.str());
    }

    bool write_camera(const CameraWrite& req) {
        std::ostringstream oss;
        oss << "{\"event\":\"WRITE_CAMERA_DATA\",\"object_uuid\":\"" << detail::json_escape(req.object_uuid) << "\"";
        if (req.data_uuid.has_value()) oss << ",\"data_uuid\":\"" << detail::json_escape(*req.data_uuid) << "\"";
        if (req.name.has_value()) oss << ",\"name\":\"" << detail::json_escape(*req.name) << "\"";
        if (req.matrix_world.has_value()) { oss << ",\"matrix_world\":"; detail::write_json_mat4(oss, *req.matrix_world); }
        if (req.camera_type.has_value()) oss << ",\"camera_type\":\"" << detail::json_escape(*req.camera_type) << "\"";
        if (req.lens_mm.has_value()) oss << ",\"lens_mm\":" << *req.lens_mm;
        if (req.sensor_width_mm.has_value()) oss << ",\"sensor_width_mm\":" << *req.sensor_width_mm;
        if (req.ortho_scale.has_value()) oss << ",\"ortho_scale\":" << *req.ortho_scale;
        if (req.clip_start.has_value()) oss << ",\"clip_start\":" << *req.clip_start;
        if (req.clip_end.has_value()) oss << ",\"clip_end\":" << *req.clip_end;
        if (req.set_active) oss << ",\"set_active\":true";
        if (!req.custom_properties_json.empty()) oss << ",\"custom_properties\":" << req.custom_properties_json;
        if (req.create_if_missing) oss << ",\"create_if_missing\":true";
        if (req.echo) oss << ",\"echo\":true";
        if (!req.request_id.empty()) oss << ",\"request_id\":\"" << detail::json_escape(req.request_id) << "\"";
        oss << "}\n";
        return send_command_line(oss.str());
    }

    bool write_frame(int frame, const std::string& request_id = {}) {
        std::ostringstream oss;
        oss << "{\"event\":\"WRITE_FRAME\",\"frame\":" << frame;
        if (!request_id.empty()) oss << ",\"request_id\":\"" << detail::json_escape(request_id) << "\"";
        oss << "}\n";
        return send_command_line(oss.str());
    }

    bool write_custom_properties(
        const std::string& target_type,
        const std::string& uuid,
        const std::string& custom_properties_json,
        bool echo = false,
        const std::string& request_id = {}
    ) {
        if (target_type.empty() || custom_properties_json.empty()) return false;
        std::ostringstream oss;
        oss << "{\"event\":\"WRITE_CUSTOM_PROPERTIES\",\"target_type\":\"" << detail::json_escape(target_type)
            << "\",\"uuid\":\"" << detail::json_escape(uuid)
            << "\",\"custom_properties\":" << custom_properties_json;
        if (echo) oss << ",\"echo\":true";
        if (!request_id.empty()) oss << ",\"request_id\":\"" << detail::json_escape(request_id) << "\"";
        oss << "}\n";
        return send_command_line(oss.str());
    }

    bool write_text_block(
        const std::string& name,
        const std::string& text,
        bool append = false,
        const std::string& text_uuid = {},
        const std::string& request_id = {}
    ) {
        std::ostringstream oss;
        oss << "{\"event\":\"WRITE_TEXT_BLOCK\",\"name\":\"" << detail::json_escape(name)
            << "\",\"text\":\"" << detail::json_escape(text)
            << "\",\"append\":" << (append ? "true" : "false");
        if (!text_uuid.empty()) oss << ",\"text_uuid\":\"" << detail::json_escape(text_uuid) << "\"";
        if (!request_id.empty()) oss << ",\"request_id\":\"" << detail::json_escape(request_id) << "\"";
        oss << "}\n";
        return send_command_line(oss.str());
    }

    // Stores raw bytes as an ID property (key) on any datablock via shared memory (persisted in the .blend).
    bool write_binary_blob(
        const std::string& target_type,
        const std::string& uuid,
        const std::string& key,
        const void* data,
        size_t size,
        const std::string& request_id = {},
        const std::string& target_name = {}
    ) {
        if (target_type.empty() || key.empty() || (size > 0 && data == nullptr)) return false;
        std::string shm_name;
        size_t offset = 0;
        size_t total_size = 0;
        if (size > 0 && !write_shm_.write(data, size, shm_name, offset, total_size)) return false;
        std::ostringstream oss;
        oss << "{\"event\":\"WRITE_BINARY_BLOB\",\"target_type\":\"" << detail::json_escape(target_type)
            << "\",\"uuid\":\"" << detail::json_escape(uuid)
            << "\",\"key\":\"" << detail::json_escape(key) << "\",\"size\":" << size;
        if (!target_name.empty()) oss << ",\"target_name\":\"" << detail::json_escape(target_name) << "\"";
        if (size > 0) {
            oss << ",\"shared_memory\":{\"name\":\"" << detail::json_escape(shm_name)
                << "\",\"offset\":" << offset << ",\"size\":" << size
                << ",\"total_size\":" << total_size << "}";
        }
        if (!request_id.empty()) oss << ",\"request_id\":\"" << detail::json_escape(request_id) << "\"";
        oss << "}\n";
        return send_command_line(oss.str());
    }

    // value_json is a raw JSON value, e.g. "3", "[1,2,3]", "\"text\"" or {"$ref":{"target_type":"WORLD","uuid":"..."}}.
    bool write_rna_property(
        const std::string& target_type,
        const std::string& uuid,
        const std::string& data_path,
        const std::string& value_json,
        const std::string& request_id = {},
        const std::string& target_name = {}
    ) {
        if (target_type.empty() || data_path.empty() || value_json.empty()) return false;
        std::ostringstream oss;
        oss << "{\"event\":\"WRITE_RNA_PROPERTY\",\"target_type\":\"" << detail::json_escape(target_type)
            << "\",\"uuid\":\"" << detail::json_escape(uuid)
            << "\",\"data_path\":\"" << detail::json_escape(data_path)
            << "\",\"value\":" << value_json;
        if (!target_name.empty()) oss << ",\"target_name\":\"" << detail::json_escape(target_name) << "\"";
        if (!request_id.empty()) oss << ",\"request_id\":\"" << detail::json_escape(request_id) << "\"";
        oss << "}\n";
        return send_command_line(oss.str());
    }

    // The value is returned in WriteAck::result_json.
    bool read_rna_property(
        const std::string& target_type,
        const std::string& uuid,
        const std::string& data_path,
        const std::string& request_id = {},
        const std::string& target_name = {}
    ) {
        if (target_type.empty() || data_path.empty()) return false;
        std::ostringstream oss;
        oss << "{\"event\":\"READ_RNA_PROPERTY\",\"target_type\":\"" << detail::json_escape(target_type)
            << "\",\"uuid\":\"" << detail::json_escape(uuid)
            << "\",\"data_path\":\"" << detail::json_escape(data_path) << "\"";
        if (!target_name.empty()) oss << ",\"target_name\":\"" << detail::json_escape(target_name) << "\"";
        if (!request_id.empty()) oss << ",\"request_id\":\"" << detail::json_escape(request_id) << "\"";
        oss << "}\n";
        return send_command_line(oss.str());
    }

    // Requires "Allow remote script execution" to be enabled in Blender's ADLiveLink panel.
    // The script may use bpy, args, scene, payload and assign `result` (returned in WriteAck::result_json).
    bool exec_python(
        const std::string& code,
        const std::string& args_json = "null",
        const std::string& request_id = {}
    ) {
        if (code.empty()) return false;
        std::ostringstream oss;
        oss << "{\"event\":\"EXEC_PYTHON\",\"code\":\"" << detail::json_escape(code)
            << "\",\"args\":" << (args_json.empty() ? std::string("null") : args_json);
        if (!request_id.empty()) oss << ",\"request_id\":\"" << detail::json_escape(request_id) << "\"";
        oss << "}\n";
        return send_command_line(oss.str());
    }

    bool delete_datablock(const std::string& target_type, const std::string& uuid, const std::string& request_id = {}) {
        if (target_type.empty() || uuid.empty()) return false;
        std::ostringstream oss;
        oss << "{\"event\":\"DELETE_DATABLOCK\",\"target_type\":\"" << detail::json_escape(target_type)
            << "\",\"uuid\":\"" << detail::json_escape(uuid) << "\"";
        if (!request_id.empty()) oss << ",\"request_id\":\"" << detail::json_escape(request_id) << "\"";
        oss << "}\n";
        return send_command_line(oss.str());
    }

    void start(uint16_t pinned_port = 0) {
        if (running_.exchange(true)) return;
        pinned_port_ = pinned_port;
        thread_ = std::thread([this]() { receive_loop(); });
    }

    void stop() {
        if (!running_.exchange(false)) return;
        if (thread_.joinable()) thread_.join();
        connected_.store(false, std::memory_order_release);
    }

    void switch_next() { switch_delta_.fetch_add(1, std::memory_order_acq_rel); }
    void switch_prev() { switch_delta_.fetch_sub(1, std::memory_order_acq_rel); }
    void switch_to(size_t index) { switch_index_.store(static_cast<int>(index), std::memory_order_release); }
    void request_snapshot() { snapshot_requested_.store(true, std::memory_order_release); }

    bool connected() const { return connected_.load(std::memory_order_acquire); }
    uint64_t revision() const { return revision_.load(std::memory_order_acquire); }

    SessionInfo active_session() const {
        std::lock_guard lock(mutex_);
        return active_session_;
    }

    size_t total_sessions() const {
        std::lock_guard lock(mutex_);
        return total_sessions_;
    }

    template <typename Fn>
    auto read_scene(Fn&& fn) const {
        std::lock_guard lock(mutex_);
        return fn(scene_);
    }

private:
    void notify_update(uint64_t rev) {
        revision_.store(rev, std::memory_order_release);
        UpdateCallback cb;
        {
            std::lock_guard lock(callback_mutex_);
            cb = on_update_;
        }
        if (cb) cb(rev);
    }

    void notify_write_ack(const WriteAck& ack) {
        WriteAckCallback cb;
        {
            std::lock_guard lock(callback_mutex_);
            cb = on_write_ack_;
        }
        if (cb) cb(ack);
    }

    bool send_command_line(const std::string& line) {
        std::lock_guard lock(send_mutex_);
        if (active_sock_ == INVALID_SOCKET) return false;
        const char* ptr = line.data();
        size_t remaining = line.size();
        while (remaining > 0) {
            const int sent = send(active_sock_, ptr, static_cast<int>(remaining), 0);
            if (sent <= 0) return false;
            ptr += sent;
            remaining -= static_cast<size_t>(sent);
        }
        return true;
    }

    struct DecodedMeshUpdate {
        std::string mesh_uuid;
        bool vertices_only = false;
        MeshData full_mesh;
        std::vector<float> positions_only;
    };

    void trigger_torn_recovery() {
        const auto now = std::chrono::steady_clock::now();
        if (std::chrono::duration_cast<std::chrono::milliseconds>(now - last_torn_recovery_).count() >= 500) {
            last_torn_recovery_ = now;
            request_snapshot();
        }
    }

    bool read_shm_payload(const detail::ParsedMessage& msg, size_t required_bytes, std::vector<std::byte>& out) {
        if (!msg.has_shm_region || required_bytes > msg.size) return false;
        out.resize(required_bytes);
        if (required_bytes == 0) return true;

        if (!msg.shm_name.empty() && msg.shm_name != shm_.name) {
            detail::SharedMemoryView blob;
            if (!blob.open(std::string(msg.shm_name))) return false;
            const auto* base = static_cast<const std::byte*>(blob.address) + msg.offset;
            std::memcpy(out.data(), base, required_bytes);
            return true;
        }

        if (!shm_.address) return false;
        const auto* base = static_cast<const std::byte*>(shm_.address) + msg.offset;
        std::memcpy(out.data(), base, required_bytes);
        if (msg.has_shm_generation && !shm_.verify_ring_slice(msg.offset, msg.shm_generation)) {
            trigger_torn_recovery();
            return false;
        }
        return true;
    }

    bool decode_mesh_update(const detail::ParsedMessage& msg, DecodedMeshUpdate& out) {
        if (msg.mesh_uuid.empty() || !msg.has_shm_region) return false;
        const size_t total = msg.coordinates_bytes + msg.normals_bytes + msg.indices_bytes +
                             msg.material_indices_bytes + msg.uvs_bytes + msg.triangle_loops_bytes;
        if (total > msg.size) return false;

        std::vector<std::byte> raw;
        if (!read_shm_payload(msg, total, raw)) return false;

        const std::byte* base = raw.data();
        size_t off = 0;

        MeshData mesh;
        mesh.mesh_uuid = std::string(msg.mesh_uuid);
        mesh.has_uv = msg.has_uv;

        if (msg.coordinates_bytes >= msg.vertex_count * 3 * sizeof(float)) {
            mesh.positions.resize(msg.vertex_count * 3);
            if (!mesh.positions.empty()) std::memcpy(mesh.positions.data(), base + off, msg.vertex_count * 3 * sizeof(float));
        }
        off += msg.coordinates_bytes;

        if (msg.per_corner_normals && msg.normals_bytes >= msg.index_count * 3 * sizeof(float)) {
            mesh.per_corner_normals = true;
            mesh.normals.resize(msg.index_count * 3);
            if (!mesh.normals.empty()) std::memcpy(mesh.normals.data(), base + off, msg.index_count * 3 * sizeof(float));
        } else if (msg.normals_bytes >= msg.vertex_count * 3 * sizeof(float)) {
            mesh.per_corner_normals = false;
            mesh.normals.resize(msg.vertex_count * 3);
            if (!mesh.normals.empty()) std::memcpy(mesh.normals.data(), base + off, msg.vertex_count * 3 * sizeof(float));
        }
        off += msg.normals_bytes;

        if (msg.indices_bytes >= msg.index_count * sizeof(uint32_t)) {
            mesh.indices.resize(msg.index_count);
            if (!mesh.indices.empty()) std::memcpy(mesh.indices.data(), base + off, msg.index_count * sizeof(uint32_t));
        }
        off += msg.indices_bytes;

        const size_t tri_count = msg.triangle_count ? msg.triangle_count : (msg.index_count / 3);
        if (msg.material_indices_bytes >= tri_count * sizeof(int32_t)) {
            mesh.material_indices.resize(tri_count);
            if (!mesh.material_indices.empty()) std::memcpy(mesh.material_indices.data(), base + off, tri_count * sizeof(int32_t));
        }
        off += msg.material_indices_bytes;

        if (msg.has_uv && msg.uvs_bytes >= msg.loop_count * 2 * sizeof(float)) {
            mesh.uvs.resize(msg.loop_count * 2);
            if (!mesh.uvs.empty()) std::memcpy(mesh.uvs.data(), base + off, msg.loop_count * 2 * sizeof(float));
        }
        off += msg.uvs_bytes;

        if (msg.has_uv && msg.triangle_loops_bytes >= msg.index_count * sizeof(uint32_t)) {
            mesh.triangle_loops.resize(msg.index_count);
            if (!mesh.triangle_loops.empty()) std::memcpy(mesh.triangle_loops.data(), base + off, msg.index_count * sizeof(uint32_t));
        }

        out.mesh_uuid = mesh.mesh_uuid;
        out.vertices_only = false;
        out.full_mesh = std::move(mesh);
        return true;
    }

    bool decode_mesh_vertices_update(const detail::ParsedMessage& msg, DecodedMeshUpdate& out) {
        if (msg.mesh_uuid.empty() || !msg.has_shm_region) return false;
        const size_t required = msg.vertex_count * 3 * sizeof(float);
        if (msg.coordinates_bytes > msg.size || required > msg.coordinates_bytes) return false;

        std::vector<std::byte> raw;
        if (!read_shm_payload(msg, required, raw)) return false;

        out.mesh_uuid = std::string(msg.mesh_uuid);
        out.vertices_only = true;
        out.positions_only.resize(msg.vertex_count * 3);
        if (required > 0) {
            std::memcpy(out.positions_only.data(), raw.data(), required);
        }
        return true;
    }

    void apply_message_locked(const detail::ParsedMessage& msg, bool& changed) {
        if (msg.event == "SCENE_LOADED") {
            scene_.clear_scene();
            changed = true;
        } else if (msg.event == "VIEW_UPDATE") {
            scene_.view.source = std::string(msg.source);
            scene_.view.orthographic = (msg.projection == "ORTHO");
            if (msg.has_matrix) scene_.view.matrix_world = msg.matrix_world;
            scene_.view.fov_degrees = static_cast<float>(msg.fov_degrees);
            scene_.view.lens_mm = static_cast<float>(msg.lens_mm);
            scene_.view.sensor_width_mm = static_cast<float>(msg.sensor_width_mm);
            scene_.view.ortho_scale = static_cast<float>(msg.ortho_scale);
            scene_.view.clip_start = static_cast<float>(msg.clip_start);
            scene_.view.clip_end = static_cast<float>(msg.clip_end);
            ++scene_.view_revision;
            ++scene_.revision;
            changed = true;
        } else if (msg.event == "INSTANCE_UPDATE" && !msg.object_uuid.empty() && !msg.mesh_uuid.empty()) {
            auto& inst = scene_.instances[std::string(msg.object_uuid)];
            inst.object_uuid = std::string(msg.object_uuid);
            inst.source_uuid = std::string(msg.source_uuid);
            inst.mesh_uuid = std::string(msg.mesh_uuid);
            inst.object_type = std::string(msg.object_type);
            inst.name = std::string(msg.name);
            inst.is_instance = msg.is_instance;
            if (msg.has_material_uuids) inst.material_uuids = msg.material_uuids;
            if (msg.has_matrix) inst.matrix_world = msg.matrix_world;
            ++scene_.structure_revision;
            ++scene_.transform_revision;
            ++scene_.revision;
            changed = true;
        } else if (msg.event == "OBJECT_TRANSFORM" && !msg.object_uuid.empty() && msg.has_matrix) {
            const std::string id(msg.object_uuid);
            if (auto it = scene_.instances.find(id); it != scene_.instances.end()) {
                it->second.matrix_world = msg.matrix_world;
                ++scene_.transform_revision;
                ++scene_.revision;
                changed = true;
            } else if (auto oit = scene_.scene_objects.find(id); oit != scene_.scene_objects.end()) {
                oit->second.matrix_world = msg.matrix_world;
                ++scene_.transform_revision;
                ++scene_.revision;
                changed = true;
            }
        } else if (msg.event == "OBJECT_DELETE" && !msg.object_uuid.empty()) {
            const std::string id(msg.object_uuid);
            scene_.instances.erase(id);
            scene_.scene_objects.erase(id);
            ++scene_.structure_revision;
            ++scene_.revision;
            changed = true;
        } else if (msg.event == "MESH_DELETE" && !msg.mesh_uuid.empty()) {
            scene_.meshes.erase(std::string(msg.mesh_uuid));
            ++scene_.mesh_revision;
            ++scene_.revision;
            changed = true;
        } else if (msg.event == "MATERIAL_UPDATE" && !msg.material_uuid.empty()) {
            auto& mat = scene_.materials[std::string(msg.material_uuid)];
            mat.material_uuid = std::string(msg.material_uuid);
            mat.name = std::string(msg.name);
            if (msg.has_color) mat.base_color = msg.color;
            mat.metallic = static_cast<float>(msg.metallic);
            mat.roughness = static_cast<float>(msg.roughness);
            mat.use_nodes = msg.use_nodes;
            mat.custom_properties_json = msg.custom_properties_json.empty()
                ? std::string("{}")
                : std::string(msg.custom_properties_json);
            ++scene_.material_revision;
            ++scene_.revision;
            changed = true;
        } else if (msg.event == "MATERIAL_DELETE" && !msg.material_uuid.empty()) {
            scene_.materials.erase(std::string(msg.material_uuid));
            ++scene_.material_revision;
            ++scene_.revision;
            changed = true;
        } else if (msg.event == "LIGHT_UPDATE" && !msg.object_uuid.empty()) {
            auto& l = scene_.lights[std::string(msg.object_uuid)];
            l.object_uuid = std::string(msg.object_uuid);
            l.data_uuid = std::string(msg.data_uuid);
            l.name = std::string(msg.name);
            l.light_type = std::string(msg.light_type);
            if (msg.has_color) l.color = {msg.color[0], msg.color[1], msg.color[2]};
            l.energy = static_cast<float>(msg.energy);
            if (msg.has_matrix) l.matrix_world = msg.matrix_world;
            ++scene_.light_revision;
            ++scene_.revision;
            changed = true;
        } else if (msg.event == "LIGHT_DELETE" && !msg.object_uuid.empty()) {
            scene_.lights.erase(std::string(msg.object_uuid));
            ++scene_.light_revision;
            ++scene_.revision;
            changed = true;
        } else if (msg.event == "WORLD_UPDATE") {
            scene_.world.world_uuid = std::string(msg.world_uuid);
            scene_.world.name = std::string(msg.name);
            if (msg.has_color) scene_.world.color = {msg.color[0], msg.color[1], msg.color[2]};
            scene_.world.strength = static_cast<float>(msg.strength);
            scene_.world.environment_texture = std::string(msg.environment_texture);
            ++scene_.world_revision;
            ++scene_.revision;
            changed = true;
        } else if (msg.event == "SCENE_OBJECT_UPDATE" && !msg.object_uuid.empty()) {
            auto& obj = scene_.scene_objects[std::string(msg.object_uuid)];
            obj.object_uuid = std::string(msg.object_uuid);
            obj.object_type = std::string(msg.object_type);
            obj.name = std::string(msg.name);
            obj.data_uuid = std::string(msg.data_uuid);
            if (msg.has_matrix) obj.matrix_world = msg.matrix_world;
            ++scene_.structure_revision;
            ++scene_.revision;
            changed = true;
        } else if (msg.event == "FRAME_CHANGE") {
            scene_.frame = msg.frame;
            ++scene_.revision;
            changed = true;
        }
    }

    struct BatchItem {
        bool is_mesh = false;
        detail::ParsedMessage msg{};
        DecodedMeshUpdate mesh{};
    };

    void process_message_batch(const std::vector<std::string_view>& lines, SOCKET sock) {
        if (lines.empty()) return;

        std::vector<BatchItem> batch;
        batch.reserve(lines.size());
        std::vector<WriteAck> acks;

        // Parse JSON and copy shared-memory payloads OUTSIDE scene mutex.
        for (std::string_view line : lines) {
            detail::ParsedMessage msg{};
            const char* p = line.data();
            const char* end = line.data() + line.size();
            detail::parse_json_object(p, end, msg);
            if (msg.event.empty()) continue;

            if (msg.event == "READY") {
                if (!msg.shared_memory.empty()) shm_.open(std::string(msg.shared_memory));
                {
                    std::lock_guard lock(mutex_);
                    scene_.protocol_version = msg.protocol_version;
                }
                const char req[] = "{\"event\":\"REQUEST_SNAPSHOT\"}\n";
                send(sock, req, static_cast<int>(sizeof(req) - 1), 0);
                continue;
            }
            if (msg.event == "WRITE_ACK") {
                WriteAck ack;
                ack.request_id = std::string(msg.request_id);
                ack.command = std::string(msg.command);
                ack.uuid = std::string(msg.uuid);
                ack.error = detail::json_unescape(msg.error);
                ack.result_json = std::string(msg.result_json);
                ack.stdout_text = detail::json_unescape(msg.stdout_text);
                ack.ok = msg.ok;
                acks.push_back(std::move(ack));
                continue;
            }
            if (msg.event == "MESH_UPDATE") {
                BatchItem item{};
                item.is_mesh = true;
                if (decode_mesh_update(msg, item.mesh)) {
                    batch.push_back(std::move(item));
                }
                continue;
            }
            if (msg.event == "MESH_VERTICES_UPDATE") {
                BatchItem item{};
                item.is_mesh = true;
                if (decode_mesh_vertices_update(msg, item.mesh)) {
                    batch.push_back(std::move(item));
                }
                continue;
            }
            BatchItem item{};
            item.is_mesh = false;
            item.msg = std::move(msg);
            batch.push_back(std::move(item));
        }

        for (const auto& ack : acks) {
            notify_write_ack(ack);
        }

        if (batch.empty()) return;

        // Apply the entire batch under a single lock acquisition.
        bool changed = false;
        uint64_t rev = 0;
        {
            std::lock_guard lock(mutex_);
            for (auto& item : batch) {
                if (item.is_mesh) {
                    if (item.mesh.vertices_only) {
                        auto it = scene_.meshes.find(item.mesh.mesh_uuid);
                        if (it != scene_.meshes.end()) {
                            it->second.positions = std::move(item.mesh.positions_only);
                            ++it->second.vertex_revision;
                            ++scene_.mesh_revision;
                            ++scene_.revision;
                            changed = true;
                        }
                    } else {
                        auto& dst = scene_.meshes[item.mesh.mesh_uuid];
                        item.mesh.full_mesh.vertex_revision = dst.vertex_revision + 1;
                        item.mesh.full_mesh.topology_revision = dst.topology_revision + 1;
                        dst = std::move(item.mesh.full_mesh);
                        ++scene_.mesh_revision;
                        ++scene_.revision;
                        changed = true;
                    }
                } else {
                    apply_message_locked(item.msg, changed);
                }
            }
            if (changed) rev = scene_.revision;
        }
        if (changed) notify_update(rev);
    }

    void receive_loop() {
        uint32_t preferred_pid = 0;
        while (running_.load(std::memory_order_acquire)) {
            auto sessions = discover_sessions();
            SessionInfo target{};
            const int delta = switch_delta_.exchange(0, std::memory_order_acq_rel);
            const int explicit_idx = switch_index_.exchange(-1, std::memory_order_acq_rel);

            if (pinned_port_ != 0) {
                target.host = "127.0.0.1";
                target.port = pinned_port_;
                for (const auto& s : sessions) {
                    if (s.port == pinned_port_) {
                        target = s;
                        break;
                    }
                }
            } else if (!sessions.empty()) {
                size_t cur = 0;
                bool found = false;
                for (size_t i = 0; i < sessions.size(); ++i) {
                    if (sessions[i].pid == preferred_pid) {
                        cur = i;
                        found = true;
                        break;
                    }
                }
                size_t idx = 0;
                if (explicit_idx >= 0 && static_cast<size_t>(explicit_idx) < sessions.size()) {
                    idx = static_cast<size_t>(explicit_idx);
                } else if (delta != 0) {
                    const ptrdiff_t n = static_cast<ptrdiff_t>(sessions.size());
                    const ptrdiff_t base = found ? static_cast<ptrdiff_t>(cur) : 0;
                    idx = static_cast<size_t>(((base + delta) % n + n) % n);
                } else {
                    idx = found ? cur : 0;
                }
                target = sessions[idx];
                preferred_pid = target.pid;
            } else {
                target.host = "127.0.0.1";
                target.port = 8765;
                preferred_pid = 0;
            }

            {
                std::lock_guard lock(mutex_);
                active_session_ = target;
                total_sessions_ = sessions.size();
            }

            SOCKET sock = ::socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
            if (sock == INVALID_SOCKET) return;
            sockaddr_in addr{};
            addr.sin_family = AF_INET;
            addr.sin_port = htons(target.port);
            inet_pton(AF_INET, target.host.empty() ? "127.0.0.1" : target.host.c_str(), &addr.sin_addr);

            if (connect(sock, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) != 0) {
                closesocket(sock);
                preferred_pid = 0;
                std::this_thread::sleep_for(std::chrono::milliseconds(300));
                continue;
            }
            BOOL nodelay = TRUE;
            setsockopt(sock, IPPROTO_TCP, TCP_NODELAY, reinterpret_cast<const char*>(&nodelay), sizeof(nodelay));
            DWORD timeout_ms = 200;
            setsockopt(sock, SOL_SOCKET, SO_RCVTIMEO, reinterpret_cast<const char*>(&timeout_ms), sizeof(timeout_ms));
            {
                std::lock_guard lock(send_mutex_);
                active_sock_ = sock;
            }
            connected_.store(true, std::memory_order_release);

            std::string pending;
            std::array<char, 65536> buf{};
            bool switching = false;
            while (running_.load(std::memory_order_acquire)) {
                if (pinned_port_ == 0 &&
                    (switch_delta_.load(std::memory_order_acquire) != 0 ||
                     switch_index_.load(std::memory_order_acquire) >= 0)) {
                    switching = true;
                    break;
                }
                if (snapshot_requested_.exchange(false, std::memory_order_acq_rel)) {
                    send_command_line("{\"event\":\"REQUEST_SNAPSHOT\"}\n");
                }
                const int n = recv(sock, buf.data(), static_cast<int>(buf.size()), 0);
                if (n == SOCKET_ERROR && WSAGetLastError() == WSAETIMEDOUT) continue;
                if (n <= 0) break;
                pending.append(buf.data(), static_cast<size_t>(n));
                std::vector<std::string_view> lines;
                size_t start = 0;
                size_t nl = 0;
                while ((nl = pending.find('\n', start)) != std::string::npos) {
                    if (nl > start) {
                        lines.emplace_back(pending.data() + start, nl - start);
                    }
                    start = nl + 1;
                }
                if (!lines.empty()) {
                    process_message_batch(lines, sock);
                }
                if (start > 0) pending.erase(0, start);
            }

            connected_.store(false, std::memory_order_release);
            {
                std::lock_guard lock(send_mutex_);
                active_sock_ = INVALID_SOCKET;
            }
            shm_.close();
            closesocket(sock);
            uint64_t rev = 0;
            {
                std::lock_guard lock(mutex_);
                scene_.clear_scene();
                rev = scene_.revision;
            }
            notify_update(rev);
            if (!switching) {
                preferred_pid = 0;
                std::this_thread::sleep_for(std::chrono::milliseconds(200));
            }
        }
    }

    bool wsa_ok_ = false;
    uint16_t pinned_port_ = 0;
    std::atomic<bool> running_{false};
    std::atomic<bool> connected_{false};
    std::atomic<uint64_t> revision_{0};
    std::atomic<int> switch_delta_{0};
    std::atomic<int> switch_index_{-1};
    std::atomic<bool> snapshot_requested_{false};
    std::thread thread_;
    mutable std::mutex mutex_;
    SceneState scene_;
    SessionInfo active_session_;
    size_t total_sessions_ = 0;
    detail::SharedMemoryView shm_;
    detail::SharedMemoryWriter write_shm_;
    std::chrono::steady_clock::time_point last_torn_recovery_{};
    std::mutex send_mutex_;
    SOCKET active_sock_ = INVALID_SOCKET;
    std::mutex callback_mutex_;
    UpdateCallback on_update_;
    WriteAckCallback on_write_ack_;
};

} // namespace adlivelink
