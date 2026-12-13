// 最小 JSON 编解码（零第三方依赖）。
//
// 为什么不引 nlohmann/json：网关只需要协议用到的这个子集，而车控组件多一个
// 第三方依赖就多一份供应链/审核成本；单头 900KB 的模板库编译也明显变慢。
// 这里 ~300 行，覆盖：object / array / string(含 \uXXXX 与代理对) / number / bool / null。
//
// 明确不支持（协议里也用不到）：注释、NaN/Infinity、重复键语义（后者覆盖前者）。
// 解析失败的输入一律抛 JsonError —— 网关对坏输入 fail-closed。

#pragma once

#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

class JsonError : public std::runtime_error {
 public:
  explicit JsonError(const std::string &message) : std::runtime_error(message) {}
};

class Json {
 public:
  enum class Type { Null, Bool, Int, Double, String, Array, Object };

  using Array = std::vector<Json>;
  using Object = std::vector<std::pair<std::string, Json>>;

  Json() = default;
  Json(std::nullptr_t) {}
  Json(bool value) : type_(Type::Bool), bool_(value) {}
  Json(int value) : type_(Type::Int), int_(value) {}
  Json(long value) : type_(Type::Int), int_(value) {}
  Json(long long value) : type_(Type::Int), int_(value) {}
  Json(double value) : type_(Type::Double), double_(value) {}
  Json(const char *value) : type_(Type::String), string_(value ? value : "") {}
  Json(std::string value) : type_(Type::String), string_(std::move(value)) {}

  static Json object() {
    Json j;
    j.type_ = Type::Object;
    return j;
  }
  static Json object(std::initializer_list<std::pair<const std::string, Json>> items) {
    Json j = object();
    for (const auto &item : items) j.set(item.first, item.second);
    return j;
  }
  static Json array() {
    Json j;
    j.type_ = Type::Array;
    return j;
  }
  static Json array(std::initializer_list<Json> items) {
    Json j = array();
    for (const auto &item : items) j.push_back(item);
    return j;
  }

  // ---- 类型查询 ----
  Type type() const { return type_; }
  bool is_null() const { return type_ == Type::Null; }
  bool is_bool() const { return type_ == Type::Bool; }
  bool is_int() const { return type_ == Type::Int; }
  bool is_double() const { return type_ == Type::Double; }
  bool is_number() const { return type_ == Type::Int || type_ == Type::Double; }
  bool is_string() const { return type_ == Type::String; }
  bool is_array() const { return type_ == Type::Array; }
  bool is_object() const { return type_ == Type::Object; }

  double as_double() const {
    if (type_ == Type::Int) return static_cast<double>(int_);
    if (type_ == Type::Double) return double_;
    throw JsonError("不是数字");
  }
  long long as_int() const {
    if (type_ == Type::Int) return int_;
    if (type_ == Type::Double) {
      if (std::floor(double_) != double_) throw JsonError("不是整数");
      return static_cast<long long>(double_);
    }
    throw JsonError("不是数字");
  }
  bool as_bool() const {
    if (type_ != Type::Bool) throw JsonError("不是 bool");
    return bool_;
  }
  const std::string &as_string() const {
    if (type_ != Type::String) throw JsonError("不是字符串");
    return string_;
  }

  // ---- object 访问 ----
  bool contains(const std::string &key) const {
    return type_ == Type::Object && find(key) != nullptr;
  }
  const Json &at(const std::string &key) const {
    if (type_ != Type::Object) throw JsonError("不是 object");
    if (const Json *value = find(key)) return *value;
    throw JsonError("缺少字段: " + key);
  }
  Json &operator[](const std::string &key) {
    if (type_ != Type::Object) {
      type_ = Type::Object;
      object_.clear();
    }
    if (Json *value = mutable_find(key)) return *value;
    object_.emplace_back(key, Json());
    return object_.back().second;
  }
  void set(const std::string &key, Json value) { (*this)[key] = std::move(value); }
  const Object &items() const { return object_; }

  // ---- array 访问 ----
  size_t size() const {
    if (type_ == Type::Array) return array_.size();
    if (type_ == Type::Object) return object_.size();
    return 0;
  }
  void push_back(Json value) {
    if (type_ != Type::Array) {
      type_ = Type::Array;
      array_.clear();
    }
    array_.push_back(std::move(value));
  }
  const Json &at(size_t index) const {
    if (type_ != Type::Array) throw JsonError("不是 array");
    if (index >= array_.size()) throw JsonError("array 下标越界");
    return array_[index];
  }
  const Array &elements() const { return array_; }

  // ---- 序列化 ----
  std::string dump() const {
    std::string out;
    dump_to(out);
    return out;
  }

  // ---- 解析 ----
  static Json parse(const std::string &text) {
    Parser parser(text);
    Json value = parser.parse_value();
    parser.skip_whitespace();
    if (!parser.eof()) throw JsonError("JSON 末尾有多余字符");
    return value;
  }

 private:
  struct Parser {
    explicit Parser(const std::string &text) : s(text) {}

    const std::string &s;
    size_t i = 0;
    int depth = 0;

    bool eof() const { return i >= s.size(); }

    void skip_whitespace() {
      while (i < s.size() && (s[i] == ' ' || s[i] == '\t' || s[i] == '\n' || s[i] == '\r')) ++i;
    }

    [[noreturn]] void fail(const std::string &message) const {
      throw JsonError(message + "（位置 " + std::to_string(i) + "）");
    }

    void expect(char c) {
      if (eof() || s[i] != c) fail(std::string("期望字符 ") + c);
      ++i;
    }

    Json parse_value() {
      if (depth > 64) fail("嵌套过深");
      skip_whitespace();
      if (eof()) fail("意外的输入结束");
      const char c = s[i];
      if (c == '{') return parse_object();
      if (c == '[') return parse_array();
      if (c == '"') return Json(parse_string());
      if (c == 't' || c == 'f') return Json(parse_bool());
      if (c == 'n') return parse_null();
      if (c == '-' || (c >= '0' && c <= '9')) return parse_number();
      fail("无法识别的值");
    }

    Json parse_object() {
      ++depth;
      expect('{');
      Json result = Json::object();
      skip_whitespace();
      if (!eof() && s[i] == '}') {
        ++i;
        --depth;
        return result;
      }
      while (true) {
        skip_whitespace();
        if (eof() || s[i] != '"') fail("object 的 key 必须是字符串");
        std::string key = parse_string();
        skip_whitespace();
        expect(':');
        result[key] = parse_value();
        skip_whitespace();
        if (eof()) fail("object 未闭合");
        if (s[i] == ',') {
          ++i;
          continue;
        }
        expect('}');
        break;
      }
      --depth;
      return result;
    }

    Json parse_array() {
      ++depth;
      expect('[');
      Json result = Json::array();
      skip_whitespace();
      if (!eof() && s[i] == ']') {
        ++i;
        --depth;
        return result;
      }
      while (true) {
        result.push_back(parse_value());
        skip_whitespace();
        if (eof()) fail("array 未闭合");
        if (s[i] == ',') {
          ++i;
          continue;
        }
        expect(']');
        break;
      }
      --depth;
      return result;
    }

    bool parse_bool() {
      if (s.compare(i, 4, "true") == 0) {
        i += 4;
        return true;
      }
      if (s.compare(i, 5, "false") == 0) {
        i += 5;
        return false;
      }
      fail("非法的 bool");
    }

    Json parse_null() {
      if (s.compare(i, 4, "null") != 0) fail("非法的 null");
      i += 4;
      return Json();
    }

    Json parse_number() {
      const size_t start = i;
      bool is_double = false;
      if (!eof() && (s[i] == '-' || s[i] == '+')) ++i;
      while (!eof() && s[i] >= '0' && s[i] <= '9') ++i;
      if (!eof() && s[i] == '.') {
        is_double = true;
        ++i;
        while (!eof() && s[i] >= '0' && s[i] <= '9') ++i;
      }
      if (!eof() && (s[i] == 'e' || s[i] == 'E')) {
        is_double = true;
        ++i;
        if (!eof() && (s[i] == '-' || s[i] == '+')) ++i;
        while (!eof() && s[i] >= '0' && s[i] <= '9') ++i;
      }
      if (i == start) fail("非法的数字");
      const std::string token = s.substr(start, i - start);
      if (!is_double && token.find('.') == std::string::npos) {
        errno = 0;
        char *end = nullptr;
        const long long value = std::strtoll(token.c_str(), &end, 10);
        if (errno == 0 && end && *end == '\0') return Json(value);
      }
      return Json(std::strtod(token.c_str(), nullptr));
    }

    std::string parse_string() {
      expect('"');
      std::string out;
      while (true) {
        if (eof()) fail("字符串未闭合");
        const unsigned char c = static_cast<unsigned char>(s[i]);
        if (c == '"') {
          ++i;
          return out;
        }
        if (c == '\\') {
          ++i;
          if (eof()) fail("转义符后意外结束");
          const char esc = s[i++];
          switch (esc) {
            case '"': out.push_back('"'); break;
            case '\\': out.push_back('\\'); break;
            case '/': out.push_back('/'); break;
            case 'b': out.push_back('\b'); break;
            case 'f': out.push_back('\f'); break;
            case 'n': out.push_back('\n'); break;
            case 'r': out.push_back('\r'); break;
            case 't': out.push_back('\t'); break;
            case 'u': append_utf8(out, parse_hex4()); break;
            default: fail("未知转义符");
          }
          continue;
        }
        if (c < 0x20) fail("字符串中包含未转义的控制字符");
        out.push_back(static_cast<char>(c));
        ++i;
      }
    }

    uint32_t parse_hex4() {
      if (i + 4 > s.size()) fail("\\u 后需要 4 位十六进制");
      uint32_t value = 0;
      for (int k = 0; k < 4; ++k) {
        const char c = s[i++];
        value <<= 4;
        if (c >= '0' && c <= '9') value |= static_cast<uint32_t>(c - '0');
        else if (c >= 'a' && c <= 'f') value |= static_cast<uint32_t>(c - 'a' + 10);
        else if (c >= 'A' && c <= 'F') value |= static_cast<uint32_t>(c - 'A' + 10);
        else fail("\\u 后不是十六进制");
      }
      return value;
    }

    void append_utf8(std::string &out, uint32_t cp) {
      if (cp >= 0xD800 && cp <= 0xDBFF) {  // 高代理：尝试合并低代理
        if (i + 6 <= s.size() && s[i] == '\\' && s[i + 1] == 'u') {
          const size_t save = i;
          i += 2;
          const uint32_t low = parse_hex4();
          if (low >= 0xDC00 && low <= 0xDFFF) {
            cp = 0x10000 + ((cp - 0xD800) << 10) + (low - 0xDC00);
          } else {
            i = save;
          }
        }
      }
      if (cp < 0x80) {
        out.push_back(static_cast<char>(cp));
      } else if (cp < 0x800) {
        out.push_back(static_cast<char>(0xC0 | (cp >> 6)));
        out.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
      } else if (cp < 0x10000) {
        out.push_back(static_cast<char>(0xE0 | (cp >> 12)));
        out.push_back(static_cast<char>(0x80 | ((cp >> 6) & 0x3F)));
        out.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
      } else {
        out.push_back(static_cast<char>(0xF0 | (cp >> 18)));
        out.push_back(static_cast<char>(0x80 | ((cp >> 12) & 0x3F)));
        out.push_back(static_cast<char>(0x80 | ((cp >> 6) & 0x3F)));
        out.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
      }
    }
  };

  const Json *find(const std::string &key) const {
    for (const auto &[k, v] : object_) {
      if (k == key) return &v;
    }
    return nullptr;
  }
  Json *mutable_find(const std::string &key) {
    for (auto &[k, v] : object_) {
      if (k == key) return &v;
    }
    return nullptr;
  }

  void dump_to(std::string &out) const {
    switch (type_) {
      case Type::Null: out += "null"; return;
      case Type::Bool: out += bool_ ? "true" : "false"; return;
      case Type::Int: out += std::to_string(int_); return;
      case Type::Double: dump_double(out, double_); return;
      case Type::String: dump_string(out, string_); return;
      case Type::Array: {
        out.push_back('[');
        for (size_t k = 0; k < array_.size(); ++k) {
          if (k) out.push_back(',');
          array_[k].dump_to(out);
        }
        out.push_back(']');
        return;
      }
      case Type::Object: {
        out.push_back('{');
        for (size_t k = 0; k < object_.size(); ++k) {
          if (k) out.push_back(',');
          dump_string(out, object_[k].first);
          out.push_back(':');
          object_[k].second.dump_to(out);
        }
        out.push_back('}');
        return;
      }
    }
  }

  static void dump_double(std::string &out, double value) {
    char buf[40];
    if (std::isfinite(value) && value == std::floor(value) && std::fabs(value) < 1e15) {
      std::snprintf(buf, sizeof(buf), "%.1f", value);  // 24.0 而不是 24，保持浮点语义
    } else {
      std::snprintf(buf, sizeof(buf), "%.17g", value);
    }
    out += buf;
  }

  static void dump_string(std::string &out, const std::string &value) {
    out.push_back('"');
    for (const char c : value) {
      const unsigned char u = static_cast<unsigned char>(c);
      switch (c) {
        case '"': out += "\\\""; break;
        case '\\': out += "\\\\"; break;
        case '\n': out += "\\n"; break;
        case '\r': out += "\\r"; break;
        case '\t': out += "\\t"; break;
        case '\b': out += "\\b"; break;
        case '\f': out += "\\f"; break;
        default:
          if (u < 0x20) {
            char buf[8];
            std::snprintf(buf, sizeof(buf), "\\u%04x", u);
            out += buf;
          } else {
            out.push_back(c);  // UTF-8 原样透传
          }
      }
    }
    out.push_back('"');
  }

  Type type_ = Type::Null;
  bool bool_ = false;
  long long int_ = 0;
  double double_ = 0.0;
  std::string string_;
  Array array_;
  Object object_;
};
