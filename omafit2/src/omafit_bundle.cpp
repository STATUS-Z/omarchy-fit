// See omafit_bundle.hpp for why this is hand-written rather than a dependency.

#include "omafit_bundle.hpp"

#include <cctype>
#include <charconv>
#include <ctime>
#include <fstream>
#include <iomanip>
#include <sstream>

namespace Bundle {

	namespace {

		// Skip whitespace.
		size_t skip_ws(std::string_view s, size_t i) {
			while (i < s.size() and std::isspace(static_cast<unsigned char>(s[i]))) ++i;
			return i;
		}

		// Given the index of an opening `{` or `[`, return the index just past its
		// matching close. Tracks string state so a brace inside a string does not
		// close the object early -- the bundle carries reason strings full of them.
		std::optional<size_t> matching_close(std::string_view s, size_t open) {
			if (open >= s.size()) return std::nullopt;
			const char o = s[open];
			const char c = (o == '{') ? '}' : ']';
			int depth = 0;
			bool in_string = false;
			bool escaped = false;
			for (size_t i = open; i < s.size(); ++i) {
				const char ch = s[i];
				if (in_string) {
					if (escaped) escaped = false;
					else if (ch == '\\') escaped = true;
					else if (ch == '"') in_string = false;
					continue;
				}
				if (ch == '"') { in_string = true; continue; }
				if (ch == o) ++depth;
				else if (ch == c) {
					if (--depth == 0) return i + 1;
				}
			}
			return std::nullopt;
		}

	} // namespace

	std::optional<std::string_view> raw_value(std::string_view object, std::string_view key) {
		if (object.empty() or key.empty()) return std::nullopt;

		const std::string needle = "\"" + std::string(key) + "\"";
		size_t pos = 0;
		while (true) {
			pos = object.find(needle, pos);
			if (pos == std::string_view::npos) return std::nullopt;
			// The key must be followed by optional space and a colon, or it is a
			// substring of a longer key or a value rather than a key.
			size_t i = skip_ws(object, pos + needle.size());
			if (i < object.size() and object[i] == ':') {
				i = skip_ws(object, i + 1);
				if (i >= object.size()) return std::nullopt;

				const char first = object[i];
				if (first == '{' or first == '[') {
					const auto end = matching_close(object, i);
					if (not end) return std::nullopt;
					return object.substr(i, *end - i);
				}
				if (first == '"') {
					size_t j = i + 1;
					bool escaped = false;
					while (j < object.size()) {
						const char ch = object[j];
						if (escaped) { escaped = false; }
						else if (ch == '\\') { escaped = true; }
						else if (ch == '"') break;
						++j;
					}
					if (j >= object.size()) return std::nullopt;
					return object.substr(i, j + 1 - i);
				}
				// A bare literal: number, true, false, null.
				size_t j = i;
				while (j < object.size()) {
					const char ch = object[j];
					if (ch == ',' or ch == '}' or ch == ']' or std::isspace(static_cast<unsigned char>(ch))) break;
					++j;
				}
				return object.substr(i, j - i);
			}
			pos += needle.size();
		}
	}

	std::optional<std::string_view> sub_object(std::string_view json, std::string_view key) {
		// Walk every occurrence of the key and return the first whose value is an
		// object.
		//
		// Taking the first match alone is wrong: `"fabric"` appears inside the boost
		// block as `"rate": {"fabric": 8.15}`, so the parser found a *number* where it
		// wanted the fabric object, rejected it, and the box reported the fabric as
		// absent while the bundle plainly had it. The same applies to `reader` and
		// `siphon`, which also appear as field names inside other objects.
		std::string_view rest = json;
		while (true) {
			const auto v = raw_value(rest, key);
			if (not v) return std::nullopt;
			if (not v->empty() and (*v)[0] == '{') return v;
			// Skip past this occurrence and look for the next.
			const auto at = rest.find(*v);
			if (at == std::string_view::npos) return std::nullopt;
			rest = rest.substr(at + v->size());
		}
	}

	std::vector<std::pair<std::string, long long>> integer_map(std::string_view object) {
		// Enumerate `"key": <int>` pairs in an object whose keys are not known ahead of
		// time. The bundle's `policy.weights` is keyed by cgroup name, which is a sha1
		// prefix that changes whenever a class does, so it cannot be read with a fixed
		// key list. Nested objects and arrays are skipped rather than misread as a
		// number.
		std::vector<std::pair<std::string, long long>> out;
		size_t i = 0;
		while (i < object.size() and object[i] != '{') ++i;
		if (i >= object.size()) return out;
		++i;
		while (i < object.size()) {
			while (i < object.size() and (object[i] == ',' or object[i] == ' ' or
			                              object[i] == '\n' or object[i] == '\t')) ++i;
			if (i >= object.size() or object[i] == '}') break;
			if (object[i] != '"') { ++i; continue; }
			const size_t key_begin = ++i;
			while (i < object.size() and object[i] != '"') ++i;
			if (i >= object.size()) break;
			const std::string key{object.substr(key_begin, i - key_begin)};
			++i;
			while (i < object.size() and object[i] != ':') ++i;
			++i;
			while (i < object.size() and (object[i] == ' ' or object[i] == '\t')) ++i;
			if (i >= object.size()) break;
			if (object[i] == '{' or object[i] == '[') {
				// Skip the nested value wholesale, tracking depth so a nested brace
				// inside a string cannot end it early.
				int depth = 0;
				while (i < object.size()) {
					if (object[i] == '{' or object[i] == '[') ++depth;
					else if (object[i] == '}' or object[i] == ']') {
						--depth;
						if (depth == 0) { ++i; break; }
					}
					++i;
				}
				continue;
			}
			const size_t val_begin = i;
			while (i < object.size() and object[i] != ',' and object[i] != '}') ++i;
			long long value = 0;
			const auto* begin = object.data() + val_begin;
			const auto* end = object.data() + i;
			const auto res = std::from_chars(begin, end, value);
			if (res.ec == std::errc{}) out.emplace_back(key, value);
		}
		return out;
	}

	std::optional<double> number(std::string_view object, std::string_view key) {		const auto v = raw_value(object, key);
		if (not v or v->empty()) return std::nullopt;
		double out = 0.0;
		const auto* begin = v->data();
		const auto* end = begin + v->size();
		const auto res = std::from_chars(begin, end, out);
		if (res.ec != std::errc{} or res.ptr != end) return std::nullopt;
		return out;
	}

	std::optional<long long> integer(std::string_view object, std::string_view key) {
		const auto v = raw_value(object, key);
		if (not v or v->empty()) return std::nullopt;
		long long out = 0;
		const auto* begin = v->data();
		const auto* end = begin + v->size();
		const auto res = std::from_chars(begin, end, out);
		if (res.ec != std::errc{} or res.ptr != end) {
			// A count may be written as `5.0`. Accept that rather than reporting the
			// key absent, which would be a wrong statement about the daemon.
			const auto d = number(object, key);
			if (not d) return std::nullopt;
			return static_cast<long long>(*d);
		}
		return out;
	}

	std::optional<bool> boolean(std::string_view object, std::string_view key) {
		const auto v = raw_value(object, key);
		if (not v) return std::nullopt;
		if (*v == "true") return true;
		if (*v == "false") return false;
		return std::nullopt;
	}

	std::optional<std::string> text(std::string_view object, std::string_view key) {
		const auto v = raw_value(object, key);
		if (not v or v->size() < 2 or (*v)[0] != '"') return std::nullopt;
		std::string out;
		out.reserve(v->size());
		bool escaped = false;
		for (size_t i = 1; i + 1 < v->size(); ++i) {
			const char ch = (*v)[i];
			if (escaped) {
				switch (ch) {
					case 'n': out.push_back('\n'); break;
					case 't': out.push_back('\t'); break;
					case 'r': out.push_back('\r'); break;
					case '"': out.push_back('"'); break;
					case '\\': out.push_back('\\'); break;
					case '/': out.push_back('/'); break;
					default: out.push_back(ch); break;
				}
				escaped = false;
				continue;
			}
			if (ch == '\\') { escaped = true; continue; }
			out.push_back(ch);
		}
		return out;
	}

	std::vector<std::string> string_list(std::string_view object, std::string_view key) {
		std::vector<std::string> out;
		const auto v = raw_value(object, key);
		if (not v or v->empty() or (*v)[0] != '[') return out;

		// Walk the array and take every quoted string. Nested objects are skipped by
		// tracking brace depth, because the bundle's arrays are flat but a future one
		// might not be, and a parser that silently reads nested keys as elements would
		// report a class name that is really a field name.
		int depth = 0;
		bool in_string = false;
		bool escaped = false;
		std::string current;
		for (const char ch : *v) {
			if (in_string) {
				if (escaped) { current.push_back(ch); escaped = false; continue; }
				if (ch == '\\') { escaped = true; continue; }
				if (ch == '"') {
					if (depth == 1) out.push_back(current);
					current.clear();
					in_string = false;
					continue;
				}
				current.push_back(ch);
				continue;
			}
			if (ch == '"') { in_string = true; continue; }
			if (ch == '{' or ch == '[') ++depth;
			else if (ch == '}' or ch == ']') --depth;
		}
		return out;
	}

	std::optional<std::string> read_file(const std::string& path) {
		std::ifstream in(path, std::ios::binary);
		if (not in) return std::nullopt;
		std::ostringstream ss;
		ss << in.rdbuf();
		if (ss.str().empty()) return std::nullopt;
		return ss.str();
	}

	int age_seconds(std::string_view updated) {
		if (updated.size() < 19) return -1;
		std::tm tm{};
		// The daemon writes `YYYY-MM-DDTHH:MM:SS` in local time.
		std::istringstream ss{std::string(updated.substr(0, 19))};
		ss >> std::get_time(&tm, "%Y-%m-%dT%H:%M:%S");
		if (ss.fail()) return -1;
		tm.tm_isdst = -1;
		const std::time_t then = std::mktime(&tm);
		if (then == static_cast<std::time_t>(-1)) return -1;
		const std::time_t now = std::time(nullptr);
		const double diff = std::difftime(now, then);
		if (diff < 0) return 0;
		return static_cast<int>(diff);
	}

} // namespace Bundle
