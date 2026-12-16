// CabinPilot 车控网关（C++17，零第三方依赖）。
//
// 为什么要有这一层：
//   真实车控不是 REST API，是状态化、实时、安全关键的信号系统。
//   Runtime 的最后一个动作必须落在「会自己再做一次校验」的边界上。
//
// 职责边界（故意很窄）：
//   - 维护车辆状态（速度/挡位/电量/空调/车窗/门锁/座椅/导航）；
//   - 范围内校验 + 物理约束（第二道防线，fail-closed）；
//   - 命令级审计；
//   - 故障注入（给 Runtime 的恢复/降级路径做实测）。
//   **不做**：要不要确认、风险分级、语义理解 —— 这些属于 Runtime 的 policy。
//
// 协议：Unix Domain Socket，一行一个 JSON（JSON Lines），同一连接可连续发多条。
//   请求 {"id":"c-1","cmd":"set_ac","args":{"zone":"driver","celsius":24}}
//   成功 {"id":"c-1","ok":true,"data":{...}}
//   失败 {"id":"c-1","ok":false,"code":"SAFETY_VIOLATION","message":"..."}

#include "json_mini.h"

#include <atomic>
#include <cerrno>
#include <chrono>
#include <cmath>
#include <csignal>
#include <cstring>
#include <ctime>
#include <iostream>
#include <map>
#include <mutex>
#include <optional>
#include <string>
#include <thread>
#include <vector>

#include <sys/socket.h>
#include <sys/un.h>
#include <unistd.h>

namespace {

// ---------------------------------------------------------------- 状态
struct AcState {
  double celsius = 22.0;
  int fan = 0;
};

struct VehicleState {
  double speed_kmh = 0.0;
  std::string gear = "P";
  double battery_pct = 62.0;
  std::map<std::string, AcState> ac{{"driver", {}}, {"passenger", {}}, {"rear", {}}};
  std::map<std::string, int> windows{
      {"driver", 0}, {"passenger", 0}, {"rear_left", 0}, {"rear_right", 0}};
  bool doors_locked = true;
  std::map<std::string, int> seat_heating{{"driver", 0}, {"passenger", 0}};
  std::map<std::string, bool> seat_occupied{{"driver", true}, {"passenger", false}};
  std::optional<std::string> nav_destination;
  std::optional<std::string> now_playing;
};

// 物理约束：中高速开窗限制开度（与 Runtime policy 的「确认阈值」不同，这是硬上限）
constexpr int kDrivingWindowMaxPct = 30;

struct GatewayError {
  std::string code;
  std::string message;
};

// ---------------------------------------------------------------- 参数取值
const Json &require_object(const Json &args, const std::string &key) {
  if (!args.contains(key) || !args.at(key).is_object()) {
    throw GatewayError{"INVALID_ARGS", "字段 " + key + " 必须是 object"};
  }
  return args.at(key);
}

std::string require_string(const Json &args, const std::string &key) {
  if (!args.contains(key) || !args.at(key).is_string()) {
    throw GatewayError{"INVALID_ARGS", "缺少或非法字段: " + key};
  }
  return args.at(key).as_string();
}

double require_number(const Json &args, const std::string &key) {
  if (!args.contains(key) || !args.at(key).is_number()) {
    throw GatewayError{"INVALID_ARGS", "缺少或非法字段: " + key};
  }
  return args.at(key).as_double();
}

int require_int(const Json &args, const std::string &key, int fallback, bool has_fallback = false) {
  if (!args.contains(key)) {
    if (has_fallback) return fallback;
    throw GatewayError{"INVALID_ARGS", "缺少字段: " + key};
  }
  const Json &value = args.at(key);
  if (!value.is_number()) throw GatewayError{"INVALID_ARGS", "字段 " + key + " 必须是整数"};
  return static_cast<int>(value.as_int());
}

// ---------------------------------------------------------------- 数字格式化
std::string num_to_string(double value) {
  char buf[32];
  if (std::isfinite(value) && value == std::floor(value) && std::fabs(value) < 1e15) {
    std::snprintf(buf, sizeof(buf), "%lld", static_cast<long long>(value));
  } else {
    std::snprintf(buf, sizeof(buf), "%.2f", value);
  }
  return buf;
}

// ---------------------------------------------------------------- 序列化
Json ac_to_json(const AcState &ac) {
  return Json::object({{"celsius", Json(ac.celsius)}, {"fan", Json(ac.fan)}});
}

Json state_to_json(const VehicleState &s) {
  Json ac = Json::object();
  for (const auto &[zone, value] : s.ac) ac.set(zone, ac_to_json(value));

  Json windows = Json::object();
  for (const auto &[name, pct] : s.windows) windows.set(name, Json(pct));

  Json seats = Json::object();
  for (const auto &[name, level] : s.seat_heating) seats.set(name, Json(level));

  Json occupied = Json::object();
  for (const auto &[name, flag] : s.seat_occupied) occupied.set(name, Json(flag));

  return Json::object({
      {"speed_kmh", Json(s.speed_kmh)},
      {"gear", Json(s.gear)},
      {"battery_pct", Json(s.battery_pct)},
      {"ac", ac},
      {"windows_open_pct", windows},
      {"doors_locked", Json(s.doors_locked)},
      {"seat_heating", seats},
      {"seat_occupied", occupied},
      {"nav_destination", s.nav_destination ? Json(*s.nav_destination) : Json()},
      {"now_playing", s.now_playing ? Json(*s.now_playing) : Json()},
  });
}

// ---------------------------------------------------------------- 命令实现
Json cmd_get_state(const Json &args, VehicleState &s) {
  Json full = state_to_json(s);
  if (!args.contains("fields")) return full;
  const Json &fields = args.at("fields");
  if (fields.is_null()) return full;
  if (!fields.is_array()) throw GatewayError{"INVALID_ARGS", "fields 必须是数组"};

  Json out = Json::object();
  for (const Json &field : fields.elements()) {
    if (!field.is_string()) throw GatewayError{"INVALID_ARGS", "fields 元素必须是字符串"};
    const std::string name = field.as_string();
    if (!full.contains(name)) throw GatewayError{"INVALID_ARGS", "未知字段: " + name};
    out.set(name, full.at(name));
  }
  return out;
}

Json cmd_set_ac(const Json &args, VehicleState &s) {
  const std::string zone = require_string(args, "zone");
  const double celsius = require_number(args, "celsius");
  auto it = s.ac.find(zone);
  if (it == s.ac.end()) throw GatewayError{"INVALID_ARGS", "未知分区: " + zone};
  if (celsius < 16.0 || celsius > 30.0) {
    throw GatewayError{"SAFETY_VIOLATION",
                       "空调温度越界: " + num_to_string(celsius) + "（允许 16–30）"};
  }
  it->second.celsius = celsius;
  if (it->second.fan == 0) it->second.fan = 1;
  return Json::object({{"zone", Json(zone)}, {"ac", ac_to_json(it->second)}});
}

Json cmd_set_fan(const Json &args, VehicleState &s) {
  const std::string zone = require_string(args, "zone");
  const int level = require_int(args, "level", 0);
  auto it = s.ac.find(zone);
  if (it == s.ac.end()) throw GatewayError{"INVALID_ARGS", "未知分区: " + zone};
  if (level < 0 || level > 5) throw GatewayError{"SAFETY_VIOLATION", "风量越界（允许 0–5）"};
  it->second.fan = level;
  return Json::object({{"zone", Json(zone)}, {"ac", ac_to_json(it->second)}});
}

Json cmd_set_seat_heating(const Json &args, VehicleState &s) {
  const std::string seat = require_string(args, "seat");
  const int level = require_int(args, "level", 0);
  auto it = s.seat_heating.find(seat);
  if (it == s.seat_heating.end()) throw GatewayError{"INVALID_ARGS", "未知座椅: " + seat};
  if (level < 0 || level > 3) throw GatewayError{"SAFETY_VIOLATION", "加热档位越界（0–3）"};
  if (level > 0 && !s.seat_occupied.at(seat)) {
    throw GatewayError{"SAFETY_VIOLATION", seat + " 座椅无人乘坐，不能开加热"};
  }
  it->second = level;
  return Json::object({{"seat", Json(seat)}, {"level", Json(level)}});
}

Json cmd_set_window(const Json &args, VehicleState &s) {
  const std::string window = require_string(args, "window");
  const std::string action = require_string(args, "action");
  auto it = s.windows.find(window);
  if (it == s.windows.end()) throw GatewayError{"INVALID_ARGS", "未知车窗: " + window};

  if (action == "close") {
    it->second = 0;
    return Json::object({{"window", Json(window)}, {"open_pct", Json(0)}});
  }
  if (action != "open") throw GatewayError{"INVALID_ARGS", "action 只能是 open/close"};

  const int percent = require_int(args, "percent", 100, true);
  if (percent < 0 || percent > 100) throw GatewayError{"SAFETY_VIOLATION", "开窗比例越界"};
  if (s.speed_kmh > 20.0 && percent > kDrivingWindowMaxPct) {
    throw GatewayError{"SAFETY_VIOLATION",
                       "车速 " + num_to_string(s.speed_kmh) + " km/h 时最多开 " +
                           num_to_string(kDrivingWindowMaxPct) + "%"};
  }
  it->second = percent;
  return Json::object({{"window", Json(window)}, {"open_pct", Json(percent)}});
}

Json cmd_set_door_lock(const Json &args, VehicleState &s) {
  const std::string action = require_string(args, "action");
  if (action != "lock" && action != "unlock") {
    throw GatewayError{"INVALID_ARGS", "action 只能是 lock/unlock"};
  }
  if (s.gear != "P" || s.speed_kmh > 0.0) {
    throw GatewayError{"SAFETY_VIOLATION", "非 P 挡不可操作门锁"};
  }
  s.doors_locked = (action == "lock");
  return Json::object({{"doors_locked", Json(s.doors_locked)}});
}

Json cmd_navigate(const Json &args, VehicleState &s) {
  const std::string destination = require_string(args, "destination");
  if (destination.empty()) throw GatewayError{"INVALID_ARGS", "目的地不能为空"};
  s.nav_destination = destination;
  return Json::object({
      {"destination", Json(destination)},
      {"eta_min", Json(26)},
      {"distance_km", Json(18.4)},
  });
}

Json cmd_search_charging(const Json &args, VehicleState &) {
  const int min_power = require_int(args, "min_power_kw", 120, true);
  const int limit = require_int(args, "limit", 3, true);
  const std::vector<Json> stations{
      Json::object({{"name", Json("虹桥枢纽超充站")}, {"power_kw", Json(240)},
                    {"distance_km", Json(3.2)}, {"queue", Json(2)}}),
      Json::object({{"name", Json("申长路快充站")}, {"power_kw", Json(180)},
                    {"distance_km", Json(5.6)}, {"queue", Json(0)}}),
      Json::object({{"name", Json("七宝万科充电站")}, {"power_kw", Json(120)},
                    {"distance_km", Json(7.1)}, {"queue", Json(4)}}),
      Json::object({{"name", Json("社区慢充点")}, {"power_kw", Json(7)},
                    {"distance_km", Json(1.2)}, {"queue", Json(0)}}),
  };

  Json matched = Json::array();
  for (const Json &station : stations) {
    if (static_cast<int>(matched.size()) >= limit) break;
    if (station.at("power_kw").as_int() >= min_power) matched.push_back(station);
  }
  return Json::object({
      {"stations", matched},
      {"count", Json(static_cast<long long>(matched.size()))},
      {"min_power_kw", Json(min_power)},
  });
}

Json cmd_play_media(const Json &args, VehicleState &s) {
  const std::string query = require_string(args, "query");
  if (query.empty()) throw GatewayError{"INVALID_ARGS", "播放内容不能为空"};
  s.now_playing = query;
  return Json::object({{"now_playing", Json(query)}});
}

Json cmd_manual_search(const Json &args, VehicleState &) {
  const std::string question = require_string(args, "question");
  return Json::object({
      {"answer", Json("（占位）手册检索将在 M9 接入向量检索；当前为固定答案。")},
      {"question", Json(question)},
      {"citations", Json::array({Json::object({{"doc", Json("CabinPilot 车主手册")},
                                               {"section", Json("3.2")},
                                               {"page", Json(27)}})})},
  });
}

// 调试/演示用：直接设定车况（真实网关不会有这个口子）
Json cmd_preset(const Json &args, VehicleState &s) {
  if (args.contains("speed_kmh")) s.speed_kmh = require_number(args, "speed_kmh");
  if (args.contains("gear")) s.gear = require_string(args, "gear");
  if (args.contains("battery_pct")) s.battery_pct = require_number(args, "battery_pct");
  if (args.contains("doors_locked")) {
    if (!args.at("doors_locked").is_bool()) {
      throw GatewayError{"INVALID_ARGS", "doors_locked 必须是 bool"};
    }
    s.doors_locked = args.at("doors_locked").as_bool();
  }
  if (args.contains("seat_occupied")) {
    for (const auto &item : require_object(args, "seat_occupied").items()) {
      if (!item.second.is_bool()) throw GatewayError{"INVALID_ARGS", "seat_occupied 值必须是 bool"};
      s.seat_occupied[item.first] = item.second.as_bool();
    }
  }
  return state_to_json(s);
}

Json dispatch(const std::string &cmd, const Json &args, VehicleState &state) {
  if (cmd == "get_state") return cmd_get_state(args, state);
  if (cmd == "set_ac") return cmd_set_ac(args, state);
  if (cmd == "set_fan") return cmd_set_fan(args, state);
  if (cmd == "set_seat_heating") return cmd_set_seat_heating(args, state);
  if (cmd == "set_window") return cmd_set_window(args, state);
  if (cmd == "set_door_lock") return cmd_set_door_lock(args, state);
  if (cmd == "navigate") return cmd_navigate(args, state);
  if (cmd == "search_charging") return cmd_search_charging(args, state);
  if (cmd == "play_media") return cmd_play_media(args, state);
  if (cmd == "manual_search") return cmd_manual_search(args, state);
  if (cmd == "preset") return cmd_preset(args, state);
  throw GatewayError{"UNSUPPORTED", "网关不支持命令: " + cmd};
}

// ---------------------------------------------------------------- 服务端
struct ServerConfig {
  std::string socket_path = "/tmp/cabinpilot.sock";
  std::string fault_on;    // 只对这条命令注入故障
  std::string fault_kind;  // timeout | disconnect | error
  int latency_ms = 0;      // 每条命令的模拟延迟
  bool verbose = false;
  bool allow_preset = true;
};

std::atomic<bool> g_running{true};
int g_listen_fd = -1;

void handle_signal(int) {
  g_running = false;
  if (g_listen_fd >= 0) ::close(g_listen_fd);
  g_listen_fd = -1;
}

std::string iso_now() {
  const std::time_t now = std::time(nullptr);
  char buf[32];
  std::strftime(buf, sizeof(buf), "%Y-%m-%dT%H:%M:%S", std::gmtime(&now));
  return buf;
}

void audit_log(const ServerConfig &cfg, const std::string &id, const std::string &purpose,
               const std::string &cmd, const Json &args, bool ok,
               const VehicleState &state, const std::string &extra) {
  if (!cfg.verbose) return;
  Json line = Json::object({{"ts", Json(iso_now())},
                            {"id", Json(id)},
                            {"purpose", Json(purpose)},
                            {"cmd", Json(cmd)},
                            {"args", args},
                            {"ok", Json(ok)},
                            {"gear", Json(state.gear)},
                            {"speed_kmh", Json(state.speed_kmh)}});
  if (!extra.empty()) line.set("extra", Json(extra));
  std::cerr << line.dump() << std::endl;
}

bool write_all(int fd, const std::string &payload) {
  size_t sent = 0;
  while (sent < payload.size()) {
    const ssize_t n = ::send(fd, payload.data() + sent, payload.size() - sent, 0);
    if (n <= 0) return false;
    sent += static_cast<size_t>(n);
  }
  return true;
}

// 返回 false 表示注入 disconnect：立即断开连接
bool process_line(const std::string &line, const ServerConfig &cfg, VehicleState &state,
                  std::mutex &mu, int fd) {
  std::string id;
  std::string purpose = "gateway";
  Json response;

  try {
    const Json request = Json::parse(line);
    if (!request.is_object()) throw GatewayError{"INVALID_ARGS", "请求必须是 JSON object"};
    if (request.contains("id") && request.at("id").is_string()) {
      id = request.at("id").as_string();
    }
    if (request.contains("purpose") && request.at("purpose").is_string()) {
      purpose = request.at("purpose").as_string();
    }
    const std::string cmd = require_string(request, "cmd");
    Json args = request.contains("args") ? request.at("args") : Json::object();
    if (!args.is_object()) throw GatewayError{"INVALID_ARGS", "args 必须是 object"};
    if (cmd == "preset" && !cfg.allow_preset) {
      throw GatewayError{"UNSUPPORTED", "preset 已禁用"};
    }

    if (!cfg.fault_on.empty() && cmd == cfg.fault_on) {
      if (cfg.fault_kind == "disconnect") {
        audit_log(cfg, id, purpose, cmd, args, false, state, "fault:disconnect");
        return false;
      }
      if (cfg.fault_kind == "timeout") {
        audit_log(cfg, id, purpose, cmd, args, false, state, "fault:timeout");
        std::this_thread::sleep_for(std::chrono::seconds(30));
        return false;
      }
      if (cfg.fault_kind == "error") {
        throw GatewayError{"UNAVAILABLE", "注入故障: error"};
      }
    }

    if (cfg.latency_ms > 0) {
      std::this_thread::sleep_for(std::chrono::milliseconds(cfg.latency_ms));
    }

    Json data;
    {
      std::lock_guard<std::mutex> lock(mu);
      data = dispatch(cmd, args, state);
      audit_log(cfg, id, purpose, cmd, args, true, state, "");
    }
    response = Json::object({{"id", Json(id)}, {"ok", Json(true)}, {"data", data}});
  } catch (const GatewayError &e) {
    response = Json::object({{"id", Json(id)},
                             {"ok", Json(false)},
                             {"code", Json(e.code)},
                             {"message", Json(e.message)}});
    audit_log(cfg, id, purpose, "?", Json::object(), false, state, e.code);
  } catch (const JsonError &e) {
    response = Json::object({{"id", Json(id)},
                             {"ok", Json(false)},
                             {"code", Json("INVALID_ARGS")},
                             {"message", Json(std::string("JSON 解析失败: ") + e.what())}});
  }

  return write_all(fd, response.dump() + "\n");
}

void serve_client(int fd, const ServerConfig &cfg, VehicleState &state, std::mutex &mu) {
  std::string buffer;
  char chunk[4096];
  while (g_running) {
    const ssize_t n = ::recv(fd, chunk, sizeof(chunk), 0);
    if (n <= 0) break;
    buffer.append(chunk, static_cast<size_t>(n));

    size_t pos = 0;
    while ((pos = buffer.find('\n')) != std::string::npos) {
      std::string line = buffer.substr(0, pos);
      buffer.erase(0, pos + 1);
      if (line.empty()) continue;
      if (!process_line(line, cfg, state, mu, fd)) {
        ::close(fd);
        return;
      }
    }
    if (buffer.size() > (1u << 20)) break;  // 防失控客户端
  }
  ::close(fd);
}

int make_listen_socket(const std::string &path) {
  ::unlink(path.c_str());
  const int fd = ::socket(AF_UNIX, SOCK_STREAM, 0);
  if (fd < 0) {
    std::perror("socket");
    return -1;
  }
  sockaddr_un addr{};
  addr.sun_family = AF_UNIX;
  if (path.size() >= sizeof(addr.sun_path)) {
    std::cerr << "socket 路径过长: " << path << std::endl;
    ::close(fd);
    return -1;
  }
  std::strncpy(addr.sun_path, path.c_str(), sizeof(addr.sun_path) - 1);
  if (::bind(fd, reinterpret_cast<sockaddr *>(&addr), sizeof(addr)) < 0) {
    std::perror("bind");
    ::close(fd);
    return -1;
  }
  if (::listen(fd, 16) < 0) {
    std::perror("listen");
    ::close(fd);
    return -1;
  }
  return fd;
}

void print_usage() {
  std::cout << "用法: cabinpilot-gateway [--socket PATH] [--verbose]\n"
            << "       [--fault-on CMD --fault-kind timeout|disconnect|error]\n"
            << "       [--latency-ms N] [--no-preset]\n";
}

}  // namespace

int main(int argc, char **argv) {
  ServerConfig cfg;
  for (int i = 1; i < argc; ++i) {
    const std::string arg = argv[i];
    auto next = [&](const char *name) -> std::string {
      if (i + 1 >= argc) {
        std::cerr << "缺少参数值: " << name << std::endl;
        std::exit(2);
      }
      return argv[++i];
    };
    if (arg == "--socket") cfg.socket_path = next("--socket");
    else if (arg == "--fault-on") cfg.fault_on = next("--fault-on");
    else if (arg == "--fault-kind") cfg.fault_kind = next("--fault-kind");
    else if (arg == "--latency-ms") cfg.latency_ms = std::stoi(next("--latency-ms"));
    else if (arg == "--verbose") cfg.verbose = true;
    else if (arg == "--no-preset") cfg.allow_preset = false;
    else if (arg == "--help" || arg == "-h") {
      print_usage();
      return 0;
    } else {
      std::cerr << "未知参数: " << arg << std::endl;
      print_usage();
      return 2;
    }
  }

  std::signal(SIGINT, handle_signal);
  std::signal(SIGTERM, handle_signal);
  std::signal(SIGPIPE, SIG_IGN);

  g_listen_fd = make_listen_socket(cfg.socket_path);
  if (g_listen_fd < 0) return 1;

  VehicleState state;
  std::mutex state_mu;
  std::cout << "cabinpilot-gateway listening on " << cfg.socket_path << std::endl;

  while (g_running) {
    const int client = ::accept(g_listen_fd, nullptr, nullptr);
    if (client < 0) {
      if (!g_running) break;
      if (errno == EINTR) continue;
      std::perror("accept");
      break;
    }
    std::thread(serve_client, client, std::cref(cfg), std::ref(state), std::ref(state_mu))
        .detach();
  }

  if (g_listen_fd >= 0) ::close(g_listen_fd);
  ::unlink(cfg.socket_path.c_str());
  std::cout << "gateway stopped" << std::endl;
  return 0;
}
