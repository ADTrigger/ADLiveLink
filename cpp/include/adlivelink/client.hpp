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
#include <cmath>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <functional>
#include <iomanip>
#include <iterator>
#include <list>
#include <limits>
#include <locale>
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

struct UVLayerData {
    std::string name;
    bool active = false;
    bool active_render = false;
    std::vector<float> uvs; // L * 2 (u, v)
};

struct ColorAttributeData {
    std::string name;
    std::string domain;     // "POINT" (V * 4) or "CORNER" (L * 4)
    std::string data_type;  // "FLOAT_COLOR" or "BYTE_COLOR"
    bool active = false;
    bool active_render = false;
    std::vector<float> values; // count * 4 (RGBA)
};

struct VertexGroupWeights {
    std::vector<std::string> group_names;
    std::vector<uint32_t> offsets;        // V + 1 (CSR row offsets)
    std::vector<float> weights;           // N (non-zero weights)
    std::vector<uint16_t> group_indices;  // N (indices into group_names)
};

struct GenericAttributeData {
    std::string name;
    std::string domain;     // "POINT" (V), "CORNER" (L), or "FACE" (remapped to T triangles)
    std::string data_type;  // "FLOAT", "FLOAT2", "FLOAT_VECTOR", "QUATERNION", "INT", "BOOLEAN"
    uint32_t components = 1;
    uint32_t count = 0;
    std::vector<float> float_values;  // count * components (for FLOAT / FLOAT2 / FLOAT_VECTOR / QUATERNION)
    std::vector<int32_t> int_values;  // count * components (for INT / BOOLEAN)
};

struct MeshData {
    std::string mesh_uuid;
    std::vector<float> positions;        // V * 3 (x, y, z)
    std::vector<float> normals;          // V * 3 (vertex) or I * 3 (per_corner_normals)
    bool per_corner_normals = false;
    std::vector<uint32_t> indices;       // T * 3 (pre-triangulated vertex indices)
    std::vector<int32_t> material_indices; // T (per-triangle material slot index)
    std::vector<float> uvs;              // L * 2 (u, v) active UV layer when has_uv == true
    std::vector<uint32_t> triangle_loops; // T * 3 (loop index per triangle corner) when has_uv, CORNER colors, or CORNER generic attrs
    bool has_uv = false;
    std::string active_uv_layer;
    std::vector<UVLayerData> uv_layers;
    std::string active_color_attribute;
    std::vector<ColorAttributeData> color_attributes;
    VertexGroupWeights vertex_weights;
    std::vector<uint32_t> prim_quads; // T * 4 CCW quad vertex indices per triangle (v3 == 0xFFFFFFFFu if non-quad)
    bool has_tangents = false;
    std::vector<float> tangents;      // L * 4 (tx, ty, tz, bitangent_sign) when has_tangents == true
    std::vector<GenericAttributeData> generic_attributes;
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
    uint32_t visibility_flags = 0x3Fu;       // bit0=CAM, bit1=DIFF, bit2=GLOSSY, bit3=TRANS, bit4=VOL, bit5=SHADOW
    bool is_shadow_catcher = false;
    bool is_holdout = false;
    bool visible_viewport = true;
    bool visible_render = true;
    std::vector<std::string> material_uuids; // Empty string represents an unassigned slot
    std::vector<std::string> collections;    // Blender collection names containing this object
    Mat4 matrix_world = identity_mat4();
};

struct MaterialTextureRef {
    std::string node_name;
    std::string image_uuid;
    std::string image_name;
    std::string colorspace;
    std::string projection = "FLAT";
    std::string extension = "REPEAT";
};

struct MaterialData {
    std::string material_uuid;
    std::string name;
    Vec4 base_color{0.8f, 0.8f, 0.8f, 1.0f};
    float metallic = 0.0f;
    float roughness = 0.5f;
    bool use_nodes = false;
    std::string surface_render_method = "DITHERED";
    bool use_backface_culling = false;
    std::string displacement_method = "BUMP";
    int pass_index = 0;
    std::vector<MaterialTextureRef> textures;
    std::string custom_properties_json; // Raw JSON object string (e.g. "{}" or "{\"adev_mat\":...}")
};

struct MaterialTreeData {
    std::string material_uuid;
    std::string name;
    bool use_nodes = false;
    std::string surface_render_method = "DITHERED";
    bool use_backface_culling = false;
    std::string displacement_method = "BUMP";
    std::string nodes_json = "[]";
    std::string links_json = "[]";
};

struct ImageData {
    std::string image_uuid;
    std::string name;
    std::string filepath;
    std::string filepath_raw;
    std::string source = "FILE";
    std::string file_format;
    int width = 0;
    int height = 0;
    int channels = 4;
    bool is_float = false;
    bool packed = false;
    std::string colorspace;
    std::string alpha_mode = "STRAIGHT";
};

struct BoneData {
    std::string name;
    std::string parent; // empty if root bone
    bool use_deform = true;
    Vec3 head{0.0f, 0.0f, 0.0f};
    Vec3 tail{0.0f, 0.0f, 0.0f};
    Mat4 rest_matrix = identity_mat4();
    Mat4 pose_matrix = identity_mat4();
};

struct ArmatureData {
    std::string object_uuid;
    std::string data_uuid;
    std::string name;
    Mat4 matrix_world = identity_mat4();
    std::vector<BoneData> bones;
};

struct NodeEditorContext {
    std::string tree_type;
    std::string tree_name;
    std::string active_node;
    std::vector<std::string> selected_nodes;
};

struct UIContextData {
    std::string mode = "OBJECT";
    std::string workspace;
    std::string active_object_uuid;
    std::string active_object_name;
    std::vector<std::string> selected_object_uuids;
    int active_material_index = -1;
    std::string active_material_uuid;
    std::string active_modifier;
    std::string active_shape_key;
    std::string active_vertex_group;
    std::string active_uv_layer;
    std::string active_color_attribute;
    std::string active_bone;
    std::vector<std::string> selected_bones;
    std::vector<std::string> properties_tabs;
    bool has_node_editor = false;
    NodeEditorContext node_editor;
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

struct AppMessage {
    std::string channel;
    std::string payload_json; // Raw JSON string of the "payload" field (or decoded UTF-8 JSON from shared_memory)
    std::string request_id;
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

struct ModifierData {
    int index = 0;
    std::string name;
    std::string type;
    bool show_viewport = true;
    bool show_render = true;
    bool show_in_editmode = true;
    bool show_on_cage = false;
    bool is_active = false;
    std::string node_group_uuid;
    std::string node_group_name;
    std::string properties_json;   // Raw JSON object string (e.g. "{\"levels\":2}")
    std::string node_inputs_json;  // Raw JSON array string for Geometry Nodes inputs
};

struct ModifierWrite {
    std::string object_uuid;
    std::string action = "UPDATE"; // ADD / REMOVE / MOVE / UPDATE
    std::optional<std::string> name;
    std::optional<std::string> new_name;
    std::optional<std::string> modifier_type;
    std::optional<int> index;
    std::optional<int> from_index;
    std::optional<int> to_index;
    std::optional<bool> show_viewport;
    std::optional<bool> show_render;
    std::optional<bool> show_in_editmode;
    std::optional<bool> show_on_cage;
    std::optional<bool> is_active;
    std::string properties_json;   // Optional raw JSON object string
    std::string node_inputs_json;  // Optional raw JSON object or array string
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
    float exposure = 0.0f;
    bool normalize = true;
    bool use_shadow = true;
    bool use_custom_distance = false;
    float cutoff_distance = 40.0f;
    bool use_soft_falloff = false;
    float diffuse_factor = 1.0f;
    float specular_factor = 1.0f;
    float transmission_factor = 1.0f;
    float volume_factor = 1.0f;
    float shadow_soft_size = 0.1f;
    float angle = 0.00918f;
    float spot_size = 0.785398f;
    float spot_blend = 0.15f;
    std::string shape = "SQUARE";
    float size = 1.0f;
    float size_y = 1.0f;
    float spread = 3.14159265f;
    bool is_portal = false;
    bool visible_viewport = true;
    bool visible_render = true;
    std::string light_link_mode = "ALL";
    std::vector<std::string> light_link_uuids;
    std::string shadow_link_mode = "ALL";
    std::vector<std::string> shadow_link_uuids;
    Mat4 matrix_world = identity_mat4();
};

struct WorldData {
    std::string world_uuid;
    std::string name;
    Vec3 color{0.05f, 0.05f, 0.05f};
    float strength = 1.0f;
    std::string environment_texture;
    std::string environment_image_uuid;
    std::string environment_projection = "EQUIRECTANGULAR";
    Vec3 environment_rotation{0.0f, 0.0f, 0.0f};
    Vec3 environment_scale{1.0f, 1.0f, 1.0f};
    bool has_camera_bg = false;
    Vec3 camera_bg_color{0.05f, 0.05f, 0.05f};
    float camera_bg_strength = 1.0f;
};

struct CameraDofData {
    bool use_dof = false;
    float focus_distance = 10.0f;
    float aperture_fstop = 2.8f;
    int aperture_blades = 0;
    float aperture_rotation = 0.0f;
    float aperture_ratio = 1.0f;
};

struct CameraData {
    std::string camera_type = "PERSP";
    float lens_mm = 50.0f;
    float sensor_width_mm = 36.0f;
    float sensor_height_mm = 24.0f;
    std::string sensor_fit = "AUTO";
    float shift_x = 0.0f;
    float shift_y = 0.0f;
    float ortho_scale = 10.0f;
    float clip_start = 0.01f;
    float clip_end = 1000.0f;
    CameraDofData dof{};
};

struct SceneObjectData {
    std::string object_uuid;
    std::string object_type;
    std::string name;
    std::string data_uuid;
    Mat4 matrix_world = identity_mat4();
    bool has_camera = false;
    CameraData camera{};
};

struct ViewState {
    std::string source;
    bool orthographic = false;
    Mat4 matrix_world = identity_mat4();
    Mat4 projection_matrix = identity_mat4();
    bool has_projection_matrix = false;
    float fov_degrees = 45.0f;
    float lens_mm = 50.0f;
    float sensor_width_mm = 36.0f;
    float sensor_height_mm = 24.0f;
    std::string sensor_fit = "AUTO";
    float shift_x = 0.0f;
    float shift_y = 0.0f;
    float ortho_scale = 10.0f;
    float clip_start = 0.01f;
    float clip_end = 1000.0f;
    CameraDofData dof{};
};

struct SceneInfo {
    std::string scene_uuid;
    std::string name;
    int fps = 24;
    double fps_base = 1.0;
    double effective_fps = 24.0;
    int frame_current = 1;
    double frame_subframe = 0.0;
    int frame_start = 1;
    int frame_end = 250;
    int frame_step = 1;
    int frame_count = 250;
    double duration_seconds = 250.0 / 24.0;
    bool use_preview_range = false;
    int frame_preview_start = 1;
    int frame_preview_end = 250;
    int resolution_x = 1920;
    int resolution_y = 1080;
    int resolution_percentage = 100;
    float pixel_aspect_x = 1.0f;
    float pixel_aspect_y = 1.0f;
    std::string render_engine;
    std::string active_camera_uuid;
    std::string unit_system = "METRIC";
    float unit_scale_length = 1.0f;
    std::string view_transform;
    std::string look;
    float exposure = 0.0f;
    float gamma = 1.0f;
    bool use_motion_blur = false;
    float motion_blur_shutter = 0.5f;
    std::string motion_blur_position = "CENTER";
    std::string custom_properties_json;

    int effective_resolution_x() const noexcept {
        return std::max(1, (resolution_x * resolution_percentage) / 100);
    }

    int effective_resolution_y() const noexcept {
        return std::max(1, (resolution_y * resolution_percentage) / 100);
    }
};

struct SceneState {
    std::unordered_map<std::string, MeshData> meshes;
    std::unordered_map<std::string, InstanceData> instances;
    std::unordered_map<std::string, MaterialData> materials;
    std::unordered_map<std::string, MaterialTreeData> material_trees;
    std::unordered_map<std::string, ImageData> images;
    std::unordered_map<std::string, LightData> lights;
    std::unordered_map<std::string, ArmatureData> armatures;
    std::unordered_map<std::string, SceneObjectData> scene_objects;
    std::unordered_map<std::string, std::vector<ModifierData>> modifiers;
    WorldData world;
    ViewState view;
    SceneInfo scene_info;
    UIContextData ui_context;
    int frame = 0;
    int protocol_version = 0;
    std::vector<std::string> capabilities;
    uint64_t revision = 0;

    bool has_capability(std::string_view cap) const {
        for (const auto& c : capabilities) {
            if (c == cap) return true;
        }
        return false;
    }
    uint64_t view_revision = 0;
    uint64_t transform_revision = 0;
    uint64_t mesh_revision = 0;
    uint64_t material_revision = 0;
    uint64_t material_tree_revision = 0;
    uint64_t image_revision = 0;
    uint64_t light_revision = 0;
    uint64_t armature_revision = 0;
    uint64_t world_revision = 0;
    uint64_t scene_info_revision = 0;
    uint64_t modifier_revision = 0;
    uint64_t ui_context_revision = 0;
    uint64_t structure_revision = 0;

    // reset_connection_info should be true only when the TCP session is closing (disconnect):
    // a SCENE_LOADED event reuses the same TCP connection and does NOT send a new READY, so
    // connection-level capabilities/protocol_version must survive scene reloads.
    void clear_scene(bool reset_connection_info = false) {
        meshes.clear();
        instances.clear();
        materials.clear();
        material_trees.clear();
        images.clear();
        lights.clear();
        armatures.clear();
        scene_objects.clear();
        modifiers.clear();
        world = WorldData{};
        view = ViewState{};
        ui_context = UIContextData{};
        scene_info = SceneInfo{};
        frame = 0;
        if (reset_connection_info) {
            protocol_version = 0;
            capabilities.clear();
        }
        ++revision;
        ++view_revision;
        ++transform_revision;
        ++mesh_revision;
        ++material_revision;
        ++material_tree_revision;
        ++image_revision;
        ++light_revision;
        ++armature_revision;
        ++world_revision;
        ++scene_info_revision;
        ++modifier_revision;
        ++ui_context_revision;
        ++structure_revision;
    }
};

namespace detail {

inline void skip_ws(const char*& p, const char* end) {
    while (p < end && (*p == ' ' || *p == '\t' || *p == '\r' || *p == '\n')) ++p;
}

inline bool range_fits(uint64_t offset, uint64_t count, uint64_t limit) noexcept {
    return offset <= limit && count <= limit - offset;
}

inline bool size_value_fits(double num) noexcept {
    if (!std::isfinite(num) || num < 0.0) return false;
    if constexpr (std::numeric_limits<size_t>::digits >= 64) {
        return num < 18446744073709551616.0; // 2^64
    } else {
        return num < 4294967296.0; // 2^32
    }
}

inline bool is_json_hex(char ch) noexcept {
    return (ch >= '0' && ch <= '9') || (ch >= 'a' && ch <= 'f') || (ch >= 'A' && ch <= 'F');
}

inline bool read_json_string(const char*& p, const char* end, std::string_view& out) {
    if (p >= end || *p != '"') return false;
    ++p;
    const char* start = p;
    while (p < end) {
        const unsigned char c = static_cast<unsigned char>(*p);
        if (c == '"') {
            out = std::string_view(start, static_cast<size_t>(p - start));
            ++p;
            return true;
        }
        if (c < 0x20) return false;
        if (c == '\\') {
            if (p + 1 >= end) return false;
            const char esc = p[1];
            if (esc == 'u') {
                if (end - p < 6) return false;
                for (int k = 2; k < 6; ++k) {
                    if (!is_json_hex(p[k])) return false;
                }
                p += 6;
                continue;
            }
            if (esc != '"' && esc != '\\' && esc != '/' && esc != 'b' &&
                esc != 'f' && esc != 'n' && esc != 'r' && esc != 't') {
                return false;
            }
            p += 2;
            continue;
        }
        ++p;
    }
    return false;
}

inline bool parse_json_number(const char*& p, const char* end, double& out) {
    skip_ws(p, end);
    const char* start = p;
    if (p < end && *p == '-') ++p;
    if (p >= end) return false;
    if (*p == '0') {
        ++p;
        if (p < end && *p >= '0' && *p <= '9') return false; // leading zero
    } else if (*p >= '1' && *p <= '9') {
        while (p < end && *p >= '0' && *p <= '9') ++p;
    } else {
        return false;
    }
    if (p < end && *p == '.') {
        ++p;
        if (p >= end || *p < '0' || *p > '9') return false;
        while (p < end && *p >= '0' && *p <= '9') ++p;
    }
    if (p < end && (*p == 'e' || *p == 'E')) {
        ++p;
        if (p < end && (*p == '+' || *p == '-')) ++p;
        if (p >= end || *p < '0' || *p > '9') return false;
        while (p < end && *p >= '0' && *p <= '9') ++p;
    }
    const size_t len = static_cast<size_t>(p - start);
    char local_buf[128];
    std::string heap_buf;
    const char* num_str = local_buf;
    if (len >= sizeof(local_buf)) {
        heap_buf.assign(start, len);
        num_str = heap_buf.c_str();
    } else {
        std::memcpy(local_buf, start, len);
        local_buf[len] = '\0';
    }
    char* next = nullptr;
    const double value = std::strtod(num_str, &next);
    const char* expected_end = (len >= sizeof(local_buf)) ? (num_str + len) : (local_buf + len);
    if (next != expected_end || !std::isfinite(value)) {
        p = start;
        return false;
    }
    out = value;
    return true;
}

inline bool parse_json_bool(const char*& p, const char* end, bool& out) {
    skip_ws(p, end);
    if (end - p >= 4 && std::memcmp(p, "true", 4) == 0) {
        p += 4;
        out = true;
        return true;
    }
    if (end - p >= 5 && std::memcmp(p, "false", 5) == 0) {
        p += 5;
        out = false;
        return true;
    }
    return false;
}

inline constexpr unsigned MAX_JSON_DEPTH = 64;

inline bool skip_json_value_impl(const char*& p, const char* end, unsigned depth) {
    if (depth > MAX_JSON_DEPTH) return false;
    skip_ws(p, end);
    if (p >= end) return false;
    if (*p == '"') {
        std::string_view dummy;
        return read_json_string(p, end, dummy);
    }
    if (*p == '{') {
        if (depth >= MAX_JSON_DEPTH) return false;
        ++p;
        skip_ws(p, end);
        if (p < end && *p == '}') { ++p; return true; }
        while (p < end) {
            skip_ws(p, end);
            std::string_view key;
            if (!read_json_string(p, end, key)) return false;
            skip_ws(p, end);
            if (p >= end || *p != ':') return false;
            ++p;
            if (!skip_json_value_impl(p, end, depth + 1)) return false;
            skip_ws(p, end);
            if (p < end && *p == ',') {
                ++p;
                skip_ws(p, end);
                if (p >= end || *p == '}') return false;
                continue;
            }
            if (p < end && *p == '}') { ++p; return true; }
            return false;
        }
        return false;
    }
    if (*p == '[') {
        if (depth >= MAX_JSON_DEPTH) return false;
        ++p;
        skip_ws(p, end);
        if (p < end && *p == ']') { ++p; return true; }
        while (p < end) {
            if (!skip_json_value_impl(p, end, depth + 1)) return false;
            skip_ws(p, end);
            if (p < end && *p == ',') {
                ++p;
                skip_ws(p, end);
                if (p >= end || *p == ']') return false;
                continue;
            }
            if (p < end && *p == ']') { ++p; return true; }
            return false;
        }
        return false;
    }
    if (*p == 't' || *p == 'f') {
        bool val = false;
        return parse_json_bool(p, end, val);
    }
    if (*p == 'n') {
        if (end - p < 4 || std::memcmp(p, "null", 4) != 0) return false;
        p += 4;
        return true;
    }
    if (*p == '-' || (*p >= '0' && *p <= '9')) {
        double num = 0.0;
        return parse_json_number(p, end, num);
    }
    return false;
}

inline bool skip_json_value(const char*& p, const char* end) {
    const char* start = p;
    if (skip_json_value_impl(p, end, 0)) return true;
    // Guarantee forward progress for legacy callers that ignore the return value.
    skip_ws(start, end);
    if (start < end) ++start;
    if (p < start) p = start;
    return false;
}

inline bool read_json_mat4(const char*& p, const char* end, Mat4& out) {
    if (p >= end || *p != '[') return false;
    ++p;
    int idx = 0;
    while (p < end) {
        double value = 0.0;
        if (!parse_json_number(p, end, value)) return false;
        if (idx >= 16) return false;
        out[static_cast<size_t>(idx)] = static_cast<float>(value);
        ++idx;
        skip_ws(p, end);
        if (p < end && *p == ',') { ++p; continue; }
        if (p < end && *p == ']') { ++p; return idx == 16; }
        return false;
    }
    return false;
}

inline bool read_json_vec4(const char*& p, const char* end, Vec4& out) {
    if (p >= end || *p != '[') return false;
    ++p;
    out = {0.0f, 0.0f, 0.0f, 1.0f};
    int idx = 0;
    while (p < end) {
        double value = 0.0;
        if (!parse_json_number(p, end, value)) return false;
        if (idx >= 4) return false;
        out[static_cast<size_t>(idx)] = static_cast<float>(value);
        ++idx;
        skip_ws(p, end);
        if (p < end && *p == ',') { ++p; continue; }
        if (p < end && *p == ']') { ++p; return idx >= 3; }
        return false;
    }
    return false;
}

inline bool read_json_vec3(const char*& p, const char* end, Vec3& out) {
    if (p >= end || *p != '[') return false;
    ++p;
    out = {0.0f, 0.0f, 0.0f};
    int idx = 0;
    while (p < end) {
        double value = 0.0;
        if (!parse_json_number(p, end, value)) return false;
        if (idx >= 3) return false;
        out[static_cast<size_t>(idx)] = static_cast<float>(value);
        ++idx;
        skip_ws(p, end);
        if (p < end && *p == ',') { ++p; continue; }
        if (p < end && *p == ']') { ++p; return idx == 3; }
        return false;
    }
    return false;
}

inline std::string json_unescape(std::string_view in);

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
            out.emplace_back(json_unescape(val));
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

inline std::string strip_json_newlines(std::string_view in) {
    if (in.find('\n') == std::string_view::npos && in.find('\r') == std::string_view::npos) {
        return std::string(in);
    }
    std::string out;
    out.reserve(in.size());
    bool in_string = false;
    bool escaped = false;
    for (char c : in) {
        if (in_string) {
            if (escaped) {
                out.push_back(c);
                escaped = false;
            } else if (c == '\\') {
                out.push_back(c);
                escaped = true;
            } else if (c == '"') {
                out.push_back(c);
                in_string = false;
            } else if (c == '\n') {
                out += "\\n";
            } else if (c == '\r') {
                out += "\\r";
            } else {
                out.push_back(c);
            }
        } else {
            if (c == '"') {
                in_string = true;
                out.push_back(c);
            } else if (c == '\n' || c == '\r') {
                continue;
            } else {
                out.push_back(c);
            }
        }
    }
    return out;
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
                auto parse_hex4 = [](const char* s, unsigned& out_val) -> bool {
                    unsigned v = 0;
                    for (int k = 0; k < 4; ++k) {
                        const char ch = s[k];
                        v <<= 4;
                        if (ch >= '0' && ch <= '9') v |= static_cast<unsigned>(ch - '0');
                        else if (ch >= 'a' && ch <= 'f') v |= static_cast<unsigned>(ch - 'a' + 10);
                        else if (ch >= 'A' && ch <= 'F') v |= static_cast<unsigned>(ch - 'A' + 10);
                        else return false;
                    }
                    out_val = v;
                    return true;
                };
                unsigned cp = 0;
                if (i + 4 < in.size() && parse_hex4(in.data() + i + 1, cp)) {
                    i += 4;
                    if (cp >= 0xD800 && cp <= 0xDBFF && i + 6 < in.size() &&
                        in[i + 1] == '\\' && in[i + 2] == 'u') {
                        unsigned lo = 0;
                        if (parse_hex4(in.data() + i + 3, lo) && lo >= 0xDC00 && lo <= 0xDFFF) {
                            i += 6;
                            cp = 0x10000u + (((cp - 0xD800u) << 10) | (lo - 0xDC00u));
                        }
                    }
                    if (cp < 0x80) {
                        out.push_back(static_cast<char>(cp));
                    } else if (cp >= 0xD800 && cp <= 0xDFFF) {
                        // Unpaired UTF-16 surrogate: emit U+FFFD instead of invalid UTF-8.
                        out.push_back(static_cast<char>(0xEF));
                        out.push_back(static_cast<char>(0xBF));
                        out.push_back(static_cast<char>(0xBD));
                    } else if (cp < 0x800) {
                        out.push_back(static_cast<char>(0xC0 | (cp >> 6)));
                        out.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
                    } else if (cp < 0x10000) {
                        out.push_back(static_cast<char>(0xE0 | (cp >> 12)));
                        out.push_back(static_cast<char>(0x80 | ((cp >> 6) & 0x3F)));
                        out.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
                    } else if (cp <= 0x10FFFF) {
                        out.push_back(static_cast<char>(0xF0 | (cp >> 18)));
                        out.push_back(static_cast<char>(0x80 | ((cp >> 12) & 0x3F)));
                        out.push_back(static_cast<char>(0x80 | ((cp >> 6) & 0x3F)));
                        out.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
                    }
                } else {
                    out.push_back('\\');
                    out.push_back('u');
                }
                break;
            }
            default: out.push_back(n); break;
        }
    }
    return out;
}

inline std::ostringstream make_json_ostream() {
    std::ostringstream oss;
    oss.imbue(std::locale::classic());
    oss << std::setprecision(std::numeric_limits<float>::max_digits10);
    return oss;
}

inline std::string format_json_float(float v) {
    if (!std::isfinite(v)) return "0";
    auto oss = make_json_ostream();
    oss << v;
    return oss.str();
}

inline void write_json_mat4(std::ostringstream& oss, const Mat4& m) {
    oss << "[";
    for (size_t i = 0; i < 16; ++i) {
        if (i > 0) oss << ",";
        oss << format_json_float(m[i]);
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
    static constexpr size_t RING_SIZE = 32 * 1024 * 1024;
    struct InflightRange {
        size_t start = 0;
        size_t end = 0;
        std::chrono::steady_clock::time_point deadline{};
    };
    HANDLE handle = nullptr;
    void* address = nullptr;
    size_t total_size = 0;
    size_t write_offset = 0;
    uint64_t sequence = 0;
    std::string name;
    std::unordered_map<std::string, InflightRange> inflight;
    std::mutex mutex;

    ~SharedMemoryWriter() { close(); }

    void close() {
        std::lock_guard lock(mutex);
        inflight.clear();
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

    void release_inflight(const std::string& request_id) {
        if (request_id.empty()) return;
        std::lock_guard lock(mutex);
        inflight.erase(request_id);
    }

    void clear_inflight() {
        std::lock_guard lock(mutex);
        inflight.clear();
    }

    bool ensure_open_locked(size_t min_size) {
        if (address && total_size >= min_size) return true;
        if (address) {
            UnmapViewOfFile(address);
            address = nullptr;
        }
        if (handle) {
            CloseHandle(handle);
            handle = nullptr;
        }
        inflight.clear();
        const size_t alloc_size = std::max(min_size, RING_SIZE);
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

    bool write_guarded(
        const std::string& request_id,
        const void* data,
        size_t size,
        std::string& out_name,
        size_t& out_offset,
        size_t& out_total_size
    ) {
        std::lock_guard lock(mutex);
        if (!ensure_open_locked(RING_SIZE)) return false;
        const size_t aligned = (size + ALIGNMENT - 1) & ~(ALIGNMENT - 1);
        if (aligned > total_size) return false;
        const auto now = std::chrono::steady_clock::now();
        for (auto it = inflight.begin(); it != inflight.end();) {
            if (it->second.deadline <= now) {
                it = inflight.erase(it);
            } else {
                ++it;
            }
        }
        size_t candidate = write_offset;
        if (candidate + aligned > total_size) candidate = 0;
        const size_t candidate_end = candidate + aligned;
        for (const auto& [rid, range] : inflight) {
            (void)rid;
            if (!(candidate_end <= range.start || candidate >= range.end)) {
                return false;
            }
        }
        out_offset = candidate;
        write_offset = candidate_end;
        if (size > 0 && data != nullptr) {
            std::memcpy(static_cast<std::byte*>(address) + out_offset, data, size);
        }
        if (!request_id.empty()) {
            inflight[request_id] = InflightRange{candidate, candidate_end, now + std::chrono::seconds(10)};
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
    size_t mapped_size = 0;

    SharedMemoryView() = default;
    SharedMemoryView(const SharedMemoryView&) = delete;
    SharedMemoryView& operator=(const SharedMemoryView&) = delete;
    SharedMemoryView(SharedMemoryView&& other) noexcept
        : handle(other.handle), address(other.address), name(std::move(other.name)), mapped_size(other.mapped_size) {
        other.handle = nullptr;
        other.address = nullptr;
        other.mapped_size = 0;
    }
    SharedMemoryView& operator=(SharedMemoryView&& other) noexcept {
        if (this != &other) {
            close();
            handle = other.handle;
            address = other.address;
            name = std::move(other.name);
            mapped_size = other.mapped_size;
            other.handle = nullptr;
            other.address = nullptr;
            other.mapped_size = 0;
        }
        return *this;
    }
    ~SharedMemoryView() { close(); }

    size_t size_bytes() const noexcept { return mapped_size; }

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
        mapped_size = 0;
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
        MEMORY_BASIC_INFORMATION mbi{};
        if (VirtualQuery(address, &mbi, sizeof(mbi)) == 0 || mbi.RegionSize == 0) {
            close();
            return false;
        }
        name = new_name;
        mapped_size = static_cast<size_t>(mbi.RegionSize);
        return true;
    }

    static bool is_ring_state_safe(uint64_t state, size_t offset, uint32_t msg_generation) noexcept {
        const uint32_t cur_gen = static_cast<uint32_t>((state >> 32) & 0xFFFFFFFFULL);
        const uint32_t cur_end = static_cast<uint32_t>(state & 0xFFFFFFFFULL);
        if (cur_gen == msg_generation) return true;
        if (cur_gen == static_cast<uint32_t>(msg_generation + 1U) && static_cast<size_t>(cur_end) <= offset) {
            return true;
        }
        return false;
    }

    // Verifies that the writer has not wrapped around and overwritten [offset, ...).
    bool verify_ring_slice(size_t offset, uint32_t msg_generation) const {
        if (!address) return false;
        std::atomic_thread_fence(std::memory_order_acquire);
        const auto* bytes = static_cast<const std::byte*>(address);
        if (std::memcmp(bytes, "ADLLRING", 8) != 0) {
            return true; // Legacy ring buffer without header
        }
        uint64_t state = 0;
        std::memcpy(&state, bytes + 8, sizeof(uint64_t));
        return is_ring_state_safe(state, offset, msg_generation);
    }

    // Seqlock-protected read of a ring slice (odd seq while writing, even when idle).
    bool read_ring_slice(size_t offset, size_t required_bytes, bool has_generation, uint32_t msg_generation, std::byte* dst) const {
        if (!address || (required_bytes > 0 && !dst)) return false;
        if (!range_fits(offset, required_bytes, mapped_size)) return false;
        const auto* bytes = static_cast<const std::byte*>(address);
        if (!has_generation || std::memcmp(bytes, "ADLLRING", 8) != 0) {
            std::memcpy(dst, bytes + offset, required_bytes);
            return true;
        }
        if (!range_fits(0, 24, mapped_size)) return false;
        for (int attempt = 0; attempt < 16; ++attempt) {
            std::atomic_thread_fence(std::memory_order_acquire);
            uint64_t state_before = 0;
            uint64_t seq_before = 0;
            std::memcpy(&state_before, bytes + 8, sizeof(uint64_t));
            std::memcpy(&seq_before, bytes + 16, sizeof(uint64_t));
            if (seq_before & 1ULL) {
                std::this_thread::sleep_for(std::chrono::milliseconds(1));
                continue;
            }
            if (!is_ring_state_safe(state_before, offset, msg_generation)) {
                return false;
            }
            std::memcpy(dst, bytes + offset, required_bytes);
            std::atomic_thread_fence(std::memory_order_acquire);
            uint64_t state_after = 0;
            uint64_t seq_after = 0;
            std::memcpy(&state_after, bytes + 8, sizeof(uint64_t));
            std::memcpy(&seq_after, bytes + 16, sizeof(uint64_t));
            if (seq_after == seq_before && state_after == state_before) {
                return true;
            }
            if (!is_ring_state_safe(state_after, offset, msg_generation)) {
                return false;
            }
            std::this_thread::sleep_for(std::chrono::milliseconds(1));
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
    std::string_view scene_uuid;
    std::string_view data_uuid;
    std::string_view name;
    std::string_view object_type;
    std::string_view light_type;
    std::string_view environment_texture;
    std::string_view render_engine;
    std::string_view active_camera_uuid;
    std::string_view unit_system;
    std::string_view view_transform;
    std::string_view look;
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
    std::string_view channel;
    std::string_view payload_json;
    std::string_view active_uv_layer;
    std::string_view active_color_attribute;
    std::string_view image_uuid;
    std::string_view filepath;
    std::string_view filepath_raw;
    std::string_view file_format;
    std::string_view colorspace;
    std::string_view alpha_mode;
    std::string_view mode;
    std::string_view workspace;
    std::string_view active_object_uuid;
    std::string_view active_object_name;
    std::string_view active_material_uuid;
    std::string_view active_modifier;
    std::string_view active_shape_key;
    std::string_view active_vertex_group;
    std::string_view active_bone;
    bool ok = false;
    Mat4 matrix_world = identity_mat4();
    bool has_matrix = false;
    Mat4 projection_matrix = identity_mat4();
    bool has_projection_matrix = false;
    Vec4 color{1.0f, 1.0f, 1.0f, 1.0f};
    bool has_color = false;
    std::vector<std::string> material_uuids;
    bool has_material_uuids = false;
    std::vector<std::string> collections;
    bool has_collections = false;
    std::vector<std::string> capabilities;
    bool has_capabilities = false;
    std::vector<ModifierData> modifiers;
    bool has_modifiers = false;
    struct UVLayerMeta {
        std::string name;
        bool active = false;
        bool active_render = false;
    };
    struct ColorAttrMeta {
        std::string name;
        std::string domain;
        std::string data_type;
        size_t bytes = 0;
        bool active = false;
        bool active_render = false;
    };
    struct GenericAttrMeta {
        std::string name;
        std::string domain;
        std::string data_type;
        uint32_t components = 1;
        uint32_t count = 0;
        size_t bytes = 0;
    };
    std::vector<UVLayerMeta> uv_layers;
    std::vector<ColorAttrMeta> color_attributes;
    std::vector<GenericAttrMeta> generic_attributes;
    std::vector<std::string> vertex_group_names;
    std::vector<MaterialTextureRef> textures;
    std::vector<BoneData> bones;
    std::vector<std::string> selected_object_uuids;
    std::vector<std::string> selected_bones;
    std::vector<std::string> properties_tabs;
    bool has_node_editor = false;
    NodeEditorContext node_editor;
    bool is_instance = false;
    bool use_nodes = false;
    bool use_backface_culling = false;
    bool is_shadow_catcher = false;
    bool is_holdout = false;
    bool has_visibility_flags = false;
    uint32_t visibility_flags = 0x3Fu;
    bool has_visible_viewport = false;
    bool visible_viewport = true;
    bool has_visible_render = false;
    bool visible_render = true;
    std::string_view surface_render_method;
    std::string_view displacement_method;
    int pass_index = 0;
    std::string_view nodes_json;
    std::string_view links_json;
    // Extended Light fields
    bool normalize = true;
    bool use_shadow = true;
    bool use_custom_distance = false;
    double cutoff_distance = 40.0;
    bool use_soft_falloff = false;
    double diffuse_factor = 1.0;
    double specular_factor = 1.0;
    double transmission_factor = 1.0;
    double volume_factor = 1.0;
    double shadow_soft_size = 0.1;
    double angle = 0.00918;
    double spot_size = 0.785398;
    double spot_blend = 0.15;
    std::string_view shape;
    double size_float = 1.0;
    bool has_size_float = false;
    double size_y = 1.0;
    double spread = 3.14159265;
    bool is_portal = false;
    std::string_view light_link_mode;
    std::vector<std::string> light_link_uuids;
    std::string_view shadow_link_mode;
    std::vector<std::string> shadow_link_uuids;
    // Extended World fields
    std::string_view environment_image_uuid;
    std::string_view environment_projection;
    Vec3 environment_rotation{0.0f, 0.0f, 0.0f};
    bool has_environment_rotation = false;
    Vec3 environment_scale{1.0f, 1.0f, 1.0f};
    bool has_environment_scale = false;
    Vec3 camera_bg_color{0.05f, 0.05f, 0.05f};
    bool has_camera_bg_color = false;
    double camera_bg_strength = 1.0;
    // Extended Camera / DOF / Motion Blur fields
    bool has_camera_obj = false;
    std::string_view camera_type;
    double sensor_height_mm = 24.0;
    std::string_view sensor_fit;
    double shift_x = 0.0;
    double shift_y = 0.0;
    bool use_dof = false;
    double focus_distance = 10.0;
    double aperture_fstop = 2.8;
    int aperture_blades = 0;
    double aperture_rotation = 0.0;
    double aperture_ratio = 1.0;
    bool use_motion_blur = false;
    double motion_blur_shutter = 0.5;
    std::string_view motion_blur_position;
    bool has_uv = false;
    bool has_tangents = false;
    bool per_corner_normals = false;
    bool use_preview_range = false;
    bool is_float = false;
    bool packed = false;
    bool has_frame_subframe = false;
    bool has_effective_fps = false;
    bool has_frame_count = false;
    bool has_duration_seconds = false;
    int protocol_version = 0;
    int frame = 0;
    int fps = 24;
    double fps_base = 1.0;
    double effective_fps = 24.0;
    int frame_current = 1;
    double frame_subframe = 0.0;
    int frame_start = 1;
    int frame_end = 250;
    int frame_step = 1;
    int frame_count = 250;
    double duration_seconds = 0.0;
    int frame_preview_start = 1;
    int frame_preview_end = 250;
    int resolution_x = 1920;
    int resolution_y = 1080;
    int resolution_percentage = 100;
    double pixel_aspect_x = 1.0;
    double pixel_aspect_y = 1.0;
    double unit_scale_length = 1.0;
    double exposure = 0.0;
    double gamma = 1.0;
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
    int width = 0;
    int height = 0;
    int channels = 4;
    int active_material_index = -1;
    size_t offset = 0;
    size_t size = 0;
    size_t shm_offset = 0;
    size_t shm_size = 0;
    size_t shm_total_size = 0;
    uint64_t shared_memory_size = 0;
    uint32_t shm_generation = 0;
    bool has_shm_generation = false;
    bool shm_is_mailbox = false;
    uint64_t shm_revision = 0;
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
    size_t extra_uvs_bytes = 0;
    size_t color_attributes_bytes = 0;
    size_t vertex_weight_count = 0;
    size_t vertex_weights_bytes = 0;
    size_t prim_quads_bytes = 0;
    size_t tangents_bytes = 0;
    size_t generic_attributes_bytes = 0;
    bool has_shm_region = false;
};

inline bool parse_shm_object(const char*& p, const char* end, ParsedMessage& msg) {
    skip_ws(p, end);
    if (p >= end || *p != '{') return false;
    ++p;
    skip_ws(p, end);
    if (p < end && *p == '}') { ++p; return true; }
    while (p < end) {
        skip_ws(p, end);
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
            if (key == "name") msg.shm_name = val;
        } else if (*p == 't' || *p == 'f') {
            bool val = false;
            if (!parse_json_bool(p, end, val)) return false;
            if (key == "mailbox") msg.shm_is_mailbox = val;
        } else if (*p == '-' || *p == '+' || (*p >= '0' && *p <= '9')) {
            double num = 0.0;
            if (!parse_json_number(p, end, num)) return false;
            if (!size_value_fits(num)) return false;
            if (key == "offset") {
                msg.shm_offset = static_cast<size_t>(num);
                msg.has_shm_region = true;
            } else if (key == "size") {
                msg.shm_size = static_cast<size_t>(num);
            } else if (key == "total_size") {
                msg.shm_total_size = static_cast<size_t>(num);
            } else if (key == "generation") {
                if (num > 4294967295.0) return false;
                msg.shm_generation = static_cast<uint32_t>(num);
                msg.has_shm_generation = true;
            } else if (key == "revision") {
                if (num >= 18446744073709551616.0) return false;
                msg.shm_revision = static_cast<uint64_t>(num);
            }
        } else {
            if (!skip_json_value(p, end)) return false;
        }
        skip_ws(p, end);
        if (p < end && *p == ',') {
            ++p;
            skip_ws(p, end);
            if (p >= end || *p == '}') return false;
            continue;
        }
        if (p < end && *p == '}') { ++p; return true; }
        return false;
    }
    return false;
}

inline bool parse_generic_attributes_array(const char*& p, const char* end, std::vector<ParsedMessage::GenericAttrMeta>& out) {
    if (p >= end || *p != '[') return false;
    ++p;
    out.clear();
    while (p < end) {
        skip_ws(p, end);
        if (p >= end || *p == ']') {
            if (p < end) ++p;
            return true;
        }
        if (*p != '{') {
            skip_json_value(p, end);
        } else {
            ++p;
            ParsedMessage::GenericAttrMeta item;
            while (p < end) {
                skip_ws(p, end);
                if (p >= end || *p == '}') {
                    if (p < end) ++p;
                    break;
                }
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
                    if (key == "name") item.name = json_unescape(val);
                    else if (key == "domain") item.domain = std::string(val);
                    else if (key == "data_type") item.data_type = std::string(val);
                } else if (*p == '-' || *p == '+' || (*p >= '0' && *p <= '9')) {
                    char* next = nullptr;
                    const double num = std::strtod(p, &next);
                    if (next == p) {
                        skip_json_value(p, end);
                    } else {
                        p = next;
                        if (key == "components") item.components = static_cast<uint32_t>(num);
                        else if (key == "count") item.count = static_cast<uint32_t>(num);
                        else if (key == "bytes") item.bytes = static_cast<size_t>(num);
                    }
                } else {
                    skip_json_value(p, end);
                }
                skip_ws(p, end);
                if (p < end && *p == ',') ++p;
            }
            out.push_back(std::move(item));
        }
        skip_ws(p, end);
        if (p < end && *p == ',') ++p;
    }
    return false;
}

inline bool parse_modifiers_array(const char*& p, const char* end, std::vector<ModifierData>& out) {
    out.clear();
    if (p >= end || *p != '[') return false;
    ++p;
    while (p < end) {
        skip_ws(p, end);
        if (p >= end || *p == ']') {
            if (p < end) ++p;
            return true;
        }
        if (*p != '{') {
            skip_json_value(p, end);
        } else {
            ++p;
            ModifierData mod;
            mod.index = static_cast<int>(out.size());
            while (p < end) {
                skip_ws(p, end);
                if (p >= end || *p == '}') {
                    if (p < end) ++p;
                    break;
                }
                std::string_view key;
                if (!read_json_string(p, end, key)) return false;
                skip_ws(p, end);
                if (p >= end || *p != ':') return false;
                ++p;
                skip_ws(p, end);
                if (p >= end) return false;
                if (*p == '{' && key == "properties") {
                    const char* start = p;
                    skip_json_value(p, end);
                    mod.properties_json.assign(start, static_cast<size_t>(p - start));
                } else if (*p == '[' && key == "node_inputs") {
                    const char* start = p;
                    skip_json_value(p, end);
                    mod.node_inputs_json.assign(start, static_cast<size_t>(p - start));
                } else if (*p == '"') {
                    std::string_view val;
                    if (!read_json_string(p, end, val)) return false;
                    if (key == "name") mod.name = json_unescape(val);
                    else if (key == "type") mod.type = json_unescape(val);
                    else if (key == "node_group_uuid") mod.node_group_uuid = json_unescape(val);
                    else if (key == "node_group_name") mod.node_group_name = json_unescape(val);
                } else if (*p == 't' || *p == 'f') {
                    const bool val = (*p == 't');
                    skip_json_value(p, end);
                    if (key == "show_viewport") mod.show_viewport = val;
                    else if (key == "show_render") mod.show_render = val;
                    else if (key == "show_in_editmode") mod.show_in_editmode = val;
                    else if (key == "show_on_cage") mod.show_on_cage = val;
                    else if (key == "is_active") mod.is_active = val;
                } else if (*p == '-' || *p == '+' || (*p >= '0' && *p <= '9')) {
                    char* next = nullptr;
                    const double num = std::strtod(p, &next);
                    if (next == p) {
                        skip_json_value(p, end);
                    } else {
                        p = next;
                        if (key == "index") mod.index = static_cast<int>(num);
                    }
                } else {
                    skip_json_value(p, end);
                }
                skip_ws(p, end);
                if (p < end && *p == ',') ++p;
            }
            if (mod.properties_json.empty()) mod.properties_json = "{}";
            out.push_back(std::move(mod));
        }
        skip_ws(p, end);
        if (p < end && *p == ',') ++p;
    }
    return false;
}

inline bool parse_uv_layers_array(const char*& p, const char* end, std::vector<ParsedMessage::UVLayerMeta>& out) {
    skip_ws(p, end);
    if (p >= end || *p != '[') return false;
    ++p;
    out.clear();
    while (p < end) {
        skip_ws(p, end);
        if (p >= end) return false;
        if (*p == ']') {
            ++p;
            return true;
        }
        if (*p != '{') {
            skip_json_value(p, end);
        } else {
            ++p;
            ParsedMessage::UVLayerMeta item;
            while (p < end) {
                skip_ws(p, end);
                if (p >= end) return false;
                if (*p == '}') {
                    ++p;
                    break;
                }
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
                    if (key == "name") item.name = json_unescape(val);
                } else if (*p == 't' || *p == 'f') {
                    const bool val = (*p == 't');
                    skip_json_value(p, end);
                    if (key == "active") item.active = val;
                    else if (key == "active_render") item.active_render = val;
                } else {
                    skip_json_value(p, end);
                }
                skip_ws(p, end);
                if (p < end && *p == ',') ++p;
            }
            out.push_back(std::move(item));
        }
        skip_ws(p, end);
        if (p < end && *p == ',') ++p;
    }
    return false;
}

inline bool parse_color_attributes_array(const char*& p, const char* end, std::vector<ParsedMessage::ColorAttrMeta>& out) {
    skip_ws(p, end);
    if (p >= end || *p != '[') return false;
    ++p;
    out.clear();
    while (p < end) {
        skip_ws(p, end);
        if (p >= end) return false;
        if (*p == ']') {
            ++p;
            return true;
        }
        if (*p != '{') {
            skip_json_value(p, end);
        } else {
            ++p;
            ParsedMessage::ColorAttrMeta item;
            while (p < end) {
                skip_ws(p, end);
                if (p >= end) return false;
                if (*p == '}') {
                    ++p;
                    break;
                }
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
                    if (key == "name") item.name = json_unescape(val);
                    else if (key == "domain") item.domain = json_unescape(val);
                    else if (key == "data_type") item.data_type = json_unescape(val);
                } else if (*p == 't' || *p == 'f') {
                    const bool val = (*p == 't');
                    skip_json_value(p, end);
                    if (key == "active") item.active = val;
                    else if (key == "active_render") item.active_render = val;
                } else if (*p == '-' || *p == '+' || (*p >= '0' && *p <= '9')) {
                    char* next = nullptr;
                    const double num = std::strtod(p, &next);
                    if (next == p) {
                        skip_json_value(p, end);
                    } else {
                        p = next;
                        if (key == "bytes" && num >= 0.0) item.bytes = static_cast<size_t>(num);
                    }
                } else {
                    skip_json_value(p, end);
                }
                skip_ws(p, end);
                if (p < end && *p == ',') ++p;
            }
            out.push_back(std::move(item));
        }
        skip_ws(p, end);
        if (p < end && *p == ',') ++p;
    }
    return false;
}

inline bool parse_textures_array(const char*& p, const char* end, std::vector<MaterialTextureRef>& out) {
    skip_ws(p, end);
    if (p >= end || *p != '[') return false;
    ++p;
    out.clear();
    while (p < end) {
        skip_ws(p, end);
        if (p >= end) return false;
        if (*p == ']') {
            ++p;
            return true;
        }
        if (*p != '{') {
            skip_json_value(p, end);
        } else {
            ++p;
            MaterialTextureRef item;
            while (p < end) {
                skip_ws(p, end);
                if (p >= end) return false;
                if (*p == '}') {
                    ++p;
                    break;
                }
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
                    if (key == "node_name") item.node_name = json_unescape(val);
                    else if (key == "image_uuid") item.image_uuid = json_unescape(val);
                    else if (key == "image_name") item.image_name = json_unescape(val);
                    else if (key == "colorspace") item.colorspace = json_unescape(val);
                    else if (key == "projection") item.projection = json_unescape(val);
                    else if (key == "extension") item.extension = json_unescape(val);
                } else {
                    skip_json_value(p, end);
                }
                skip_ws(p, end);
                if (p < end && *p == ',') ++p;
            }
            out.push_back(std::move(item));
        }
        skip_ws(p, end);
        if (p < end && *p == ',') ++p;
    }
    return false;
}

inline bool parse_bones_array(const char*& p, const char* end, std::vector<BoneData>& out) {
    skip_ws(p, end);
    if (p >= end || *p != '[') return false;
    ++p;
    out.clear();
    while (p < end) {
        skip_ws(p, end);
        if (p >= end) return false;
        if (*p == ']') {
            ++p;
            return true;
        }
        if (*p != '{') {
            skip_json_value(p, end);
        } else {
            ++p;
            BoneData bone;
            while (p < end) {
                skip_ws(p, end);
                if (p >= end) return false;
                if (*p == '}') {
                    ++p;
                    break;
                }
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
                    if (key == "name") bone.name = json_unescape(val);
                    else if (key == "parent") bone.parent = json_unescape(val);
                } else if (*p == 't' || *p == 'f') {
                    const bool val = (*p == 't');
                    skip_json_value(p, end);
                    if (key == "use_deform") bone.use_deform = val;
                } else if (*p == '[') {
                    if (key == "head") read_json_vec3(p, end, bone.head);
                    else if (key == "tail") read_json_vec3(p, end, bone.tail);
                    else if (key == "rest_matrix") read_json_mat4(p, end, bone.rest_matrix);
                    else if (key == "pose_matrix") read_json_mat4(p, end, bone.pose_matrix);
                    else skip_json_value(p, end);
                } else {
                    skip_json_value(p, end);
                }
                skip_ws(p, end);
                if (p < end && *p == ',') ++p;
            }
            out.push_back(std::move(bone));
        }
        skip_ws(p, end);
        if (p < end && *p == ',') ++p;
    }
    return false;
}

inline bool parse_node_editor_object(const char*& p, const char* end, NodeEditorContext& out) {
    skip_ws(p, end);
    if (p >= end || *p != '{') return false;
    ++p;
    out = NodeEditorContext{};
    while (p < end) {
        skip_ws(p, end);
        if (p >= end) return false;
        if (*p == '}') {
            ++p;
            return true;
        }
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
            if (key == "tree_type") out.tree_type = json_unescape(val);
            else if (key == "tree_name") out.tree_name = json_unescape(val);
            else if (key == "active_node") out.active_node = json_unescape(val);
        } else if (*p == '[') {
            if (key == "selected_nodes") read_json_string_array(p, end, out.selected_nodes);
            else skip_json_value(p, end);
        } else {
            skip_json_value(p, end);
        }
        skip_ws(p, end);
        if (p < end && *p == ',') ++p;
    }
    return false;
}

inline bool parse_json_object_impl(const char*& p, const char* end, ParsedMessage& msg, unsigned depth) {
    if (depth > MAX_JSON_DEPTH) return false;
    skip_ws(p, end);
    if (p >= end || *p != '{') return false;
    ++p;
    skip_ws(p, end);
    if (p < end && *p == '}') { ++p; return true; }
    while (p < end) {
        skip_ws(p, end);
        std::string_view key;
        if (!read_json_string(p, end, key)) return false;
        skip_ws(p, end);
        if (p >= end || *p != ':') return false;
        ++p;
        skip_ws(p, end);
        if (p >= end) return false;

        if (key == "result") {
            const char* value_start = p;
            if (!skip_json_value(p, end)) return false;
            msg.result_json = std::string_view(value_start, static_cast<size_t>(p - value_start));
        } else if (key == "payload") {
            const char* value_start = p;
            if (!skip_json_value(p, end)) return false;
            msg.payload_json = std::string_view(value_start, static_cast<size_t>(p - value_start));
        } else if (*p == '{') {
            if (key == "custom_properties") {
                const char* obj_start = p;
                if (!skip_json_value(p, end)) return false;
                msg.custom_properties_json = std::string_view(obj_start, static_cast<size_t>(p - obj_start));
            } else if (key == "shared_memory") {
                if (!parse_shm_object(p, end, msg)) return false;
            } else if (key == "node_editor") {
                if (!parse_node_editor_object(p, end, msg.node_editor)) return false;
                msg.has_node_editor = true;
            } else if (key == "camera" || key == "mesh" || key == "dof") {
                // Protocol-defined nested objects whose fields map onto ParsedMessage.
                if (key == "camera") msg.has_camera_obj = true;
                if (!parse_json_object_impl(p, end, msg, depth + 1)) return false;
            } else {
                // Unknown objects must never merge their keys into the flat message.
                if (!skip_json_value(p, end)) return false;
            }
        } else if (*p == '[') {
            if (key == "matrix_world") {
                if (!read_json_mat4(p, end, msg.matrix_world)) return false;
                msg.has_matrix = true;
            } else if (key == "projection_matrix") {
                if (!read_json_mat4(p, end, msg.projection_matrix)) return false;
                msg.has_projection_matrix = true;
            } else if (key == "base_color" || key == "color") {
                if (!read_json_vec4(p, end, msg.color)) return false;
                msg.has_color = true;
            } else if (key == "environment_rotation") {
                if (!read_json_vec3(p, end, msg.environment_rotation)) return false;
                msg.has_environment_rotation = true;
            } else if (key == "environment_scale") {
                if (!read_json_vec3(p, end, msg.environment_scale)) return false;
                msg.has_environment_scale = true;
            } else if (key == "camera_bg_color") {
                if (!read_json_vec3(p, end, msg.camera_bg_color)) return false;
                msg.has_camera_bg_color = true;
            } else if (key == "light_link_uuids") {
                if (!read_json_string_array(p, end, msg.light_link_uuids)) return false;
            } else if (key == "shadow_link_uuids") {
                if (!read_json_string_array(p, end, msg.shadow_link_uuids)) return false;
            } else if (key == "nodes") {
                const char* arr_start = p;
                if (!skip_json_value(p, end)) return false;
                msg.nodes_json = std::string_view(arr_start, static_cast<size_t>(p - arr_start));
            } else if (key == "links") {
                const char* arr_start = p;
                if (!skip_json_value(p, end)) return false;
                msg.links_json = std::string_view(arr_start, static_cast<size_t>(p - arr_start));
            } else if (key == "material_uuids") {
                if (!read_json_string_array(p, end, msg.material_uuids)) return false;
                msg.has_material_uuids = true;
            } else if (key == "collections") {
                if (!read_json_string_array(p, end, msg.collections)) return false;
                msg.has_collections = true;
            } else if (key == "capabilities") {
                if (!read_json_string_array(p, end, msg.capabilities)) return false;
                msg.has_capabilities = true;
            } else if (key == "modifiers") {
                if (!parse_modifiers_array(p, end, msg.modifiers)) return false;
                msg.has_modifiers = true;
            } else if (key == "uv_layers") {
                if (!parse_uv_layers_array(p, end, msg.uv_layers)) return false;
            } else if (key == "color_attributes") {
                if (!parse_color_attributes_array(p, end, msg.color_attributes)) return false;
            } else if (key == "generic_attributes") {
                if (!parse_generic_attributes_array(p, end, msg.generic_attributes)) return false;
            } else if (key == "vertex_group_names") {
                if (!read_json_string_array(p, end, msg.vertex_group_names)) return false;
            } else if (key == "textures") {
                if (!parse_textures_array(p, end, msg.textures)) return false;
            } else if (key == "bones") {
                if (!parse_bones_array(p, end, msg.bones)) return false;
            } else if (key == "selected_object_uuids") {
                if (!read_json_string_array(p, end, msg.selected_object_uuids)) return false;
            } else if (key == "selected_bones") {
                if (!read_json_string_array(p, end, msg.selected_bones)) return false;
            } else if (key == "properties_tabs") {
                if (!read_json_string_array(p, end, msg.properties_tabs)) return false;
            } else {
                if (!skip_json_value(p, end)) return false;
            }
        } else if (*p == '"') {
            std::string_view val;
            if (!read_json_string(p, end, val)) return false;
            if (key == "event") msg.event = val;
            else if (key == "object_uuid") msg.object_uuid = val;
            else if (key == "source_uuid") msg.source_uuid = val;
            else if (key == "mesh_uuid") msg.mesh_uuid = val;
            else if (key == "material_uuid") msg.material_uuid = val;
            else if (key == "world_uuid") msg.world_uuid = val;
            else if (key == "scene_uuid") msg.scene_uuid = val;
            else if (key == "data_uuid") msg.data_uuid = val;
            else if (key == "image_uuid") msg.image_uuid = val;
            else if (key == "name") msg.name = val;
            else if (key == "object_type") msg.object_type = val;
            else if (key == "light_type") msg.light_type = val;
            else if (key == "shape") msg.shape = val;
            else if (key == "light_link_mode") msg.light_link_mode = val;
            else if (key == "shadow_link_mode") msg.shadow_link_mode = val;
            else if (key == "environment_texture") msg.environment_texture = val;
            else if (key == "environment_image_uuid") msg.environment_image_uuid = val;
            else if (key == "environment_projection") msg.environment_projection = val;
            else if (key == "surface_render_method") msg.surface_render_method = val;
            else if (key == "displacement_method") msg.displacement_method = val;
            else if (key == "camera_type") msg.camera_type = val;
            else if (key == "sensor_fit") msg.sensor_fit = val;
            else if (key == "motion_blur_position") msg.motion_blur_position = val;
            else if (key == "render_engine") msg.render_engine = val;
            else if (key == "active_camera_uuid") msg.active_camera_uuid = val;
            else if (key == "unit_system") msg.unit_system = val;
            else if (key == "view_transform") msg.view_transform = val;
            else if (key == "look") msg.look = val;
            else if (key == "shared_memory") msg.shared_memory = val;
            else if (key == "projection") msg.projection = val;
            else if (key == "source") msg.source = val;
            else if (key == "filepath") msg.filepath = val;
            else if (key == "filepath_raw") msg.filepath_raw = val;
            else if (key == "file_format") msg.file_format = val;
            else if (key == "colorspace") msg.colorspace = val;
            else if (key == "alpha_mode") msg.alpha_mode = val;
            else if (key == "request_id") msg.request_id = val;
            else if (key == "command") msg.command = val;
            else if (key == "uuid") msg.uuid = val;
            else if (key == "error") msg.error = val;
            else if (key == "stdout") msg.stdout_text = val;
            else if (key == "channel") msg.channel = val;
            else if (key == "active_uv_layer") msg.active_uv_layer = val;
            else if (key == "active_color_attribute") msg.active_color_attribute = val;
            else if (key == "mode") msg.mode = val;
            else if (key == "workspace") msg.workspace = val;
            else if (key == "active_object_uuid") msg.active_object_uuid = val;
            else if (key == "active_object_name") msg.active_object_name = val;
            else if (key == "active_material_uuid") msg.active_material_uuid = val;
            else if (key == "active_modifier") msg.active_modifier = val;
            else if (key == "active_shape_key") msg.active_shape_key = val;
            else if (key == "active_vertex_group") msg.active_vertex_group = val;
            else if (key == "active_bone") msg.active_bone = val;
        } else if (*p == 't' || *p == 'f') {
            bool val = false;
            if (!parse_json_bool(p, end, val)) return false;
            if (key == "is_instance") msg.is_instance = val;
            else if (key == "use_nodes") msg.use_nodes = val;
            else if (key == "use_backface_culling") msg.use_backface_culling = val;
            else if (key == "is_shadow_catcher") msg.is_shadow_catcher = val;
            else if (key == "is_holdout") msg.is_holdout = val;
            else if (key == "visible_viewport") { msg.visible_viewport = val; msg.has_visible_viewport = true; }
            else if (key == "visible_render") { msg.visible_render = val; msg.has_visible_render = true; }
            else if (key == "normalize") msg.normalize = val;
            else if (key == "use_shadow") msg.use_shadow = val;
            else if (key == "use_custom_distance") msg.use_custom_distance = val;
            else if (key == "use_soft_falloff") msg.use_soft_falloff = val;
            else if (key == "is_portal") msg.is_portal = val;
            else if (key == "use_dof") msg.use_dof = val;
            else if (key == "use_motion_blur") msg.use_motion_blur = val;
            else if (key == "has_uv") msg.has_uv = val;
            else if (key == "has_tangents") msg.has_tangents = val;
            else if (key == "per_corner_normals") msg.per_corner_normals = val;
            else if (key == "use_preview_range") msg.use_preview_range = val;
            else if (key == "ok") msg.ok = val;
            else if (key == "is_float") msg.is_float = val;
            else if (key == "packed") msg.packed = val;
        } else if (*p == '-' || (*p >= '0' && *p <= '9')) {
            double num = 0.0;
            if (!parse_json_number(p, end, num)) return false;
            {
                static constexpr std::string_view kSizeKeys[] = {
                    "offset", "size", "vertex_count", "index_count", "triangle_count", "loop_count",
                    "coordinates_bytes", "normals_bytes", "indices_bytes", "material_indices_bytes",
                    "uvs_bytes", "triangle_loops_bytes", "extra_uvs_bytes", "color_attributes_bytes",
                    "vertex_weight_count", "vertex_weights_bytes", "prim_quads_bytes", "tangents_bytes",
                    "generic_attributes_bytes", "shared_memory_size",
                };
                if (std::find(std::begin(kSizeKeys), std::end(kSizeKeys), key) != std::end(kSizeKeys) &&
                    !size_value_fits(num)) {
                    return false;
                }
            }
            {
                if (key == "protocol_version") msg.protocol_version = static_cast<int>(num);
                else if (key == "frame") msg.frame = static_cast<int>(num);
                else if (key == "fps") msg.fps = static_cast<int>(num);
                else if (key == "fps_base") msg.fps_base = num;
                else if (key == "effective_fps") { msg.effective_fps = num; msg.has_effective_fps = true; }
                else if (key == "frame_current") msg.frame_current = static_cast<int>(num);
                else if (key == "frame_subframe") { msg.frame_subframe = num; msg.has_frame_subframe = true; }
                else if (key == "frame_start") msg.frame_start = static_cast<int>(num);
                else if (key == "frame_end") msg.frame_end = static_cast<int>(num);
                else if (key == "frame_step") msg.frame_step = static_cast<int>(num);
                else if (key == "frame_count") { msg.frame_count = static_cast<int>(num); msg.has_frame_count = true; }
                else if (key == "duration_seconds") { msg.duration_seconds = num; msg.has_duration_seconds = true; }
                else if (key == "frame_preview_start") msg.frame_preview_start = static_cast<int>(num);
                else if (key == "frame_preview_end") msg.frame_preview_end = static_cast<int>(num);
                else if (key == "resolution_x") msg.resolution_x = static_cast<int>(num);
                else if (key == "resolution_y") msg.resolution_y = static_cast<int>(num);
                else if (key == "resolution_percentage") msg.resolution_percentage = static_cast<int>(num);
                else if (key == "pixel_aspect_x") msg.pixel_aspect_x = num;
                else if (key == "pixel_aspect_y") msg.pixel_aspect_y = num;
                else if (key == "unit_scale_length") msg.unit_scale_length = num;
                else if (key == "exposure") msg.exposure = num;
                else if (key == "gamma") msg.gamma = num;
                else if (key == "fov_degrees") msg.fov_degrees = num;
                else if (key == "lens_mm") msg.lens_mm = num;
                else if (key == "sensor_width_mm") msg.sensor_width_mm = num;
                else if (key == "sensor_height_mm") msg.sensor_height_mm = num;
                else if (key == "shift_x") msg.shift_x = num;
                else if (key == "shift_y") msg.shift_y = num;
                else if (key == "ortho_scale") msg.ortho_scale = num;
                else if (key == "clip_start") msg.clip_start = num;
                else if (key == "clip_end") msg.clip_end = num;
                else if (key == "focus_distance") msg.focus_distance = num;
                else if (key == "aperture_fstop") msg.aperture_fstop = num;
                else if (key == "aperture_blades") msg.aperture_blades = static_cast<int>(num);
                else if (key == "aperture_rotation") msg.aperture_rotation = num;
                else if (key == "aperture_ratio") msg.aperture_ratio = num;
                else if (key == "motion_blur_shutter") msg.motion_blur_shutter = num;
                else if (key == "metallic") msg.metallic = num;
                else if (key == "roughness") msg.roughness = num;
                else if (key == "pass_index") msg.pass_index = static_cast<int>(num);
                else if (key == "visibility_flags") { msg.visibility_flags = static_cast<uint32_t>(num); msg.has_visibility_flags = true; }
                else if (key == "energy") msg.energy = num;
                else if (key == "cutoff_distance") msg.cutoff_distance = num;
                else if (key == "diffuse_factor") msg.diffuse_factor = num;
                else if (key == "specular_factor") msg.specular_factor = num;
                else if (key == "transmission_factor") msg.transmission_factor = num;
                else if (key == "volume_factor") msg.volume_factor = num;
                else if (key == "shadow_soft_size") msg.shadow_soft_size = num;
                else if (key == "angle") msg.angle = num;
                else if (key == "spot_size") msg.spot_size = num;
                else if (key == "spot_blend") msg.spot_blend = num;
                else if (key == "size_y") msg.size_y = num;
                else if (key == "spread") msg.spread = num;
                else if (key == "camera_bg_strength") msg.camera_bg_strength = num;
                else if (key == "strength") msg.strength = num;
                else if (key == "width") msg.width = static_cast<int>(num);
                else if (key == "height") msg.height = static_cast<int>(num);
                else if (key == "channels") msg.channels = static_cast<int>(num);
                else if (key == "active_material_index") msg.active_material_index = static_cast<int>(num);
                else if (key == "offset") { msg.offset = static_cast<size_t>(num); }
                else if (key == "size") { msg.size = static_cast<size_t>(num); msg.size_float = num; msg.has_size_float = true; }
                else if (key == "shared_memory_size") msg.shared_memory_size = static_cast<uint64_t>(num);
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
                else if (key == "extra_uvs_bytes") msg.extra_uvs_bytes = static_cast<size_t>(num);
                else if (key == "color_attributes_bytes") msg.color_attributes_bytes = static_cast<size_t>(num);
                else if (key == "vertex_weight_count") msg.vertex_weight_count = static_cast<size_t>(num);
                else if (key == "vertex_weights_bytes") msg.vertex_weights_bytes = static_cast<size_t>(num);
                else if (key == "prim_quads_bytes") msg.prim_quads_bytes = static_cast<size_t>(num);
                else if (key == "tangents_bytes") msg.tangents_bytes = static_cast<size_t>(num);
                else if (key == "generic_attributes_bytes") msg.generic_attributes_bytes = static_cast<size_t>(num);
            }
        } else {
            if (!skip_json_value(p, end)) return false;
        }

        skip_ws(p, end);
        if (p < end && *p == ',') {
            ++p;
            skip_ws(p, end);
            if (p >= end || *p == '}') return false; // trailing comma
            continue;
        }
        if (p < end && *p == '}') { ++p; return true; }
        return false;
    }
    return false;
}

inline bool parse_json_object(const char*& p, const char* end, ParsedMessage& msg) {
    return parse_json_object_impl(p, end, msg, 0);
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
            if (key == "host") out.host = json_unescape(val);
            else if (key == "shared_memory") out.shared_memory = json_unescape(val);
            else if (key == "blend_file") out.blend_file = json_unescape(val);
            else if (key == "blend_name") out.blend_name = json_unescape(val);
            else if (key == "scene_name") out.scene_name = json_unescape(val);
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

inline std::string_view event_topic(std::string_view event) noexcept {
    if (event == "APP_MESSAGE") return "app_message";
    if (event == "SCENE_UPDATE" || event == "FRAME_CHANGE" ||
        event == "WORLD_UPDATE" || event == "WORLD_CLEARED" || event == "SCENE_LOADED") {
        return "scene_meta";
    }
    if (event == "INSTANCE_UPDATE" || event == "OBJECT_TRANSFORM" ||
        event == "OBJECT_MODIFIERS_UPDATE" || event == "OBJECT_DELETE" ||
        event == "SCENE_OBJECT_UPDATE" || event == "MATERIAL_UPDATE" ||
        event == "MATERIAL_DELETE" || event == "LIGHT_UPDATE" || event == "LIGHT_DELETE" ||
        event == "IMAGE_UPDATE" || event == "IMAGE_DELETE" ||
        event == "ARMATURE_UPDATE" || event == "ARMATURE_DELETE") {
        return "render_instances";
    }
    if (event == "MESH_UPDATE" || event == "MESH_VERTICES_UPDATE" || event == "MESH_DELETE") {
        return "render_geometry";
    }
    if (event == "VIEW_UPDATE") return "viewport";
    if (event == "UI_CONTEXT_UPDATE") return "ui_context";
    return {};
}

inline std::vector<std::string> expand_topics(const std::vector<std::string>& topics) {
    std::vector<std::string> out;
    out.reserve(topics.size() + 6);
    for (const auto& t : topics) {
        if (t == "all") {
            out.emplace_back("app_message");
            out.emplace_back("scene_meta");
            out.emplace_back("render_instances");
            out.emplace_back("render_geometry");
            out.emplace_back("viewport");
            out.emplace_back("ui_context");
        } else if (!t.empty()) {
            out.push_back(t);
        }
    }
    std::sort(out.begin(), out.end());
    out.erase(std::unique(out.begin(), out.end()), out.end());
    return out;
}

inline bool has_scene_topic(const std::vector<std::string>& expanded) noexcept {
    for (const auto& t : expanded) {
        if (t == "scene_meta" || t == "render_instances" || t == "render_geometry" ||
            t == "viewport" || t == "ui_context") {
            return true;
        }
    }
    return false;
}

inline bool has_native_shader_trees_topic(const std::vector<std::string>& expanded) noexcept {
    for (const auto& t : expanded) {
        if (t == "native_shader_trees") return true;
    }
    return false;
}

// Resolves an explicit switch index or relative delta against the current session list.
// Returns nullopt for an invalid explicit index with no accompanying relative delta.
inline std::optional<size_t> resolve_switch_target_index(
    const std::vector<SessionInfo>& sessions,
    uint32_t current_pid,
    int delta,
    int explicit_idx
) {
    if (sessions.empty()) return std::nullopt;
    size_t cur = 0;
    bool found = false;
    for (size_t i = 0; i < sessions.size(); ++i) {
        if (sessions[i].pid == current_pid) {
            cur = i;
            found = true;
            break;
        }
    }
    if (explicit_idx >= 0) {
        if (static_cast<size_t>(explicit_idx) < sessions.size()) {
            return static_cast<size_t>(explicit_idx);
        }
        if (delta == 0) return std::nullopt;
    }
    if (delta != 0) {
        const ptrdiff_t n = static_cast<ptrdiff_t>(sessions.size());
        const ptrdiff_t base = found ? static_cast<ptrdiff_t>(cur) : 0;
        return static_cast<size_t>(((base + static_cast<ptrdiff_t>(delta)) % n + n) % n);
    }
    return found ? cur : size_t{0};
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
    using AppMessageCallback = std::function<void(const AppMessage&)>;
    static constexpr size_t LARGE_APP_MESSAGE_THRESHOLD = 256 * 1024;

    Client() {
        WSADATA wsa{};
        wsa_ok_ = (WSAStartup(MAKEWORD(2, 2), &wsa) == 0);
    }

    ~Client() {
        stop();
        close_all_write_blobs();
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

    void set_on_app_message(AppMessageCallback cb) {
        std::lock_guard lock(callback_mutex_);
        on_app_message_ = std::move(cb);
    }

    std::vector<std::string> capabilities() const {
        std::lock_guard lock(mutex_);
        return scene_.capabilities;
    }

    bool has_capability(std::string_view cap) const {
        std::lock_guard lock(mutex_);
        return scene_.has_capability(cap);
    }

    // Configures the topics this client subscribes to (e.g. {"app_message"} or {"app_message", "viewport"}).
    // Automatically replayed on READY after connect/reconnect; also sent immediately if already connected
    // to a server advertising the "subscriptions" capability.
    void set_subscriptions(std::vector<std::string> topics) {
        const auto expanded = detail::expand_topics(topics);
        bool send_now = false;
        {
            std::lock_guard lock(mutex_);
            subscriptions_ = expanded;
            has_custom_subscriptions_ = true;
            if (!auto_request_snapshot_override_.has_value()) {
                auto_request_snapshot_ = detail::has_scene_topic(expanded);
            }
            send_now = connected_.load(std::memory_order_acquire) && scene_.has_capability("subscriptions");
        }
        if (send_now) {
            send_subscriptions_line(expanded, {});
        }
    }

    // Updates configured subscriptions (replayed on reconnect) and immediately transmits SET_SUBSCRIPTIONS.
    bool send_subscriptions(const std::vector<std::string>& topics, const std::string& request_id = {}) {
        const auto expanded = detail::expand_topics(topics);
        {
            std::lock_guard lock(mutex_);
            subscriptions_ = expanded;
            has_custom_subscriptions_ = true;
            if (!auto_request_snapshot_override_.has_value()) {
                auto_request_snapshot_ = detail::has_scene_topic(expanded);
            }
        }
        return send_subscriptions_line(expanded, request_id);
    }

    void set_auto_request_snapshot(bool enabled) {
        std::lock_guard lock(mutex_);
        auto_request_snapshot_override_ = enabled;
        auto_request_snapshot_ = enabled;
    }

    // Sends a transient APP_MESSAGE to peer Blender add-ons without modifying bpy.data or Undo.
    // Payloads >= 256 KiB are automatically staged in dedicated named shared memory until WRITE_ACK.
    bool send_app_message(
        const std::string& channel,
        const std::string& payload_json,
        const std::string& request_id = {}
    ) {
        if (channel.empty()) return false;
        const std::string json_body = payload_json.empty() ? std::string("null") : payload_json;
        if (json_body.size() < LARGE_APP_MESSAGE_THRESHOLD) {
            const std::string compact_body = detail::strip_json_newlines(json_body);
            auto oss = detail::make_json_ostream();
            oss << "{\"event\":\"APP_MESSAGE\",\"channel\":\"" << detail::json_escape(channel)
                << "\",\"payload\":" << compact_body;
            if (!request_id.empty()) {
                oss << ",\"request_id\":\"" << detail::json_escape(request_id) << "\"";
            }
            oss << "}\n";
            return send_command_line(oss.str());
        }

        const std::string rid = request_id.empty()
            ? ("app-" + std::to_string(GetCurrentProcessId()) + "-" + std::to_string(++app_msg_seq_))
            : request_id;
        std::string shm_name;
        if (!stage_write_blob(rid, json_body.data(), json_body.size(), shm_name)) return false;

        auto oss = detail::make_json_ostream();
        oss << "{\"event\":\"APP_MESSAGE\",\"channel\":\"" << detail::json_escape(channel)
            << "\",\"shared_memory\":{\"name\":\"" << detail::json_escape(shm_name)
            << "\",\"offset\":0,\"size\":" << json_body.size()
            << ",\"total_size\":" << json_body.size()
            << "},\"request_id\":\"" << detail::json_escape(rid) << "\"}\n";
        if (!send_command_line(oss.str())) {
            release_write_blob(rid);
            return false;
        }
        return true;
    }

    bool write_material(const MaterialWrite& req) {
        auto oss = detail::make_json_ostream();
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
            oss << ",\"custom_properties\":" << detail::strip_json_newlines(req.custom_properties_json);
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
        std::string effective_rid = request_id;
        std::string shm_name;
        size_t offset = 0;
        size_t total_size = 0;
        if (bytes > 0) {
            if (!stage_write_payload(positions_xyz, bytes, effective_rid, shm_name, offset, total_size)) return false;
        }
        auto oss = detail::make_json_ostream();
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
        if (!effective_rid.empty()) {
            oss << ",\"request_id\":\"" << detail::json_escape(effective_rid) << "\"";
        }
        oss << "}\n";
        if (!send_command_line(oss.str())) {
            if (bytes > 0) release_write_payload(effective_rid);
            return false;
        }
        return true;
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

        std::string effective_rid = req.request_id;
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
            if (!stage_write_payload(packed.data(), total_payload, effective_rid, shm_name, offset, total_size)) return false;
        }

        auto oss = detail::make_json_ostream();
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
        if (!req.custom_properties_json.empty()) oss << ",\"custom_properties\":" << detail::strip_json_newlines(req.custom_properties_json);
        if (req.create_if_missing) oss << ",\"create_if_missing\":true";
        if (req.create_object) oss << ",\"create_object\":true";
        if (!req.object_uuid.empty()) oss << ",\"object_uuid\":\"" << detail::json_escape(req.object_uuid) << "\"";
        if (!req.object_name.empty()) oss << ",\"object_name\":\"" << detail::json_escape(req.object_name) << "\"";
        if (req.matrix_world.has_value()) { oss << ",\"matrix_world\":"; detail::write_json_mat4(oss, *req.matrix_world); }
        if (req.echo) oss << ",\"echo\":true";
        if (!effective_rid.empty()) oss << ",\"request_id\":\"" << detail::json_escape(effective_rid) << "\"";
        oss << "}\n";
        if (!send_command_line(oss.str())) {
            if (total_payload > 0) release_write_payload(effective_rid);
            return false;
        }
        return true;
    }

    bool write_object_transform(const ObjectTransformWrite& req) {
        if (req.object_uuid.empty()) return false;
        auto oss = detail::make_json_ostream();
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
        if (!req.custom_properties_json.empty()) oss << ",\"custom_properties\":" << detail::strip_json_newlines(req.custom_properties_json);
        if (req.echo) oss << ",\"echo\":true";
        if (!req.request_id.empty()) oss << ",\"request_id\":\"" << detail::json_escape(req.request_id) << "\"";
        oss << "}\n";
        return send_command_line(oss.str());
    }

    bool write_modifier(const ModifierWrite& req) {
        if (req.object_uuid.empty()) return false;
        auto oss = detail::make_json_ostream();
        oss << "{\"event\":\"WRITE_MODIFIER\",\"object_uuid\":\"" << detail::json_escape(req.object_uuid)
            << "\",\"action\":\"" << detail::json_escape(req.action.empty() ? std::string_view("UPDATE") : std::string_view(req.action)) << "\"";
        if (req.name.has_value()) oss << ",\"name\":\"" << detail::json_escape(*req.name) << "\"";
        if (req.new_name.has_value()) oss << ",\"new_name\":\"" << detail::json_escape(*req.new_name) << "\"";
        if (req.modifier_type.has_value()) oss << ",\"modifier_type\":\"" << detail::json_escape(*req.modifier_type) << "\"";
        if (req.index.has_value()) oss << ",\"index\":" << *req.index;
        if (req.from_index.has_value()) oss << ",\"from_index\":" << *req.from_index;
        if (req.to_index.has_value()) oss << ",\"to_index\":" << *req.to_index;
        if (req.show_viewport.has_value()) oss << ",\"show_viewport\":" << (*req.show_viewport ? "true" : "false");
        if (req.show_render.has_value()) oss << ",\"show_render\":" << (*req.show_render ? "true" : "false");
        if (req.show_in_editmode.has_value()) oss << ",\"show_in_editmode\":" << (*req.show_in_editmode ? "true" : "false");
        if (req.show_on_cage.has_value()) oss << ",\"show_on_cage\":" << (*req.show_on_cage ? "true" : "false");
        if (req.is_active.has_value()) oss << ",\"is_active\":" << (*req.is_active ? "true" : "false");
        if (!req.properties_json.empty()) oss << ",\"properties\":" << detail::strip_json_newlines(req.properties_json);
        if (!req.node_inputs_json.empty()) oss << ",\"node_inputs\":" << detail::strip_json_newlines(req.node_inputs_json);
        if (req.echo) oss << ",\"echo\":true";
        if (!req.request_id.empty()) oss << ",\"request_id\":\"" << detail::json_escape(req.request_id) << "\"";
        oss << "}\n";
        return send_command_line(oss.str());
    }

    bool write_light(const LightWrite& req) {
        auto oss = detail::make_json_ostream();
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
        if (!req.custom_properties_json.empty()) oss << ",\"custom_properties\":" << detail::strip_json_newlines(req.custom_properties_json);
        if (req.create_if_missing) oss << ",\"create_if_missing\":true";
        if (req.echo) oss << ",\"echo\":true";
        if (!req.request_id.empty()) oss << ",\"request_id\":\"" << detail::json_escape(req.request_id) << "\"";
        oss << "}\n";
        return send_command_line(oss.str());
    }

    bool write_world(const WorldWrite& req) {
        auto oss = detail::make_json_ostream();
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
        if (!req.custom_properties_json.empty()) oss << ",\"custom_properties\":" << detail::strip_json_newlines(req.custom_properties_json);
        if (req.echo) oss << ",\"echo\":true";
        if (!req.request_id.empty()) oss << ",\"request_id\":\"" << detail::json_escape(req.request_id) << "\"";
        oss << "}\n";
        return send_command_line(oss.str());
    }

    bool write_camera(const CameraWrite& req) {
        auto oss = detail::make_json_ostream();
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
        if (!req.custom_properties_json.empty()) oss << ",\"custom_properties\":" << detail::strip_json_newlines(req.custom_properties_json);
        if (req.create_if_missing) oss << ",\"create_if_missing\":true";
        if (req.echo) oss << ",\"echo\":true";
        if (!req.request_id.empty()) oss << ",\"request_id\":\"" << detail::json_escape(req.request_id) << "\"";
        oss << "}\n";
        return send_command_line(oss.str());
    }

    bool write_frame(int frame, const std::string& request_id = {}) {
        auto oss = detail::make_json_ostream();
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
        auto oss = detail::make_json_ostream();
        oss << "{\"event\":\"WRITE_CUSTOM_PROPERTIES\",\"target_type\":\"" << detail::json_escape(target_type)
            << "\",\"uuid\":\"" << detail::json_escape(uuid)
            << "\",\"custom_properties\":" << detail::strip_json_newlines(custom_properties_json);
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
        auto oss = detail::make_json_ostream();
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
        std::string effective_rid = request_id;
        std::string shm_name;
        size_t offset = 0;
        size_t total_size = 0;
        if (size > 0 && !stage_write_payload(data, size, effective_rid, shm_name, offset, total_size)) return false;
        auto oss = detail::make_json_ostream();
        oss << "{\"event\":\"WRITE_BINARY_BLOB\",\"target_type\":\"" << detail::json_escape(target_type)
            << "\",\"uuid\":\"" << detail::json_escape(uuid)
            << "\",\"key\":\"" << detail::json_escape(key) << "\",\"size\":" << size;
        if (!target_name.empty()) oss << ",\"target_name\":\"" << detail::json_escape(target_name) << "\"";
        if (size > 0) {
            oss << ",\"shared_memory\":{\"name\":\"" << detail::json_escape(shm_name)
                << "\",\"offset\":" << offset << ",\"size\":" << size
                << ",\"total_size\":" << total_size << "}";
        }
        if (!effective_rid.empty()) oss << ",\"request_id\":\"" << detail::json_escape(effective_rid) << "\"";
        oss << "}\n";
        if (!send_command_line(oss.str())) {
            if (size > 0) release_write_payload(effective_rid);
            return false;
        }
        return true;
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
        auto oss = detail::make_json_ostream();
        oss << "{\"event\":\"WRITE_RNA_PROPERTY\",\"target_type\":\"" << detail::json_escape(target_type)
            << "\",\"uuid\":\"" << detail::json_escape(uuid)
            << "\",\"data_path\":\"" << detail::json_escape(data_path)
            << "\",\"value\":" << detail::strip_json_newlines(value_json);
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
        auto oss = detail::make_json_ostream();
        oss << "{\"event\":\"READ_RNA_PROPERTY\",\"target_type\":\"" << detail::json_escape(target_type)
            << "\",\"uuid\":\"" << detail::json_escape(uuid)
            << "\",\"data_path\":\"" << detail::json_escape(data_path) << "\"";
        if (!target_name.empty()) oss << ",\"target_name\":\"" << detail::json_escape(target_name) << "\"";
        if (!request_id.empty()) oss << ",\"request_id\":\"" << detail::json_escape(request_id) << "\"";
        oss << "}\n";
        return send_command_line(oss.str());
    }

    // Requests pixel data for an image datablock ("rgba8", "rgba32f", or "packed").
    // The response arrives in WriteAck::result_json (containing shared_memory mailbox descriptor or data_b64).
    bool read_image_pixels(
        const std::string& image_uuid,
        const std::string& mode = "rgba8",
        bool inline_base64 = false,
        const std::string& request_id = {}
    ) {
        if (image_uuid.empty()) return false;
        const std::string effective_rid = request_id.empty()
            ? ("img-" + std::to_string(GetCurrentProcessId()) + "-" + std::to_string(++app_msg_seq_))
            : request_id;
        auto oss = detail::make_json_ostream();
        oss << "{\"event\":\"READ_IMAGE_PIXELS\",\"image_uuid\":\"" << detail::json_escape(image_uuid)
            << "\",\"mode\":\"" << detail::json_escape(mode.empty() ? std::string("rgba8") : mode)
            << "\",\"inline_base64\":" << (inline_base64 ? "true" : "false")
            << ",\"request_id\":\"" << detail::json_escape(effective_rid) << "\"}\n";
        return send_command_line(oss.str());
    }

    // Reads a seqlock-guarded shared-memory mailbox payload (e.g. returned in READ_IMAGE_PIXELS WriteAck).
    static bool read_shared_memory_mailbox(
        const std::string& shm_name,
        size_t offset,
        size_t required_bytes,
        uint64_t expected_rev,
        std::vector<std::byte>& out,
        bool allow_newer = false
    ) {
        out.resize(required_bytes);
        if (required_bytes == 0) return true;
        if (shm_name.empty()) return false;
        detail::SharedMemoryView view;
        if (!view.open(shm_name) || !view.address) return false;
        if (!detail::range_fits(0, 16, view.size_bytes()) ||
            !detail::range_fits(offset, required_bytes, view.size_bytes())) {
            return false;
        }
        const auto* base = static_cast<const std::byte*>(view.address);
        for (int attempt = 0; attempt < 16; ++attempt) {
            std::atomic_thread_fence(std::memory_order_acquire);
            uint64_t seq = 0;
            uint64_t payload_size = 0;
            std::memcpy(&seq, base, sizeof(uint64_t));
            std::memcpy(&payload_size, base + sizeof(uint64_t), sizeof(uint64_t));
            if (seq & 1ULL) {
                std::this_thread::sleep_for(std::chrono::milliseconds(1));
                continue;
            }
            if (seq == 0ULL) return false;
            if (expected_rev != 0ULL) {
                if (seq < expected_rev || (!allow_newer && seq > expected_rev)) return false;
            }
            if (!detail::range_fits(0, required_bytes, payload_size) ||
                !detail::range_fits(offset, required_bytes, view.size_bytes())) {
                return false;
            }
            std::memcpy(out.data(), base + offset, required_bytes);
            std::atomic_thread_fence(std::memory_order_acquire);
            uint64_t seq_after = 0;
            std::memcpy(&seq_after, base, sizeof(uint64_t));
            if (seq_after == seq && !(seq_after & 1ULL)) return true;
            std::this_thread::sleep_for(std::chrono::milliseconds(1));
        }
        return false;
    }

    // Requires "Allow remote script execution" in Blender's ADLiveLink add-on preferences.
    // The script may use bpy, args, scene, payload and assign `result` (returned in WriteAck::result_json).
    bool exec_python(
        const std::string& code,
        const std::string& args_json = "null",
        const std::string& request_id = {}
    ) {
        if (code.empty()) return false;
        auto oss = detail::make_json_ostream();
        oss << "{\"event\":\"EXEC_PYTHON\",\"code\":\"" << detail::json_escape(code)
            << "\",\"args\":" << (args_json.empty() ? std::string("null") : detail::strip_json_newlines(args_json));
        if (!request_id.empty()) oss << ",\"request_id\":\"" << detail::json_escape(request_id) << "\"";
        oss << "}\n";
        return send_command_line(oss.str());
    }

    bool delete_datablock(const std::string& target_type, const std::string& uuid, const std::string& request_id = {}) {
        if (target_type.empty() || uuid.empty()) return false;
        auto oss = detail::make_json_ostream();
        oss << "{\"event\":\"DELETE_DATABLOCK\",\"target_type\":\"" << detail::json_escape(target_type)
            << "\",\"uuid\":\"" << detail::json_escape(uuid) << "\"";
        if (!request_id.empty()) oss << ",\"request_id\":\"" << detail::json_escape(request_id) << "\"";
        oss << "}\n";
        return send_command_line(oss.str());
    }

    void start(uint16_t pinned_port = 0) {
        if (thread_.joinable() && thread_.get_id() == std::this_thread::get_id()) {
            // Still inside the previous receive thread's callback stack: assigning a new
            // std::thread over a joinable thread_ would call std::terminate.
            return;
        }
        if (running_.load(std::memory_order_acquire)) return;
        if (thread_.joinable()) thread_.join();
        pinned_port_ = pinned_port;
        running_.store(true, std::memory_order_release);
        thread_ = std::thread([this]() { receive_loop(); });
    }

    void stop() {
        running_.store(false, std::memory_order_release);
        connected_.store(false, std::memory_order_release);
        if (thread_.joinable()) {
            if (thread_.get_id() == std::this_thread::get_id()) {
                // Called from inside a receive-thread callback: signal exit and let the loop unwind.
                // receive_loop() and the next external stop()/destructor clean up blobs and join.
                return;
            }
            thread_.join();
        }
        close_all_write_blobs();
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
        if (cb) {
            try { cb(rev); } catch (...) {}
        }
    }

    void notify_write_ack(const WriteAck& ack) {
        WriteAckCallback cb;
        {
            std::lock_guard lock(callback_mutex_);
            cb = on_write_ack_;
        }
        if (cb) {
            try { cb(ack); } catch (...) {}
        }
    }

    void notify_app_message(const AppMessage& msg) {
        AppMessageCallback cb;
        {
            std::lock_guard lock(callback_mutex_);
            cb = on_app_message_;
        }
        if (cb) {
            try { cb(msg); } catch (...) {}
        }
    }

    struct WriteBlob {
        HANDLE handle = nullptr;
        void* address = nullptr;
        std::chrono::steady_clock::time_point deadline{};
    };

    void close_blob_handles(WriteBlob& blob) {
        if (blob.address) {
            UnmapViewOfFile(blob.address);
            blob.address = nullptr;
        }
        if (blob.handle) {
            CloseHandle(blob.handle);
            blob.handle = nullptr;
        }
    }

    void reap_write_blobs_locked(std::chrono::steady_clock::time_point now) {
        for (auto it = write_blobs_.begin(); it != write_blobs_.end();) {
            if (it->second.deadline <= now) {
                close_blob_handles(it->second);
                it = write_blobs_.erase(it);
            } else {
                ++it;
            }
        }
    }

    bool stage_write_blob(const std::string& request_id, const void* data, size_t size, std::string& out_name) {
        std::lock_guard lock(write_blobs_mutex_);
        const auto now = std::chrono::steady_clock::now();
        reap_write_blobs_locked(now);
        if (auto existing = write_blobs_.find(request_id); existing != write_blobs_.end()) {
            close_blob_handles(existing->second);
            write_blobs_.erase(existing);
        }
        out_name = "ad-live-link-in-" + std::to_string(GetCurrentProcessId()) + "-b-" + std::to_string(++write_blob_seq_);
        const DWORD hi = static_cast<DWORD>((static_cast<uint64_t>(size) >> 32) & 0xFFFFFFFFULL);
        const DWORD lo = static_cast<DWORD>(static_cast<uint64_t>(size) & 0xFFFFFFFFULL);
        HANDLE h = CreateFileMappingA(INVALID_HANDLE_VALUE, nullptr, PAGE_READWRITE, hi, lo, out_name.c_str());
        if (!h) {
            out_name.clear();
            return false;
        }
        void* addr = MapViewOfFile(h, FILE_MAP_ALL_ACCESS, 0, 0, size);
        if (!addr) {
            CloseHandle(h);
            out_name.clear();
            return false;
        }
        if (size > 0 && data != nullptr) {
            std::memcpy(addr, data, size);
        }
        WriteBlob blob;
        blob.handle = h;
        blob.address = addr;
        blob.deadline = now + std::chrono::seconds(10);
        write_blobs_.emplace(request_id, blob);
        return true;
    }

    static constexpr size_t LARGE_WRITE_THRESHOLD = 256 * 1024;

    bool stage_write_payload(
        const void* data,
        size_t size,
        std::string& request_id,
        std::string& out_name,
        size_t& out_offset,
        size_t& out_total_size
    ) {
        if (request_id.empty()) {
            request_id = "cpp-" + std::to_string(GetCurrentProcessId()) + "-" + std::to_string(++write_blob_seq_);
        }
        if (size >= LARGE_WRITE_THRESHOLD) {
            if (!stage_write_blob(request_id, data, size, out_name)) return false;
            out_offset = 0;
            out_total_size = size;
            return true;
        }
        if (write_shm_.write_guarded(request_id, data, size, out_name, out_offset, out_total_size)) {
            return true;
        }
        if (!stage_write_blob(request_id, data, size, out_name)) return false;
        out_offset = 0;
        out_total_size = size;
        return true;
    }

    void release_write_payload(const std::string& request_id) {
        if (request_id.empty()) return;
        write_shm_.release_inflight(request_id);
        release_write_blob(request_id);
    }

    void release_write_blob(const std::string& request_id) {
        if (request_id.empty()) return;
        std::lock_guard lock(write_blobs_mutex_);
        if (auto it = write_blobs_.find(request_id); it != write_blobs_.end()) {
            close_blob_handles(it->second);
            write_blobs_.erase(it);
        }
    }

    void close_all_write_blobs() {
        write_shm_.clear_inflight();
        std::lock_guard lock(write_blobs_mutex_);
        for (auto& [id, blob] : write_blobs_) {
            (void)id;
            close_blob_handles(blob);
        }
        write_blobs_.clear();
    }

    bool send_subscriptions_line(const std::vector<std::string>& topics, const std::string& request_id) {
        auto oss = detail::make_json_ostream();
        oss << "{\"event\":\"SET_SUBSCRIPTIONS\",\"topics\":[";
        for (size_t i = 0; i < topics.size(); ++i) {
            if (i > 0) oss << ",";
            oss << "\"" << detail::json_escape(topics[i]) << "\"";
        }
        oss << "]";
        if (!request_id.empty()) {
            oss << ",\"request_id\":\"" << detail::json_escape(request_id) << "\"";
        }
        oss << "}\n";
        return send_command_line(oss.str());
    }

    bool is_event_subscribed(std::string_view event) const {
        if (event == "SCENE_LOADED") {
            auto lock = acquire_receive_scene_lock();
            if (!lock.owns_lock()) return false;
            if (!has_custom_subscriptions_) return true;
            return detail::has_scene_topic(subscriptions_) ||
                   detail::has_native_shader_trees_topic(subscriptions_);
        }
        const std::string_view topic = detail::event_topic(event);
        if (topic.empty()) return true;
        auto lock = acquire_receive_scene_lock();
        if (!lock.owns_lock()) return false;
        if (!has_custom_subscriptions_) return true;
        for (const auto& t : subscriptions_) {
            if (t == topic) return true;
        }
        return false;
    }

    // Receive-thread lock acquisition that stops waiting as soon as stop() is requested,
    // preventing deadlock when a thread holding mutex_ (e.g. in read_scene) calls stop().
    std::unique_lock<std::recursive_mutex> acquire_receive_scene_lock() const {
        std::unique_lock<std::recursive_mutex> lk(mutex_, std::defer_lock);
        while (running_.load(std::memory_order_acquire)) {
            if (lk.try_lock()) return lk;
            std::this_thread::sleep_for(std::chrono::milliseconds(1));
        }
        return lk;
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

    detail::SharedMemoryView* get_mailbox_view(const std::string& name) {
        auto it = mailbox_views_.find(name);
        if (it != mailbox_views_.end() && it->second.address) {
            if (auto pos_it = mailbox_pos_.find(name); pos_it != mailbox_pos_.end()) {
                mailbox_order_.splice(mailbox_order_.end(), mailbox_order_, pos_it->second);
            }
            return &it->second;
        }
        detail::SharedMemoryView view;
        if (!view.open(name)) return nullptr;
        auto [ins_it, inserted] = mailbox_views_.insert_or_assign(name, std::move(view));
        if (auto pos_it = mailbox_pos_.find(name); pos_it != mailbox_pos_.end()) {
            mailbox_order_.splice(mailbox_order_.end(), mailbox_order_, pos_it->second);
        } else {
            mailbox_order_.push_back(name);
            mailbox_pos_[name] = std::prev(mailbox_order_.end());
        }
        while (mailbox_views_.size() > 128 && !mailbox_order_.empty()) {
            const std::string oldest = mailbox_order_.front();
            if (oldest == name) break;
            mailbox_order_.pop_front();
            mailbox_pos_.erase(oldest);
            mailbox_views_.erase(oldest);
        }
        (void)inserted;
        return &ins_it->second;
    }

    void release_mesh_mailboxes(const std::string& mesh_uuid) {
        auto it = mesh_mailbox_names_.find(mesh_uuid);
        if (it == mesh_mailbox_names_.end()) return;
        for (const auto& name : it->second) {
            if (auto pos_it = mailbox_pos_.find(name); pos_it != mailbox_pos_.end()) {
                mailbox_order_.erase(pos_it->second);
                mailbox_pos_.erase(pos_it);
            }
            mailbox_views_.erase(name);
        }
        mesh_mailbox_names_.erase(it);
    }

    void close_mailboxes() {
        mailbox_views_.clear();
        mailbox_order_.clear();
        mailbox_pos_.clear();
        mesh_mailbox_names_.clear();
    }

    bool read_mailbox_payload(const detail::ParsedMessage& msg, size_t required_bytes, std::vector<std::byte>& out) {
        const std::string shm_name = detail::json_unescape(msg.shm_name);
        detail::SharedMemoryView* view = get_mailbox_view(shm_name);
        if (!view || !view->address || !detail::range_fits(0, 16, view->size_bytes())) {
            trigger_torn_recovery();
            return false;
        }
        uint64_t effective_limit = static_cast<uint64_t>(view->size_bytes());
        if (msg.shm_total_size > 0 && static_cast<uint64_t>(msg.shm_total_size) < effective_limit) {
            effective_limit = static_cast<uint64_t>(msg.shm_total_size);
        }
        if (!msg.mesh_uuid.empty() && !shm_name.empty()) {
            auto& names = mesh_mailbox_names_[detail::json_unescape(msg.mesh_uuid)];
            if (std::find(names.begin(), names.end(), shm_name) == names.end()) {
                names.push_back(shm_name);
            }
        }
        const auto* base = static_cast<const std::byte*>(view->address);
        const uint64_t expected_rev = msg.shm_revision;
        for (int attempt = 0; attempt < 16; ++attempt) {
            std::atomic_thread_fence(std::memory_order_acquire);
            uint64_t seq = 0;
            uint64_t payload_size = 0;
            std::memcpy(&seq, base, sizeof(uint64_t));
            std::memcpy(&payload_size, base + sizeof(uint64_t), sizeof(uint64_t));
            if (seq & 1ULL) {
                std::this_thread::sleep_for(std::chrono::milliseconds(1));
                continue;
            }
            if (seq == 0ULL) {
                trigger_torn_recovery();
                return false;
            }
            if (expected_rev != 0ULL) {
                if (seq > expected_rev) {
                    // Superseded by a newer revision whose message follows on the control channel.
                    return false;
                }
                if (seq < expected_rev) {
                    trigger_torn_recovery();
                    return false;
                }
            }
            if (!detail::range_fits(0, required_bytes, payload_size)) {
                trigger_torn_recovery();
                return false;
            }
            if (!detail::range_fits(msg.shm_offset, required_bytes, effective_limit) ||
                !detail::range_fits(msg.shm_offset, required_bytes, view->size_bytes())) {
                trigger_torn_recovery();
                return false;
            }
            std::memcpy(out.data(), base + msg.shm_offset, required_bytes);
            std::atomic_thread_fence(std::memory_order_acquire);
            uint64_t seq_after = 0;
            std::memcpy(&seq_after, base, sizeof(uint64_t));
            if (seq_after == seq && !(seq_after & 1ULL)) {
                return true;
            }
            std::this_thread::sleep_for(std::chrono::milliseconds(1));
        }
        trigger_torn_recovery();
        return false;
    }

    bool read_shm_payload(const detail::ParsedMessage& msg, size_t required_bytes, std::vector<std::byte>& out) {
        if (!msg.has_shm_region || !detail::range_fits(0, required_bytes, msg.shm_size)) return false;
        out.resize(required_bytes);
        if (required_bytes == 0) return true;

        const std::string unescaped_shm_name = detail::json_unescape(msg.shm_name);
        if (!unescaped_shm_name.empty() && unescaped_shm_name != shm_.name) {
            if (msg.shm_is_mailbox) {
                return read_mailbox_payload(msg, required_bytes, out);
            }
            detail::SharedMemoryView blob;
            if (!blob.open(unescaped_shm_name)) {
                trigger_torn_recovery();
                return false;
            }
            if (!detail::range_fits(msg.shm_offset, required_bytes, blob.size_bytes()) ||
                (msg.shm_total_size > 0 &&
                 !detail::range_fits(msg.shm_offset, required_bytes, msg.shm_total_size))) {
                trigger_torn_recovery();
                return false;
            }
            const auto* base = static_cast<const std::byte*>(blob.address) + msg.shm_offset;
            std::memcpy(out.data(), base, required_bytes);
            return true;
        }

        if (!shm_.address) {
            trigger_torn_recovery();
            return false;
        }
        if (!shm_.read_ring_slice(msg.shm_offset, required_bytes, msg.has_shm_generation, msg.shm_generation, out.data())) {
            trigger_torn_recovery();
            return false;
        }
        return true;
    }

    bool decode_mesh_update(const detail::ParsedMessage& msg, DecodedMeshUpdate& out) {
        if (msg.mesh_uuid.empty() || !msg.has_shm_region) return false;
        size_t total = 0;
        const size_t sections[] = {
            msg.coordinates_bytes,
            msg.normals_bytes,
            msg.indices_bytes,
            msg.material_indices_bytes,
            msg.uvs_bytes,
            msg.triangle_loops_bytes,
            msg.extra_uvs_bytes,
            msg.color_attributes_bytes,
            msg.vertex_weights_bytes,
            msg.prim_quads_bytes,
            msg.tangents_bytes,
            msg.generic_attributes_bytes,
        };
        for (size_t s : sections) {
            if (!detail::range_fits(0, s, msg.shm_size) || total > msg.shm_size - s) return false;
            total += s;
        }

        std::vector<std::byte> raw;
        if (!read_shm_payload(msg, total, raw)) return false;

        const std::byte* base = raw.data();
        size_t off = 0;

        MeshData mesh;
        mesh.mesh_uuid = detail::json_unescape(msg.mesh_uuid);
        mesh.has_uv = msg.has_uv;
        mesh.active_uv_layer = detail::json_unescape(msg.active_uv_layer);
        mesh.active_color_attribute = detail::json_unescape(msg.active_color_attribute);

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

        if (msg.index_count > 0 && msg.triangle_loops_bytes >= msg.index_count * sizeof(uint32_t)) {
            mesh.triangle_loops.resize(msg.index_count);
            if (!mesh.triangle_loops.empty()) std::memcpy(mesh.triangle_loops.data(), base + off, msg.index_count * sizeof(uint32_t));
        }
        off += msg.triangle_loops_bytes;

        // Section 7: extra UV layers (non-active layers in uv_layers order)
        if (!msg.uv_layers.empty() && msg.loop_count > 0) {
            const size_t layer_bytes = msg.loop_count * 2 * sizeof(float);
            size_t ex_off = off;
            const size_t ex_end = off + msg.extra_uvs_bytes;
            bool active_used = false;
            mesh.uv_layers.reserve(msg.uv_layers.size());
            for (const auto& meta : msg.uv_layers) {
                UVLayerData layer;
                layer.name = meta.name;
                layer.active = meta.active;
                layer.active_render = meta.active_render;
                if (meta.active && !active_used && !mesh.uvs.empty()) {
                    active_used = true;
                    layer.uvs = mesh.uvs;
                    mesh.uv_layers.push_back(std::move(layer));
                } else if (ex_off + layer_bytes <= ex_end) {
                    layer.uvs.resize(msg.loop_count * 2);
                    std::memcpy(layer.uvs.data(), base + ex_off, layer_bytes);
                    ex_off += layer_bytes;
                    mesh.uv_layers.push_back(std::move(layer));
                }
            }
        }
        off += msg.extra_uvs_bytes;

        // Section 8: color attributes (POINT or CORNER RGBA float32)
        if (!msg.color_attributes.empty() && msg.color_attributes_bytes > 0) {
            size_t c_off = off;
            const size_t c_end = off + msg.color_attributes_bytes;
            mesh.color_attributes.reserve(msg.color_attributes.size());
            for (const auto& meta : msg.color_attributes) {
                if (meta.bytes > c_end - c_off) break;
                const size_t count = (meta.domain == "POINT") ? msg.vertex_count
                                   : (meta.domain == "CORNER" ? msg.loop_count : 0);
                const size_t needed = count * 4 * sizeof(float);
                if (count > 0 && meta.bytes >= needed) {
                    ColorAttributeData attr;
                    attr.name = meta.name;
                    attr.domain = meta.domain;
                    attr.data_type = meta.data_type;
                    attr.active = meta.active;
                    attr.active_render = meta.active_render;
                    attr.values.resize(count * 4);
                    std::memcpy(attr.values.data(), base + c_off, needed);
                    mesh.color_attributes.push_back(std::move(attr));
                }
                c_off += meta.bytes;
            }
        }
        off += msg.color_attributes_bytes;

        // Section 9: sparse CSR vertex group weights
        mesh.vertex_weights.group_names = msg.vertex_group_names;
        if (msg.vertex_weights_bytes > 0 && msg.vertex_weight_count > 0) {
            const size_t off_bytes = (msg.vertex_count + 1) * sizeof(uint32_t);
            const size_t w_bytes = msg.vertex_weight_count * sizeof(float);
            const size_t gi_bytes = msg.vertex_weight_count * sizeof(uint16_t);
            if (off_bytes <= msg.vertex_weights_bytes &&
                w_bytes <= msg.vertex_weights_bytes - off_bytes &&
                gi_bytes <= msg.vertex_weights_bytes - off_bytes - w_bytes) {
                mesh.vertex_weights.offsets.resize(msg.vertex_count + 1);
                mesh.vertex_weights.weights.resize(msg.vertex_weight_count);
                mesh.vertex_weights.group_indices.resize(msg.vertex_weight_count);
                std::memcpy(mesh.vertex_weights.offsets.data(), base + off, off_bytes);
                std::memcpy(mesh.vertex_weights.weights.data(), base + off + off_bytes, w_bytes);
                std::memcpy(mesh.vertex_weights.group_indices.data(), base + off + off_bytes + w_bytes, gi_bytes);
            }
        }
        off += msg.vertex_weights_bytes;

        // Section 10: per-triangle quad vertex indices (T * 4 uint32; v3 == 0xFFFFFFFFu if non-quad)
        if (tri_count > 0 && msg.prim_quads_bytes >= tri_count * 4 * sizeof(uint32_t)) {
            mesh.prim_quads.resize(tri_count * 4);
            std::memcpy(mesh.prim_quads.data(), base + off, tri_count * 4 * sizeof(uint32_t));
        }
        off += msg.prim_quads_bytes;

        // Section 11: MikkTSpace per-loop tangents (L * 4 float32: tx, ty, tz, bitangent_sign)
        mesh.has_tangents = msg.has_tangents;
        if (msg.has_tangents && msg.loop_count > 0 && msg.tangents_bytes >= msg.loop_count * 4 * sizeof(float)) {
            mesh.tangents.resize(msg.loop_count * 4);
            std::memcpy(mesh.tangents.data(), base + off, msg.loop_count * 4 * sizeof(float));
        } else {
            mesh.has_tangents = false;
        }
        off += msg.tangents_bytes;

        // Section 12: generic mesh.attributes (POINT / CORNER / FACE->triangle; float32 or int32)
        if (!msg.generic_attributes.empty() && msg.generic_attributes_bytes > 0) {
            size_t g_off = off;
            const size_t g_end = off + msg.generic_attributes_bytes;
            mesh.generic_attributes.reserve(msg.generic_attributes.size());
            for (const auto& meta : msg.generic_attributes) {
                if (meta.bytes > g_end - g_off) break;
                const size_t elem_count = static_cast<size_t>(meta.count) * static_cast<size_t>(meta.components);
                const size_t needed = elem_count * 4;
                if (elem_count > 0 && meta.bytes >= needed) {
                    GenericAttributeData attr;
                    attr.name = meta.name;
                    attr.domain = meta.domain;
                    attr.data_type = meta.data_type;
                    attr.components = meta.components;
                    attr.count = meta.count;
                    if (meta.data_type == "INT" || meta.data_type == "BOOLEAN") {
                        attr.int_values.resize(elem_count);
                        std::memcpy(attr.int_values.data(), base + g_off, needed);
                    } else {
                        attr.float_values.resize(elem_count);
                        std::memcpy(attr.float_values.data(), base + g_off, needed);
                    }
                    mesh.generic_attributes.push_back(std::move(attr));
                }
                g_off += meta.bytes;
            }
        }

        out.mesh_uuid = mesh.mesh_uuid;
        out.vertices_only = false;
        out.full_mesh = std::move(mesh);
        return true;
    }

    bool decode_mesh_vertices_update(const detail::ParsedMessage& msg, DecodedMeshUpdate& out) {
        if (msg.mesh_uuid.empty() || !msg.has_shm_region) return false;
        if (msg.vertex_count > ((std::numeric_limits<size_t>::max)() / 3) / sizeof(float)) return false;
        const size_t required = msg.vertex_count * 3 * sizeof(float);
        if (msg.coordinates_bytes > msg.shm_size || required > msg.coordinates_bytes) return false;

        std::vector<std::byte> raw;
        if (!read_shm_payload(msg, required, raw)) return false;

        out.mesh_uuid = detail::json_unescape(msg.mesh_uuid);
        out.vertices_only = true;
        out.positions_only.resize(msg.vertex_count * 3);
        if (required > 0) {
            std::memcpy(out.positions_only.data(), raw.data(), required);
        }
        return true;
    }

    void apply_message_locked(const detail::ParsedMessage& msg, bool& changed) {
        if (msg.event == "SCENE_LOADED") {
            close_mailboxes();
            scene_.clear_scene();
            changed = true;
        } else if (msg.event == "VIEW_UPDATE") {
            scene_.view.source = detail::json_unescape(msg.source);
            scene_.view.orthographic = (msg.projection == "ORTHO");
            if (msg.has_matrix) scene_.view.matrix_world = msg.matrix_world;
            scene_.view.has_projection_matrix = msg.has_projection_matrix;
            if (msg.has_projection_matrix) scene_.view.projection_matrix = msg.projection_matrix;
            scene_.view.fov_degrees = static_cast<float>(msg.fov_degrees);
            scene_.view.lens_mm = static_cast<float>(msg.lens_mm);
            scene_.view.sensor_width_mm = static_cast<float>(msg.sensor_width_mm);
            scene_.view.sensor_height_mm = static_cast<float>(msg.sensor_height_mm);
            scene_.view.sensor_fit = msg.sensor_fit.empty() ? std::string("AUTO") : detail::json_unescape(msg.sensor_fit);
            scene_.view.shift_x = static_cast<float>(msg.shift_x);
            scene_.view.shift_y = static_cast<float>(msg.shift_y);
            scene_.view.ortho_scale = static_cast<float>(msg.ortho_scale);
            scene_.view.clip_start = static_cast<float>(msg.clip_start);
            scene_.view.clip_end = static_cast<float>(msg.clip_end);
            scene_.view.dof.use_dof = msg.use_dof;
            scene_.view.dof.focus_distance = static_cast<float>(msg.focus_distance);
            scene_.view.dof.aperture_fstop = static_cast<float>(msg.aperture_fstop);
            scene_.view.dof.aperture_blades = msg.aperture_blades;
            scene_.view.dof.aperture_rotation = static_cast<float>(msg.aperture_rotation);
            scene_.view.dof.aperture_ratio = static_cast<float>(msg.aperture_ratio);
            ++scene_.view_revision;
            ++scene_.revision;
            changed = true;
        } else if (msg.event == "INSTANCE_UPDATE" && !msg.object_uuid.empty() && !msg.mesh_uuid.empty()) {
            const std::string obj_id = detail::json_unescape(msg.object_uuid);
            auto& inst = scene_.instances[obj_id];
            inst.object_uuid = obj_id;
            inst.source_uuid = detail::json_unescape(msg.source_uuid);
            inst.mesh_uuid = detail::json_unescape(msg.mesh_uuid);
            inst.object_type = detail::json_unescape(msg.object_type);
            inst.name = detail::json_unescape(msg.name);
            inst.is_instance = msg.is_instance;
            inst.visibility_flags = msg.has_visibility_flags ? msg.visibility_flags : 0x3Fu;
            inst.is_shadow_catcher = msg.is_shadow_catcher;
            inst.is_holdout = msg.is_holdout;
            inst.visible_viewport = msg.has_visible_viewport ? msg.visible_viewport : true;
            inst.visible_render = msg.has_visible_render ? msg.visible_render : true;
            if (msg.has_material_uuids) inst.material_uuids = msg.material_uuids;
            if (msg.has_collections) inst.collections = msg.collections;
            if (msg.has_matrix) inst.matrix_world = msg.matrix_world;
            ++scene_.structure_revision;
            ++scene_.transform_revision;
            ++scene_.revision;
            changed = true;
        } else if (msg.event == "OBJECT_TRANSFORM" && !msg.object_uuid.empty() && msg.has_matrix) {
            const std::string id = detail::json_unescape(msg.object_uuid);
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
            const std::string id = detail::json_unescape(msg.object_uuid);
            scene_.instances.erase(id);
            scene_.scene_objects.erase(id);
            scene_.modifiers.erase(id);
            ++scene_.modifier_revision;
            ++scene_.structure_revision;
            ++scene_.revision;
            changed = true;
        } else if (msg.event == "OBJECT_MODIFIERS_UPDATE" && !msg.object_uuid.empty()) {
            const std::string id = detail::json_unescape(msg.object_uuid);
            if (msg.modifiers.empty()) {
                scene_.modifiers.erase(id);
            } else {
                scene_.modifiers[id] = msg.modifiers;
            }
            ++scene_.modifier_revision;
            ++scene_.revision;
            changed = true;
        } else if (msg.event == "MESH_DELETE" && !msg.mesh_uuid.empty()) {
            const std::string mesh_id = detail::json_unescape(msg.mesh_uuid);
            scene_.meshes.erase(mesh_id);
            release_mesh_mailboxes(mesh_id);
            ++scene_.mesh_revision;
            ++scene_.revision;
            changed = true;
        } else if (msg.event == "MATERIAL_UPDATE" && !msg.material_uuid.empty()) {
            const std::string mat_id = detail::json_unescape(msg.material_uuid);
            auto& mat = scene_.materials[mat_id];
            mat.material_uuid = mat_id;
            mat.name = detail::json_unescape(msg.name);
            if (msg.has_color) mat.base_color = msg.color;
            mat.metallic = static_cast<float>(msg.metallic);
            mat.roughness = static_cast<float>(msg.roughness);
            mat.use_nodes = msg.use_nodes;
            mat.surface_render_method = msg.surface_render_method.empty()
                ? std::string("DITHERED")
                : detail::json_unescape(msg.surface_render_method);
            mat.use_backface_culling = msg.use_backface_culling;
            mat.displacement_method = msg.displacement_method.empty()
                ? std::string("BUMP")
                : detail::json_unescape(msg.displacement_method);
            mat.pass_index = msg.pass_index;
            mat.textures = msg.textures;
            mat.custom_properties_json = msg.custom_properties_json.empty()
                ? std::string("{}")
                : std::string(msg.custom_properties_json);
            ++scene_.material_revision;
            ++scene_.revision;
            changed = true;
        } else if (msg.event == "MATERIAL_TREE_UPDATE" && !msg.material_uuid.empty()) {
            const std::string mat_id = detail::json_unescape(msg.material_uuid);
            auto& mt = scene_.material_trees[mat_id];
            mt.material_uuid = mat_id;
            mt.name = detail::json_unescape(msg.name);
            mt.use_nodes = msg.use_nodes;
            mt.surface_render_method = msg.surface_render_method.empty()
                ? std::string("DITHERED")
                : detail::json_unescape(msg.surface_render_method);
            mt.use_backface_culling = msg.use_backface_culling;
            mt.displacement_method = msg.displacement_method.empty()
                ? std::string("BUMP")
                : detail::json_unescape(msg.displacement_method);
            mt.nodes_json = msg.nodes_json.empty() ? std::string("[]") : std::string(msg.nodes_json);
            mt.links_json = msg.links_json.empty() ? std::string("[]") : std::string(msg.links_json);
            ++scene_.material_tree_revision;
            ++scene_.revision;
            changed = true;
        } else if (msg.event == "MATERIAL_DELETE" && !msg.material_uuid.empty()) {
            const std::string mat_id = detail::json_unescape(msg.material_uuid);
            scene_.materials.erase(mat_id);
            scene_.material_trees.erase(mat_id);
            ++scene_.material_revision;
            ++scene_.material_tree_revision;
            ++scene_.revision;
            changed = true;
        } else if (msg.event == "IMAGE_UPDATE" && !msg.image_uuid.empty()) {
            const std::string img_id = detail::json_unescape(msg.image_uuid);
            auto& img = scene_.images[img_id];
            img.image_uuid = img_id;
            img.name = detail::json_unescape(msg.name);
            img.filepath = detail::json_unescape(msg.filepath);
            img.filepath_raw = detail::json_unescape(msg.filepath_raw);
            img.source = msg.source.empty() ? std::string("FILE") : detail::json_unescape(msg.source);
            img.file_format = detail::json_unescape(msg.file_format);
            img.width = msg.width;
            img.height = msg.height;
            img.channels = msg.channels;
            img.is_float = msg.is_float;
            img.packed = msg.packed;
            img.colorspace = detail::json_unescape(msg.colorspace);
            img.alpha_mode = msg.alpha_mode.empty() ? std::string("STRAIGHT") : detail::json_unescape(msg.alpha_mode);
            ++scene_.image_revision;
            ++scene_.revision;
            changed = true;
        } else if (msg.event == "IMAGE_DELETE" && !msg.image_uuid.empty()) {
            scene_.images.erase(detail::json_unescape(msg.image_uuid));
            ++scene_.image_revision;
            ++scene_.revision;
            changed = true;
        } else if (msg.event == "ARMATURE_UPDATE" && !msg.object_uuid.empty()) {
            const std::string arm_id = detail::json_unescape(msg.object_uuid);
            auto& arm = scene_.armatures[arm_id];
            arm.object_uuid = arm_id;
            arm.data_uuid = detail::json_unescape(msg.data_uuid);
            arm.name = detail::json_unescape(msg.name);
            if (msg.has_matrix) arm.matrix_world = msg.matrix_world;
            arm.bones = msg.bones;
            ++scene_.armature_revision;
            ++scene_.revision;
            changed = true;
        } else if (msg.event == "ARMATURE_DELETE" && !msg.object_uuid.empty()) {
            scene_.armatures.erase(detail::json_unescape(msg.object_uuid));
            ++scene_.armature_revision;
            ++scene_.revision;
            changed = true;
        } else if (msg.event == "UI_CONTEXT_UPDATE") {
            auto& ui = scene_.ui_context;
            ui.mode = msg.mode.empty() ? std::string("OBJECT") : detail::json_unescape(msg.mode);
            ui.workspace = detail::json_unescape(msg.workspace);
            ui.active_object_uuid = detail::json_unescape(msg.active_object_uuid);
            ui.active_object_name = detail::json_unescape(msg.active_object_name);
            ui.selected_object_uuids = msg.selected_object_uuids;
            ui.active_material_index = msg.active_material_index;
            ui.active_material_uuid = detail::json_unescape(msg.active_material_uuid);
            ui.active_modifier = detail::json_unescape(msg.active_modifier);
            ui.active_shape_key = detail::json_unescape(msg.active_shape_key);
            ui.active_vertex_group = detail::json_unescape(msg.active_vertex_group);
            ui.active_uv_layer = detail::json_unescape(msg.active_uv_layer);
            ui.active_color_attribute = detail::json_unescape(msg.active_color_attribute);
            ui.active_bone = detail::json_unescape(msg.active_bone);
            ui.selected_bones = msg.selected_bones;
            ui.properties_tabs = msg.properties_tabs;
            ui.has_node_editor = msg.has_node_editor;
            ui.node_editor = msg.has_node_editor ? msg.node_editor : NodeEditorContext{};
            ++scene_.ui_context_revision;
            ++scene_.revision;
            changed = true;
        } else if (msg.event == "LIGHT_UPDATE" && !msg.object_uuid.empty()) {
            const std::string light_id = detail::json_unescape(msg.object_uuid);
            auto& l = scene_.lights[light_id];
            l.object_uuid = light_id;
            l.data_uuid = detail::json_unescape(msg.data_uuid);
            l.name = detail::json_unescape(msg.name);
            l.light_type = detail::json_unescape(msg.light_type);
            if (msg.has_color) l.color = {msg.color[0], msg.color[1], msg.color[2]};
            l.energy = static_cast<float>(msg.energy);
            l.exposure = static_cast<float>(msg.exposure);
            l.normalize = msg.normalize;
            l.use_shadow = msg.use_shadow;
            l.use_custom_distance = msg.use_custom_distance;
            l.cutoff_distance = static_cast<float>(msg.cutoff_distance);
            l.use_soft_falloff = msg.use_soft_falloff;
            l.diffuse_factor = static_cast<float>(msg.diffuse_factor);
            l.specular_factor = static_cast<float>(msg.specular_factor);
            l.transmission_factor = static_cast<float>(msg.transmission_factor);
            l.volume_factor = static_cast<float>(msg.volume_factor);
            l.shadow_soft_size = static_cast<float>(msg.shadow_soft_size);
            l.angle = static_cast<float>(msg.angle);
            l.spot_size = static_cast<float>(msg.spot_size);
            l.spot_blend = static_cast<float>(msg.spot_blend);
            l.shape = msg.shape.empty() ? std::string("SQUARE") : detail::json_unescape(msg.shape);
            l.size = msg.has_size_float ? static_cast<float>(msg.size_float) : 1.0f;
            l.size_y = static_cast<float>(msg.size_y);
            l.spread = static_cast<float>(msg.spread);
            l.is_portal = msg.is_portal;
            l.visible_viewport = msg.has_visible_viewport ? msg.visible_viewport : true;
            l.visible_render = msg.has_visible_render ? msg.visible_render : true;
            l.light_link_mode = msg.light_link_mode.empty() ? std::string("ALL") : detail::json_unescape(msg.light_link_mode);
            l.light_link_uuids = msg.light_link_uuids;
            l.shadow_link_mode = msg.shadow_link_mode.empty() ? std::string("ALL") : detail::json_unescape(msg.shadow_link_mode);
            l.shadow_link_uuids = msg.shadow_link_uuids;
            if (msg.has_matrix) l.matrix_world = msg.matrix_world;
            ++scene_.light_revision;
            ++scene_.revision;
            changed = true;
        } else if (msg.event == "LIGHT_DELETE" && !msg.object_uuid.empty()) {
            scene_.lights.erase(detail::json_unescape(msg.object_uuid));
            ++scene_.light_revision;
            ++scene_.revision;
            changed = true;
        } else if (msg.event == "WORLD_UPDATE") {
            scene_.world.world_uuid = detail::json_unescape(msg.world_uuid);
            scene_.world.name = detail::json_unescape(msg.name);
            if (msg.has_color) scene_.world.color = {msg.color[0], msg.color[1], msg.color[2]};
            scene_.world.strength = static_cast<float>(msg.strength);
            scene_.world.environment_texture = detail::json_unescape(msg.environment_texture);
            scene_.world.environment_image_uuid = detail::json_unescape(msg.environment_image_uuid);
            scene_.world.environment_projection = msg.environment_projection.empty()
                ? std::string("EQUIRECTANGULAR")
                : detail::json_unescape(msg.environment_projection);
            scene_.world.environment_rotation = msg.has_environment_rotation ? msg.environment_rotation : Vec3{0.0f, 0.0f, 0.0f};
            scene_.world.environment_scale = msg.has_environment_scale ? msg.environment_scale : Vec3{1.0f, 1.0f, 1.0f};
            scene_.world.has_camera_bg = msg.has_camera_bg_color;
            scene_.world.camera_bg_color = msg.has_camera_bg_color ? msg.camera_bg_color : Vec3{0.05f, 0.05f, 0.05f};
            scene_.world.camera_bg_strength = static_cast<float>(msg.camera_bg_strength);
            ++scene_.world_revision;
            ++scene_.revision;
            changed = true;
        } else if (msg.event == "WORLD_CLEARED") {
            scene_.world = WorldData{};
            ++scene_.world_revision;
            ++scene_.revision;
            changed = true;
        } else if (msg.event == "SCENE_OBJECT_UPDATE" && !msg.object_uuid.empty()) {
            const std::string obj_id = detail::json_unescape(msg.object_uuid);
            auto& obj = scene_.scene_objects[obj_id];
            obj.object_uuid = obj_id;
            obj.object_type = detail::json_unescape(msg.object_type);
            obj.name = detail::json_unescape(msg.name);
            obj.data_uuid = detail::json_unescape(msg.data_uuid);
            if (msg.has_matrix) obj.matrix_world = msg.matrix_world;
            obj.has_camera = msg.has_camera_obj;
            if (msg.has_camera_obj) {
                obj.camera.camera_type = msg.camera_type.empty() ? std::string("PERSP") : detail::json_unescape(msg.camera_type);
                obj.camera.lens_mm = static_cast<float>(msg.lens_mm);
                obj.camera.sensor_width_mm = static_cast<float>(msg.sensor_width_mm);
                obj.camera.sensor_height_mm = static_cast<float>(msg.sensor_height_mm);
                obj.camera.sensor_fit = msg.sensor_fit.empty() ? std::string("AUTO") : detail::json_unescape(msg.sensor_fit);
                obj.camera.shift_x = static_cast<float>(msg.shift_x);
                obj.camera.shift_y = static_cast<float>(msg.shift_y);
                obj.camera.ortho_scale = static_cast<float>(msg.ortho_scale);
                obj.camera.clip_start = static_cast<float>(msg.clip_start);
                obj.camera.clip_end = static_cast<float>(msg.clip_end);
                obj.camera.dof.use_dof = msg.use_dof;
                obj.camera.dof.focus_distance = static_cast<float>(msg.focus_distance);
                obj.camera.dof.aperture_fstop = static_cast<float>(msg.aperture_fstop);
                obj.camera.dof.aperture_blades = msg.aperture_blades;
                obj.camera.dof.aperture_rotation = static_cast<float>(msg.aperture_rotation);
                obj.camera.dof.aperture_ratio = static_cast<float>(msg.aperture_ratio);
            }
            ++scene_.structure_revision;
            ++scene_.revision;
            changed = true;
        } else if (msg.event == "SCENE_UPDATE") {
            auto& info = scene_.scene_info;
            info.scene_uuid = detail::json_unescape(msg.scene_uuid);
            info.name = detail::json_unescape(msg.name);
            info.fps = msg.fps;
            info.fps_base = msg.fps_base;
            info.effective_fps = msg.has_effective_fps
                ? msg.effective_fps
                : (msg.fps_base > 0.0 ? (static_cast<double>(msg.fps) / msg.fps_base) : static_cast<double>(msg.fps));
            info.frame_current = msg.frame_current;
            info.frame_subframe = msg.has_frame_subframe ? msg.frame_subframe : 0.0;
            info.frame_start = msg.frame_start;
            info.frame_end = msg.frame_end;
            info.frame_step = std::max(1, msg.frame_step);
            const int span_frames = std::max(0, info.frame_end - info.frame_start + 1);
            info.frame_count = msg.has_frame_count
                ? msg.frame_count
                : (info.frame_end >= info.frame_start ? ((info.frame_end - info.frame_start) / info.frame_step + 1) : 0);
            info.duration_seconds = msg.has_duration_seconds
                ? msg.duration_seconds
                : (info.effective_fps > 0.0 ? (static_cast<double>(span_frames) / info.effective_fps) : 0.0);
            info.use_preview_range = msg.use_preview_range;
            info.frame_preview_start = msg.frame_preview_start;
            info.frame_preview_end = msg.frame_preview_end;
            info.resolution_x = msg.resolution_x;
            info.resolution_y = msg.resolution_y;
            info.resolution_percentage = msg.resolution_percentage;
            info.pixel_aspect_x = static_cast<float>(msg.pixel_aspect_x);
            info.pixel_aspect_y = static_cast<float>(msg.pixel_aspect_y);
            info.render_engine = detail::json_unescape(msg.render_engine);
            info.active_camera_uuid = detail::json_unescape(msg.active_camera_uuid);
            info.unit_system = msg.unit_system.empty() ? std::string("METRIC") : detail::json_unescape(msg.unit_system);
            info.unit_scale_length = static_cast<float>(msg.unit_scale_length);
            info.view_transform = detail::json_unescape(msg.view_transform);
            info.look = detail::json_unescape(msg.look);
            info.exposure = static_cast<float>(msg.exposure);
            info.gamma = static_cast<float>(msg.gamma);
            info.use_motion_blur = msg.use_motion_blur;
            info.motion_blur_shutter = static_cast<float>(msg.motion_blur_shutter);
            info.motion_blur_position = msg.motion_blur_position.empty()
                ? std::string("CENTER")
                : detail::json_unescape(msg.motion_blur_position);
            info.custom_properties_json = msg.custom_properties_json.empty()
                ? std::string("{}")
                : std::string(msg.custom_properties_json);
            scene_.frame = info.frame_current;
            ++scene_.scene_info_revision;
            ++scene_.revision;
            changed = true;
        } else if (msg.event == "FRAME_CHANGE") {
            scene_.frame = msg.frame;
            scene_.scene_info.frame_current = msg.frame;
            if (msg.has_frame_subframe) {
                scene_.scene_info.frame_subframe = msg.frame_subframe;
            }
            ++scene_.scene_info_revision;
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
        (void)sock;
        if (lines.empty()) return;

        std::vector<BatchItem> batch;
        batch.reserve(lines.size());
        std::vector<WriteAck> acks;
        std::vector<AppMessage> app_messages;

        // Parse JSON and copy shared-memory payloads OUTSIDE scene mutex.
        for (std::string_view line : lines) {
            detail::ParsedMessage msg{};
            const char* p = line.data();
            const char* end = line.data() + line.size();
            if (!detail::parse_json_object(p, end, msg)) continue;
            detail::skip_ws(p, end);
            if (p != end || msg.event.empty()) continue;
            // Server-side snapshot barrier marker: never treated as a scene mutation.
            if (msg.event == "SCENE_SNAPSHOT_COMPLETE") continue;

            if (msg.event == "READY") {
                if (!msg.shared_memory.empty()) shm_.open(detail::json_unescape(msg.shared_memory));
                std::vector<std::string> subs_to_send;
                bool has_custom_subs = false;
                bool server_supports_subs = false;
                bool auto_snap = true;
                {
                    auto lock = acquire_receive_scene_lock();
                    if (!lock.owns_lock()) continue;
                    scene_.protocol_version = msg.protocol_version;
                    scene_.capabilities = msg.has_capabilities ? msg.capabilities : std::vector<std::string>{};
                    ready_shm_size_ = msg.shared_memory_size;
                    server_supports_subs = scene_.has_capability("subscriptions");
                    has_custom_subs = has_custom_subscriptions_;
                    if (has_custom_subs) subs_to_send = subscriptions_;
                    auto_snap = auto_request_snapshot_;
                }
                if (has_custom_subs && server_supports_subs) {
                    send_subscriptions_line(subs_to_send, {});
                }
                if (auto_snap) {
                    send_command_line("{\"event\":\"REQUEST_SNAPSHOT\"}\n");
                }
                continue;
            }
            if (!is_event_subscribed(msg.event)) {
                continue;
            }
            if (msg.event == "WRITE_ACK") {
                WriteAck ack;
                ack.request_id = detail::json_unescape(msg.request_id);
                ack.command = detail::json_unescape(msg.command);
                ack.uuid = detail::json_unescape(msg.uuid);
                ack.error = detail::json_unescape(msg.error);
                ack.result_json = std::string(msg.result_json);
                ack.stdout_text = detail::json_unescape(msg.stdout_text);
                ack.ok = msg.ok;
                if (!ack.request_id.empty()) {
                    release_write_payload(ack.request_id);
                }
                acks.push_back(std::move(ack));
                continue;
            }
            if (msg.event == "APP_MESSAGE") {
                AppMessage am;
                am.channel = detail::json_unescape(msg.channel);
                am.request_id = detail::json_unescape(msg.request_id);
                if (msg.has_shm_region) {
                    if (msg.shm_size > 0) {
                        std::vector<std::byte> raw;
                        if (!read_shm_payload(msg, msg.shm_size, raw)) continue;
                        am.payload_json.assign(reinterpret_cast<const char*>(raw.data()), raw.size());
                    } else {
                        am.payload_json = "null";
                    }
                } else {
                    am.payload_json = msg.payload_json.empty()
                        ? std::string("null")
                        : std::string(msg.payload_json);
                }
                app_messages.push_back(std::move(am));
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

        if (!batch.empty()) {
            // Apply the entire batch under a single lock acquisition.
            bool changed = false;
            bool need_recovery = false;
            uint64_t rev = 0;
            {
                auto lock = acquire_receive_scene_lock();
                if (lock.owns_lock()) {
                    for (auto& item : batch) {
                        if (item.is_mesh) {
                            if (item.mesh.vertices_only) {
                                auto it = scene_.meshes.find(item.mesh.mesh_uuid);
                                if (it == scene_.meshes.end() ||
                                    it->second.positions.size() != item.mesh.positions_only.size()) {
                                    need_recovery = true;
                                } else {
                                    it->second.positions = std::move(item.mesh.positions_only);
                                    it->second.normals.clear();
                                    it->second.per_corner_normals = false;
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
            }
            if (need_recovery) trigger_torn_recovery();
            if (changed) notify_update(rev);
        }

        for (const auto& ack : acks) {
            notify_write_ack(ack);
        }
        for (const auto& am : app_messages) {
            notify_app_message(am);
        }
    }

    void receive_loop() {
        try {
            receive_loop_impl();
        } catch (...) {
            running_.store(false, std::memory_order_release);
            connected_.store(false, std::memory_order_release);
        }
        running_.store(false, std::memory_order_release);
        connected_.store(false, std::memory_order_release);
        close_all_write_blobs();
    }

    void receive_loop_impl() {
        uint32_t preferred_pid = 0;
        std::optional<SessionInfo> pending_switch_target;
        while (running_.load(std::memory_order_acquire)) {
            auto sessions = discover_sessions();
            SessionInfo target{};
            const int delta = switch_delta_.exchange(0, std::memory_order_acq_rel);
            const int explicit_idx = switch_index_.exchange(-1, std::memory_order_acq_rel);

            if (pending_switch_target.has_value()) {
                target = *pending_switch_target;
                pending_switch_target.reset();
                preferred_pid = target.pid;
            } else if (pinned_port_ != 0) {
                target.host = "127.0.0.1";
                target.port = pinned_port_;
                for (const auto& s : sessions) {
                    if (s.port == pinned_port_) {
                        target = s;
                        break;
                    }
                }
            } else if (!sessions.empty()) {
                if (const auto idx = detail::resolve_switch_target_index(sessions, preferred_pid, delta, explicit_idx)) {
                    target = sessions[*idx];
                } else {
                    bool found_cur = false;
                    for (const auto& s : sessions) {
                        if (s.pid == preferred_pid) {
                            target = s;
                            found_cur = true;
                            break;
                        }
                    }
                    if (!found_cur) target = sessions.front();
                }
                preferred_pid = target.pid;
            } else {
                target.host = "127.0.0.1";
                target.port = 8765;
                preferred_pid = 0;
            }

            {
                auto lock = acquire_receive_scene_lock();
                if (!lock.owns_lock()) return;
                active_session_ = target;
                total_sessions_ = sessions.size();
            }

            SOCKET sock = ::socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
            if (sock == INVALID_SOCKET) {
                running_.store(false, std::memory_order_release);
                return;
            }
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
            DWORD send_timeout_ms = 2000;
            setsockopt(sock, SOL_SOCKET, SO_SNDTIMEO, reinterpret_cast<const char*>(&send_timeout_ms), sizeof(send_timeout_ms));
            {
                std::lock_guard lock(send_mutex_);
                active_sock_ = sock;
            }
            connected_.store(true, std::memory_order_release);

            static constexpr size_t MAX_INCOMING_LINE_BYTES = 16 * 1024 * 1024;
            std::string pending;
            size_t scan_pos = 0;
            std::array<char, 65536> buf{};
            bool switching = false;
            while (running_.load(std::memory_order_acquire)) {
                if (switch_delta_.load(std::memory_order_acquire) != 0 ||
                    switch_index_.load(std::memory_order_acquire) >= 0) {
                    // Consume the request before deciding whether it actually changes session.
                    const int delta_req = switch_delta_.exchange(0, std::memory_order_acq_rel);
                    const int idx_req = switch_index_.exchange(-1, std::memory_order_acq_rel);
                    if (pinned_port_ == 0) {
                        const auto current_sessions = discover_sessions();
                        if (const auto target_idx = detail::resolve_switch_target_index(
                                current_sessions, target.pid, delta_req, idx_req)) {
                            const SessionInfo& candidate = current_sessions[*target_idx];
                            const bool same_session =
                                (target.pid != 0 && candidate.pid == target.pid) ||
                                candidate.port == target.port;
                            if (!same_session) {
                                pending_switch_target = candidate;
                                switching = true;
                                break;
                            }
                        }
                    }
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
                bool oversized = false;
                while ((nl = pending.find('\n', scan_pos)) != std::string::npos) {
                    const size_t line_len = nl - start;
                    if (line_len > MAX_INCOMING_LINE_BYTES) {
                        oversized = true;
                        break;
                    }
                    if (line_len > 0) {
                        lines.emplace_back(pending.data() + start, line_len);
                    }
                    start = nl + 1;
                    scan_pos = start;
                }
                if (oversized) break;
                if (!lines.empty()) {
                    process_message_batch(lines, sock);
                }
                if (start > 0) {
                    pending.erase(0, start);
                    scan_pos = pending.size();
                } else {
                    scan_pos = pending.size();
                    if (pending.size() > MAX_INCOMING_LINE_BYTES) break;
                }
            }

            connected_.store(false, std::memory_order_release);
            {
                std::lock_guard lock(send_mutex_);
                active_sock_ = INVALID_SOCKET;
            }
            shm_.close();
            close_mailboxes();
            closesocket(sock);
            uint64_t rev = 0;
            bool had_scene_data = false;
            if (running_.load(std::memory_order_acquire)) {
                // Skip scene reset on external stop(): a caller holding mutex_ in read_scene()
                // may be joining this thread. All cleanup above uses independent locks/handles.
                auto lock = acquire_receive_scene_lock();
                if (lock.owns_lock() && scene_.revision > 0) {
                    scene_.clear_scene(true);
                    rev = scene_.revision;
                    had_scene_data = true;
                }
            }
            if (had_scene_data) {
                notify_update(rev);
            }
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
    mutable std::recursive_mutex mutex_;
    SceneState scene_;
    SessionInfo active_session_;
    size_t total_sessions_ = 0;
    detail::SharedMemoryView shm_;
    uint64_t ready_shm_size_ = 0;
    std::unordered_map<std::string, detail::SharedMemoryView> mailbox_views_;
    std::list<std::string> mailbox_order_;
    std::unordered_map<std::string, std::list<std::string>::iterator> mailbox_pos_;
    std::unordered_map<std::string, std::vector<std::string>> mesh_mailbox_names_;
    detail::SharedMemoryWriter write_shm_;
    std::mutex write_blobs_mutex_;
    std::unordered_map<std::string, WriteBlob> write_blobs_;
    std::atomic<uint64_t> write_blob_seq_{0};
    std::atomic<uint64_t> app_msg_seq_{0};
    std::chrono::steady_clock::time_point last_torn_recovery_{};
    std::mutex send_mutex_;
    SOCKET active_sock_ = INVALID_SOCKET;
    std::mutex callback_mutex_;
    UpdateCallback on_update_;
    WriteAckCallback on_write_ack_;
    AppMessageCallback on_app_message_;
    std::vector<std::string> subscriptions_;
    bool has_custom_subscriptions_ = false;
    std::optional<bool> auto_request_snapshot_override_;
    bool auto_request_snapshot_ = true;
};

} // namespace adlivelink
