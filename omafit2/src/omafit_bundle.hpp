// A minimal reader for the omarchy-fit bundle.
//
// btop++ ships no JSON parser and adding a dependency to a 2 MB static binary for
// one file is the wrong trade. The bundle's schema is fixed and published by the
// daemon, so what is needed is not a general parser: it is a way to pull a named
// scalar out of a known object, and to tell "absent" from "zero".
//
// That distinction is the whole reason this file exists rather than a `find("key")`
// one-liner. A missing measurement must read as missing, because a zero is a claim
// about the machine and an absent key is the absence of a claim. Every extractor
// here returns `std::optional` and every caller has to decide what to do with the
// nothing.
//
// The parser is deliberately strict about what it accepts: a value must be followed
// by `,` `}` `]` or whitespace, so `"usable": 5.5` cannot match a key named
// `usable_something`. It handles the shapes the bundle actually uses -- numbers,
// booleans, strings, and nested objects addressed by a dotted path.

#pragma once

#include <optional>
#include <string>
#include <string_view>
#include <vector>

namespace Bundle {

	// Find `key` inside the JSON object that starts at `from` and return the text of
	// its value. `from` is advanced past the value so a caller can walk siblings.
	//
	// Returns nullopt when the key is absent. This is the primitive every typed
	// accessor below is built on, and it is the only place that knows the shape of a
	// key/value pair.
	std::optional<std::string_view> raw_value(std::string_view object, std::string_view key);

	// The object text for a top-level key, e.g. `"reader"` -> the `{...}` after it.
	// Used to address nested fields without a full parser.
	std::optional<std::string_view> sub_object(std::string_view json, std::string_view key);

	// Typed accessors. Each returns nullopt when the key is absent or the value does
	// not parse as the requested type -- never a default, because a default would be
	// indistinguishable from a measurement.
	std::optional<double> number(std::string_view object, std::string_view key);
	std::optional<long long> integer(std::string_view object, std::string_view key);
	std::optional<bool> boolean(std::string_view object, std::string_view key);
	std::optional<std::string> text(std::string_view object, std::string_view key);

	// The string elements of a JSON array, e.g. `"ceiling": ["fs-mm", "mm-security"]`.
	// Returns an empty vector when the key is absent or is not an array, so a caller
	// can distinguish "no list" from "an empty list" by checking presence first.
	std::vector<std::string> string_list(std::string_view object, std::string_view key);

	// Every `"key": <integer>` pair in an object whose keys are not known ahead of time,
	// e.g. `policy.weights`, which is keyed by cgroup name. Nested objects and arrays
	// are skipped rather than misread as numbers. Returns an empty vector when the
	// object is absent, which the caller reports as "no weights readable" rather than
	// as "all weights are zero".
	std::vector<std::pair<std::string, long long>> integer_map(std::string_view object);
	// Read a whole file. Returns nullopt when it cannot be opened, which the caller
	// reports as "no bundle" rather than as an empty one.
	std::optional<std::string> read_file(const std::string& path);
	// Seconds since the bundle's own `updated` stamp, or -1 when absent or
	// unparsable. Taken from the document rather than the file's mtime because a
	// daemon that stopped ticking leaves a fresh mtime only if something else
	// touched the file, while the stamp is what the daemon itself last wrote.
	int age_seconds(std::string_view updated);

} // namespace Bundle
