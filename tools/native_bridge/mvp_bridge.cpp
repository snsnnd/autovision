// mvp_bridge.cpp - Headless & TCP-18066 Native MVP_BaseLib CLI Bridge (UTF-8 JSON output)
// Build via tools/build_native_bridge.ps1 (links MVP_BaseLib.lib, ws2_32.lib).
//
// Safety invariants (docs/native-kernel-refactor.md Phase 0):
//  * SDK strings are copied through bounded, NUL-terminated readers;
//  * MSG_HEAD/DATA_SEG_HEAD traversal is bounded by MsgLen/SegDataLen;
//  * image buffers are validated (type, dimensions, stride, size) and copied
//    into an owned snapshot before any further SDK call;
//  * MVP_Clear() runs on every post-initialization exit path (RAII guard);
//  * mutating steps fail closed: a failed setter/link/step stops the operation
//    instead of continuing to a partially configured kernel.
//  * stdout carries exactly one JSON protocol line; diagnostics go to stderr.

#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <winsock2.h>
#include <ws2tcpip.h>
#include <windows.h>
#include <shellapi.h>

#include <algorithm>
#include <atomic>
#include <cctype>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <deque>
#include <iostream>
#include <iterator>
#include <map>
#include <memory>
#include <mutex>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <limits>
#include <sstream>
#include <stdexcept>
#include <string>
#include <sys/stat.h>
#include <vector>

#include "UI_Interface.h"

#pragma comment(lib, "ws2_32.lib")
#pragma comment(lib, "version.lib")

namespace {

struct BridgeError : std::runtime_error {
    std::string code;
    BridgeError(const std::string& error_code, const std::string& message)
        : std::runtime_error(message), code(error_code) {}
};

constexpr int kMaxImageDimension = 65536;
constexpr int64_t kMaxImageBytes = 256LL * 1024 * 1024;

std::string utf8_to_gbk(const std::string& s, bool strict = false) {
    if (s.empty()) return "";
    if (s.find('\0') != std::string::npos) return "";
    int wlen = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, s.c_str(), -1, nullptr, 0);
    if (wlen <= 0) return "";
    std::wstring wbuf(static_cast<size_t>(wlen), L'\0');
    if (MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, s.c_str(), -1, &wbuf[0], wlen) != wlen) return "";
    DWORD flags = strict ? WC_NO_BEST_FIT_CHARS : 0;
    int glen = WideCharToMultiByte(936, flags, wbuf.c_str(), -1, nullptr, 0, nullptr, nullptr);
    if (glen <= 0) return "";
    std::string out(static_cast<size_t>(glen), '\0');  // Win32 length includes NUL
    BOOL substituted = FALSE;
    if (WideCharToMultiByte(936, flags, wbuf.c_str(), -1, &out[0], glen, nullptr, &substituted) != glen ||
        (strict && substituted)) return "";
    out.resize(static_cast<size_t>(glen) - 1);  // drop trailing NUL
    return out;
}

std::string gbk_to_utf8(const char* s) {
    if (!s || !*s) return "";
    int wlen = MultiByteToWideChar(936, 0, s, -1, nullptr, 0);
    if (wlen <= 0) return "";
    std::wstring wbuf(static_cast<size_t>(wlen), L'\0');
    if (MultiByteToWideChar(936, 0, s, -1, &wbuf[0], wlen) != wlen) return "";
    int ulen = WideCharToMultiByte(CP_UTF8, 0, wbuf.c_str(), -1, nullptr, 0, nullptr, nullptr);
    if (ulen <= 0) return "";
    std::string out(static_cast<size_t>(ulen), '\0');
    if (WideCharToMultiByte(CP_UTF8, 0, wbuf.c_str(), -1, &out[0], ulen, nullptr, nullptr) != ulen) return "";
    out.resize(static_cast<size_t>(ulen) - 1);  // drop trailing NUL
    return out;
}

// Read a NUL-terminated GBK string from a fixed-size SDK array (e.g. Msg.Str[1024]).
std::string fixed_gbk_to_utf8(const char* data, size_t capacity) {
    if (!data || capacity == 0) return "";
    size_t len = 0;
    while (len < capacity && data[len] != '\0') ++len;
    if (len == capacity) return "";  // missing terminator: refuse to read past the field
    std::string raw(data, len);
    return gbk_to_utf8(raw.c_str());
}

std::string json_escape(const std::string& in) {
    std::string out;
    out.reserve(in.size() + 8);
    for (unsigned char c : in) {
        switch (c) {
            case '"': out += "\\\""; break;
            case '\\': out += "\\\\"; break;
            case '\b': out += "\\b"; break;
            case '\f': out += "\\f"; break;
            case '\n': out += "\\n"; break;
            case '\r': out += "\\r"; break;
            case '\t': out += "\\t"; break;
            default:
                if (c < 0x20) {
                    char buf[8];
                    snprintf(buf, sizeof(buf), "\\u%04x", static_cast<unsigned int>(c));
                    out += buf;
                } else {
                    out.push_back(static_cast<char>(c));
                }
        }
    }
    return out;
}

std::string json_str(const std::string& utf8) {
    return "\"" + json_escape(utf8) + "\"";
}

std::string runtime_fields() {
    std::wstring path(32768, L'\0');
    HMODULE dll = GetModuleHandleW(L"MVP_BaseLib.dll");
    DWORD len = dll ? GetModuleFileNameW(dll, path.data(), static_cast<DWORD>(path.size())) : 0;
    path.resize(len < path.size() ? len : 0);
    DWORD ignored = 0;
    DWORD size = GetFileVersionInfoSizeW(path.c_str(), &ignored);
    std::vector<unsigned char> bytes(size);
    void* raw = nullptr;
    UINT count = 0;
    std::ostringstream version;
    if (size && GetFileVersionInfoW(path.c_str(), 0, size, bytes.data()) &&
        VerQueryValueW(bytes.data(), L"\\", &raw, &count) && count >= sizeof(VS_FIXEDFILEINFO)) {
        const auto& v = *static_cast<VS_FIXEDFILEINFO*>(raw);
        version << HIWORD(v.dwFileVersionMS) << '.' << LOWORD(v.dwFileVersionMS)
                << '.' << HIWORD(v.dwFileVersionLS) << '.' << LOWORD(v.dwFileVersionLS);
    }
    return "\"protocol_version\":2,\"bridge_version\":\"vcli-mvp-bridge-2.0.1\","
           "\"build_arch\":\"x64\",\"runtime_dll_path\":" + json_str(std::filesystem::path(path).u8string()) +
           ",\"runtime_version\":" + json_str(version.str());
}

void probe_stage(const char* stage) {
    std::cerr << "VCLI_STAGE:" << stage << std::endl;
}

bool check_port_open(const char* host, unsigned short port) {
    WSADATA wsa;
    if (WSAStartup(MAKEWORD(2, 2), &wsa) != 0) return false;
    SOCKET s = socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
    bool open = false;
    if (s != INVALID_SOCKET) {
        sockaddr_in addr{};
        addr.sin_family = AF_INET;
        addr.sin_port = htons(port);
        inet_pton(AF_INET, host ? host : "127.0.0.1", &addr.sin_addr);
        open = (connect(s, reinterpret_cast<sockaddr*>(&addr), sizeof(addr)) == 0);
        closesocket(s);
    }
    WSACleanup();
    return open;
}

std::vector<std::string> get_cmd_args_utf8() {
    int nArgs = 0;
    LPWSTR* wargv = CommandLineToArgvW(GetCommandLineW(), &nArgs);
    std::vector<std::string> out;
    if (!wargv) return out;
    for (int i = 0; i < nArgs; ++i) {
        int ulen = WideCharToMultiByte(CP_UTF8, 0, wargv[i], -1, nullptr, 0, nullptr, nullptr);
        if (ulen > 0) {
            std::string s(static_cast<size_t>(ulen), '\0');
            if (WideCharToMultiByte(CP_UTF8, 0, wargv[i], -1, &s[0], ulen, nullptr, nullptr) == ulen) {
                s.resize(static_cast<size_t>(ulen) - 1);
                out.push_back(std::move(s));
            } else {
                out.push_back("");
            }
        } else {
            out.push_back("");
        }
    }
    LocalFree(wargv);
    return out;
}

// ---- Bounded MSG_HEAD/DATA_SEG_HEAD traversal --------------------------------

struct SegmentView {
    DATA_SEG_HEAD* head = nullptr;
    const BYTE* body = nullptr;
    unsigned int body_len = 0;
};

// MsgLen is the total size of the message buffer, including MSG_HEAD (vendor
// code allocates/copies exactly MsgLen bytes).
bool message_total_len(const MSG_HEAD* msg, unsigned int& total, std::string& err) {
    if (!msg) {
        err = "SDK returned a null message";
        return false;
    }
    if (msg->MsgLen < sizeof(MSG_HEAD) || msg->MsgLen > 16u * 1024u * 1024u) {
        err = "invalid message length";
        return false;
    }
    total = msg->MsgLen;
    return true;
}

bool next_segment(const MSG_HEAD* msg, unsigned int total, unsigned int& offset, SegmentView& view,
                  std::string& err) {
    if (offset > total || total - offset < sizeof(DATA_SEG_HEAD)) {
        err = "segment header exceeds message bounds";
        return false;
    }
    auto* head = reinterpret_cast<DATA_SEG_HEAD*>(reinterpret_cast<BYTE*>(const_cast<MSG_HEAD*>(msg)) + offset);
    if (head->SegDataLen < sizeof(DATA_SEG_HEAD) || head->SegDataLen > total - offset) {
        err = "segment length exceeds message bounds";
        return false;
    }
    view.head = head;
    view.body = reinterpret_cast<const BYTE*>(head) + sizeof(DATA_SEG_HEAD);
    view.body_len = head->SegDataLen - sizeof(DATA_SEG_HEAD);
    offset += head->SegDataLen;
    return true;
}

bool read_cstr(const BYTE* body, unsigned int body_len, unsigned int& cursor, std::string& out,
               std::string& err) {
    if (cursor >= body_len) {
        err = "string field starts beyond segment";
        return false;
    }
    const char* start = reinterpret_cast<const char*>(body + cursor);
    const void* nul = memchr(start, '\0', static_cast<size_t>(body_len - cursor));
    if (!nul) {
        err = "unterminated string field in segment";
        return false;
    }
    out.assign(start, static_cast<const char*>(nul) - start);
    cursor = static_cast<unsigned int>(reinterpret_cast<const BYTE*>(nul) - body) + 1;
    return true;
}

bool seg_first_name(const SegmentView& view, std::string& out, std::string& err) {
    unsigned int cursor = 0;
    return read_cstr(view.body, view.body_len, cursor, out, err);
}

// ---- Owned image snapshot ----------------------------------------------------

struct ImageSnapshot {
    int width = 0;
    int height = 0;
    int bpp = 0;
    int stride = 0;
    std::vector<unsigned char> pixels;
    std::string message;
    SHAPE_REPORT_DATA std_shape{};
    SHAPE_REPORT_DATA actual_shape{};
    SHAPE_REPORT_DATA region_shape{};
};

bool bpp_for_image_type(int image_type, int& bpp) {
    switch (image_type) {
        case PIXEL_FORMAT_MONO8: bpp = 1; return true;
        case PIXEL_FORMAT_RGB24: bpp = 3; return true;
        case PIXEL_FORMAT_RGB32: bpp = 4; return true;
        default: return false;
    }
}

bool validate_and_copy_image(const IMAGE_REPORT_DATA& img, ImageSnapshot& out, std::string& err) {
    int64_t w64 = static_cast<int64_t>(img.right) - static_cast<int64_t>(img.left);
    int64_t h64 = static_cast<int64_t>(img.bottom) - static_cast<int64_t>(img.top);
    if (w64 <= 0 || h64 <= 0 || w64 > kMaxImageDimension || h64 > kMaxImageDimension) {
        err = "invalid image dimensions";
        return false;
    }
    if (!img.pImageBuff || img.ImageSize <= 0) {
        err = "empty image buffer";
        return false;
    }
    int bpp = 0;
    if (!bpp_for_image_type(img.ImageType, bpp)) {
        err = "unsupported image type " + std::to_string(img.ImageType);
        return false;
    }
    int64_t img_size = static_cast<int64_t>(img.ImageSize);
    if (img_size > kMaxImageBytes) {
        err = "image buffer exceeds safety limit";
        return false;
    }
    int64_t row_bytes = w64 * bpp;
    int64_t stride64 = img_size / h64;
    if (row_bytes <= 0 || stride64 < row_bytes) {
        err = "image stride smaller than row width";
        return false;
    }
    // Last row must be fully readable inside the declared buffer.
    int64_t needed = stride64 * (h64 - 1) + row_bytes;
    if (needed > img_size) {
        err = "image buffer shorter than declared geometry";
        return false;
    }
    out.width = static_cast<int>(w64);
    out.height = static_cast<int>(h64);
    out.bpp = bpp;
    out.stride = static_cast<int>(stride64);
    // Owned copy of exactly the validated region; no SDK pointer is retained.
    out.pixels.resize(static_cast<size_t>(img_size));
    memcpy(out.pixels.data(), img.pImageBuff, static_cast<size_t>(img_size));
    return true;
}

std::string shape_json(const SHAPE_REPORT_DATA& shape, bool full_shape) {
    std::ostringstream os;
    const char* type_name = "unknown";
    const char* note = nullptr;
    switch (shape.ShapeType) {
        case MVP_SHAPE_RECT: type_name = "rect"; break;
        case MVP_SHAPE_CIRCLE: type_name = "circle"; break;
        case MVP_SHAPE_ELLIPSE: type_name = "ellipse"; break;
        case MVP_SHAPE_POLYGON3:
        case MVP_SHAPE_POLYGON4:
        case MVP_SHAPE_POLYGON5:
        case MVP_SHAPE_POLYGON6:
        case MVP_SHAPE_POLYGON7:
        case MVP_SHAPE_POLYGON8:
            type_name = "polygon"; break;
        case MVP_SHAPE_LINE: type_name = "lines"; break;
        // DIR_LINE (9), DIR_ARC (10) and POINT (12) have no verified payload
        // ABI in this SDK build; report raw_type instead of guessing.
        default: note = "unsupported_shape_type"; break;
    }
    os << "{\"type\":" << json_str(type_name)
       << ",\"raw_type\":" << shape.ShapeType;
    if (note) os << ",\"note\":" << json_str(note);
    switch (shape.ShapeType) {
        case MVP_SHAPE_RECT: {
            int l = std::min(shape.Rect.left, shape.Rect.right);
            int t = std::min(shape.Rect.top, shape.Rect.bottom);
            int r = std::max(shape.Rect.left, shape.Rect.right);
            int b = std::max(shape.Rect.top, shape.Rect.bottom);
            os << ",\"bbox\":[" << l << "," << t << "," << r << "," << b << "]"
               << ",\"center\":[" << (l + r) / 2 << "," << (t + b) / 2 << "]";
            break;
        }
        case MVP_SHAPE_CIRCLE:
            os << ",\"center\":[" << shape.Circle.Ox << "," << shape.Circle.Oy << "]"
               << ",\"radius\":" << shape.Circle.r;
            break;
        case MVP_SHAPE_ELLIPSE:
            os << ",\"center\":[" << shape.Ellipse.Ox << "," << shape.Ellipse.Oy << "]"
               << ",\"a\":" << shape.Ellipse.a << ",\"b\":" << shape.Ellipse.b;
            break;
        case MVP_SHAPE_POLYGON3:
        case MVP_SHAPE_POLYGON4:
        case MVP_SHAPE_POLYGON5:
        case MVP_SHAPE_POLYGON6:
        case MVP_SHAPE_POLYGON7:
        case MVP_SHAPE_POLYGON8: {
            int count = shape.Polygon.PointNum;
            if (count < 0 || count > MAX_HANDLE_NUM) count = 0;  // never read past the fixed arrays
            os << ",\"point_count\":" << count << ",\"points\":[";
            if (full_shape) {
                for (int i = 0; i < count; ++i) {
                    if (i) os << ",";
                    os << "[" << shape.Polygon.x[i] << "," << shape.Polygon.y[i] << "]";
                }
            }
            os << "]";
            break;
        }
        case MVP_SHAPE_LINE: {
            int count = shape.Lines.LineNum;
            if (count < 0 || count > MAX_HANDLE_NUM) count = 0;
            os << ",\"line_count\":" << count << ",\"lines\":[";
            if (full_shape) {
                for (int i = 0; i < count; ++i) {
                    if (i) os << ",";
                    os << "[" << shape.Lines.x0[i] << "," << shape.Lines.y0[i] << ","
                       << shape.Lines.x1[i] << "," << shape.Lines.y1[i] << "]";
                }
            }
            os << "]";
            break;
        }
        default:
            break;  // unsupported shapes expose only raw_type + note
    }
    os << "}";
    return os.str();
}

bool snapshot_remote_image(const std::string& component, int command_id, ImageSnapshot& out,
                           std::string& err) {
    int out_size = 0;
    char* raw = MVP_ComponentCommand(const_cast<char*>(utf8_to_gbk(component).c_str()), command_id,
                                     nullptr, 0, &out_size);
    if (!raw) {
        err = "MVP_ComponentCommand 未返回图像: " + component;
        return false;
    }
    if (out_size < static_cast<int>(sizeof(IMAGE_REPORT_DATA))) {
        err = "远程图像头长度不足";
        return false;
    }
    IMAGE_REPORT_DATA header{};
    memcpy(&header, raw, sizeof(header));
    size_t available = static_cast<size_t>(out_size) - sizeof(IMAGE_REPORT_DATA);
    if (header.ImageSize < 0 || static_cast<size_t>(header.ImageSize) > available) {
        err = "远程图像像素长度超出返回缓冲";
        return false;
    }
    IMAGE_REPORT_DATA owned = header;
    owned.pImageBuff = reinterpret_cast<BYTE*>(raw) + sizeof(IMAGE_REPORT_DATA);
    if (!validate_and_copy_image(owned, out, err)) return false;
    out.message.clear();
    return true;
}

bool snapshot_proc_result(const PROC_IMAGE_RESULT* res, ImageSnapshot& out, std::string& err) {
    if (!res) {
        err = "SDK returned a null image result";
        return false;
    }
    if (!validate_and_copy_image(res->OutputImage, out, err)) return false;
    out.message = fixed_gbk_to_utf8(res->Msg.Str, sizeof(res->Msg.Str));
    // Copy shapes while the kernel result is still owned/valid.
    memcpy(&out.std_shape, &res->StdShape, sizeof(out.std_shape));
    memcpy(&out.actual_shape, &res->ActualShape, sizeof(out.actual_shape));
    memcpy(&out.region_shape, &res->RegionShape, sizeof(out.region_shape));
    return true;
}

bool write_bmp_from_snapshot(const ImageSnapshot& snap, const std::string& out_path_gbk, std::string& err) {
    int w = snap.width;
    int h = snap.height;
    int dst_bpp = (snap.bpp == 1) ? 1 : 3;
    int64_t dst_stride64 = ((static_cast<int64_t>(w) * dst_bpp + 3) / 4) * 4;
    int64_t pixel_bytes64 = dst_stride64 * h;
    int palette_size = (dst_bpp == 1) ? (256 * 4) : 0;
    int64_t header_size64 = 14 + 40 + palette_size;
    int64_t file_bytes64 = header_size64 + pixel_bytes64;
    if (dst_stride64 <= 0 || pixel_bytes64 <= 0 || file_bytes64 > static_cast<int64_t>(UINT32_MAX)) {
        err = "BMP size overflows";
        return false;
    }

    BITMAPFILEHEADER bfh{};
    bfh.bfType = 0x4D42;
    bfh.bfOffBits = static_cast<DWORD>(header_size64);
    bfh.bfSize = static_cast<DWORD>(file_bytes64);

    BITMAPINFOHEADER bih{};
    bih.biSize = sizeof(BITMAPINFOHEADER);
    bih.biWidth = w;
    bih.biHeight = -h;  // top-down
    bih.biPlanes = 1;
    bih.biBitCount = static_cast<WORD>(dst_bpp * 8);
    bih.biCompression = BI_RGB;
    bih.biSizeImage = static_cast<DWORD>(pixel_bytes64);

    std::ofstream f(out_path_gbk, std::ios::binary);
    if (!f) {
        err = "cannot open output file for write";
        return false;
    }
    f.write(reinterpret_cast<const char*>(&bfh), sizeof(bfh));
    f.write(reinterpret_cast<const char*>(&bih), sizeof(bih));
    if (dst_bpp == 1) {
        for (int i = 0; i < 256; ++i) {
            unsigned char entry[4] = {static_cast<unsigned char>(i), static_cast<unsigned char>(i),
                                      static_cast<unsigned char>(i), 0};
            f.write(reinterpret_cast<const char*>(entry), 4);
        }
    }

    std::vector<unsigned char> row(static_cast<size_t>(dst_stride64), 0);
    for (int y = 0; y < h; ++y) {
        if (snap.bpp == 1) {
            memcpy(row.data(), snap.pixels.data() + static_cast<size_t>(y) * snap.stride,
                   static_cast<size_t>(w));
        } else if (snap.bpp == 3) {
            const unsigned char* src = snap.pixels.data() + static_cast<size_t>(y) * snap.stride;
            for (int x = 0; x < w; ++x) {
                row[x * 3 + 0] = src[x * 3 + 0];
                row[x * 3 + 1] = src[x * 3 + 1];
                row[x * 3 + 2] = src[x * 3 + 2];
            }
        } else {
            const unsigned char* src = snap.pixels.data() + static_cast<size_t>(y) * snap.stride;
            for (int x = 0; x < w; ++x) {
                row[x * 3 + 0] = src[x * 4 + 0];
                row[x * 3 + 1] = src[x * 4 + 1];
                row[x * 3 + 2] = src[x * 4 + 2];
            }
        }
        f.write(reinterpret_cast<const char*>(row.data()), static_cast<std::streamsize>(dst_stride64));
    }
    f.flush();
    bool ok = static_cast<bool>(f);
    f.close();
    if (!ok) {
        err = "failed while writing BMP";
        return false;
    }
    return true;
}

// ---- Tree / attributes -------------------------------------------------------

struct TreeInfo {
    struct SlotInfo {
        std::string name;
        std::string owner;
        int type = 0;
        int subtype = 0;
    };
    std::string project;
    std::string libs;
    std::vector<std::string> factories;
    std::vector<std::string> components;
    std::vector<std::pair<std::string, int>> component_details;
    std::vector<SlotInfo> slots;
};

bool read_tree(TreeInfo& info, std::string& err, bool trace = false) {
    if (trace) probe_stage("project");
    info.project = gbk_to_utf8(MVP_GetAttrVal(const_cast<char*>(utf8_to_gbk("组件管理器").c_str()),
                                              const_cast<char*>(utf8_to_gbk("当前工程名称").c_str())));
    if (trace) probe_stage("libraries");
    info.libs = gbk_to_utf8(MVP_GetAttrVal(const_cast<char*>(utf8_to_gbk("组件管理器").c_str()),
                                           const_cast<char*>(utf8_to_gbk("已使用的库文件").c_str())));

    if (trace) probe_stage("component_tree");
    MSG_HEAD* pTree = MVP_GetComponentTree();
    if (!pTree) {
        err = "MVP_GetComponentTree returned NULL";
        return false;
    }
    unsigned int total = 0;
    if (!message_total_len(pTree, total, err)) return false;
    unsigned int offset = sizeof(MSG_HEAD);
    unsigned int seg_count = pTree->DataSegNum;
    std::string current_component;
    for (unsigned int i = 0; i < seg_count; ++i) {
        SegmentView view;
        if (!next_segment(pTree, total, offset, view, err)) return false;
        std::string name;
        if (!seg_first_name(view, name, err)) return false;
        std::string nameUtf8 = gbk_to_utf8(name.c_str());
        if (view.head->DataType == COM_TYPE_FACTORY) {
            info.factories.push_back(nameUtf8);
        } else if (view.head->DataType == COM_TYPE_COMPONENT) {
            current_component = nameUtf8;
            info.components.push_back(nameUtf8);
            info.component_details.push_back({nameUtf8, static_cast<int>(view.head->SubType)});
        } else if (view.head->DataType == COM_TYPE_SEND_SLOT ||
                   view.head->DataType == COM_TYPE_RECV_SLOT) {
            info.slots.push_back({nameUtf8, current_component, static_cast<int>(view.head->DataType),
                                  static_cast<int>(view.head->SubType)});
        }
    }
    return true;
}

std::string build_tree_json(const TreeInfo& info) {
    std::ostringstream os;
    os << "{";
    os << "\"project\":" << json_str(info.project) << ",";
    os << "\"libs\":" << json_str(info.libs) << ",";
    os << "\"factories\":[";
    for (size_t i = 0; i < info.factories.size(); ++i) {
        if (i) os << ",";
        os << json_str(info.factories[i]);
    }
    os << "],\"components\":[";
    for (size_t i = 0; i < info.components.size(); ++i) {
        if (i) os << ",";
        os << json_str(info.components[i]);
    }
    os << "],\"component_details\":[";
    for (size_t i = 0; i < info.component_details.size(); ++i) {
        if (i) os << ",";
        os << "{\"name\":" << json_str(info.component_details[i].first)
           << ",\"subtype\":" << info.component_details[i].second << "}";
    }
    os << "],\"slots\":[";
    for (size_t i = 0; i < info.slots.size(); ++i) {
        if (i) os << ",";
        os << "{\"name\":" << json_str(info.slots[i].name)
           << ",\"owner\":" << json_str(info.slots[i].owner)
           << ",\"type\":" << info.slots[i].type
           << ",\"subtype\":" << info.slots[i].subtype << "}";
    }
    os << "]}";
    return os.str();
}

bool build_attrs_json(const std::string& comp_utf8, std::string& out_json, bool& found, std::string& err,
                      const std::string& mode = "attrs") {
    std::string compGbk = utf8_to_gbk(comp_utf8);
    found = false;
    if (mode == "links") probe_stage("attribute_catalog");
    MSG_HEAD* pAttrs = MVP_GetComponentAttrInfo(const_cast<char*>(compGbk.c_str()), ATTR_FILTER_ALL);
    if (!pAttrs) {
        out_json = "{\"found\":false,\"component\":" + json_str(comp_utf8) + ",\"attributes\":[]}";
        return true;
    }
    unsigned int total = 0;
    if (!message_total_len(pAttrs, total, err)) return false;

    struct AttrRow {
        std::string name, name_gbk, group, desc, val, real_val, link, type_str;
        int subtype = 0;
        bool output = false, readonly = false, has_link = false;
    };
    std::vector<AttrRow> rows;
    std::string compDesc;
    unsigned int offset = sizeof(MSG_HEAD);
    unsigned int seg_count = pAttrs->DataSegNum;
    for (unsigned int i = 0; i < seg_count; ++i) {
        SegmentView view;
        if (!next_segment(pAttrs, total, offset, view, err)) return false;
        if (view.head->DataType == DATA_TYPE_COMPONENT_DESCRIP) {
            std::string desc;
            if (!seg_first_name(view, desc, err)) return false;
            compDesc = gbk_to_utf8(desc.c_str());
        } else if (view.head->DataType == DATA_TYPE_ATTRIBUTE_INFO) {
            unsigned int cursor = 0;
            std::string aName, aGroup, aDesc, aVal;
            if (!read_cstr(view.body, view.body_len, cursor, aName, err) ||
                !read_cstr(view.body, view.body_len, cursor, aGroup, err) ||
                !read_cstr(view.body, view.body_len, cursor, aDesc, err) ||
                !read_cstr(view.body, view.body_len, cursor, aVal, err)) {
                return false;
            }
            AttrRow r;
            r.name = gbk_to_utf8(aName.c_str());
            r.group = gbk_to_utf8(aGroup.c_str());
            r.desc = gbk_to_utf8(aDesc.c_str());
            if (mode == "attrs") r.val = gbk_to_utf8(aVal.c_str());
            r.subtype = static_cast<int>(view.head->SubType);
            r.output = view.head->AttrOutput != 0;
            r.readonly = view.head->AttrReadOnly != 0;
            r.has_link = view.head->AttrHasLink != 0;
            if (mode == "links" && !r.has_link) continue;
            r.name_gbk = std::move(aName);
            rows.push_back(std::move(r));
        }
    }

    // Finish parsing the SDK-owned message before issuing more remote calls.
    for (auto& r : rows) {
        std::string type;
        MVP_GetAttrTypeStr(r.subtype, type);
        r.type_str = gbk_to_utf8(type.c_str());
        if (mode == "catalog") continue;
        if (mode == "attrs") {
            char* rv = MVP_GetAttrRealVal(compGbk.data(), r.name_gbk.data());
            r.real_val = (rv && *rv) ? gbk_to_utf8(rv) : r.val;
        }
        if (r.has_link) {
            if (mode == "links") probe_stage("link_target");
            r.link = gbk_to_utf8(MVP_GetAttributeLink(compGbk.data(), r.name_gbk.data()));
        }
    }
    found = true;
    std::ostringstream os;
    os << "{";
    os << "\"found\":true,\"component\":" << json_str(comp_utf8) << ",";
    os << "\"describe\":" << json_str(compDesc) << ",";
    os << "\"count\":" << rows.size() << ",";
    os << "\"attributes\":[";
    for (size_t i = 0; i < rows.size(); ++i) {
        if (i) os << ",";
        const auto& r = rows[i];
        os << "{\"name\":" << json_str(r.name)
           << ",\"group\":" << json_str(r.group)
           << ",\"describe\":" << json_str(r.desc);
        if (mode == "attrs") os << ",\"value\":" << json_str(r.real_val) << ",\"raw_value\":" << json_str(r.val);
        os << ",\"type\":" << json_str(r.type_str)
           << ",\"type_id\":" << r.subtype
           << ",\"output\":" << (r.output ? "true" : "false")
           << ",\"readonly\":" << (r.readonly ? "true" : "false")
           << ",\"has_link\":" << (r.has_link ? "true" : "false");
        if (mode != "catalog") os << ",\"link\":" << json_str(r.link);
        os << "}";
    }
    os << "]}";
    out_json = os.str();
    return true;
}

bool split_dot_pair(const std::string& key, std::string& comp, std::string& attr) {
    size_t pos = key.find('.');
    if (pos == std::string::npos || pos == 0 || pos + 1 >= key.size()) return false;
    comp = key.substr(0, pos);
    attr = key.substr(pos + 1);
    return true;
}

bool split_kv(const std::string& kv, std::string& k, std::string& v) {
    size_t pos = kv.find('=');
    if (pos == std::string::npos || pos == 0) return false;
    k = kv.substr(0, pos);
    v = kv.substr(pos + 1);
    return true;
}

bool set_attr_checked(const std::string& comp, const std::string& attr, const std::string& value,
                      std::string& err) {
    bool ok = MVP_SetAttributeVal(const_cast<char*>(utf8_to_gbk(comp).c_str()),
                                  const_cast<char*>(utf8_to_gbk(attr).c_str()),
                                  const_cast<char*>(utf8_to_gbk(value).c_str()));
    if (!ok) err = "MVP_SetAttributeVal failed: " + comp + "." + attr;
    return ok;
}

bool ensure_project_loaded(bool local_mode, const std::string& project_utf8, const std::string& libs_utf8,
                           std::string& err) {
    if (!local_mode) return true;
    std::string target = project_utf8.empty() ? "新工程" : project_utf8;
    if (!set_attr_checked("组件管理器", "当前工程名称", target, err)) return false;
    if (!libs_utf8.empty()) {
        if (!set_attr_checked("组件管理器", "已使用的库文件", libs_utf8, err)) return false;
    }
    return true;
}

// Empirically verified against the installed SDK:
//   * MVP_ModifyStrList addresses slots as "component:slot";
//   * connection-line 发送槽位/接收槽位 take the bare slot name;
//   * 槽位类型 is "1" (image slot).
bool wire_components(const std::string& srcCompUtf8, const std::string& srcSlotUtf8,
                     const std::string& dstCompUtf8, const std::string& dstSlotUtf8, std::string& err) {
    std::string srcFull = srcCompUtf8 + ":" + srcSlotUtf8;
    std::string dstFull = dstCompUtf8 + ":" + dstSlotUtf8;
    bool listOk = MVP_ModifyStrList(const_cast<char*>(utf8_to_gbk(srcFull).c_str()),
                                    const_cast<char*>(utf8_to_gbk("接收槽位列表").c_str()),
                                    ATTRIBUT_OPERATE_ADD,
                                    const_cast<char*>(utf8_to_gbk(dstFull).c_str()),
                                    -1);
    if (!listOk) {
        err = "MVP_ModifyStrList failed wiring " + srcSlotUtf8 + " -> " + dstSlotUtf8;
        return false;
    }
    char* lineRaw = MVP_AddNewComponent(const_cast<char*>(utf8_to_gbk("槽位连接线").c_str()), nullptr);
    if (!lineRaw || !*lineRaw) {
        err = "failed to create slot connection line";
        return false;
    }
    std::string lineName = gbk_to_utf8(lineRaw);  // AddNewComponent returns GBK
    return set_attr_checked(lineName, "槽位类型", "1", err) &&
           set_attr_checked(lineName, "发送槽位", srcSlotUtf8, err) &&
           set_attr_checked(lineName, "接收槽位", dstSlotUtf8, err);
}

// ---- Script file commands and generic component command ---------------------

constexpr size_t kMaxScriptBytes = 1024 * 1024;

std::string fnv1a_hex(const std::string& data) {
    uint64_t hash = 1469598103934665603ULL;
    for (unsigned char c : data) {
        hash ^= c;
        hash *= 1099511628211ULL;
    }
    char buf[32];
    snprintf(buf, sizeof(buf), "%016llx", static_cast<unsigned long long>(hash));
    return buf;
}

std::string base64_encode(const std::vector<BYTE>& data) {
    static const char* alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    std::string out;
    out.reserve(((data.size() + 2) / 3) * 4);
    for (size_t i = 0; i < data.size(); i += 3) {
        unsigned int chunk = static_cast<unsigned int>(data[i]) << 16;
        if (i + 1 < data.size()) chunk |= static_cast<unsigned int>(data[i + 1]) << 8;
        if (i + 2 < data.size()) chunk |= data[i + 2];
        out.push_back(alphabet[(chunk >> 18) & 0x3F]);
        out.push_back(alphabet[(chunk >> 12) & 0x3F]);
        out.push_back(i + 1 < data.size() ? alphabet[(chunk >> 6) & 0x3F] : '=');
        out.push_back(i + 2 < data.size() ? alphabet[chunk & 0x3F] : '=');
    }
    return out;
}

bool resolve_script_path(const std::string& root_utf8, const std::string& name_utf8,
                         std::string& target_utf8, std::string& err) {
    namespace fs = std::filesystem;
    std::error_code ec;
    fs::path name = fs::u8path(name_utf8);
    const std::string leaf = name.u8string();
    if (name_utf8.empty() || name.is_absolute() || name.has_parent_path() ||
        leaf == "." || leaf == ".." || leaf.find('\\') != std::string::npos ||
        leaf.find('/') != std::string::npos) {
        err = "脚本名必须是受控目录内的单层文件名";
        return false;
    }
    fs::path root = fs::weakly_canonical(fs::u8path(root_utf8), ec);
    if (ec || !fs::is_directory(root, ec)) {
        err = "脚本根目录不存在: " + root_utf8;
        return false;
    }
    fs::path target = fs::weakly_canonical(root / name, ec);
    if (ec || target.parent_path() != root) {
        err = "脚本路径越界（可能包含 .. 或重解析点）";
        return false;
    }
    target_utf8 = target.u8string();
    return true;
}

bool read_script_file(const std::string& root_utf8, const std::string& name_utf8,
                      std::string& text_gbk, std::string& path_utf8, std::string& err) {
    if (!resolve_script_path(root_utf8, name_utf8, path_utf8, err)) return false;
    std::string path_gbk = utf8_to_gbk(path_utf8);
    int out_size = 0;
    char* raw = MVP_ComponentCommand(const_cast<char*>(utf8_to_gbk("组件管理器").c_str()),
                                     COMMANAGER_READFILE,
                                     const_cast<char*>(path_gbk.c_str()),
                                     static_cast<int>(path_gbk.size() + 1), &out_size);
    if (!raw) {
        err = "COMMANAGER_READFILE 失败: " + path_utf8;
        return false;
    }
    if (out_size < static_cast<int>(sizeof(int))) {
        err = "READFILE 返回长度不足";
        return false;
    }
    int file_len = 0;
    memcpy(&file_len, raw, sizeof(int));
    if (file_len < 0 || static_cast<size_t>(file_len) > kMaxScriptBytes ||
        static_cast<size_t>(file_len) + sizeof(int) > static_cast<size_t>(out_size)) {
        err = "READFILE 返回的文件长度非法";
        return false;
    }
    text_gbk.assign(raw + sizeof(int), static_cast<size_t>(file_len));
    // Vendor editor writes strlen+1 bytes, so the on-disk length may include a
    // trailing NUL. Strip terminators for a stable text/hash contract.
    while (!text_gbk.empty() && text_gbk.back() == '\0') text_gbk.pop_back();
    return true;
}

std::string normalize_newlines(const std::string& input) {
    std::string out;
    out.reserve(input.size());
    for (size_t i = 0; i < input.size(); ++i) {
        if (input[i] == '\r' && i + 1 < input.size() && input[i + 1] == '\n') continue;
        out.push_back(input[i]);
    }
    return out;
}

bool write_script_file(const std::string& root_utf8, const std::string& name_utf8,
                       const std::string& content_gbk, std::string& path_utf8,
                       std::string& written_gbk, std::string& err) {
    if (content_gbk.size() > kMaxScriptBytes) {
        err = "脚本超过 1MB 上限";
        return false;
    }
    if (!resolve_script_path(root_utf8, name_utf8, path_utf8, err)) return false;
    std::string path_gbk = utf8_to_gbk(path_utf8);
    std::vector<char> payload;
    payload.reserve(path_gbk.size() + 1 + content_gbk.size() + 1);
    payload.insert(payload.end(), path_gbk.begin(), path_gbk.end());
    payload.push_back('\0');
    payload.insert(payload.end(), content_gbk.begin(), content_gbk.end());
    payload.push_back('\0');
    int out_size = 0;
    char* raw = MVP_ComponentCommand(const_cast<char*>(utf8_to_gbk("组件管理器").c_str()),
                                     COMMANAGER_WRITEFILE, payload.data(),
                                     static_cast<int>(payload.size()), &out_size);
    if (!raw) {
        err = "COMMANAGER_WRITEFILE 失败: " + path_utf8;
        return false;
    }
    // Verify by reading the file back through the same kernel API.
    std::string verify, verify_path;
    std::string verify_err;
    if (!read_script_file(root_utf8, name_utf8, verify, verify_path, verify_err)) {
        err = "写入后读回失败: " + verify_err;
        return false;
    }
    // The kernel editor normalizes line endings to CRLF; compare normalized
    // text explicitly instead of requiring byte equality.
    if (normalize_newlines(verify) != normalize_newlines(content_gbk)) {
        err = "写入后读回内容不一致";
        return false;
    }
    written_gbk = verify;
    return true;
}

bool delete_script_file(const std::string& root_utf8, const std::string& name_utf8,
                        std::string& path_utf8, std::string& err) {
    if (!resolve_script_path(root_utf8, name_utf8, path_utf8, err)) return false;
    std::string path_gbk = utf8_to_gbk(path_utf8);
    int out_size = 0;
    char* raw = MVP_ComponentCommand(const_cast<char*>(utf8_to_gbk("组件管理器").c_str()),
                                     COMMANAGER_DELETEFILE,
                                     const_cast<char*>(path_gbk.c_str()),
                                     static_cast<int>(path_gbk.size() + 1), &out_size);
    if (!raw) {
        err = "COMMANAGER_DELETEFILE 失败: " + path_utf8;
        return false;
    }
    return true;
}

std::string script_result_json(const std::string& path_utf8, const std::string& content_gbk,
                               bool include_text) {
    std::string utf8 = gbk_to_utf8(content_gbk.c_str());
    std::ostringstream os;
    os << "{\"path\":" << json_str(path_utf8)
       << ",\"size\":" << content_gbk.size()
       << ",\"hash\":" << json_str(fnv1a_hex(content_gbk));
    if (include_text) os << ",\"text\":" << json_str(utf8);
    os << "}";
    return os.str();
}

// ---- Minimal JSON reader for the line-oriented worker protocol ---------------

struct Json {
    enum Kind { Null, Bool, Number, String, Array, Object } kind = Null;
    bool boolean = false;
    double number = 0.0;
    std::string text;
    std::vector<Json> items;
    std::map<std::string, Json> fields;

    const Json* find(const std::string& key) const {
        auto it = fields.find(key);
        return it == fields.end() ? nullptr : &it->second;
    }
    std::string as_string() const { return kind == String ? text : ""; }
    int as_int(int fallback = 0) const {
        return kind == Number ? static_cast<int>(number) : fallback;
    }
    bool as_bool(bool fallback = false) const { return kind == Bool ? boolean : fallback; }
};

class JsonReader {
public:
    explicit JsonReader(const std::string& input) : src_(input) {}

    Json parse() {
        ws();
        Json value = value_();
        ws();
        if (pos_ != src_.size()) throw std::runtime_error("trailing characters in JSON");
        return value;
    }

private:
    const std::string& src_;
    size_t pos_ = 0;

    void ws() {
        while (pos_ < src_.size() && (src_[pos_] == ' ' || src_[pos_] == '\t' ||
                                      src_[pos_] == '\r' || src_[pos_] == '\n')) {
            ++pos_;
        }
    }
    char peek() const {
        if (pos_ >= src_.size()) throw std::runtime_error("unexpected end of JSON");
        return src_[pos_];
    }
    char get() {
        char c = peek();
        ++pos_;
        return c;
    }
    void expect(char c) {
        if (get() != c) throw std::runtime_error(std::string("expected '") + c + "'");
    }

    Json value_() {
        ws();
        char c = peek();
        if (c == '{') return object_();
        if (c == '[') return array_();
        if (c == '"') {
            Json out;
            out.kind = Json::String;
            out.text = string_();
            return out;
        }
        if (c == 't') {
            literal_("true");
            Json out;
            out.kind = Json::Bool;
            out.boolean = true;
            return out;
        }
        if (c == 'f') {
            literal_("false");
            Json out;
            out.kind = Json::Bool;
            out.boolean = false;
            return out;
        }
        if (c == 'n') {
            literal_("null");
            return Json{};
        }
        return number_();
    }

    void literal_(const char* word) {
        size_t len = strlen(word);
        if (src_.compare(pos_, len, word) != 0) throw std::runtime_error("invalid literal");
        pos_ += len;
    }

    Json object_() {
        expect('{');
        Json out;
        out.kind = Json::Object;
        ws();
        if (peek() == '}') {
            get();
            return out;
        }
        for (;;) {
            ws();
            std::string key = string_();
            ws();
            expect(':');
            out.fields[key] = value_();
            ws();
            char c = get();
            if (c == '}') break;
            if (c != ',') throw std::runtime_error("expected ',' or '}'");
        }
        return out;
    }

    Json array_() {
        expect('[');
        Json out;
        out.kind = Json::Array;
        ws();
        if (peek() == ']') {
            get();
            return out;
        }
        for (;;) {
            out.items.push_back(value_());
            ws();
            char c = get();
            if (c == ']') break;
            if (c != ',') throw std::runtime_error("expected ',' or ']'");
        }
        return out;
    }

    static void append_utf8(std::string& out, unsigned int cp) {
        if (cp <= 0x7F) {
            out.push_back(static_cast<char>(cp));
        } else if (cp <= 0x7FF) {
            out.push_back(static_cast<char>(0xC0 | (cp >> 6)));
            out.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
        } else {
            out.push_back(static_cast<char>(0xE0 | (cp >> 12)));
            out.push_back(static_cast<char>(0x80 | ((cp >> 6) & 0x3F)));
            out.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
        }
    }

    std::string string_() {
        expect('"');
        std::string out;
        for (;;) {
            if (pos_ >= src_.size()) throw std::runtime_error("unterminated string");
            char c = get();
            if (c == '"') break;
            if (static_cast<unsigned char>(c) < 0x20) throw std::runtime_error("control char in string");
            if (c != '\\') {
                out.push_back(c);
                continue;
            }
            char esc = get();
            switch (esc) {
                case '"': out.push_back('"'); break;
                case '\\': out.push_back('\\'); break;
                case '/': out.push_back('/'); break;
                case 'b': out.push_back('\b'); break;
                case 'f': out.push_back('\f'); break;
                case 'n': out.push_back('\n'); break;
                case 'r': out.push_back('\r'); break;
                case 't': out.push_back('\t'); break;
                case 'u': {
                    if (pos_ + 4 > src_.size()) throw std::runtime_error("short \\u escape");
                    unsigned int cp = static_cast<unsigned int>(
                        std::stoul(src_.substr(pos_, 4), nullptr, 16));
                    pos_ += 4;
                    append_utf8(out, cp);
                    break;
                }
                default: throw std::runtime_error("invalid escape");
            }
        }
        return out;
    }

    Json number_() {
        size_t start = pos_;
        if (peek() == '-') ++pos_;
        while (pos_ < src_.size() && std::isdigit(static_cast<unsigned char>(src_[pos_]))) ++pos_;
        if (pos_ < src_.size() && src_[pos_] == '.') {
            ++pos_;
            while (pos_ < src_.size() && std::isdigit(static_cast<unsigned char>(src_[pos_]))) ++pos_;
        }
        if (pos_ < src_.size() && (src_[pos_] == 'e' || src_[pos_] == 'E')) {
            ++pos_;
            if (pos_ < src_.size() && (src_[pos_] == '+' || src_[pos_] == '-')) ++pos_;
            while (pos_ < src_.size() && std::isdigit(static_cast<unsigned char>(src_[pos_]))) ++pos_;
        }
        if (pos_ == start) throw std::runtime_error("invalid number");
        Json out;
        out.kind = Json::Number;
        out.number = std::stod(src_.substr(start, pos_ - start));
        return out;
    }
};

// ---- Bounded native event callback queue ------------------------------------

struct EventRecord {
    unsigned int major = 0;
    unsigned int minor = 0;
    std::string component;
    std::vector<BYTE> payload;
    unsigned long long hwnd = 0;
    unsigned long long hdev = 0;
};

std::mutex g_event_mutex;
std::deque<EventRecord> g_events;
std::atomic<bool> g_event_listening{false};
std::atomic<unsigned long long> g_event_dropped{0};
constexpr size_t kMaxQueuedEvents = 512;
constexpr size_t kMaxEventPayload = 64 * 1024;

void on_native_event(BYTE* data, int len, void* /*user_data*/) {
    // Callback thread: copy only, no disk I/O, no Python. The SDK passes a
    // MSG_HEAD containing one or more packed EVENT_INFO segments (see the
    // vendor QApp callback), not a bare EVENT_INFO.
    if (!g_event_listening.load(std::memory_order_relaxed)) return;
    if (!data || len < static_cast<int>(sizeof(MSG_HEAD))) {
        g_event_dropped.fetch_add(1, std::memory_order_relaxed);
        return;
    }
    const MSG_HEAD* msg = reinterpret_cast<const MSG_HEAD*>(data);
    if (msg->MsgCode != COMAND_REPORT_EVENT) return;
    unsigned int total = msg->MsgLen;
    if (total < sizeof(MSG_HEAD) || total > static_cast<unsigned int>(len)) {
        g_event_dropped.fetch_add(1, std::memory_order_relaxed);
        return;
    }
    const size_t event_header = offsetof(EVENT_INFO, Data);
    unsigned int offset = sizeof(MSG_HEAD);
    std::vector<EventRecord> ready;
    for (unsigned int i = 0; i < msg->DataSegNum; ++i) {
        std::string err;
        // MSG_HEAD/DATA_SEG_HEAD use the same packed layout as tree messages.
        const BYTE* payload = nullptr;
        unsigned int payload_len = 0;
        unsigned short seg_type = 0;
        if (offset > total || total - offset < sizeof(DATA_SEG_HEAD)) {
            g_event_dropped.fetch_add(1, std::memory_order_relaxed);
            break;
        }
        const DATA_SEG_HEAD* seg = reinterpret_cast<const DATA_SEG_HEAD*>(data + offset);
        unsigned int seg_len = seg->SegDataLen;
        if (seg_len < sizeof(DATA_SEG_HEAD) || seg_len > total - offset) {
            g_event_dropped.fetch_add(1, std::memory_order_relaxed);
            break;
        }
        payload = data + offset + sizeof(DATA_SEG_HEAD);
        payload_len = seg_len - sizeof(DATA_SEG_HEAD);
        seg_type = seg->DataType;
        offset += seg_len;
        (void)seg_type;
        if (payload_len < event_header) continue;
        EVENT_INFO info{};
        memcpy(&info, payload, event_header);
        if (info.preamble != EVENT_PREAMBLE) continue;  // e.g. DEBUG_INFO segment
        int seg_event_len = info.SegLen;
        if (seg_event_len < static_cast<int>(event_header) ||
            static_cast<size_t>(seg_event_len) > payload_len) {
            g_event_dropped.fetch_add(1, std::memory_order_relaxed);
            continue;
        }
        int data_size = info.DataSize;
        if (data_size < 0 || static_cast<size_t>(data_size) > payload_len - event_header ||
            static_cast<size_t>(data_size) > kMaxEventPayload) {
            g_event_dropped.fetch_add(1, std::memory_order_relaxed);
            continue;
        }
        EventRecord record;
        record.major = info.MajorEventID;
        record.minor = info.MinorEventID;
        record.component = fixed_gbk_to_utf8(info.szComponentName, MAX_NAME_LEN);
        record.hwnd = info.hWnd;
        record.hdev = info.hDev;
        // Payload bytes live in the segment, not inside the local header copy.
        record.payload.assign(payload + event_header, payload + event_header + data_size);
        ready.push_back(std::move(record));
    }
    if (ready.empty()) return;
    std::lock_guard<std::mutex> guard(g_event_mutex);
    for (auto& record : ready) {
        if (g_events.size() >= kMaxQueuedEvents) {
            g_event_dropped.fetch_add(1, std::memory_order_relaxed);
            break;
        }
        g_events.push_back(std::move(record));
    }
}

// Owns MVP_Clear() for every path after a successful MVP_Initial().
struct MvpLifetime {
    ~MvpLifetime() { MVP_Clear(); }
    MvpLifetime() = default;
    MvpLifetime(const MvpLifetime&) = delete;
    MvpLifetime& operator=(const MvpLifetime&) = delete;
};

void emit_result(bool ok, const std::string& op, const std::string& data_json,
                 const std::string& error_utf8 = "", const std::string& error_code = "") {
    printf("{\"ok\":%s,\"operation\":%s,\"data\":%s,\"error\":%s",
           ok ? "true" : "false",
           json_str(op).c_str(),
           data_json.empty() ? "{}" : data_json.c_str(),
           error_utf8.empty() ? "null" : json_str(error_utf8).c_str());
    if (!error_code.empty()) {
        printf(",\"error_code\":%s", json_str(error_code).c_str());
    }
    printf("}\n");
    fflush(stdout);
}

// ---- Line-oriented resident worker (`serve`) --------------------------------

void emit_serve(long long id, bool ok, const std::string& op, const std::string& data_json,
                const std::string& error_utf8 = "", const std::string& error_code = "",
                double duration_ms = 0.0) {
    std::ostringstream os;
    os << "{\"id\":" << id << ",\"ok\":" << (ok ? "true" : "false")
       << ",\"operation\":" << json_str(op) << ",\"data\":" << (data_json.empty() ? "{}" : data_json)
       << ",\"error\":";
    if (error_utf8.empty()) {
        os << "null";
    } else {
        os << "{\"code\":" << json_str(error_code.empty() ? "MVP_COMMAND_FAILED" : error_code)
           << ",\"phase\":" << json_str(op) << ",\"message\":" << json_str(error_utf8)
           << ",\"retryable\":false}";
    }
    os << ",\"duration_ms\":" << duration_ms << "}\n";
    const std::string out = os.str();
    fwrite(out.data(), 1, out.size(), stdout);
    fflush(stdout);
}

std::string json_scalar_to_string(const Json& value) {
    switch (value.kind) {
        case Json::String: return value.text;
        case Json::Bool: return value.boolean ? "true" : "false";
        case Json::Number: {
            double n = value.number;
            if (n == static_cast<long long>(n)) return std::to_string(static_cast<long long>(n));
            std::ostringstream os;
            os.precision(15);
            os << n;
            return os.str();
        }
        case Json::Null: return "";
        default: return "";
    }
}

std::string get_pairs_json(const std::vector<std::string>& keys,
                           std::vector<std::string>& missing) {
    std::ostringstream values;
    values << "{";
    bool first = true;
    for (const auto& key : keys) {
        std::string comp, attr;
        if (!split_dot_pair(key, comp, attr)) {
            missing.push_back(key);
            continue;
        }
        std::string compG = utf8_to_gbk(comp), attrG = utf8_to_gbk(attr);
        char* raw = MVP_GetAttrRealVal(const_cast<char*>(compG.c_str()), const_cast<char*>(attrG.c_str()));
        if (!raw) raw = MVP_GetAttrVal(const_cast<char*>(compG.c_str()), const_cast<char*>(attrG.c_str()));
        if (!raw) {
            missing.push_back(key);
            continue;
        }
        if (!first) values << ",";
        first = false;
        values << json_str(key) << ":" << json_str(gbk_to_utf8(raw));
    }
    values << "}";
    std::ostringstream os;
    os << "{\"values\":" << values.str() << ",\"missing\":[";
    for (size_t i = 0; i < missing.size(); ++i) {
        if (i) os << ",";
        os << json_str(missing[i]);
    }
    os << "]}";
    return os.str();
}

bool collect_output_attrs(const std::string& comp, std::string& out, std::string& err) {
    std::string attrs_json;
    bool found = false;
    if (!build_attrs_json(comp, attrs_json, found, err) || !found) {
        if (err.empty()) err = "component not found: " + comp;
        return false;
    }
    Json doc = JsonReader(attrs_json).parse();
    const Json* attrs = doc.find("attributes");
    std::ostringstream os;
    os << "{";
    bool first = true;
    if (attrs && attrs->kind == Json::Array) {
        for (const auto& row : attrs->items) {
            const Json* is_output = row.find("output");
            const Json* name = row.find("name");
            const Json* value = row.find("value");
            if (!is_output || !is_output->as_bool() || !name) continue;
            if (!first) os << ",";
            first = false;
            os << json_str(name->as_string()) << ":" << json_str(value ? value->as_string() : "");
        }
    }
    os << "}";
    out = os.str();
    return true;
}

// Keep 1 ms single-channel polling inside the connected worker. The caller
// still checks project/state on this session before publishing the batch.
std::string sample_burst(const Json& args) {
    using namespace std::chrono;
    const Json* key = args.find("key");
    std::string comp, attr;
    if (!key || !split_dot_pair(key->as_string(), comp, attr))
        throw BridgeError("MVP_USAGE", "sample.burst requires component.attribute");
    auto c = utf8_to_gbk(comp, true), a = utf8_to_gbk(attr, true);
    if (c.empty() || a.empty()) throw BridgeError("GBK_ENCODING_ERROR", "invalid attribute name");
    // CREATE_WAITABLE_TIMER_HIGH_RESOLUTION (Windows 10 1803+).
    std::unique_ptr<void, decltype(&CloseHandle)> timer(
        CreateWaitableTimerExW(nullptr, nullptr, 0x2, TIMER_ALL_ACCESS), CloseHandle);
    const auto begin = steady_clock::now();
    auto due = begin;
    std::string result = "{\"samples\":[";
    for (int i = 0; i < 24; ++i) {
        const auto remaining = due - steady_clock::now();
        if (remaining > steady_clock::duration::zero()) {
            LARGE_INTEGER wait;
            wait.QuadPart = -std::max<long long>(1, duration_cast<nanoseconds>(remaining).count() / 100);
            if (timer && SetWaitableTimer(timer.get(), &wait, 0, nullptr, nullptr, FALSE))
                WaitForSingleObject(timer.get(), 2);
            else
                Sleep(1);
        }
        const auto start = steady_clock::now();
        if (i && start - begin >= milliseconds(32)) break;
        due = std::max(due + milliseconds(1), start);
        char* raw = MVP_GetAttrRealVal(c.data(), a.data());
        if (!raw) raw = MVP_GetAttrVal(c.data(), a.data());
        FILETIME ft;
        GetSystemTimePreciseAsFileTime(&ft);
        const uint64_t ticks = (uint64_t(ft.dwHighDateTime) << 32) | ft.dwLowDateTime;
        if (i) result += ",";
        result += "[" + std::to_string((ticks - 116444736000000000ULL) / 10) + ",";
        result += raw ? json_str(gbk_to_utf8(raw)) : "null";
        result += "]";
        if (!raw || result.size() > 1024 * 1024) break;
    }
    return result + "]}";
}

std::string snapshot_shapes_json(const ImageSnapshot* snap, bool full_shape) {
    if (!snap) return "{\"standard\":null,\"actual\":null,\"region\":null}";
    return "{\"standard\":" + shape_json(snap->std_shape, full_shape) +
           ",\"actual\":" + shape_json(snap->actual_shape, full_shape) +
           ",\"region\":" + shape_json(snap->region_shape, full_shape) + "}";
}

int run_serve(bool bLocal, const std::string& project, const std::string& libs) {
    std::string err;
    if (!ensure_project_loaded(bLocal, project, libs, err)) {
        emit_serve(0, false, "session-open", "{}", "加载工程/库失败: " + err, "MVP_SET_ATTRIBUTE_FAILED");
        return 1;
    }
    MVP_RegiseterEventCallback(on_native_event, nullptr);
    g_event_listening.store(true);

    struct WorkerState {
        bool prepared = false;
        std::string camera, detector, algo;
    } state;

    const size_t kMaxRequest = 8 * 1024 * 1024;
    std::string line;
    while (std::getline(std::cin, line)) {
        if (line.find_first_not_of(" \t\r") == std::string::npos) continue;
        if (line.size() > kMaxRequest) {
            emit_serve(0, false, "", "{}", "worker request exceeds limit", "BRIDGE_INVALID_JSON");
            break;
        }
        DWORD started = GetTickCount();
        long long id = 0;
        std::string op;
        try {
            Json req = JsonReader(line).parse();
            if (req.kind != Json::Object) throw std::runtime_error("request must be an object");
            if (const Json* idv = req.find("id"); idv && idv->kind == Json::Number) {
                id = static_cast<long long>(idv->number);
            }
            if (const Json* opv = req.find("op")) op = opv->as_string();
            if (op.empty()) throw std::runtime_error("missing op");
            static const Json kEmptyArgs;
            const Json* args_ptr = req.find("args");
            const Json& args = args_ptr ? *args_ptr : kEmptyArgs;
            std::string data;

            if (op == "session-open") {
                data = "{" + runtime_fields() + ",\"session\":" +
                       json_str(req.find("session") ? req.find("session")->as_string() : "") +
                       ",\"mvp_initial_count\":1"
                       ",\"capabilities\":{\"tree\":true,\"attrs\":true,\"get\":true,\"set\":true,"
                       "\"catalog\":true,\"links\":true,\"schema_probe\":true,\"project_save\":true,\"eval_prepare\":true,"
                       "\"eval_run\":true,\"events_poll\":true,\"sample_burst\":true,\"command\":false}}";
            } else if (op == "session-close") {
                g_event_listening.store(false);
                emit_serve(id, true, op, "{}", "", "", GetTickCount() - started);
                break;
            } else if (op == "session-reset") {
                data = "{\"reset\":true,\"note\":\"in-process state is retained; restart the worker for a clean kernel\"}";
            } else if (op == "health") {
                data = std::string("{\"local\":") + (bLocal ? "true" : "false") +
                       ",\"prepared\":" + (state.prepared ? "true" : "false") +
                       ",\"event_dropped\":" + std::to_string(g_event_dropped.load()) + "}";
            } else if (op == "tree") {
                TreeInfo tree;
                if (!read_tree(tree, err)) throw BridgeError("MVP_TREE_FAILED", err);
                data = build_tree_json(tree);
            } else if (op == "attrs" || op == "catalog" || op == "links") {
                std::string comp = args.find("component") ? args.find("component")->as_string() : "";
                if (comp.empty()) throw BridgeError("MVP_USAGE", "attrs requires component");
                bool found = false;
                if (!build_attrs_json(comp, data, found, err, op)) {
                    throw BridgeError("MVP_INVALID_MESSAGE_SEGMENT", err);
                }
                if (!found) throw BridgeError("MVP_COMPONENT_NOT_FOUND", "组件不存在: " + comp);
            } else if (op == "sample.burst") {
                data = sample_burst(args);
            } else if (op == "get") {
                std::vector<std::string> keys;
                const Json* keys_json = args.find("keys");
                if (keys_json && keys_json->kind == Json::Array) {
                    for (const auto& item : keys_json->items) keys.push_back(item.as_string());
                }
                std::vector<std::string> missing;
                data = get_pairs_json(keys, missing);
            } else if (op == "set") {
                std::ostringstream updated;
                updated << "{";
                std::vector<std::string> failed;
                bool first = true;
                if (const Json* pairs = args.find("pairs"); pairs && pairs->kind == Json::Object) {
                    for (const auto& [key, value] : pairs->fields) {
                        auto text = json_scalar_to_string(value);
                        if (utf8_to_gbk(key, true).empty() || (!text.empty() && utf8_to_gbk(text, true).empty()))
                            throw BridgeError("GBK_ENCODING_ERROR", "属性名或值无法无损转换为 GBK");
                    }
                    for (const auto& [key, value] : pairs->fields) {
                        std::string comp, attr;
                        if (!split_dot_pair(key, comp, attr) || !set_attr_checked(comp, attr, json_scalar_to_string(value), err)) {
                            failed.push_back(key);
                            continue;
                        }
                        std::string compG = utf8_to_gbk(comp), attrG = utf8_to_gbk(attr);
                        char* raw = MVP_GetAttrRealVal(const_cast<char*>(compG.c_str()), const_cast<char*>(attrG.c_str()));
                        if (!raw) raw = MVP_GetAttrVal(const_cast<char*>(compG.c_str()), const_cast<char*>(attrG.c_str()));
                        if (!first) updated << ",";
                        first = false;
                        updated << json_str(key) << ":" << json_str(raw ? gbk_to_utf8(raw) : "");
                    }
                }
                updated << "}";
                std::ostringstream os;
                os << "{\"updated\":" << updated.str() << ",\"failed\":[";
                for (size_t i = 0; i < failed.size(); ++i) {
                    if (i) os << ",";
                    os << json_str(failed[i]);
                }
                os << "]}";
                data = os.str();
            } else if (op == "schema-probe") {
                std::string factory = args.find("factory") ? args.find("factory")->as_string() : "";
                if (factory.empty()) throw BridgeError("MVP_USAGE", "schema-probe requires factory");
                char* inst = MVP_AddNewComponent(const_cast<char*>(utf8_to_gbk(factory).c_str()), nullptr);
                std::string instance = (inst && *inst) ? gbk_to_utf8(inst) : "";
                if (instance.empty()) throw BridgeError("MVP_FACTORY_NOT_FOUND", "无法创建 factory 实例: " + factory);
                std::string schema_json;
                bool found = false;
                bool schema_ok = build_attrs_json(instance, schema_json, found, err) && found;
                std::ostringstream slots;
                slots << "[";
                bool first = true;
                TreeInfo tree;
                std::string tree_err;
                if (read_tree(tree, tree_err)) {
                    for (const auto& slot : tree.slots) {
                        if (slot.owner != instance) continue;
                        if (!first) slots << ",";
                        first = false;
                        slots << "{\"name\":" << json_str(slot.name) << ",\"type\":" << slot.type
                              << ",\"subtype\":" << slot.subtype << "}";
                    }
                }
                slots << "]";
                bool deleted = MVP_DelComponent(const_cast<char*>(utf8_to_gbk(instance).c_str()));
                if (!schema_ok || !deleted) {
                    throw BridgeError(!schema_ok ? "MVP_GET_ATTRIBUTE_FAILED" : "MVP_COMPONENT_DELETE_FAILED",
                                      !schema_ok ? ("读取 schema 失败: " + err) : "MVP_DelComponent 失败");
                }
                data = "{\"factory\":" + json_str(factory) + ",\"instance\":" + json_str(instance) +
                       ",\"schema_source\":\"native_runtime\",\"schema\":" + schema_json +
                       ",\"slots\":" + slots.str() + "}";
            } else if (op == "project-save") {
                std::string target = args.find("path") ? args.find("path")->as_string() : "";
                if (target.empty()) throw BridgeError("MVP_USAGE", "project-save requires path");
                if (!set_attr_checked("组件管理器", "保存当前工程", target, err)) {
                    throw BridgeError("MVP_SAVE_FAILED", err);
                }
                std::string target_gbk = utf8_to_gbk(target);
                std::vector<std::pair<std::string, std::string>> candidates{{target, target_gbk}};
                if (target.find('\\') == std::string::npos && target.find('/') == std::string::npos) {
                    std::string rel = "Project\\" + target;
                    candidates.push_back({rel, utf8_to_gbk(rel)});
                }
                std::string found_path;
                long long found_size = 0;
                for (const auto& cand : candidates) {
                    struct _stat64 st {};
                    if (_stat64(cand.second.c_str(), &st) == 0 && st.st_size > 0) {
                        found_path = cand.first;
                        found_size = static_cast<long long>(st.st_size);
                        break;
                    }
                }
                if (found_path.empty()) throw BridgeError("MVP_SAVE_FAILED", "工程文件未生成或为空");
                data = "{\"requested_path\":" + json_str(target) + ",\"path\":" + json_str(found_path) +
                       ",\"exists\":true,\"size\":" + std::to_string(found_size) + "}";
            } else if (op == "script.read") {
                std::string root = args.find("root") ? args.find("root")->as_string() : "";
                std::string name = args.find("name") ? args.find("name")->as_string() : "";
                std::string text_gbk, path_utf8;
                if (root.empty() || name.empty()) throw BridgeError("MVP_USAGE", "script.read requires root/name");
                if (!read_script_file(root, name, text_gbk, path_utf8, err)) {
                    throw BridgeError("MVP_COMMAND_FAILED", err);
                }
                data = script_result_json(path_utf8, text_gbk, true);
            } else if (op == "script.write") {
                std::string root = args.find("root") ? args.find("root")->as_string() : "";
                std::string name = args.find("name") ? args.find("name")->as_string() : "";
                if (root.empty() || name.empty()) throw BridgeError("MVP_USAGE", "script.write requires root/name");
                std::string content_utf8 = args.find("content") ? args.find("content")->as_string() : "";
                std::string content_file = args.find("content_file") ? args.find("content_file")->as_string() : "";
                if (!content_file.empty()) {
                    std::ifstream in(std::filesystem::u8path(content_file), std::ios::binary);
                    if (!in) throw BridgeError("BRIDGE_INVALID_ARGUMENT", "无法读取 content_file");
                    content_utf8.assign(std::istreambuf_iterator<char>(in), std::istreambuf_iterator<char>());
                    if (content_utf8.size() >= 3 &&
                        static_cast<unsigned char>(content_utf8[0]) == 0xEF &&
                        static_cast<unsigned char>(content_utf8[1]) == 0xBB &&
                        static_cast<unsigned char>(content_utf8[2]) == 0xBF) {
                        content_utf8.erase(0, 3);
                    }
                }
                std::string content_gbk = utf8_to_gbk(content_utf8);
                if (content_gbk.empty() && !content_utf8.empty()) {
                    throw BridgeError("BRIDGE_INVALID_ENCODING", "脚本内容无法转换为 GBK");
                }
                std::string old_text, old_path, old_err;
                bool had_old = read_script_file(root, name, old_text, old_path, old_err);
                std::string path_utf8, written_gbk;
                if (!write_script_file(root, name, content_gbk, path_utf8, written_gbk, err)) {
                    throw BridgeError("MVP_COMMAND_FAILED", err);
                }
                data = "{\"path\":" + json_str(path_utf8) +
                       ",\"old\":" + (had_old ? script_result_json(old_path, old_text, false) : "null") +
                       ",\"new\":" + script_result_json(path_utf8, written_gbk, false) +
                       ",\"verified\":true,\"reloaded\":false}";
            } else if (op == "script.delete") {
                std::string root = args.find("root") ? args.find("root")->as_string() : "";
                std::string name = args.find("name") ? args.find("name")->as_string() : "";
                std::string path_utf8;
                if (!delete_script_file(root, name, path_utf8, err)) {
                    throw BridgeError("MVP_COMMAND_FAILED", err);
                }
                data = "{\"path\":" + json_str(path_utf8) + ",\"deleted\":true}";
            } else if (op == "script.reload") {
                std::string component = args.find("component") ? args.find("component")->as_string() : "";
                std::string filename = args.find("filename") ? args.find("filename")->as_string() : "";
                if (component.empty() || filename.empty()) {
                    throw BridgeError("MVP_USAGE", "script.reload requires component/filename");
                }
                // Vendor UI reload trigger: re-set 组件源代码文件 to force compile.
                if (!set_attr_checked(component, "组件源代码文件", filename, err)) {
                    throw BridgeError("MVP_SET_ATTRIBUTE_FAILED", err);
                }
                data = "{\"component\":" + json_str(component) + ",\"filename\":" +
                       json_str(filename) + ",\"reload_requested\":true}";
            } else if (op == "component.command") {
                std::string component = args.find("component") ? args.find("component")->as_string() : "";
                int command_id = args.find("command_id") ? args.find("command_id")->as_int(-1) : -1;
                if (component.empty() || command_id < 0) {
                    throw BridgeError("MVP_USAGE", "component.command requires component/command_id");
                }
                std::vector<char> input;
                std::string input_text = args.find("input_text") ? args.find("input_text")->as_string() : "";
                std::string input_file = args.find("input_file") ? args.find("input_file")->as_string() : "";
                if (!input_text.empty()) {
                    std::string gbk = utf8_to_gbk(input_text);
                    input.assign(gbk.begin(), gbk.end());
                    input.push_back('\0');
                } else if (!input_file.empty()) {
                    std::ifstream in(std::filesystem::u8path(input_file), std::ios::binary);
                    if (!in) throw BridgeError("BRIDGE_INVALID_ARGUMENT", "无法读取 input_file");
                    input.assign(std::istreambuf_iterator<char>(in), std::istreambuf_iterator<char>());
                }
                int out_size = 0;
                char* raw = MVP_ComponentCommand(const_cast<char*>(utf8_to_gbk(component).c_str()),
                                                 command_id, input.empty() ? nullptr : input.data(),
                                                 static_cast<int>(input.size()), &out_size);
                if (!raw) {
                    throw BridgeError("MVP_COMMAND_FAILED", "MVP_ComponentCommand 失败");
                }
                std::vector<BYTE> bytes;
                if (out_size > 0) bytes.assign(reinterpret_cast<BYTE*>(raw), reinterpret_cast<BYTE*>(raw) + out_size);
                data = "{\"component\":" + json_str(component) + ",\"command_id\":" +
                       std::to_string(command_id) + ",\"output_size\":" + std::to_string(bytes.size()) +
                       ",\"output_base64\":" + json_str(base64_encode(bytes)) + "}";
            } else if (op == "eval.prepare") {
                if (!bLocal) {
                    throw BridgeError("NATIVE_COMMAND_UNSUPPORTED",
                                      "eval.* 仅支持本地隔离沙盒；连接模式不允许修改运行中宿主工程");
                }
                if (state.prepared) {
                    data = "{\"camera\":" + json_str(state.camera) + ",\"detector\":" + json_str(state.detector) +
                           ",\"algo\":" + json_str(state.algo) + ",\"prepared\":true,\"reused\":true}";
                } else {
                    std::string factory = args.find("algo") ? args.find("algo")->as_string() : "";
                    if (factory.empty()) throw BridgeError("MVP_USAGE", "eval.prepare requires algo");
                    char* cam = MVP_AddNewComponent(const_cast<char*>(utf8_to_gbk("虚拟相机设备").c_str()), nullptr);
                    std::string camera = (cam && *cam) ? gbk_to_utf8(cam) : "";
                    char* det = MVP_AddNewComponent(const_cast<char*>(utf8_to_gbk("图像检测器").c_str()), nullptr);
                    std::string detector = (det && *det) ? gbk_to_utf8(det) : "";
                    char* algo = MVP_AddNewComponent(const_cast<char*>(utf8_to_gbk(factory).c_str()), nullptr);
                    std::string algo_name = (algo && *algo) ? gbk_to_utf8(algo) : "";
                    if (camera.empty() || detector.empty() || algo_name.empty()) {
                        throw BridgeError("MVP_COMPONENT_CREATE_FAILED", "创建沙盒组件失败");
                    }
                    TreeInfo tree;
                    std::string tree_err;
                    int subtype = -1;
                    std::string send_slot, recv_slot;
                    if (!read_tree(tree, tree_err)) throw BridgeError("MVP_TREE_FAILED", tree_err);
                    for (const auto& row : tree.component_details) {
                        if (row.first == algo_name) subtype = row.second;
                    }
                    for (const auto& slot : tree.slots) {
                        if (send_slot.empty() && slot.owner == camera && slot.type == COM_TYPE_SEND_SLOT) send_slot = slot.name;
                        else if (recv_slot.empty() && slot.owner == detector && slot.type == COM_TYPE_RECV_SLOT) recv_slot = slot.name;
                    }
                    if (subtype != COM_SUBTYPE_IMGRROC_OBJ) {
                        throw BridgeError("NON_IMAGE_FACTORY", "算子不是图像处理对象，拒绝进入图像沙盒");
                    }
                    if (send_slot.empty() || recv_slot.empty()) {
                        throw BridgeError("MVP_SLOT_LINK_FAILED", "沙盒缺少图像发送/接收槽位");
                    }
                    std::string detG = utf8_to_gbk(detector), algoG = utf8_to_gbk(algo_name);
                    if (!MVP_ModifyStrList(const_cast<char*>(detG.c_str()),
                                           const_cast<char*>(utf8_to_gbk("图像处理对象列表").c_str()),
                                           ATTRIBUT_OPERATE_ADD, const_cast<char*>(algoG.c_str()), -1)) {
                        throw BridgeError("MVP_SLOT_LINK_FAILED", "detector.图像处理对象列表 添加失败");
                    }
                    if (!wire_components(camera, send_slot, detector, recv_slot, err)) {
                        throw BridgeError("MVP_SLOT_LINK_FAILED", err);
                    }
                    if (!set_attr_checked(camera, "是否循环发送", "true", err) ||
                        !set_attr_checked(camera, "定时间隔(ms)", "50", err)) {
                        throw BridgeError("MVP_SET_ATTRIBUTE_FAILED", err);
                    }
                    state.prepared = true;
                    state.camera = camera;
                    state.detector = detector;
                    state.algo = algo_name;
                    data = "{\"camera\":" + json_str(camera) + ",\"detector\":" + json_str(detector) +
                           ",\"algo\":" + json_str(algo_name) + ",\"prepared\":true,\"reused\":false}";
                }
            } else if (op == "eval.run") {
                if (!state.prepared) throw BridgeError("MVP_USAGE", "eval.prepare must run first");
                std::string image = args.find("image") ? args.find("image")->as_string() : "";
                int wait_ms = args.find("wait_ms") ? args.find("wait_ms")->as_int(2500) : 2500;
                if (image.empty()) throw BridgeError("MVP_USAGE", "eval.run requires image folder");
                if (!set_attr_checked(state.camera, "图像文件夹路径", image, err)) {
                    throw BridgeError("MVP_SET_ATTRIBUTE_FAILED", err);
                }
                if (const Json* params = args.find("params"); params && params->kind == Json::Object) {
                    for (const auto& [key, value] : params->fields) {
                        std::string comp_name = state.algo, attr_name = key;
                        split_dot_pair(key, comp_name, attr_name);
                        if (!set_attr_checked(comp_name, attr_name, json_scalar_to_string(value), err)) {
                            throw BridgeError("MVP_SET_ATTRIBUTE_FAILED", err);
                        }
                    }
                }
                if (const Json* links = args.find("links"); links && links->kind == Json::Object) {
                    for (const auto& [key, value] : links->fields) {
                        std::string comp_name = state.algo, attr_name = key;
                        split_dot_pair(key, comp_name, attr_name);
                        if (!MVP_SetAttributeLink(const_cast<char*>(utf8_to_gbk(comp_name).c_str()),
                                                  const_cast<char*>(utf8_to_gbk(attr_name).c_str()),
                                                  const_cast<char*>(utf8_to_gbk(json_scalar_to_string(value)).c_str()))) {
                            throw BridgeError("MVP_SET_LINK_FAILED", "MVP_SetAttributeLink failed: " + key);
                        }
                    }
                }
                int baseline = 0;
                char* before = MVP_GetAttrRealVal(const_cast<char*>(utf8_to_gbk(state.camera).c_str()),
                                                  const_cast<char*>(utf8_to_gbk("发送帧数").c_str()));
                if (!before) before = MVP_GetAttrVal(const_cast<char*>(utf8_to_gbk(state.camera).c_str()),
                                                     const_cast<char*>(utf8_to_gbk("发送帧数").c_str()));
                baseline = before ? atoi(before) : 0;
                if (!set_attr_checked("组件管理器", "启停开关", "true", err)) {
                    throw BridgeError("MVP_SET_ATTRIBUTE_FAILED", err);
                }
                int frames = 0;
                DWORD t0 = GetTickCount();
                std::string camera_gbk = utf8_to_gbk(state.camera);
                while (static_cast<int>(GetTickCount() - t0) < wait_ms) {
                    char* counter = MVP_GetAttrRealVal(const_cast<char*>(camera_gbk.c_str()),
                                                       const_cast<char*>(utf8_to_gbk("发送帧数").c_str()));
                    if (!counter) counter = MVP_GetAttrVal(const_cast<char*>(camera_gbk.c_str()),
                                                           const_cast<char*>(utf8_to_gbk("发送帧数").c_str()));
                    int total = counter ? atoi(counter) : 0;
                    frames = total - baseline;
                    if (frames >= 1) break;
                    Sleep(20);
                }
                Sleep(80);  // let downstream processing finish
                if (!set_attr_checked("组件管理器", "启停开关", "false", err)) {
                    throw BridgeError("MVP_SET_ATTRIBUTE_FAILED", err);
                }
                if (frames < 1) throw BridgeError("MVP_NO_FRAME", "无帧发送（frames_sent==0）");
                std::string outputs;
                if (!collect_output_attrs(state.algo, outputs, err)) {
                    throw BridgeError("MVP_GET_ATTRIBUTE_FAILED", err);
                }
                ImageSnapshot shapes_snap;
                bool shapes_ok = false;
                ImageSnapshot image_snap;
                std::string image_json = "null";
                PROC_IMAGE_RESULT* res = MVP_GetProcImageResult(const_cast<char*>(utf8_to_gbk(state.algo).c_str()));
                if (!res || !res->OutputImage.pImageBuff) {
                    res = MVP_GetProcImageResult(const_cast<char*>(utf8_to_gbk(state.detector).c_str()));
                }
                if (res) {
                    std::string shape_err;
                    if (snapshot_proc_result(res, image_snap, shape_err)) {
                        shapes_snap = image_snap;
                        shapes_ok = true;
                        std::string out_path = args.find("out") ? args.find("out")->as_string() : "";
                        if (!out_path.empty()) {
                            if (write_bmp_from_snapshot(image_snap, utf8_to_gbk(out_path), shape_err)) {
                                image_json = "{\"path\":" + json_str(out_path) + ",\"width\":" +
                                             std::to_string(image_snap.width) + ",\"height\":" +
                                             std::to_string(image_snap.height) + "}";
                            }
                        }
                    } else {
                        // Shapes are still valid even when no image pixels were produced.
                        memcpy(&shapes_snap.std_shape, &res->StdShape, sizeof(shapes_snap.std_shape));
                        memcpy(&shapes_snap.actual_shape, &res->ActualShape, sizeof(shapes_snap.actual_shape));
                        memcpy(&shapes_snap.region_shape, &res->RegionShape, sizeof(shapes_snap.region_shape));
                        shapes_ok = true;
                    }
                }
                bool full_shape = args.find("full_shape") ? args.find("full_shape")->as_bool(false) : false;
                data = "{\"frames_sent\":" + std::to_string(frames) + ",\"outputs\":" + outputs +
                       ",\"shapes\":" + (shapes_ok ? snapshot_shapes_json(&shapes_snap, full_shape) : "null") +
                       ",\"image\":" + image_json +
                       // Outputs are read after the image result; without a
                       // shared frame identity this must never claim atomic.
                       ",\"atomic\":false,\"sync_status\":\"component_result\""
                       ",\"attrs_sync_status\":\"post_snapshot\"}";
            } else if (op == "eval.close") {
                std::vector<std::string> deleted;
                for (const auto& name : {state.algo, state.detector, state.camera}) {
                    if (name.empty()) continue;
                    if (MVP_DelComponent(const_cast<char*>(utf8_to_gbk(name).c_str()))) deleted.push_back(name);
                }
                state = WorkerState{};
                std::ostringstream os;
                os << "{\"deleted\":[";
                for (size_t i = 0; i < deleted.size(); ++i) {
                    if (i) os << ",";
                    os << json_str(deleted[i]);
                }
                os << "]}";
                data = os.str();
            } else if (op == "events.poll") {
                int max_events = args.find("max_events") ? args.find("max_events")->as_int(64) : 64;
                std::vector<EventRecord> events;
                {
                    std::lock_guard<std::mutex> guard(g_event_mutex);
                    while (!g_events.empty() && static_cast<int>(events.size()) < max_events) {
                        events.push_back(std::move(g_events.front()));
                        g_events.pop_front();
                    }
                }
                std::ostringstream os;
                os << "{\"dropped\":" << g_event_dropped.load() << ",\"events\":[";
                for (size_t i = 0; i < events.size(); ++i) {
                    if (i) os << ",";
                    os << "{\"major\":" << events[i].major << ",\"minor\":" << events[i].minor
                       << ",\"component\":" << json_str(events[i].component)
                       << ",\"data_size\":" << events[i].payload.size()
                       << ",\"sync_status\":\"event_received\"}";
                }
                os << "]}";
                data = os.str();
            } else {
                throw BridgeError("NATIVE_COMMAND_UNSUPPORTED", "未知 serve op: " + op);
            }
            emit_serve(id, true, op, data, "", "", GetTickCount() - started);
        } catch (const BridgeError& exc) {
            emit_serve(id, false, op, "{}", exc.what(), exc.code, GetTickCount() - started);
        } catch (const std::exception& exc) {
            emit_serve(id, false, op, "{}", exc.what(), "BRIDGE_INVALID_REQUEST", GetTickCount() - started);
        }
    }
    g_event_listening.store(false);
    return 0;
}

}  // namespace

int main() {
    SetConsoleOutputCP(CP_UTF8);
    std::vector<std::string> argv = get_cmd_args_utf8();
    if (argv.size() < 2) {
        emit_result(false, "usage", "{}",
                    "usage: mvp_bridge <probe|tree|attrs|catalog|links|get|set|snap|eval-sandbox> [options]",
                    "MVP_USAGE");
        return 2;
    }

    std::string cmd = argv[1];
    bool bLocal = true;
    std::string serverIp;
    std::string project;
    std::string libs = "BasePackage;PowerCV;";
    std::string saveAs;
    std::string outPath;
    std::string algoType;
    std::string imagePath;
    std::string exportXml;
    int waitMs = 3000;
    int durationMs = 1000;
    int maxEvents = 128;
    bool fullShape = false;
    std::string contentFile;
    std::string contentInline;
    std::string componentName;
    std::string inputFile;
    std::string inputText;
    std::string inputB64;
    int commandId = -1;
    std::vector<std::string> pos;
    std::vector<std::string> params;
    std::vector<std::string> links;
    std::vector<std::string> reqAttrs;

    for (size_t i = 2; i < argv.size(); ++i) {
        const std::string& a = argv[i];
        if (a == "--connect" && i + 1 < argv.size()) {
            bLocal = false;
            serverIp = argv[++i];
        } else if (a == "--local") {
            bLocal = true;
        } else if (a == "--project" && i + 1 < argv.size()) {
            project = argv[++i];
        } else if (a == "--libs" && i + 1 < argv.size()) {
            libs = argv[++i];
        } else if (a == "--save" && i + 1 < argv.size()) {
            saveAs = argv[++i];
        } else if (a == "--out" && i + 1 < argv.size()) {
            outPath = argv[++i];
        } else if (a == "--algo" && i + 1 < argv.size()) {
            algoType = argv[++i];
        } else if (a == "--image" && i + 1 < argv.size()) {
            imagePath = argv[++i];
        } else if (a == "--export-xml" && i + 1 < argv.size()) {
            exportXml = argv[++i];
        } else if (a == "--wait-ms" && i + 1 < argv.size()) {
            waitMs = atoi(argv[++i].c_str());
        } else if (a == "--param" && i + 1 < argv.size()) {
            params.push_back(argv[++i]);
        } else if (a == "--link" && i + 1 < argv.size()) {
            links.push_back(argv[++i]);
        } else if (a == "--attr" && i + 1 < argv.size()) {
            reqAttrs.push_back(argv[++i]);
        } else if (a == "--full-shape") {
            fullShape = true;
        } else if (a == "--duration-ms" && i + 1 < argv.size()) {
            durationMs = atoi(argv[++i].c_str());
        } else if (a == "--max-events" && i + 1 < argv.size()) {
            maxEvents = atoi(argv[++i].c_str());
        } else if (a == "--content-file" && i + 1 < argv.size()) {
            contentFile = argv[++i];
        } else if (a == "--content" && i + 1 < argv.size()) {
            contentInline = argv[++i];
        } else if (a == "--component" && i + 1 < argv.size()) {
            componentName = argv[++i];
        } else if (a == "--command-id" && i + 1 < argv.size()) {
            commandId = atoi(argv[++i].c_str());
        } else if (a == "--input-file" && i + 1 < argv.size()) {
            inputFile = argv[++i];
        } else if (a == "--input-text" && i + 1 < argv.size()) {
            inputText = argv[++i];
        } else if (a == "--input-b64" && i + 1 < argv.size()) {
            inputB64 = argv[++i];
        } else {
            pos.push_back(a);
        }
    }

    if (cmd == "set" || cmd == "get" || cmd == "attrs" || cmd == "catalog" || cmd == "links") {
        auto invalid = [](const std::string& s) { return !s.empty() && utf8_to_gbk(s, true).empty(); };
        if (std::any_of(pos.begin(), pos.end(), invalid) || std::any_of(links.begin(), links.end(), invalid)
            || invalid(project) || invalid(saveAs)) {
            emit_result(false, cmd, "{}", "参数无法无损转换为 GBK", "GBK_ENCODING_ERROR");
            return 2;
        }
    }
    if (cmd == "probe") probe_stage("initial");
    if (!MVP_Initial(bLocal, bLocal ? nullptr : const_cast<char*>(serverIp.c_str()), false)) {
        emit_result(false, cmd, "{}",
                    bLocal ? "MVP_Initial(local) 失败" : ("无法连接原生内核 TCP " + serverIp + ":18066"),
                    "MVP_INITIAL_FAILED");
        return 3;
    }
    MvpLifetime lifetime;

    std::string err;
    int exit_rc = 0;

    // Only a local kernel can be licence-initialized from this process; a
    // connect-mode probe must not claim a licence result it never checked.
    bool licChecked = bLocal;
    if (bLocal && cmd == "probe") probe_stage("license");
    bool licOk = bLocal ? MVP_InitialLicence(const_cast<char*>("C:\\MVP_LIC\\"), nullptr) : false;

    if (cmd == "serve") {
        return run_serve(bLocal, project, libs);
    }

    if (cmd == "probe") {
        if (bLocal) probe_stage("port");
        bool pOpen = !bLocal || check_port_open("127.0.0.1", MVP_SERVER_PORT);
        TreeInfo tree;
        bool treeOk = read_tree(tree, err, true);
        probe_stage("response");
        std::ostringstream os;
        os << "{" << runtime_fields() << ",\"local\":" << (bLocal ? "true" : "false")
           << ",\"license_checked\":" << (licChecked ? "true" : "false")
           << ",\"license_ok\":" << (licChecked ? (licOk ? "true" : "false") : "null")
           << ",\"port_18066_open\":" << (pOpen ? "true" : "false")
           << ",\"tree_ok\":" << (treeOk ? "true" : "false")
           << ",\"capabilities\":{\"tree\":true,\"attrs\":true,\"get\":true,\"set\":true,"
              "\"catalog\":true,\"links\":true,\"snap\":true,\"slots\":true,"
              "\"command\":true,\"script_write\":true,\"project_save\":true,"
              "\"events\":true,\"schema_probe\":true,\"serve\":true}"
           << ",\"tree\":" << (treeOk ? build_tree_json(tree) : "null");
        if (!treeOk) os << ",\"tree_error\":" << json_str(err);
        os << "}";
        emit_result(true, "probe", os.str());
        probe_stage("clear");
    } else if (cmd == "tree") {
        if (!ensure_project_loaded(bLocal, project, libs, err)) {
            emit_result(false, "tree", "{}", "加载工程/库失败: " + err, "MVP_SET_ATTRIBUTE_FAILED");
            exit_rc = 1;
        } else {
            TreeInfo tree;
            if (!read_tree(tree, err)) {
                emit_result(false, "tree", "{}", err, "MVP_TREE_FAILED");
                exit_rc = 1;
            } else {
                emit_result(true, "tree", build_tree_json(tree));
            }
        }
    } else if (cmd == "attrs" || cmd == "catalog" || cmd == "links") {
        if (pos.empty()) {
            emit_result(false, cmd, "{}", "缺少组件名称", "MVP_USAGE");
            exit_rc = 2;
        } else if (!ensure_project_loaded(bLocal, project, libs, err)) {
            emit_result(false, cmd, "{}", "加载工程/库失败: " + err, "MVP_SET_ATTRIBUTE_FAILED");
            exit_rc = 1;
        } else {
            std::string body;
            bool found = false;
            if (!build_attrs_json(pos[0], body, found, err, cmd)) {
                emit_result(false, cmd, "{}", "读取组件属性失败: " + err, "MVP_INVALID_MESSAGE_SEGMENT");
                exit_rc = 1;
            } else {
                emit_result(found, cmd, body, found ? "" : ("组件不存在: " + pos[0]),
                            found ? "" : "MVP_COMPONENT_NOT_FOUND");
                if (!found) exit_rc = 1;
            }
        }
    } else if (cmd == "get") {
        bool ok = ensure_project_loaded(bLocal, project, "", err);
        std::ostringstream os;
        os << "{\"values\":{";
        std::vector<std::string> missing;
        bool first = true;
        for (const auto& k : pos) {
            std::string c, a;
            if (!split_dot_pair(k, c, a)) {
                missing.push_back(k);
                continue;
            }
            std::string cG = utf8_to_gbk(c), aG = utf8_to_gbk(a);
            char* rv = MVP_GetAttrRealVal(const_cast<char*>(cG.c_str()), const_cast<char*>(aG.c_str()));
            if (!rv) rv = MVP_GetAttrVal(const_cast<char*>(cG.c_str()), const_cast<char*>(aG.c_str()));
            if (!rv) {
                missing.push_back(k);
                continue;
            }
            if (!first) os << ",";
            first = false;
            os << json_str(k) << ":" << json_str(gbk_to_utf8(rv));
        }
        os << "},\"missing\":[";
        for (size_t i = 0; i < missing.size(); ++i) {
            if (i) os << ",";
            os << json_str(missing[i]);
        }
        os << "]}";
        emit_result(ok, "get", os.str(), ok ? "" : ("加载工程失败: " + err),
                    ok ? "" : "MVP_SET_ATTRIBUTE_FAILED");
        if (!ok) exit_rc = 1;
    } else if (cmd == "set") {
        bool projectOk = ensure_project_loaded(bLocal, project, "", err);
        std::ostringstream os;
        os << "{\"updated\":{";
        std::vector<std::string> failed;
        bool first = true;
        if (projectOk) {
            for (const auto& kv : pos) {
                std::string k, v, c, a;
                if (!split_kv(kv, k, v) || !split_dot_pair(k, c, a)) {
                    failed.push_back(kv);
                    continue;
                }
                std::string cG = utf8_to_gbk(c), aG = utf8_to_gbk(a), vG = utf8_to_gbk(v);
                bool okSet = MVP_SetAttributeVal(const_cast<char*>(cG.c_str()), const_cast<char*>(aG.c_str()),
                                                 const_cast<char*>(vG.c_str()));
                if (!okSet) {
                    failed.push_back(kv);
                    continue;
                }
                char* rv = MVP_GetAttrRealVal(const_cast<char*>(cG.c_str()), const_cast<char*>(aG.c_str()));
                if (!rv) rv = MVP_GetAttrVal(const_cast<char*>(cG.c_str()), const_cast<char*>(aG.c_str()));
                if (!first) os << ",";
                first = false;
                os << json_str(k) << ":" << json_str(gbk_to_utf8(rv));
            }
            for (const auto& lk : links) {
                std::string k, target, c, a;
                if (!split_kv(lk, k, target) || !split_dot_pair(k, c, a)) {
                    failed.push_back(lk);
                    continue;
                }
                bool okLk = MVP_SetAttributeLink(
                    const_cast<char*>(utf8_to_gbk(c).c_str()),
                    const_cast<char*>(utf8_to_gbk(a).c_str()),
                    const_cast<char*>(utf8_to_gbk(target).c_str()));
                if (!okLk) failed.push_back(lk);
            }
        }
        os << "}";
        bool saved = true;
        if (projectOk && !saveAs.empty()) {
            saved = MVP_SetAttributeVal(
                const_cast<char*>(utf8_to_gbk("组件管理器").c_str()),
                const_cast<char*>(utf8_to_gbk("保存当前工程").c_str()),
                const_cast<char*>(utf8_to_gbk(saveAs).c_str()));
            os << ",\"saved\":" << (saved ? "true" : "false") << ",\"save_path\":" << json_str(saveAs);
        }
        os << ",\"failed\":[";
        for (size_t i = 0; i < failed.size(); ++i) {
            if (i) os << ",";
            os << json_str(failed[i]);
        }
        os << "]}";
        bool allOk = projectOk && failed.empty() && saved;
        const char* code = !projectOk ? "MVP_SET_ATTRIBUTE_FAILED"
                                       : (!saved ? "MVP_SAVE_FAILED"
                                                 : (allOk ? "" : "MVP_SET_ATTRIBUTE_FAILED"));
        emit_result(allOk, "set", os.str(),
                    allOk ? "" : (projectOk ? "部分属性/链接写入或保存失败" : ("加载工程失败: " + err)),
                    code);
        if (!allOk) exit_rc = 1;
    } else if (cmd == "snap") {
        if (pos.empty() || outPath.empty()) {
            emit_result(false, "snap", "{}", "用法: mvp_bridge snap <comp> --out <bmp_path> [--attr A ...]",
                        "MVP_USAGE");
            exit_rc = 2;
        } else if (!ensure_project_loaded(bLocal, project, "", err)) {
            emit_result(false, "snap", "{}", "加载工程失败: " + err, "MVP_SET_ATTRIBUTE_FAILED");
            exit_rc = 1;
        } else {
            const std::string& comp = pos[0];
            std::string compG = utf8_to_gbk(comp);
            ImageSnapshot snap;
            bool got_image = false;
            std::string image_err;
            if (bLocal) {
                PROC_IMAGE_RESULT* res = MVP_GetProcImageResult(const_cast<char*>(compG.c_str()));
                if (!res) {
                    image_err = "MVP_GetProcImageResult 返回 NULL（组件未出图或不存在）";
                } else if (!snapshot_proc_result(res, snap, image_err)) {
                    image_err = "原生图像结果无效: " + image_err;
                } else {
                    got_image = true;
                }
            } else {
                // Remote kernel: the local pointer is invalid. Use the vendor
                // IPO/ISP commands that return header + pixels in one buffer.
                if (snapshot_remote_image(comp, IPO_GETOUTPUTIMAGE, snap, image_err)) {
                    got_image = true;
                } else if (snapshot_remote_image(comp, ISP_GETCURRENTIMAGE, snap, image_err)) {
                    got_image = true;
                }
            }
            if (!got_image) {
                emit_result(false, "snap", "{}", image_err, "MVP_NO_FRAME");
                exit_rc = 1;
            } else if (!write_bmp_from_snapshot(snap, utf8_to_gbk(outPath), err)) {
                emit_result(false, "snap", "{}", "保存图像失败: " + err, "MVP_EMPTY_IMAGE");
                exit_rc = 1;
            } else {
                std::ostringstream os;
                os << "{\"component\":" << json_str(comp)
                   << ",\"path\":" << json_str(outPath)
                   << ",\"width\":" << snap.width
                   << ",\"height\":" << snap.height
                   << ",\"image_type\":" << snap.bpp
                   << ",\"msg\":" << json_str(snap.message)
                   << ",\"atomic\":false"
                   << ",\"sync_status\":\"component_result\""
                   << ",\"shapes\":{"
                   << "\"standard\":" << shape_json(snap.std_shape, fullShape)
                   << ",\"actual\":" << shape_json(snap.actual_shape, fullShape)
                   << ",\"region\":" << shape_json(snap.region_shape, fullShape)
                   << "}"
                   << ",\"attrs\":{";
                bool first = true;
                for (const auto& a : reqAttrs) {
                    std::string aG = utf8_to_gbk(a);
                    char* rv = MVP_GetAttrRealVal(const_cast<char*>(compG.c_str()), const_cast<char*>(aG.c_str()));
                    if (!rv) rv = MVP_GetAttrVal(const_cast<char*>(compG.c_str()), const_cast<char*>(aG.c_str()));
                    if (rv) {
                        if (!first) os << ",";
                        first = false;
                        os << json_str(a) << ":" << json_str(gbk_to_utf8(rv));
                    }
                }
                os << "}}";
                emit_result(true, "snap", os.str());
            }
        }
    } else if (cmd == "listen-events") {
        if (durationMs < 0 || maxEvents <= 0) {
            emit_result(false, "listen-events", "{}", "--duration-ms 必须 >= 0 且 --max-events > 0",
                        "MVP_USAGE");
            exit_rc = 2;
        } else if (!ensure_project_loaded(bLocal, project, libs, err)) {
            emit_result(false, "listen-events", "{}", "加载工程/库失败: " + err, "MVP_SLOT_LINK_FAILED");
            exit_rc = 1;
        } else {
            {
                std::lock_guard<std::mutex> guard(g_event_mutex);
                g_events.clear();
            }
            g_event_dropped.store(0);
            MVP_RegiseterEventCallback(on_native_event, nullptr);
            g_event_listening.store(true);
            DWORD t0 = GetTickCount();
            while (static_cast<int>(GetTickCount() - t0) < durationMs) {
                Sleep(20);
            }
            g_event_listening.store(false);
            Sleep(30);  // let in-flight callbacks observe the stop flag
            std::vector<EventRecord> events;
            {
                std::lock_guard<std::mutex> guard(g_event_mutex);
                while (!g_events.empty() && static_cast<int>(events.size()) < maxEvents) {
                    events.push_back(std::move(g_events.front()));
                    g_events.pop_front();
                }
            }
            std::ostringstream os;
            os << "{\"duration_ms\":" << durationMs
               << ",\"dropped\":" << g_event_dropped.load()
               << ",\"events\":[";
            for (size_t i = 0; i < events.size(); ++i) {
                if (i) os << ",";
                os << "{\"major\":" << events[i].major
                   << ",\"minor\":" << events[i].minor
                   << ",\"component\":" << json_str(events[i].component)
                   << ",\"data_size\":" << events[i].payload.size()
                   // No frame/inspection identity is exposed by EVENT_INFO, so
                   // events never claim exact frame synchronization.
                   << ",\"sync_status\":\"event_received\""
                   << "}";
            }
            os << "]}";
            emit_result(true, "listen-events", os.str());
        }
    } else if (cmd == "script-read") {
        if (pos.size() < 2) {
            emit_result(false, "script-read", "{}", "用法: mvp_bridge script-read <root> <name>", "MVP_USAGE");
            exit_rc = 2;
        } else {
            std::string text_gbk, path_utf8;
            if (!read_script_file(pos[0], pos[1], text_gbk, path_utf8, err)) {
                emit_result(false, "script-read", "{}", err, "MVP_COMMAND_FAILED");
                exit_rc = 1;
            } else {
                emit_result(true, "script-read", script_result_json(path_utf8, text_gbk, true));
            }
        }
    } else if (cmd == "script-write") {
        if (pos.size() < 2) {
            emit_result(false, "script-write", "{}", "用法: mvp_bridge script-write <root> <name> --content-file <utf8_path>|--content <text>",
                        "MVP_USAGE");
            exit_rc = 2;
        } else {
            std::string content_utf8 = contentInline;
            if (!contentFile.empty()) {
                std::ifstream in(std::filesystem::u8path(contentFile), std::ios::binary);
                if (!in) {
                    emit_result(false, "script-write", "{}", "无法读取 --content-file: " + contentFile, "BRIDGE_INVALID_ARGUMENT");
                    exit_rc = 2;
                } else {
                    content_utf8.assign(std::istreambuf_iterator<char>(in), std::istreambuf_iterator<char>());
                }
            }
            if (content_utf8.size() >= 3 && static_cast<unsigned char>(content_utf8[0]) == 0xEF &&
                static_cast<unsigned char>(content_utf8[1]) == 0xBB &&
                static_cast<unsigned char>(content_utf8[2]) == 0xBF) {
                content_utf8.erase(0, 3);
            }
            std::string content_gbk = utf8_to_gbk(content_utf8);
            if (content_gbk.empty() && !content_utf8.empty()) {
                emit_result(false, "script-write", "{}", "脚本内容无法转换为 GBK", "BRIDGE_INVALID_ENCODING");
                exit_rc = 1;
            } else {
                std::string old_text, old_path;
                std::string old_err;
                bool had_old = read_script_file(pos[0], pos[1], old_text, old_path, old_err);
                std::string path_utf8, written_gbk;
                if (!write_script_file(pos[0], pos[1], content_gbk, path_utf8, written_gbk, err)) {
                    emit_result(false, "script-write", "{}", err, "MVP_COMMAND_FAILED");
                    exit_rc = 1;
                } else {
                    std::ostringstream os;
                    os << "{\"path\":" << json_str(path_utf8)
                       << ",\"old\":" << (had_old ? script_result_json(old_path, old_text, false) : "null")
                       << ",\"new\":" << script_result_json(path_utf8, written_gbk, false)
                       << ",\"verified\":true,\"reloaded\":false}";
                    emit_result(true, "script-write", os.str());
                }
            }
        }
    } else if (cmd == "script-delete") {
        if (pos.size() < 2) {
            emit_result(false, "script-delete", "{}", "用法: mvp_bridge script-delete <root> <name>", "MVP_USAGE");
            exit_rc = 2;
        } else {
            std::string path_utf8;
            if (!delete_script_file(pos[0], pos[1], path_utf8, err)) {
                emit_result(false, "script-delete", "{}", err, "MVP_COMMAND_FAILED");
                exit_rc = 1;
            } else {
                emit_result(true, "script-delete", "{\"path\":" + json_str(path_utf8) + ",\"deleted\":true}");
            }
        }
    } else if (cmd == "component-command") {
        if (componentName.empty() || commandId < 0) {
            emit_result(false, "component-command", "{}", "需要 --component 与 --command-id", "MVP_USAGE");
            exit_rc = 2;
        } else {
            std::vector<char> input;
            if (!inputText.empty()) {
                std::string gbk = utf8_to_gbk(inputText);
                input.assign(gbk.begin(), gbk.end());
                input.push_back('\0');
            } else if (!inputFile.empty()) {
                std::ifstream in(std::filesystem::u8path(inputFile), std::ios::binary);
                if (!in) {
                    emit_result(false, "component-command", "{}", "无法读取 --input-file", "BRIDGE_INVALID_ARGUMENT");
                    exit_rc = 2;
                } else {
                    input.assign(std::istreambuf_iterator<char>(in), std::istreambuf_iterator<char>());
                }
            }
            int out_size = 0;
            char* raw = MVP_ComponentCommand(const_cast<char*>(utf8_to_gbk(componentName).c_str()),
                                             commandId,
                                             input.empty() ? nullptr : input.data(),
                                             static_cast<int>(input.size()), &out_size);
            if (!raw) {
                emit_result(false, "component-command", "{}",
                            "MVP_ComponentCommand 失败: " + componentName + " cmd=" + std::to_string(commandId),
                            "MVP_COMMAND_FAILED");
                exit_rc = 1;
            } else {
                std::vector<BYTE> bytes;
                if (out_size > 0) {
                    bytes.assign(reinterpret_cast<BYTE*>(raw), reinterpret_cast<BYTE*>(raw) + out_size);
                }
                std::ostringstream os;
                os << "{\"component\":" << json_str(componentName)
                   << ",\"command_id\":" << commandId
                   << ",\"output_size\":" << bytes.size()
                   << ",\"output_base64\":" << json_str(base64_encode(bytes)) << "}";
                emit_result(true, "component-command", os.str());
            }
        }
    } else if (cmd == "contour-region") {
        // Verified ABI (README/research): GETIMGFILEDATA(205) -> ATTR_IMAGE_DATA
        // header(104B, pixels at +0x64) -> PRE_PROC_GET_CONTOUR_REGION(401).
        std::string component = componentName.empty() && !pos.empty() ? pos[0] : componentName;
        std::string image_arg = !inputFile.empty() ? inputFile : (pos.size() > 1 ? pos[1] : imagePath);
        if (component.empty() || image_arg.empty() || outPath.empty()) {
            emit_result(false, "contour-region", "{}",
                        "用法: mvp_bridge contour-region <component> --image <file> --out <bmp>", "MVP_USAGE");
            exit_rc = 2;
        } else {
            if (bLocal && !ensure_project_loaded(true, project, libs, err)) {
                emit_result(false, "contour-region", "{}", "加载工程/库失败: " + err, "MVP_SLOT_LINK_FAILED");
                exit_rc = 1;
                return exit_rc;
            }
            // Vendor SetImageAttrUi invokes PRE_PROC_GET_CONTOUR_REGION on the factory
            // component ("图像预处理工具") directly rather than creating an empty instance.
            std::string image_gbk = utf8_to_gbk(image_arg);
            int image_out_size = 0;
            char* image_raw = MVP_ComponentCommand(const_cast<char*>(utf8_to_gbk("组件管理器").c_str()),
                                                   COMMANAGER_GETIMGFILEDATA,
                                                   const_cast<char*>(image_gbk.c_str()),
                                                   static_cast<int>(image_gbk.size() + 1), &image_out_size);
            if (!image_raw || image_out_size < static_cast<int>(sizeof(ATTR_IMAGE_DATA))) {
                emit_result(false, "contour-region", "{}", "读取输入图像失败: " + image_arg, "MVP_NO_FRAME");
                exit_rc = 1;
            } else {
                ATTR_IMAGE_DATA header{};
                memcpy(&header, image_raw, sizeof(header));
                const int width = header.right;
                const int height = header.bottom;
                if (width <= 0 || height <= 0 || header.ImageSize <= 0 ||
                    header.ImageSize < width * height ||
                    image_out_size < static_cast<int>(sizeof(ATTR_IMAGE_DATA)) + header.ImageSize) {
                    emit_result(false, "contour-region", "{}", "输入图像头/像素长度非法", "MVP_INVALID_IMAGE_BUFFER");
                    exit_rc = 1;
                } else if (header.ImageType != PIXEL_FORMAT_MONO8) {
                    emit_result(false, "contour-region", "{}",
                                "PRE_PROC_GET_CONTOUR_REGION 仅接受 MONO8 输入", "MVP_UNSUPPORTED_SHAPE");
                    exit_rc = 1;
                } else {
                    size_t total = sizeof(ATTR_IMAGE_DATA) + static_cast<size_t>(header.ImageSize);
                    if (header.bHasRegionMask) total += static_cast<size_t>(width) * height;
                    if (total > static_cast<size_t>(image_out_size)) {
                        emit_result(false, "contour-region", "{}", "输入图像含 mask 但缓冲不足",
                                    "MVP_INVALID_IMAGE_BUFFER");
                        exit_rc = 1;
                    } else {
                        std::vector<BYTE> request(total);
                        memcpy(request.data(), image_raw, total);
                        // Vendor UI passes ImageSize + sizeof(ATTR_MEM_DATA);
                        // the handler's required prefix is not fully documented,
                        // so keep the same padded length as the UI call site.
                        size_t vendor_size = static_cast<size_t>(header.ImageSize) + sizeof(ATTR_MEM_DATA);
                        if (request.size() < vendor_size) request.resize(vendor_size, 0);
                        ATTR_IMAGE_DATA* req_header = reinterpret_cast<ATTR_IMAGE_DATA*>(request.data());
                        float f0 = 1.0f, f1 = 10.0f, f2 = 30.0f;
                        std::string param_text = inputText;
                        if (param_text.empty() && !params.empty()) {
                            for (size_t i = 0; i < params.size(); ++i) {
                                if (i) param_text += " ";
                                param_text += params[i];
                            }
                        }
                        if (!param_text.empty()) {
                            for (char& c : param_text) if (c == ',') c = ' ';
                            std::istringstream stream(param_text);
                            stream >> f0 >> f1 >> f2;
                        }
                        req_header->fPara[0] = f0;
                        req_header->fPara[1] = f1;
                        req_header->fPara[2] = f2;
                        int contour_out_size = 0;
                        std::string cmd_target = component;
                        char* contour_raw = MVP_ComponentCommand(
                            const_cast<char*>(utf8_to_gbk(cmd_target).c_str()),
                            PRE_PROC_GET_CONTOUR_REGION, request.data(),
                            static_cast<int>(request.size()), &contour_out_size);
                        if ((!contour_raw || contour_out_size < static_cast<int>(sizeof(ATTR_IMAGE_DATA))) &&
                            cmd_target != "图像预处理工具") {
                            contour_out_size = 0;
                            cmd_target = "图像预处理工具";
                            contour_raw = MVP_ComponentCommand(
                                const_cast<char*>(utf8_to_gbk(cmd_target).c_str()),
                                PRE_PROC_GET_CONTOUR_REGION, request.data(),
                                static_cast<int>(request.size()), &contour_out_size);
                        }
                        if (!contour_raw || contour_out_size < static_cast<int>(sizeof(ATTR_IMAGE_DATA))) {
                            std::ostringstream detail;
                            detail << "PRE_PROC_GET_CONTOUR_REGION 未返回图像 (component=" << cmd_target
                                   << ", image_type=" << header.ImageType
                                   << ", w=" << width << ", h=" << height
                                   << ", image_size=" << header.ImageSize
                                   << ", in_size=" << request.size()
                                   << ", out_size=" << contour_out_size << ")";
                            emit_result(false, "contour-region", "{}", detail.str(), "MVP_COMMAND_FAILED");
                            exit_rc = 1;
                        } else {
                            ATTR_IMAGE_DATA out_header{};
                            memcpy(&out_header, contour_raw, sizeof(out_header));
                            const int out_w = out_header.right;
                            const int out_h = out_header.bottom;
                            if (out_header.ImageSize <= 0 || out_w <= 0 || out_h <= 0 ||
                                static_cast<size_t>(out_header.ImageSize) < static_cast<size_t>(out_w) * out_h ||
                                contour_out_size < static_cast<int>(sizeof(ATTR_IMAGE_DATA)) + out_header.ImageSize) {
                                emit_result(false, "contour-region", "{}", "contour 输出图像头非法",
                                            "MVP_INVALID_IMAGE_BUFFER");
                                exit_rc = 1;
                            } else {
                                ImageSnapshot snap;
                                int bpp = 0;
                                if (!bpp_for_image_type(out_header.ImageType, bpp)) {
                                    emit_result(false, "contour-region", "{}", "contour 输出格式不支持",
                                                "MVP_UNSUPPORTED_SHAPE");
                                    exit_rc = 1;
                                } else {
                                    snap.width = out_w;
                                    snap.height = out_h;
                                    snap.bpp = bpp;
                                    snap.stride = out_w * bpp;
                                    const BYTE* pixels = reinterpret_cast<const BYTE*>(contour_raw) +
                                                         offsetof(ATTR_IMAGE_DATA, ImageBuff);
                                    snap.pixels.assign(pixels, pixels + snap.stride * snap.height);
                                    if (!write_bmp_from_snapshot(snap, utf8_to_gbk(outPath), err)) {
                                        emit_result(false, "contour-region", "{}", "保存 contour 图像失败: " + err,
                                                    "MVP_EMPTY_IMAGE");
                                        exit_rc = 1;
                                    } else {
                                        std::ostringstream os;
                                        os << "{\"component\":" << json_str(component)
                                           << ",\"path\":" << json_str(outPath)
                                           << ",\"width\":" << snap.width
                                           << ",\"height\":" << snap.height
                                           << ",\"image_type\":" << out_header.ImageType
                                           << ",\"params\":[" << f0 << "," << f1 << "," << f2 << "]"
                                           << ",\"command_id\":401}";
                                        emit_result(true, "contour-region", os.str());
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
    } else if (cmd == "schema-probe") {
        if (!bLocal || algoType.empty()) {
            emit_result(false, "schema-probe", "{}", "schema-probe 需要 --local 与 --algo <factory>",
                        "MVP_USAGE");
            exit_rc = 2;
        } else if (!ensure_project_loaded(true, "", libs, err)) {
            emit_result(false, "schema-probe", "{}", "加载工程/库失败: " + err, "MVP_SLOT_LINK_FAILED");
            exit_rc = 1;
        } else {
            char* instRaw = MVP_AddNewComponent(const_cast<char*>(utf8_to_gbk(algoType).c_str()), nullptr);
            std::string instance = (instRaw && *instRaw) ? gbk_to_utf8(instRaw) : "";
            if (instance.empty()) {
                emit_result(false, "schema-probe", "{}", "无法创建 factory 实例: " + algoType,
                            "MVP_FACTORY_NOT_FOUND");
                exit_rc = 1;
            } else {
                std::string schemaJson;
                bool schemaFound = false;
                bool schemaOk = build_attrs_json(instance, schemaJson, schemaFound, err) && schemaFound;
                std::ostringstream slots;
                slots << "[";
                bool firstSlot = true;
                TreeInfo tree;
                std::string treeErr;
                if (read_tree(tree, treeErr)) {
                    for (const auto& slot : tree.slots) {
                        if (slot.owner != instance) continue;
                        if (!firstSlot) slots << ",";
                        firstSlot = false;
                        slots << "{\"name\":" << json_str(slot.name)
                              << ",\"type\":" << slot.type
                              << ",\"subtype\":" << slot.subtype << "}";
                    }
                }
                slots << "]";
                bool deleted = MVP_DelComponent(const_cast<char*>(utf8_to_gbk(instance).c_str()));
                std::ostringstream os;
                if (schemaOk && deleted) {
                    os << "{\"factory\":" << json_str(algoType)
                       << ",\"instance\":" << json_str(instance)
                       << ",\"schema_source\":\"native_runtime\""
                       << ",\"schema\":" << schemaJson
                       << ",\"slots\":" << slots.str() << "}";
                    emit_result(true, "schema-probe", os.str());
                } else {
                    os << "{\"factory\":" << json_str(algoType)
                       << ",\"instance\":" << json_str(instance)
                       << ",\"schema_source\":\"native_runtime\""
                       << ",\"deleted\":" << (deleted ? "true" : "false") << "}";
                    emit_result(false, "schema-probe", os.str(),
                                !schemaOk ? ("读取 native schema 失败: " + err) : "MVP_DelComponent 失败",
                                !schemaOk ? "MVP_GET_ATTRIBUTE_FAILED" : "MVP_COMPONENT_DELETE_FAILED");
                    exit_rc = 1;
                }
            }
        }
    } else if (cmd == "project-save") {
        std::string target = !saveAs.empty() ? saveAs : (pos.empty() ? "" : pos[0]);
        if (target.empty()) {
            emit_result(false, "project-save", "{}", "用法: mvp_bridge project-save <path>", "MVP_USAGE");
            exit_rc = 2;
        } else if (!ensure_project_loaded(bLocal, project, libs, err)) {
            emit_result(false, "project-save", "{}", "加载工程/库失败: " + err, "MVP_SET_ATTRIBUTE_FAILED");
            exit_rc = 1;
        } else if (!set_attr_checked("组件管理器", "保存当前工程", target, err)) {
            emit_result(false, "project-save", "{}", "保存工程失败: " + err, "MVP_SAVE_FAILED");
            exit_rc = 1;
        } else {
            // A true return from the kernel is not enough: the file must exist
            // and be non-empty before the operation may be reported as saved.
            // The kernel's save dialog accepts a file name; bare names land in
            // the sandbox Project directory (cwd\Project).
            std::string targetGbk = utf8_to_gbk(target);
            std::vector<std::pair<std::string, std::string>> candidates;
            candidates.push_back({target, targetGbk});
            if (target.find('\\') == std::string::npos && target.find('/') == std::string::npos) {
                std::string rel = "Project\\" + target;
                candidates.push_back({rel, utf8_to_gbk(rel)});
            }
            std::string foundPath;
            long long foundSize = 0;
            for (const auto& cand : candidates) {
                struct _stat64 st {};
                if (_stat64(cand.second.c_str(), &st) == 0 && st.st_size > 0) {
                    foundPath = cand.first;
                    foundSize = static_cast<long long>(st.st_size);
                    break;
                }
            }
            std::ostringstream os;
            os << "{\"requested_path\":" << json_str(target)
               << ",\"path\":" << json_str(foundPath)
               << ",\"exists\":" << (foundPath.empty() ? "false" : "true")
               << ",\"size\":" << foundSize << "}";
            if (foundPath.empty() || foundSize <= 0) {
                emit_result(false, "project-save", os.str(), "工程文件未生成或为空", "MVP_SAVE_FAILED");
                exit_rc = 1;
            } else {
                emit_result(true, "project-save", os.str());
            }
        }
    } else if (cmd == "eval-sandbox") {
        if (!bLocal || algoType.empty()) {
            emit_result(false, "eval-sandbox", "{}", "eval-sandbox 需要 --local 与 --algo <算子类型>",
                        "MVP_USAGE");
            exit_rc = 2;
        } else if (waitMs < 0) {
            emit_result(false, "eval-sandbox", "{}", "--wait-ms 不能为负数", "MVP_USAGE");
            exit_rc = 2;
        } else {
            bool ok_step = true;
            bool startedCamera = false;
            bool stopped = false;
            std::string camName, detName, createdAlgo;

            ok_step = ensure_project_loaded(true, "", libs, err);
            if (ok_step) {
                char* camRaw = MVP_AddNewComponent(const_cast<char*>(utf8_to_gbk("虚拟相机设备").c_str()), nullptr);
                camName = (camRaw && *camRaw) ? gbk_to_utf8(camRaw) : "";
                char* detRaw = MVP_AddNewComponent(const_cast<char*>(utf8_to_gbk("图像检测器").c_str()), nullptr);
                detName = (detRaw && *detRaw) ? gbk_to_utf8(detRaw) : "";
                char* algoRaw = MVP_AddNewComponent(const_cast<char*>(utf8_to_gbk(algoType).c_str()), nullptr);
                createdAlgo = (algoRaw && *algoRaw) ? gbk_to_utf8(algoRaw) : "";
                if (camName.empty() || detName.empty() || createdAlgo.empty()) {
                    err = "创建沙盒组件失败（请确认 DLL 已加载且算子名正确）";
                    ok_step = false;
                }
            }

            // Non-image factories must never enter the image sandbox chain; wires
            // use the real slot component names reported by the kernel.
            std::string sendSlotName;
            std::string recvSlotName;
            if (ok_step) {
                TreeInfo tree;
                std::string treeErr;
                int algoSubtype = -1;
                if (!read_tree(tree, treeErr)) {
                    err = "无法读取组件树以校验沙盒: " + treeErr;
                    ok_step = false;
                } else {
                    for (const auto& row : tree.component_details) {
                        if (row.first == createdAlgo) {
                            algoSubtype = row.second;
                            break;
                        }
                    }
                    if (algoSubtype != COM_SUBTYPE_IMGRROC_OBJ) {
                        err = "算子不是图像处理对象（subtype != COM_SUBTYPE_IMGRROC_OBJ），拒绝进入图像沙盒";
                        ok_step = false;
                    }
                    for (const auto& slot : tree.slots) {
                        if (sendSlotName.empty() && slot.owner == camName &&
                            slot.type == COM_TYPE_SEND_SLOT) {
                            sendSlotName = slot.name;
                        } else if (recvSlotName.empty() && slot.owner == detName &&
                                   slot.type == COM_TYPE_RECV_SLOT) {
                            recvSlotName = slot.name;
                        }
                    }
                    if (ok_step && (sendSlotName.empty() || recvSlotName.empty())) {
                        err = "沙盒缺少图像发送/接收槽位";
                        ok_step = false;
                    }
                }
            }

            if (ok_step) {
                std::string detG = utf8_to_gbk(detName);
                std::string algoG = utf8_to_gbk(createdAlgo);
                if (!MVP_ModifyStrList(const_cast<char*>(detG.c_str()),
                                       const_cast<char*>(utf8_to_gbk("图像处理对象列表").c_str()),
                                       ATTRIBUT_OPERATE_ADD,
                                       const_cast<char*>(algoG.c_str()),
                                       -1)) {
                    err = "detector.图像处理对象列表 添加失败";
                    ok_step = false;
                }
            }
            if (ok_step) {
                ok_step = wire_components(camName, sendSlotName, detName, recvSlotName, err);
            }
            if (ok_step && !imagePath.empty()) {
                ok_step = set_attr_checked(camName, "图像文件夹路径", imagePath, err);
            }
            if (ok_step) {
                // The virtual camera's timer interval is exposed as 定时间隔(ms);
                // the old 发送周期(ms) name does not exist in the runtime schema.
                ok_step = set_attr_checked(camName, "是否循环发送", "true", err) &&
                          set_attr_checked(camName, "定时间隔(ms)", "50", err);
            }
            // Apply every requested parameter/link or stop before starting the camera.
            if (ok_step) {
                for (const auto& p : params) {
                    std::string k, v;
                    if (!split_kv(p, k, v)) {
                        err = "非法 --param 格式: " + p;
                        ok_step = false;
                        break;
                    }
                    std::string tgtComp = createdAlgo;
                    std::string tgtAttr = k;
                    split_dot_pair(k, tgtComp, tgtAttr);
                    if (!set_attr_checked(tgtComp, tgtAttr, v, err)) {
                        ok_step = false;
                        break;
                    }
                }
            }
            if (ok_step) {
                for (const auto& lk : links) {
                    std::string k, v;
                    if (!split_kv(lk, k, v)) {
                        err = "非法 --link 格式: " + lk;
                        ok_step = false;
                        break;
                    }
                    std::string tgtComp = createdAlgo;
                    std::string tgtAttr = k;
                    split_dot_pair(k, tgtComp, tgtAttr);
                    bool okLk = MVP_SetAttributeLink(const_cast<char*>(utf8_to_gbk(tgtComp).c_str()),
                                                     const_cast<char*>(utf8_to_gbk(tgtAttr).c_str()),
                                                     const_cast<char*>(utf8_to_gbk(v).c_str()));
                    if (!okLk) {
                        err = "MVP_SetAttributeLink failed: " + tgtComp + "." + tgtAttr;
                        ok_step = false;
                        break;
                    }
                }
            }

            int framesSent = 0;
            if (ok_step && !imagePath.empty()) {
                if (!set_attr_checked("组件管理器", "启停开关", "true", err)) {
                    ok_step = false;
                } else {
                    startedCamera = true;
                    DWORD t0 = GetTickCount();
                    std::string camG = utf8_to_gbk(camName);
                    while (static_cast<int>(GetTickCount() - t0) < waitMs) {
                        char* cntStr = MVP_GetAttrRealVal(const_cast<char*>(camG.c_str()),
                                                          const_cast<char*>(utf8_to_gbk("发送帧数").c_str()));
                        if (!cntStr) cntStr = MVP_GetAttrVal(const_cast<char*>(camG.c_str()),
                                                             const_cast<char*>(utf8_to_gbk("发送帧数").c_str()));
                        framesSent = cntStr ? atoi(cntStr) : 0;
                        if (framesSent >= 1) break;
                        Sleep(30);
                    }
                    Sleep(80);  // let the detector finish processing the frame
                    stopped = set_attr_checked("组件管理器", "启停开关", "false", err);
                }
            }

            if (ok_step && !imagePath.empty() && framesSent < 1) {
                err = "无帧发送（frames_sent==0）";
                ok_step = false;
            }

            std::string savedImageJson = "null";
            if (ok_step && !outPath.empty()) {
                PROC_IMAGE_RESULT* res = MVP_GetProcImageResult(const_cast<char*>(utf8_to_gbk(createdAlgo).c_str()));
                if (!res || !res->OutputImage.pImageBuff) {
                    res = MVP_GetProcImageResult(const_cast<char*>(utf8_to_gbk(detName).c_str()));
                }
                ImageSnapshot snap;
                std::string imgErr;
                if (res && snapshot_proc_result(res, snap, imgErr) &&
                    write_bmp_from_snapshot(snap, utf8_to_gbk(outPath), imgErr)) {
                    std::ostringstream ios;
                    ios << "{\"path\":" << json_str(outPath) << ",\"width\":" << snap.width
                        << ",\"height\":" << snap.height << "}";
                    savedImageJson = ios.str();
                }
            }

            if (ok_step && !exportXml.empty()) {
                ok_step = set_attr_checked("组件管理器", "保存当前工程", exportXml, err);
            }

            std::string algoSchemaJson = "null";
            if (ok_step && !createdAlgo.empty()) {
                std::string schemaErr;
                bool found = false;
                if (!build_attrs_json(createdAlgo, algoSchemaJson, found, schemaErr) || !found) {
                    algoSchemaJson = "null";
                }
            }

            // Safety net: never leave the sandbox camera running on an error path.
            if (startedCamera && !stopped) {
                MVP_SetAttributeVal(const_cast<char*>(utf8_to_gbk("组件管理器").c_str()),
                                    const_cast<char*>(utf8_to_gbk("启停开关").c_str()),
                                    const_cast<char*>("false"));
            }

            if (ok_step) {
                std::ostringstream os;
                os << "{\"camera\":" << json_str(camName)
                   << ",\"detector\":" << json_str(detName)
                   << ",\"algo\":" << json_str(createdAlgo)
                   << ",\"frames_sent\":" << framesSent
                   << ",\"image\":" << savedImageJson
                   << ",\"algo_schema\":" << algoSchemaJson << "}";
                emit_result(true, "eval-sandbox", os.str());
            } else {
                emit_result(false, "eval-sandbox", "{}", err, "MVP_SET_ATTRIBUTE_FAILED");
                exit_rc = 1;
            }
        }
    } else {
        emit_result(false, cmd, "{}", "未知命令: " + cmd, "MVP_USAGE");
        exit_rc = 2;
    }

    return exit_rc;
}
