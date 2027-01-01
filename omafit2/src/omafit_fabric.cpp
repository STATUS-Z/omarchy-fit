// omafit 2.0 -- the execution-plane box. See omafit_fabric.hpp for the why.

#include "omafit_bundle.hpp"
#include "omafit_fabric.hpp"

#include "btop_config.hpp"
#include "btop_draw.hpp"
#include "btop_shared.hpp"
#include "btop_theme.hpp"
#include "btop_tools.hpp"

#include <algorithm>
#include <array>
#include <atomic>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <filesystem>
#include <fstream>
#include <map>
#include <mutex>
#include <thread>
#include <deque>
#include <string>
#include <vector>

namespace Fabric {

	using std::string;
	using namespace Tools;

	// Position and size, in btop++'s own convention: percentages of the screen with
	// an absolute minimum, so the box behaves like every other box under resize.
	int width_p = 45, height_p = 40;
	int min_width = 40, min_height = 10;
	int x = 1, y, width = 20, height;
	bool shown = true, redraw = true;
	bool focused = true;
	int height_mode = 0;
	// First logical content line shown. `j`/`k` move it. The bundle publishes more field
	// rows than any box fits, so without this the tail of the bundle is unreachable.
	int scroll = 0;
	// The number of logical lines the last draw produced, so a key handler can clamp
	// scrolling to the content instead of guessing a maximum.
	int logical_lines = 0;
	string box;

	namespace {
		// A theme lookup that cannot throw.
		//
		// `Theme::c()` is `colors.at(name)`, which throws on a key the active theme
		// does not define. btop++'s built-in default theme does not define every key a
		// custom `.theme` file does, so a box that adds a lookup has to degrade to a
		// readable colour rather than abort the runner thread with `unordered_map::at`.
		string colour(const string& key) {
			try { return Theme::c(key); }
			catch (const std::exception&) { return colour("main_fg"); }
		}

		// History for the two graphs. Sized to the widest panel this box is likely to
		// occupy so a resize does not truncate the series, and bounded so a
		// long-running session does not grow.
		constexpr size_t HISTORY = 240;
		// One history per series the box is wired to. The box reads seven quantities
		// from the bundle and a number alone cannot say whether a value is high or
		// rising -- which is the difference between a monitor and a readout. The
		// fabric graph existed and the other six did not, so the box showed six
		// numbers with no shape.
		std::deque<double> reader_history;
		std::deque<double> fabric_history;
		std::deque<double> siphon_history;
		std::deque<double> boost_history;
		std::deque<double> overhead_history;
		std::deque<double> deadline_history;

		// A value as `12.3ms` or `1.2s`, because a nanosecond count is unreadable at
		// a glance and the whole point of the box is the glance.
		string ms_or_s(const double ns) {
			const double ms = ns / 1'000'000.0;
			if (ms >= 1000.0) return fmt::format("{:.1f}s", ms / 1000.0);
			return fmt::format("{:.1f}ms", ms);
		}

		// One labelled line, padded so the values form a column.
		string line(const string& label, const string& value, const string& color) {
			return fmt::format("{}{:<12}{}", Fx::reset + colour("main_fg"), label,
				colour(color) + value + Fx::reset);
		}

		// A bar drawn with two colours: filled part in `color`, remainder dim. btop++
		// has no block glyph in Symbols, so the bar uses the horizontal line glyph its
		// boxes already draw, which exists in every font it supports.
		string meter(const double fraction, const int cells, const string& color) {
			const int filled = std::clamp(
				static_cast<int>(std::llround(std::clamp(fraction, 0.0, 1.0) * cells)), 0, cells);
			string out;
			for (int i = 0; i < cells; ++i)
				out += (i < filled ? colour(color) : colour("inactive_fg")) + Symbols::h_line;
			return out;
		}

		// A one-line sparkline: eight block glyphs, right-aligned, scaled to the
		// series' own range so a value that moves between 0.2 and 0.3 still shows a
		// shape. `min_cells` keeps it from drawing one lonely dot when the box is
		// narrow -- a single glyph is not a trend.
		string spark(const std::deque<double>& series, const int cells, const string& color) {
			if (cells < 3 or series.size() < 2) return "";
			// The block glyphs are multi-byte UTF-8, so they cannot be `char` -- a
			// `std::array<char, 8>` of them is a narrowing error and, if it compiled,
			// would emit one byte per glyph and render as mojibake.
			static const std::array<const char*, 8> ramp{
				"\u2581", "\u2582", "\u2583", "\u2584",
				"\u2585", "\u2586", "\u2587", "\u2588"};

			const double lo = *std::min_element(series.begin(), series.end());
			const double hi = *std::max_element(series.begin(), series.end());
			// A flat series is a real observation -- "this has not moved" -- but it has
			// no shape to show: normalising by a 1.0 span draws a mid-height line whether
			// the value is 0.0000 or 10000, which is a picture of nothing. A flat series
			// gets a level marker instead, so "steady" is distinguishable from "rising".
			if ((hi - lo) < 1e-9) {
				string flat = colour(color);
				for (int i = 0; i < std::min<int>(cells, static_cast<int>(series.size())); ++i)
					flat += "\u2500";
				return flat;
			}
			const double span = hi - lo;

			const int take = std::min<int>(cells, static_cast<int>(series.size()));
			const int skip = static_cast<int>(series.size()) - take;
			string out = colour(color);
			for (int i = 0; i < take; ++i) {
				const double v = series[static_cast<size_t>(skip + i)];
				const double t = std::clamp((v - lo) / span, 0.0, 1.0);
				const auto idx = static_cast<size_t>(std::lround(t * (ramp.size() - 1)));
				out += ramp[std::min(idx, ramp.size() - 1)];
			}
			return out;
		}

		// Trim a reason string to the box width. `uresize` handles wide characters,
		// which a reason string can contain: the bundle's reasons use U+22A5.
		string fit(const string& s, const int cells) {
			if (cells <= 0) return "";
			// Trim to `cells` *visible* characters, keeping escape sequences whole.
			//
			// `uresize` was used here and it counts every byte it is handed, escape
			// sequences included. A 100-cell budget therefore cut a colour sequence in
			// half and the raw remainder -- `[38;2;204;204` -- was written to the
			// terminal and rendered as text. That is what put "foreground weight: [38;2;204;204"
			// on screen.
			//
			// The loop copies an escape sequence verbatim and counts only visible
			// characters against the budget, so a truncation can never land inside one.
			size_t index = 0;
			int visible = 0;
			string out;
			while (index < s.size()) {
				if (s[index] == '\x1b') {
					// Copy through to the sequence terminator: `m` for SGR, or one letter
					// for the two-byte forms this code emits.
					const size_t start = index;
					++index;
					if (index < s.size() and s[index] == '[') {
						++index;
						while (index < s.size() and not std::isalpha(
							static_cast<unsigned char>(s[index]))) ++index;
						if (index < s.size()) ++index;
					}
					else if (index < s.size()) {
						++index;
					}
					out.append(s, start, index - start);
					continue;
				}
				if (visible >= cells) {
					// Skip the remainder of this line, but keep any trailing reset so the
					// colour does not bleed into the next row.
					++index;
					continue;
				}
				// A UTF-8 continuation byte belongs to the character already counted.
				const unsigned char byte = static_cast<unsigned char>(s[index]);
				if ((byte & 0xC0) != 0x80) ++visible;
				out.push_back(s[index]);
				++index;
			}
			return out;
		}

		// How many sparkline cells fit on a line that already uses `used` columns.
		//
		// The sparkline must not write past the right border: doing so wraps onto the
		// next row and overwrites whatever is drawn there, which is how the fabric line
		// disappeared while still being "drawn".
		int spark_cells(const int inner, const int used) {
			const int left = inner - used - 1;
			return left >= 3 ? left : 0;
		}

		// #region agent log
		// Debug instrumentation for this session. Appends one NDJSON line to the log
		// path the debug harness provided. Small and non-throwing on purpose: a debug
		// hook must never change what is being measured.
		void dbg(const string& location, const string& message,
		         const std::map<string, string>& data, const string& hypothesis) {
			try {
				std::ofstream f("/tmp/dbg-fabric.log",
					std::ios::app);
				if (not f) return;
				f << "{\"sessionId\":\"48c6c1\",\"hypothesisId\":\"" << hypothesis
				  << "\",\"location\":\"" << location << "\",\"message\":\""
				  << message << "\",\"data\":{";
				bool first = true;
				for (const auto& [k, v] : data) {
					if (not first) f << ",";
					first = false;
					f << "\"" << k << "\":\"" << v << "\"";
				}
				f << "},\"timestamp\":"
				  << std::chrono::duration_cast<std::chrono::milliseconds>(
				         std::chrono::system_clock::now().time_since_epoch()).count()
				  << "}\n";
			}
			catch (...) {}
		}
		// #endregion

		// ---- v-power probe ----------------------------------------------------
		//
		// Ported from the ratatui UI, which is the only place this existed. The probe
		// runs `vpower.py --probe --json` and keeps the last verdict; the box prints it.
		// Without this, omafit2 had a `vpower_status` field that nothing ever filled,
		// so it could not do the one thing the previous UI could.
		//
		// Run on a detached thread: the probe measures two workload windows and takes
		// about a second, and blocking the draw on it would freeze the whole UI.
		std::mutex vpower_mutex;
		string vpower_status;
		string vpower_reason;
		std::atomic<bool> vpower_running{false};

		string find_vpower_script() {
			for (const char* candidate : {"/usr/local/lib/omarchy-fit/vpower.py"}) {
				if (std::filesystem::is_regular_file(candidate)) return candidate;
			}
			if (const auto home = std::getenv("HOME"); home != nullptr) {
				const string dev = string(home) + "/Work/omarchy-fit-delta/vpower.py";
				if (std::filesystem::is_regular_file(dev)) return dev;
			}
			return "";
		}

		void run_vpower_probe() {
			if (vpower_running.exchange(true)) return;   // already running
			const string script = find_vpower_script();
			if (script.empty()) {
				std::lock_guard<std::mutex> lock(vpower_mutex);
				vpower_status = "refused";
				vpower_reason = "vpower.py not under /usr/local/lib/omarchy-fit";
				vpower_running.store(false);
				return;
			}

			std::thread([script] {
				// `popen` rather than fork/exec: this needs the child's stdout and
				// nothing else, and popen gives that in one call.
				const string cmd = "python3 " + script + " --probe --json 2>/dev/null";
				string output;
				if (FILE* pipe = popen(cmd.c_str(), "r"); pipe != nullptr) {
					std::array<char, 4096> buf{};
					while (fgets(buf.data(), buf.size(), pipe) != nullptr) output += buf.data();
					pclose(pipe);
				}
				std::lock_guard<std::mutex> lock(vpower_mutex);
				if (output.empty()) {
					vpower_status = "error";
					vpower_reason = "vpower probe produced no output";
				}
				else {
					// The probe emits one JSON object. Pull the two fields the box shows
					// rather than linking a parser for them.
					const auto field = [&](const string& key) {
						const auto at = output.find("\"" + key + "\"");
						if (at == string::npos) return string{};
						auto colon = output.find(':', at);
						if (colon == string::npos) return string{};
						auto q1 = output.find('"', colon);
						if (q1 == string::npos) return string{};
						auto q2 = output.find('"', q1 + 1);
						if (q2 == string::npos) return string{};
						return output.substr(q1 + 1, q2 - q1 - 1);
					};
					vpower_status = field("status");
					vpower_reason = field("reason");
					if (vpower_status.empty()) vpower_status = "ok";
				}
				vpower_running.store(false);
			}).detach();
		}

		string vpower_line() {
			std::lock_guard<std::mutex> lock(vpower_mutex);
			if (vpower_running.load()) return "running";
			if (vpower_status.empty()) return "";
			return vpower_status;
		}

	} // namespace

	// Public wrappers. The probe state is file-scope so the input handler can start a
	// run and the draw can read the verdict, without either of them owning the state.
	void probe_vpower() { run_vpower_probe(); }
	string vpower_status_line() { return vpower_line(); }
	string vpower_reason_line() {
		std::lock_guard<std::mutex> lock(vpower_mutex);
		return vpower_reason;
	}

	// ---- the reading contract
	//
	// Three programs read the bundle and each used to hardcode its own thresholds. They
	// had drifted: `>` here and `>=` there at the same boundary, and `LG` treated as the
	// only lawful cell here while the bar accepted `LG` or `LN`. The daemon publishes
	// `contract.json` beside the bundle; these read it, and fall back to the compiled
	// values only when it is missing. `verify_contract.py` fails when they disagree.
	//
	// Cached because the draw path runs every tick and the file changes about never.
	struct Contract {
		int stale_after_s = 6;
		double over_budget_at = 1.0;
		double tight_at = 0.8;
		std::vector<std::string> lawful_cells{"LG", "LN"};
		bool loaded = false;
	};

	Contract& contract() {
		static Contract cached;
		static bool tried = false;
		if (tried) return cached;
		tried = true;
		// Beside the bundle, which is where the daemon writes it.
		const auto doc = Bundle::read_file("/var/lib/omarchy-fit/contract.json");
		if (not doc) return cached;
		if (const auto v = Bundle::integer(*doc, "stale_after_s"))
			cached.stale_after_s = static_cast<int>(*v);
		if (const auto v = Bundle::number(*doc, "over_budget_at"))
			cached.over_budget_at = *v;
		if (const auto v = Bundle::number(*doc, "tight_at"))
			cached.tight_at = *v;
		const auto listed = Bundle::string_list(*doc, "lawful_cells");
		if (not listed.empty()) cached.lawful_cells = listed;
		cached.loaded = true;
		return cached;
	}

	int contract_stale_after_s() { return contract().stale_after_s; }
	double contract_over_budget_at() { return contract().over_budget_at; }
	double contract_tight_at() { return contract().tight_at; }

	bool cell_is_lawful(const std::string& cell) {
		const auto& cells = contract().lawful_cells;
		return std::find(cells.begin(), cells.end(), cell) != cells.end();
	}

	Reading read_bundle(const string& path) {
		Reading r;
		const auto doc = Bundle::read_file(path);
		if (not doc) {
			r.vpower_reason = "no bundle at " + path + " (is omarchy-fit.service running?)";
			return r;
		}
		r.present = true;
		if (const auto upd = Bundle::text(*doc, "updated")) {
			r.updated = *upd;
			r.age_seconds = Bundle::age_seconds(*upd);
		}

		// ---- reader
		if (const auto o = Bundle::sub_object(*doc, "reader")) {
			r.reader_status = Bundle::text(*o, "status").value_or("");
			r.reader_cell = Bundle::text(*o, "cell").value_or("");
			r.reader_fraction = Bundle::number(*o, "fraction");
			r.reader_cpu_ns = Bundle::integer(*o, "cpu_ns");
			r.reader_budget_ns = Bundle::integer(*o, "budget_ns");
			r.reader_budget_rate_ns = Bundle::integer(*o, "budget_rate_ns");
			r.reader_window_s = Bundle::number(*o, "window_s");
			r.reader_cutoff_ns = Bundle::integer(*o, "cutoff_ns");
			r.reader_latency_ns = Bundle::integer(*o, "latency_ns");
			r.reader_log_loss = Bundle::number(*o, "log_loss");
			r.reader_processed = Bundle::integer(*o, "processed");
			r.reader_n_max = Bundle::integer(*o, "n_max");
			r.reader_loss = Bundle::text(*o, "loss").value_or("");
			r.reader_retry = Bundle::integer(*o, "retry");
			r.reader_selected = Bundle::text(*o, "selected").value_or("");
			r.reader_reason = Bundle::text(*o, "reason").value_or("");
			if (const auto rej = Bundle::sub_object(*o, "rejected")) {
				// `rejected` is a map of candidate -> reason; the count is what fits on a line.
				long long n = 0;
				for (size_t i = 0; i < rej->size(); ++i) if ((*rej)[i] == '"') { ++n; break; }
				r.reader_rejected = static_cast<long long>(
					std::count(rej->begin(), rej->end(), ':')) ;
			}
		}

		// ---- siphon
		if (const auto o = Bundle::sub_object(*doc, "siphon")) {
			r.siphon_status = Bundle::text(*o, "status").value_or("");
			r.siphon_ok = Bundle::boolean(*o, "ok");
			r.siphon_cell = Bundle::text(*o, "cell").value_or("");
			r.siphon_units = Bundle::number(*o, "units");
			r.siphon_sent = Bundle::number(*o, "sent_units");
			r.siphon_refused = Bundle::integer(*o, "refused");
			r.siphon_peers_before = Bundle::integer(*o, "peers_before");
			r.siphon_peers_after = Bundle::integer(*o, "peers_after");
			r.siphon_capacity_before = Bundle::number(*o, "capacity_before");
			r.siphon_capacity_after = Bundle::number(*o, "capacity_after");
			r.siphon_reason = Bundle::text(*o, "reason").value_or("");
		}

		// ---- boost
		if (const auto o = Bundle::sub_object(*doc, "boost")) {
			r.boost_status = Bundle::text(*o, "status").value_or("");
			r.boost_autocatalytic = Bundle::boolean(*o, "autocatalytic");
			r.boost_cap_imposed = Bundle::boolean(*o, "cap_imposed");
			r.boost_displaced = Bundle::number(*o, "displaced");
			r.boost_fabric_growth = Bundle::number(*o, "fabric_growth");
			r.boost_sustain_threshold = Bundle::number(*o, "sustain_threshold");
			r.boost_reason = Bundle::text(*o, "reason").value_or("");
			if (const auto rate = Bundle::sub_object(*o, "rate")) {
				r.boost_rate_total = Bundle::number(*rate, "total");
				r.boost_rate_fabric = Bundle::number(*rate, "fabric");
				r.boost_rate_local = Bundle::number(*rate, "local");
			}
		}

		// ---- fabric
		if (const auto o = Bundle::sub_object(*doc, "fabric")) {
			r.fabric_usable = Bundle::number(*o, "usable");
			r.fabric_peers = Bundle::integer(*o, "peers");
			r.fabric_reachable = Bundle::boolean(*o, "reachable");
			r.fabric_backend = Bundle::text(*o, "backend").value_or("");
			r.fabric_total = Bundle::number(*o, "total");
			r.fabric_clipped = Bundle::number(*o, "clipped");
			r.fabric_tau_ns = Bundle::integer(*o, "tau_ns");
			r.fabric_derived_tau_ns = Bundle::integer(*o, "derived_tau_ns");
		}

		// ---- deadline
		if (const auto o = Bundle::sub_object(*doc, "deadline")) {
			r.deadline_t2_ns = Bundle::integer(*o, "t2_ns");
			r.deadline_tasks = Bundle::integer(*o, "tasks");
			r.deadline_misses = Bundle::integer(*o, "misses");
			r.deadline_worst_ns = Bundle::integer(*o, "worst_latency_ns");
		}

		// ---- resource
		if (const auto o = Bundle::sub_object(*doc, "resource")) {
			r.resource_kind = Bundle::text(*o, "kind").value_or("");
			r.resource_provider = Bundle::text(*o, "provider").value_or("");
			r.resource_scope = Bundle::text(*o, "scope").value_or("");
			r.resource_units = Bundle::number(*o, "units");
			r.resource_reachable = Bundle::boolean(*o, "reachable");
		}

		// ---- npc
		if (const auto o = Bundle::sub_object(*doc, "npc")) {
			r.npc_generation = Bundle::integer(*o, "generation");
			r.npc_resident = Bundle::integer(*o, "resident");
			r.npc_retired = Bundle::integer(*o, "retired");
			r.npc_pinned = Bundle::boolean(*o, "pinned");
		}

		// ---- alignment_distribution
		if (const auto o = Bundle::sub_object(*doc, "alignment_distribution")) {
			r.align_last_cell = Bundle::text(*o, "last_cell").value_or("");
			r.align_total = Bundle::integer(*o, "total");
			r.align_cells = Bundle::string_list(*o, "cells");
			r.align_gate = Bundle::boolean(*o, "gate");
		}

		// ---- self_overhead
		if (const auto o = Bundle::sub_object(*doc, "self_overhead")) {
			r.overhead_ratio = Bundle::number(*o, "ratio");
			r.overhead_bound = Bundle::number(*o, "bound");
			r.overhead_gate = Bundle::boolean(*o, "gate");
			r.overhead_daemon_s = Bundle::number(*o, "daemon_s");
			// The two numbers that let a reader check the ratio arithmetic rather than
			// trust it. Both were declared and drawn and never parsed, so they were blank
			// on screen while the bundle carried 13168.104 and 50492.09.
			r.overhead_total_s = Bundle::number(*o, "total_s");
			r.overhead_interval_s = Bundle::number(*o, "interval_s");
		}

		// ---- counters
		if (const auto o = Bundle::sub_object(*doc, "counters")) {
			r.switches = Bundle::integer(*o, "switches");
			r.predict_hit_rate = Bundle::number(*o, "predict_hit_rate");
			r.predict_tables = Bundle::integer(*o, "predict_tables");
			r.coupling_density = Bundle::number(*o, "coupling_density");
			r.coupling_edges = Bundle::integer(*o, "coupling_edges");
			r.hot_mb = Bundle::number(*o, "hot_mb");
			r.cold_mb = Bundle::number(*o, "cold_mb");
			if (const auto pre = Bundle::sub_object(*o, "prestage")) {
				r.prestage_issued = Bundle::integer(*pre, "issued");
			}
		}

		// ---- scalars and lists
		r.k_pi = Bundle::integer(*doc, "k_pi");
		r.scheduler_backend = Bundle::text(*doc, "scheduler_backend").value_or("");
		r.feed = Bundle::boolean(*doc, "feed");
		r.foreground = Bundle::text(*doc, "foreground").value_or("");
		r.foreground_class = Bundle::text(*doc, "foreground_class").value_or("");
		r.transport_scope = Bundle::text(*doc, "transport_scope").value_or("");
		r.ceiling = Bundle::string_list(*doc, "ceiling");
		r.ceiling_total = static_cast<long long>(r.ceiling.size());
		r.active_failure_modes = Bundle::string_list(*doc, "active_failure_modes");

		// ---- plane_reasons
		if (const auto o = Bundle::sub_object(*doc, "plane_reasons")) {
			r.reason_siphon = Bundle::text(*o, "siphon").value_or("");
			r.reason_npc = Bundle::text(*o, "npc").value_or("");
			r.reason_negotiation = Bundle::text(*o, "negotiation").value_or("");
			r.reason_thermal = Bundle::text(*o, "thermal").value_or("");
			r.reason_self_overhead = Bundle::text(*o, "self_overhead").value_or("");
			r.reason_scheduler = Bundle::text(*o, "scheduler_backend").value_or("");
			r.policy_reason = Bundle::text(*o, "policy").value_or("");
		}

		// ---- policy: the calm claim, as the kernel reports it.
		if (const auto o = Bundle::sub_object(*doc, "policy")) {
			r.policy_reason = Bundle::text(*o, "reason").value_or(r.policy_reason);
			if (const auto weights = Bundle::sub_object(*o, "weights")) {
				for (const auto& [name, value] : Bundle::integer_map(*weights))
					r.policy_weights[name] = value;
			}
			if (const auto arb = Bundle::sub_object(*o, "arbitration")) {
				r.policy_arbitration_share = Bundle::number(*arb, "share");
				r.policy_arbitration_predicted = Bundle::number(*arb, "predicted");
				r.policy_arbitration_binds = Bundle::boolean(*arb, "ok");
				r.policy_arbitration_verdict = Bundle::text(*arb, "verdict").value_or("");
				r.policy_arbitration_heavy_usec = Bundle::integer(*arb, "heavy_usec");
				r.policy_arbitration_light_usec = Bundle::integer(*arb, "light_usec");
				r.policy_arbitration_heavy_weight = Bundle::integer(*arb, "heavy_weight");
				r.policy_arbitration_light_weight = Bundle::integer(*arb, "light_weight");
				r.policy_arbitration_error = Bundle::number(*arb, "error");
				r.policy_arbitration_heavy = Bundle::text(*arb, "heavy").value_or("");
				r.policy_arbitration_light = Bundle::text(*arb, "light").value_or("");
			}
		}

		// ---- upgrade_state
		if (const auto o = Bundle::sub_object(*doc, "upgrade_state")) {
			r.upgrade_kernel = Bundle::text(*o, "kernel").value_or("");
			r.upgrade_pacman_lock = Bundle::text(*o, "pacman_lock").value_or("");
			r.upgrade_pacman_active = Bundle::boolean(*o, "pacman_active");
			r.upgrade_reloaded = Bundle::boolean(*o, "reloaded");
			r.upgrade_txid = Bundle::text(*o, "txid").value_or("");
			r.upgrade_reason = Bundle::text(*o, "reason").value_or("");
		}

		// ---- boost.window, and whether the trajectory is monotone.
		if (const auto o = Bundle::sub_object(*doc, "boost")) {
			r.boost_trajectory_monotone = Bundle::boolean(*o, "trajectory_monotone");
			if (const auto w = Bundle::sub_object(*o, "window")) {
				r.boost_window_open = Bundle::boolean(*w, "open");
				r.boost_window_fabric_reachable = Bundle::boolean(*w, "fabric_reachable");
				r.boost_window_fabric_density = Bundle::number(*w, "fabric_density");
				r.boost_window_slack_ns = Bundle::integer(*w, "slack_ns");
				r.boost_window_alignment_cell = Bundle::text(*w, "alignment_cell").value_or("");
				r.boost_window_reason = Bundle::text(*w, "reason").value_or("");
			}
		}

		// ---- energy_per_class and counters.memory, which feed rows already drawn.
		if (const auto o = Bundle::sub_object(*doc, "energy_per_class")) {
			r.energy_total_usage_us = Bundle::number(*o, "total_usage_us");
			if (const auto classes = Bundle::string_list(*o, "classes");
			    not classes.empty()) {
				string joined;
				for (size_t i = 0; i < classes.size() and i < 4; ++i)
					joined += (i ? ", " : "") + classes[i];
				r.energy_classes = joined;
			}
		}
		if (const auto o = Bundle::sub_object(*doc, "counters")) {
			if (const auto m = Bundle::sub_object(*o, "memory")) {
				r.memory_available = Bundle::boolean(*m, "available");
				r.memory_probes = Bundle::integer(*m, "probes");
			}
			if (const auto p = Bundle::sub_object(*o, "prestage"))
				r.prestage_issued_nested = Bundle::integer(*p, "issued");
		}
		if (const auto o = Bundle::sub_object(*doc, "induction"))
			r.induction_profile = Bundle::text(*o, "profile").value_or("");

		// ---- induction
		if (const auto o = Bundle::sub_object(*doc, "induction")) {
			r.induction_p50_ns = Bundle::integer(*o, "p50_ns");
			r.induction_p95_ns = Bundle::integer(*o, "p95_ns");
			r.induction_p99_ns = Bundle::integer(*o, "p99_ns");
			r.induction_misses = Bundle::integer(*o, "misses");
		}

		// ---- nas
		if (const auto o = Bundle::sub_object(*doc, "nas")) {
			r.nas_generations = Bundle::integer(*o, "generations");
			r.nas_evaluated = Bundle::integer(*o, "evaluated");
			r.nas_best_fitness = Bundle::number(*o, "best_fitness");
		}

		// ---- energy_per_class
		if (const auto o = Bundle::sub_object(*doc, "energy_per_class")) {
			r.energy_ok = Bundle::boolean(*o, "ok");
			r.energy_package_j = Bundle::number(*o, "package_j");
			r.energy_reason = Bundle::text(*o, "reason").value_or("");
		}

		// ---- upgrade_state
		if (const auto o = Bundle::sub_object(*doc, "upgrade_state")) {
			r.upgrade_phase = Bundle::text(*o, "phase").value_or("");
			r.upgrade_paused = Bundle::boolean(*o, "paused");
			r.upgrade_skew = Bundle::boolean(*o, "skew");
		}

		return r;
	}

	void push_history(const Reading& r) {
		// One helper, so a new series is one line and the bounded-ring logic cannot be
		// forgotten for it.
		const auto push = [](std::deque<double>& series, const std::optional<double>& value) {
			if (not value) return;
			if (series.size() >= HISTORY) series.pop_front();
			series.push_back(*value);
		};

		if (r.reader_fraction) {
			push(reader_history, *r.reader_fraction);
		}
		else if (r.reader_cpu_ns and r.reader_budget_ns and *r.reader_budget_ns > 0) {
			// Older bundles carry the two counts but not the ratio; deriving it keeps
			// the graph alive rather than blank on a bundle written by a previous
			// daemon version.
			push(reader_history,
				static_cast<double>(*r.reader_cpu_ns) / static_cast<double>(*r.reader_budget_ns));
		}
		push(fabric_history, r.fabric_usable);
		push(siphon_history, r.siphon_units);
		push(boost_history, r.boost_rate_total);
		push(overhead_history, r.overhead_ratio);
		if (r.deadline_misses) {
			push(deadline_history, static_cast<double>(*r.deadline_misses));
		}
	}

	void clear_history() {
		reader_history.clear();
		fabric_history.clear();
		siphon_history.clear();
		boost_history.clear();
		overhead_history.clear();
		deadline_history.clear();
	}

	int rows_for(int rows) {
		// The execution plane is the subject of this program, so it takes a real share
		// of the screen rather than a strip at the bottom.
		//
		// The height is derived from the content, not from a percentage. Measured with
		// the previous 40% rule at 44 terminal rows: the box got 17 rows while its
		// content wanted 25, and everything after the reader was written ten rows past
		// the border and off the screen. A percentage cannot know how many fields the
		// bundle carries, so it cannot be right.
		//
		// Measured again after the policy and arbitration rows were added: at 44 rows
		// the box got 20 and the draw reported `clipped_rows: 38`. The content is now
		// about 76 field lines, which in two columns is 38 rows plus the header, the
		// policy row, and the reason -- 42. The machine panels still need their 24, so
		// at 44 rows the honest answer is that the plane cannot show everything, and the
		// box says so on its reason row rather than pretending the fields are absent.
		//
		// A two-thirds split was tried and reverted: at 120x44 it asked for 48 rows and
		// btop++ refused to draw at all ("Terminal size too small: Needed 80x48"). A
		// program that will not start is worse than one that clips and says so. The
		// machine floor is therefore a real floor, and a user who wants all 38 rows
		// maximises the terminal -- at 60 rows the plane gets 36 and the content fits.
		constexpr int machine_floor = 24;
		constexpr int min_plane = 11;
		const int spare = rows - machine_floor;
		if (spare < 4) return 0;
		if (spare < min_plane) return spare;
		// `f` cycles how much of the spare room the plane takes: half by default, all of
		// it on the second press, the minimum on the third. A user who wants every field
		// visible gives the plane the whole spare band and reads the machine panels at
		// their floor.
		if (height_mode == 1) return spare;
		if (height_mode == 2) return min_plane;
		const int half = rows / 2;
		return std::min(spare, std::max(min_plane, half));
	}

	string draw(const Reading& r, bool force_redraw, bool data_same) {
		if (Runner::stopping) return "";
		if (force_redraw) redraw = true;
		(void)data_same;

		// The body is guarded so a theme key or gradient the active theme lacks costs
		// this box and not the whole UI. btop++ resolves both with `.at()`, so a
		// missing key aborts the runner thread -- which is exactly what happened the
		// first time this box drew: a valid rectangle, no content, and the entire
		// interface dead.
		try {
			return draw_guarded(r);
		}
		catch (const std::exception& e) {
			return Mv::to(y + 1, x + 2) + colour("inactive_fg")
				+ string("fabric unavailable: ") + e.what() + Fx::reset;
		}
	}

	string draw_guarded(const Reading& r) {
		// The box is drawn once and the interior is repainted each tick, which is what
		// every other btop++ box does: redrawing the frame every time is a lot of
		// escape traffic for no visible change.
		if (redraw or box.empty()) {
			box = Draw::createBox(x, y, width, height, colour("proc_box"), true,
				"omarchy-fit", "", 0);
			redraw = false;
		}

		string out = box;

		if (not r.present) {
			out += Mv::to(y + 2, x + 2) + colour("temp_end") + "no bundle" + Fx::reset;
			out += Mv::to(y + 3, x + 2) + colour("inactive_fg")
				+ fit(r.vpower_reason, width - 4) + Fx::reset;
			return out;
		}

		const int inner = width - 4;
		const int last = y + height - 3;   // last row inside the border, above the reason
		int row = y + 1;
		int col = 0;
		// How many field lines had nowhere to go. A box shorter than its content used to
		// drop them silently, which is why `deadline`, `self_overhead` and `vpower` were
		// "missing fields" rather than a box that was too small. Counting them turns a
		// silent omission into a visible one.
		int clipped_rows = 0;
		// A logical line counter, independent of the screen row. Scrolling is expressed in
		// logical lines, so the window can move over content taller than the box.
		//
		// This is what makes the plane complete rather than merely honest about being
		// incomplete: the bundle publishes 171 leaves and the box fits about 20 rows, so
		// without scrolling 89 fields are unreachable no matter how tall the terminal is.
		// `scroll` is the first logical line shown; `j`/`k` move it.
		int logical = 0;

		// Two columns when the box is wide enough. The bundle publishes about a hundred
		// fields; one column needs fifty rows and no terminal has them.
		//
		// This was dead code: `two_col` and `col_w` were computed, and every block
		// bypassed them with `at(row)` + `++row`, so all content went to column 0 and ran
		// ten rows past the border. Measured before the fix:
		//   two_col=1  col_at_exit=0  row_final=52  last=42  overflow_rows=10
		const bool two_col = inner >= 76;
		const int col_w = two_col ? inner / 2 : inner;

		// The only place that writes a field line. It knows about columns and it is the
		// only thing that can refuse to write past `last`, which is what bounds the
		// content by the box's height rather than by the screen's.
		const auto emit = [&](const string& text) {
			// Logical position, which scrolling is expressed in. A line above the window
			// is skipped without drawing; a line below it counts as clipped so the
			// reason row can say how many remain.
			const int line_index = logical++;
			const int screen_row = line_index - scroll;
			// Column packing must follow the *logical* position, not the drawing history.
			// Otherwise a line scrolled off the top leaves `col` at 1 and the next visible
			// line is written into the right column, which is what put "units: 4" beside
			// nothing and left the left column blank after scrolling.
			const int logical_col = two_col ? (line_index % 2) : 0;
			if (screen_row < 0) return;
			if (screen_row >= (last - (y + 1) + 1)) { ++clipped_rows; return; }
			out += Mv::to((y + 1) + screen_row, x + 2 + logical_col * col_w)
				+ text + Fx::reset;
		};
		// Full-width line, for the header and the reason. Trimmed to the box width: a
		// header longer than `inner` wraps onto the next row, and a terminal that wraps
		// scrolls the entire frame up by one, which shifts every panel.
		const auto emit_wide = [&](const string& text) {
			// A full-width line always starts on a fresh row, so it advances the logical
			// counter to the next even position and never shares a row with a field.
			if (two_col and (logical % 2) != 0) ++logical;
			const int line_index = logical++;
			const int screen_row = line_index - scroll;
			if (screen_row < 0) return;
			if (screen_row >= (last - (y + 1) + 1)) { ++clipped_rows; return; }
			out += Mv::to((y + 1) + screen_row, x + 2) + fit(text, inner) + Fx::reset;
		};

		// Field helpers. `label` is the bundle's own JSON key, so a reader who knows the
		// bundle recognises the screen.
		const auto field = [&](const string& label, const string& value,
		                       const string& color = "main_fg") {
			emit(colour("inactive_fg") + label + ": " + Fx::reset
				+ colour(color) + value);
		};
		const auto field_num = [&](const string& label, const std::optional<double>& v,
		                           const string& spec) {
			if (v) field(label, fmt::format(fmt::runtime(spec), *v));
		};
		const auto field_int = [&](const string& label,
		                           const std::optional<long long>& v) {
			if (v) field(label, fmt::format("{}", *v));
		};
		const auto field_bool = [&](const string& label, const std::optional<bool>& v) {
			if (v) field(label, *v ? "true" : "false",
				*v ? "cpu_start" : "temp_mid");
		};
		const auto field_ns = [&](const string& label,
		                          const std::optional<long long>& v) {
			if (v) field(label, ms_or_s(static_cast<double>(*v)));
		};

		// ---- freshness and identity, across the full width.
		{
			const int kStaleAfterSeconds = contract_stale_after_s();
			const bool stale = r.age_seconds < 0 or r.age_seconds > kStaleAfterSeconds;
			string head = (stale ? colour("temp_end") : colour("cpu_start"))
				+ Fx::b + (stale ? "STALE" : "LIVE") + Fx::ub + Fx::reset;
			if (r.age_seconds >= 0)
				head += colour("inactive_fg") + fmt::format("  {}s", r.age_seconds) + Fx::reset;
			// The bundle's own timestamp, not just an age. "3s" says how old the file is;
			// this says which tick it is, which is what a reader needs when comparing the
			// screen against `bundle.json` directly.
			if (not r.updated.empty()) {
				string stamp = r.updated;
				if (const auto at = stamp.find('T'); at != string::npos)
					stamp = stamp.substr(at + 1);
				head += colour("inactive_fg") + "  updated: " + Fx::reset
					+ colour("main_fg") + fit(stamp, 13) + Fx::reset;
			}
			if (not r.foreground.empty())
				head += colour("inactive_fg") + "  foreground: " + Fx::reset
					+ colour("main_fg") + r.foreground + Fx::reset;
			if (not r.foreground_class.empty())
				head += colour("inactive_fg") + " (" + r.foreground_class + ")" + Fx::reset;
			if (r.k_pi)
				head += colour("inactive_fg") + fmt::format("  k_pi: {}", *r.k_pi) + Fx::reset;
			// #region agent log
			// H6: does the header fit? `emit_wide` writes without trimming, so a header
			// longer than `inner` wraps onto the next row and the terminal scrolls the
			// whole frame up by one -- which is what put "e reader" on the border row.
			{
				const auto plain_len = [](const string& s) {
					size_t n = 0;
					for (size_t i = 0; i < s.size();) {
						if (s[i] == '\x1b') { while (i < s.size() and s[i] != 'm') ++i; ++i; }
						else { ++n; ++i; }
					}
					return n;
				};
				dbg("omafit_fabric.cpp:header", "header width vs box",
					{{"header_cells", std::to_string(plain_len(head))},
					 {"inner", std::to_string(inner)},
					 {"overflow", std::to_string(
						static_cast<long long>(plain_len(head)) - inner)}},
					"H6");
			}
			// #endregion
			emit_wide(head);
		}

		// ---- the calm claim, first.
		//
		// `cpu.weight` on the foreground cgroup, what the kernel reports it as, and
		// whether the weight actually arbitrates. This is the evidence that the machine
		// is being kept calm, so it belongs at the top of the box rather than below
		// seventy field rows that a 44-row terminal cannot fit. It was previously not
		// drawn at all: the bundle carried `policy.weights` and `policy.arbitration` and
		// no view showed them.
		{
			string line = colour("main_fg") + "policy" + Fx::reset;
			if (not r.policy_weights.empty()) {
				long long heavy = 0;
				for (const auto& [name, weight] : r.policy_weights)
					heavy = std::max(heavy, weight);
				line += colour("inactive_fg") + "  foreground weight: " + Fx::reset
					+ colour(heavy > 100 ? "cpu_start" : "temp_end")
					+ fmt::format("{}", heavy) + Fx::reset
					+ colour("inactive_fg") + fmt::format(" of {} cgroups", r.policy_weights.size())
					+ Fx::reset;
			}
			else {
				line += colour("temp_end") + "  no cgroup weights readable" + Fx::reset;
			}
			if (r.policy_arbitration_share) {
				const double share = *r.policy_arbitration_share;
				const bool binds = r.policy_arbitration_binds.value_or(false);
				// Labelled "startup", because that is what it is: a bounded experiment run
				// once when the daemon started, not a live reading. Calling it just
				// "arbitration" invited the reading that the fit is continuously proving
				// itself, which it is not -- the experiment deliberately creates
				// contention, and a monitor that does that every tick would be measuring
				// itself. The live number beside it is the weight, which is read from the
				// kernel every tick.
				line += colour("inactive_fg") + "  arbitration (startup): " + Fx::reset
					+ colour(binds ? "cpu_start" : "temp_end")
					+ fmt::format("{:.1f}% of one contended core", share * 100.0) + Fx::reset;
				if (r.policy_arbitration_predicted)
					line += colour("inactive_fg")
						+ fmt::format(" vs {:.1f}% predicted", *r.policy_arbitration_predicted * 100.0)
						+ Fx::reset;
			}
			else {
				line += colour("inactive_fg") + "  arbitration (startup): not run" + Fx::reset;
			}
			emit_wide(line);
		}

		// ---- the live half of the calm claim.
		//
		// The row above is a one-shot experiment. This is what the kernel holds right
		// now, read from the bundle every tick: the weight on each cgroup and whether the
		// plane is actually applying policy. Without this pair the screen showed a
		// startup calibration beside a claim about the present, and nothing distinguished
		// them.
		if (not r.policy_weights.empty()) {
			long long heaviest = 0;
			for (const auto& [name, weight] : r.policy_weights)
				heaviest = std::max(heaviest, weight);
			string line = colour("main_fg") + "policy (live)" + Fx::reset
				+ colour("inactive_fg") + "  heaviest weight: " + Fx::reset
				+ colour(heaviest > 100 ? "cpu_start" : "temp_end")
				+ fmt::format("{}", heaviest) + Fx::reset
				+ colour("inactive_fg") + fmt::format(" across {} cgroups", r.policy_weights.size())
				+ Fx::reset;
			line += colour("inactive_fg") + "  npc resident: " + Fx::reset
				+ colour(r.npc_resident.value_or(0) > 0 ? "cpu_start" : "temp_mid")
				+ fmt::format("{}", r.npc_resident.value_or(0)) + Fx::reset;
			emit(line);
		}

		// ---- reader, under F-046/F-049/F-050/F-052/F-053. The fraction is the headline
		// number of the whole project, so it leads with a meter beside it.
		//
		// Meter and status are emitted as ONE line, not two. In two-column mode a second
		// `emit` goes to the other column on the same physical row, so "status: fired"
		// landed beside the meter and the reader block read as two half-lines.
		if (r.reader_fraction or (r.reader_cpu_ns and r.reader_budget_ns)) {
			const double frac = r.reader_fraction.value_or(
				static_cast<double>(r.reader_cpu_ns.value_or(0))
				/ std::max<double>(1.0, static_cast<double>(r.reader_budget_ns.value_or(1))));
			const string color = frac >= contract_over_budget_at() ? colour("temp_end")
				: frac >= contract_tight_at() ? colour("temp_mid") : colour("cpu_start");
			const int cells = two_col ? 16 : std::min(30, inner - 24);
			string line = colour("main_fg") + "reader" + Fx::reset
				+ "  " + meter(frac, std::max(6, cells), color)
				+ colour("main_fg") + fmt::format(" {:.1f}%", frac * 100.0) + Fx::reset;
			if (not r.reader_status.empty()) {
				const string cell_color = cell_is_lawful(r.reader_cell) ? colour("cpu_start")
					: r.reader_cell == "LN" ? colour("temp_mid") : colour("temp_end");
				line += colour("inactive_fg") + "  status: " + Fx::reset
					+ colour("main_fg") + r.reader_status + Fx::reset
					+ colour("inactive_fg") + "  cell: " + Fx::reset
					+ cell_color + r.reader_cell + Fx::reset;
			}
			// The budget over time. The meter above is this tick; this is the shape of
			// the last several, which is what shows a reader trending toward its bound
			// before it crosses it. `reader_history` was declared and filled and never
			// drawn, so the trend existed in memory and nowhere on screen.
			line += spark(reader_history, spark_cells(two_col ? col_w : inner, 40), "cpu_start");
			emit(line);
		}
		if (not r.reader_loss.empty() or r.reader_retry) {
			string line = colour("inactive_fg") + "  loss: " + Fx::reset
				+ colour("main_fg") + (r.reader_loss.empty() ? "0" : r.reader_loss) + Fx::reset;
			if (r.reader_retry)
				line += colour("inactive_fg") + "  retry: " + Fx::reset
					+ colour("main_fg") + fmt::format("{}", *r.reader_retry) + Fx::reset;
			emit(line);
		}
		field_ns("  cpu_ns", r.reader_cpu_ns);
		field_ns("  budget_ns", r.reader_budget_ns);
		field_ns("  budget_rate_ns", r.reader_budget_rate_ns);
		field_ns("  cutoff_ns", r.reader_cutoff_ns);
		field_ns("  latency_ns", r.reader_latency_ns);
		field_num("  window_s", r.reader_window_s, "{:.1f}");
		field_num("  log_loss", r.reader_log_loss, "{:.4f}");
		field_int("  processed", r.reader_processed);
		field_int("  n_max", r.reader_n_max);
		field_int("  rejected", r.reader_rejected);
		field_num("  fraction", r.reader_fraction, "{:.4f}");
		if (not r.reader_reason.empty()) field("  reason", r.reader_reason);
		if (not r.reader_selected.empty())
			field("  selected", fit(r.reader_selected, two_col ? col_w - 16 : inner - 16));

		// ---- siphon
		if (not r.siphon_status.empty()) {
			const string color = r.siphon_status == "sent" ? colour("cpu_start")
				: r.siphon_status == "refused" ? colour("temp_mid") : colour("inactive_fg");
			emit(colour("main_fg") + "siphon" + Fx::reset
				+ "  " + color + r.siphon_status + Fx::reset
				+ colour("inactive_fg") + "  cell: " + Fx::reset
				+ colour("main_fg") + r.siphon_cell + Fx::reset);
		}
		field_bool("  ok", r.siphon_ok);
		field_num("  units", r.siphon_units, "{:.0f}");
		field_num("  sent_units", r.siphon_sent, "{:.0f}");
		field_int("  refused", r.siphon_refused);
		field_num("  capacity_before", r.siphon_capacity_before, "{:.2f}");
		field_num("  capacity_after", r.siphon_capacity_after, "{:.2f}");
		if (r.siphon_peers_before or r.siphon_peers_after)
			field("  peers", fmt::format("{}->{}", r.siphon_peers_before.value_or(0),
				r.siphon_peers_after.value_or(0)));
		// The siphon's own reason. It is empty on a healthy tick, and non-empty exactly
		// when something refused -- which is the moment a reader most needs it. Drawing
		// it only when present keeps the healthy case clean without hiding the failure.
		if (not r.siphon_reason.empty()) field("  reason", r.siphon_reason);

		// ---- boost
		if (not r.boost_status.empty()) {
			const bool fired = r.boost_status == "fired";
			string line = colour("main_fg") + "boost" + Fx::reset + "  "
				+ (fired ? colour("proc_misc") : colour("inactive_fg"))
				+ r.boost_status + Fx::reset;
			// The boost's own rate over time. `boost_history` was filled and never read,
			// so the one number that says whether the autocatalytic loop is climbing was
			// a value with no trend beside it.
			line += spark(boost_history, spark_cells(two_col ? col_w : inner, 34), "proc_misc");
			emit(line);
		}
		field_bool("  autocatalytic", r.boost_autocatalytic);
		field_bool("  cap_imposed", r.boost_cap_imposed);
		field_num("  rate.total", r.boost_rate_total, "{:.2f}");
		field_num("  rate.fabric", r.boost_rate_fabric, "{:.2f}");
		field_num("  rate.local", r.boost_rate_local, "{:.2f}");
		field_num("  fabric_growth", r.boost_fabric_growth, "{:.3f}");
		field_num("  displaced", r.boost_displaced, "{:.2f}");
		field_num("  sustain_threshold", r.boost_sustain_threshold, "{:.2f}");
		field_bool("  trajectory_monotone", r.boost_trajectory_monotone);
		// The window the boost opened. A fired boost with a closed window and one with an
		// open window are different machines, and only the second is a boost in progress.
		field_bool("  window.open", r.boost_window_open);
		field_bool("  window.fabric_reachable", r.boost_window_fabric_reachable);
		field_num("  window.fabric_density", r.boost_window_fabric_density, "{:.3f}");
		field_ns("  window.slack_ns", r.boost_window_slack_ns);
		if (not r.boost_window_alignment_cell.empty())
			field("  window.alignment_cell", r.boost_window_alignment_cell);
		if (not r.boost_window_reason.empty())
			field("  window.reason", r.boost_window_reason);

		// ---- fabric, with its history drawn as a sparkline beside the value.
		if (r.fabric_usable) {
			string line = colour("main_fg") + "fabric" + Fx::reset
				+ colour("net_box") + fmt::format("  usable: {:.2f}", *r.fabric_usable) + Fx::reset;
			if (r.fabric_peers)
				line += colour("inactive_fg") + fmt::format("  peers: {}", *r.fabric_peers) + Fx::reset;
			line += spark(fabric_history, spark_cells(col_w, 26), "net_box");
			emit(line);
		}
		field_bool("  reachable", r.fabric_reachable);
		if (not r.fabric_backend.empty()) field("  backend", r.fabric_backend);
		// Clipping, made visible. `clipped` is what arrived after the deadline and
		// contributed nothing; when it is zero the bound did not bite, and the derived
		// tau is the bound that would. Showing both is the difference between a deadline
		// that is doing its job and one that is 1500 ms away from being relevant.
		field_num("  total", r.fabric_total, "{:.3f}");
		field_num("  clipped", r.fabric_clipped, "{:.4f}");
		field_ns("  tau_ns", r.fabric_tau_ns);
		field_ns("  derived_tau_ns", r.fabric_derived_tau_ns);

		// ---- deadline, with misses over time.
		if (r.deadline_tasks) {
			const auto misses = r.deadline_misses.value_or(0);
			string line = colour("main_fg") + "deadline" + Fx::reset
				+ fmt::format("  tasks: {}", *r.deadline_tasks)
				+ colour(misses > 0 ? "temp_end" : "inactive_fg")
				+ fmt::format("  misses: {}", misses) + Fx::reset;
			line += spark(deadline_history, spark_cells(col_w, 26), "proc_box");
			emit(line);
		}
		field_ns("  t2_ns", r.deadline_t2_ns);
		field_ns("  worst", r.deadline_worst_ns);

		// ---- resource
		if (r.resource_units or not r.resource_kind.empty()) {
			string line = colour("main_fg") + "resource" + Fx::reset;
			if (not r.resource_kind.empty())
				line += colour("inactive_fg") + "  kind: " + Fx::reset
					+ colour("main_fg") + r.resource_kind + Fx::reset;
			if (r.resource_units)
				line += colour("inactive_fg") + fmt::format("  units: {:.1f}", *r.resource_units) + Fx::reset;
			emit(line);
		}
		field_bool("  reachable", r.resource_reachable);
		if (not r.resource_provider.empty()) field("  provider", r.resource_provider);
		if (not r.resource_scope.empty()) field("  scope", r.resource_scope);

		// ---- npc
		if (r.npc_generation) {
			string line = colour("main_fg") + "npc" + Fx::reset
				+ colour("inactive_fg") + fmt::format("  generation: {}", *r.npc_generation) + Fx::reset
				+ colour("inactive_fg") + fmt::format("  resident: {}", r.npc_resident.value_or(0)) + Fx::reset
				+ colour("inactive_fg") + fmt::format("  retired: {}", r.npc_retired.value_or(0)) + Fx::reset;
			emit(line);
		}
		field_bool("  pinned", r.npc_pinned);

		// ---- alignment_distribution
		if (not r.align_last_cell.empty()) {
			emit(colour("main_fg") + "alignment_distribution" + Fx::reset
				+ "  last_cell: " + colour("cpu_start") + r.align_last_cell + Fx::reset);
		}
		field_int("  total", r.align_total);
		field_bool("  gate", r.align_gate);
		if (not r.align_cells.empty()) {
			string joined;
			for (size_t i = 0; i < r.align_cells.size(); ++i)
				joined += (i ? ", " : "") + r.align_cells[i];
			field("  cells", joined);
		}

		// ---- self_overhead, with its history: the number that says whether this
		// monitor is the problem it is watching for.
		if (r.overhead_ratio and r.overhead_bound) {
			const double frac = *r.overhead_bound > 0 ? *r.overhead_ratio / *r.overhead_bound : 0.0;
			string line = colour("main_fg") + "self_overhead" + Fx::reset
				+ colour(frac >= 1.0 ? "temp_end" : "main_fg")
				+ fmt::format("  ratio: {:.4f}", *r.overhead_ratio) + Fx::reset
				+ colour("inactive_fg") + fmt::format("  bound: {:.2f}", *r.overhead_bound) + Fx::reset;
			line += spark(overhead_history, spark_cells(col_w, 30), "title");
			emit(line);
		}
		field_bool("  gate", r.overhead_gate);
		field_num("  daemon_s", r.overhead_daemon_s, "{:.2f}");
		field_num("  total_s", r.overhead_total_s, "{:.1f}");
		field_num("  interval_s", r.overhead_interval_s, "{:.1f}");
		if (not r.reason_self_overhead.empty())
			field("  reason", r.reason_self_overhead);

		// ---- identity, as named fields rather than header fragments. The header is
		// width-constrained and truncated these, so a reader could see "scheduler: porta"
		// and not the value. They are bundle keys, so they are labelled as such.
		field_bool("  feed", r.feed);
		if (not r.foreground_class.empty()) field("  foreground_class", r.foreground_class);
		if (not r.scheduler_backend.empty()) field("  scheduler_backend", r.scheduler_backend);
		if (not r.transport_scope.empty()) field("  transport_scope", r.transport_scope);
		if (not r.updated.empty()) field("  updated", r.updated);
		if (not r.active_failure_modes.empty()) {
			string joined;
			for (size_t i = 0; i < r.active_failure_modes.size(); ++i)
				joined += (i ? ", " : "") + r.active_failure_modes[i];
			field("  active_failure_modes", joined);
		}

		// ---- counters, with siphon and boost history beside them.
		if (r.switches) {
			string line = colour("main_fg") + "counters" + Fx::reset
				+ colour("inactive_fg") + fmt::format("  switches: {}", *r.switches) + Fx::reset;
			line += spark(siphon_history, spark_cells(col_w, 26), "net_box");
			emit(line);
		}
		field_num("  predict_hit_rate", r.predict_hit_rate, "{:.4f}");
		field_int("  predict_tables", r.predict_tables);
		field_num("  coupling_density", r.coupling_density, "{:.2f}");
		field_int("  coupling_edges", r.coupling_edges);
		field_num("  hot_mb", r.hot_mb, "{:.1f}");
		field_num("  cold_mb", r.cold_mb, "{:.1f}");
		field_int("  prestage", r.prestage_issued);
		// counters.memory: what `hot_mb` is derived from. Without these the number above
		// is a claim with no provenance on screen.
		field_bool("  memory.available", r.memory_available);
		field_int("  memory.probes", r.memory_probes);
		field_int("  prestage.issued", r.prestage_issued_nested);

		// ---- the remaining layers, one row each, only when published.
		if (not r.ceiling.empty()) {
			string names;
			for (size_t i = 0; i < r.ceiling.size() and i < 3; ++i)
				names += (i ? ", " : "") + r.ceiling[i];
			if (r.ceiling.size() > 3) names += fmt::format(" +{}", r.ceiling.size() - 3);
			emit(colour("main_fg") + "ceiling" + Fx::reset
				+ colour("inactive_fg") + fmt::format("  {}: ", r.ceiling.size()) + Fx::reset
				+ colour("main_fg") + fit(names, two_col ? col_w - 18 : inner - 18) + Fx::reset);
		}
		field_int("  ceiling_total", r.ceiling_total);
		if (not r.active_failure_modes.empty()) {
			emit(colour("main_fg") + "failure_modes" + Fx::reset
				+ colour("temp_end") + fmt::format("  {}", r.active_failure_modes.size())
				+ Fx::reset);
		}
		if (r.induction_p95_ns) {
			emit(colour("main_fg") + "induction" + Fx::reset
				+ colour("inactive_fg") + "  p50: " + Fx::reset
				+ colour("main_fg") + ms_or_s(static_cast<double>(r.induction_p50_ns.value_or(0))) + Fx::reset
				+ colour("inactive_fg") + "  p95: " + Fx::reset
				+ colour("main_fg") + ms_or_s(static_cast<double>(*r.induction_p95_ns)) + Fx::reset);
		}
		field_ns("  p99", r.induction_p99_ns);
		field_int("  induction_misses", r.induction_misses);
		if (not r.induction_profile.empty()) field("  profile", r.induction_profile);

		// ---- plane_reasons, all of them. The reason row at the bottom shows one at a
		// time, chosen by priority, so a second active reason was invisible. These are
		// the daemon's own explanations for a skipped producer, and each one is a
		// completed statement rather than a gap.
		if (not r.reason_negotiation.empty()) field("  plane_reasons.negotiation", r.reason_negotiation);
		if (not r.reason_scheduler.empty()) field("  plane_reasons.scheduler_backend", r.reason_scheduler);
		if (not r.reason_thermal.empty()) field("  plane_reasons.thermal", r.reason_thermal);
		if (not r.reason_npc.empty()) field("  plane_reasons.npc", r.reason_npc);
		if (not r.reason_siphon.empty()) field("  plane_reasons.siphon", r.reason_siphon);
		if (r.nas_generations) {
			emit(colour("main_fg") + "nas" + Fx::reset
				+ colour("inactive_fg") + fmt::format("  generations: {}", *r.nas_generations) + Fx::reset);
		}
		field_int("  evaluated", r.nas_evaluated);
		field_num("  best_fitness", r.nas_best_fitness, "{:.3f}");
		if (r.energy_ok) {
			emit(colour("main_fg") + "energy_per_class" + Fx::reset
				+ colour("inactive_fg") + "  ok: " + Fx::reset
				+ colour(*r.energy_ok ? "cpu_start" : "temp_mid")
				+ (*r.energy_ok ? "true" : "false") + Fx::reset);
		}
		field_num("  package_j", r.energy_package_j, "{:.3f}");
		field_num("  total_usage_us", r.energy_total_usage_us, "{:.0f}");
		if (not r.energy_classes.empty()) field("  classes", r.energy_classes);
		if (not r.upgrade_phase.empty()) {
			emit(colour("main_fg") + "upgrade_state" + Fx::reset
				+ colour("inactive_fg") + "  phase: " + Fx::reset
				+ colour("main_fg") + r.upgrade_phase + Fx::reset);
		}
		field_bool("  skew", r.upgrade_skew);
		field_bool("  paused", r.upgrade_paused);
		// The rest of `upgrade_state`. These were published by the daemon and drawn
		// nowhere, so a paused upgrade and a healthy one looked the same on screen.
		field("  phase", r.upgrade_phase);
		if (not r.upgrade_kernel.empty()) field("  kernel", r.upgrade_kernel);
		field_bool("  pacman_active", r.upgrade_pacman_active);
		field_bool("  reloaded", r.upgrade_reloaded);
		if (not r.upgrade_pacman_lock.empty()) field("  pacman_lock", r.upgrade_pacman_lock);
		if (not r.upgrade_txid.empty()) field("  txid", r.upgrade_txid);
		if (not r.upgrade_reason.empty()) field("  reason", r.upgrade_reason);

		// ---- the arbitration in full. The policy row at the top shows the headline; a
		// reader who scrolls here gets the measurement it came from, so the claim "the
		// weight binds" can be checked rather than trusted.
		if (r.policy_arbitration_share) {
			field_num("  arbitration.share", r.policy_arbitration_share, "{:.4f}");
			field_num("  arbitration.predicted", r.policy_arbitration_predicted, "{:.4f}");
			if (not r.policy_arbitration_verdict.empty())
				field("  arbitration.verdict", r.policy_arbitration_verdict);
			field_int("  arbitration.heavy_usec", r.policy_arbitration_heavy_usec);
			field_int("  arbitration.light_usec", r.policy_arbitration_light_usec);
			field_int("  arbitration.heavy_weight", r.policy_arbitration_heavy_weight);
			field_int("  arbitration.light_weight", r.policy_arbitration_light_weight);
			field_num("  arbitration.error", r.policy_arbitration_error, "{:.4f}");
			if (not r.policy_arbitration_heavy.empty())
				field("  arbitration.heavy", r.policy_arbitration_heavy);
			if (not r.policy_arbitration_light.empty())
				field("  arbitration.light", r.policy_arbitration_light);
		}
		if (not r.policy_reason.empty()) field("  policy.reason", r.policy_reason);

		// ---- v-power, the probe this program can run. It had a status field that
		// nothing ever filled until the probe was ported; pressing `v` now starts it and
		// the verdict appears here.
		{
			const string status = vpower_status_line();
			if (not status.empty()) {
				const string color = status == "measured" ? "cpu_start"
					: status == "refused" ? "temp_mid"
					: status == "running" ? "title" : "temp_end";
				string line = colour("main_fg") + "vpower" + Fx::reset
					+ colour("inactive_fg") + "  status: " + Fx::reset
					+ colour(color) + status + Fx::reset;
				const string why = vpower_reason_line();
				if (not why.empty())
					line += colour("inactive_fg") + "  " + Fx::reset
						+ colour("main_fg") + fit(why, two_col ? col_w - 28 : inner - 28) + Fx::reset;
				emit(line);
			}
			else {
				emit(colour("main_fg") + "vpower" + Fx::reset
					+ colour("inactive_fg") + "  press v to probe" + Fx::reset);
			}
		}

		// ---- the reason, full width on the last row inside the border. The daemon
		// writes excellent reasons -- the boost one explains why its arithmetic and the
		// observation disagree -- and a status without one is the silent default this
		// project exists to avoid.
		//
		// Pinned to the bottom row and drawn outside the scrolling window, so it is
		// always visible: a reason that scrolls away is a reason nobody reads.
		logical_lines = logical;
		const int reason_row = y + height - 2;
		string reason;
		if (not r.boost_reason.empty()) reason = "boost: " + r.boost_reason;
		else if (not r.reader_reason.empty()) reason = "reader: " + r.reader_reason;
		else if (not r.reason_siphon.empty()) reason = "siphon: " + r.reason_siphon;
		else if (not r.policy_reason.empty()) reason = "policy: " + r.policy_reason;
		else if (not r.reason_thermal.empty()) reason = "thermal: " + r.reason_thermal;
		else if (not r.reason_scheduler.empty()) reason = "scheduler: " + r.reason_scheduler;
		else if (not r.reason_self_overhead.empty()) reason = "self_overhead: " + r.reason_self_overhead;
		else if (not r.reason_npc.empty()) reason = "npc: " + r.reason_npc;
		else if (not r.reason_negotiation.empty()) reason = "negotiation: " + r.reason_negotiation;
		else if (not r.energy_reason.empty()) reason = "energy: " + r.energy_reason;
		// When the box is shorter than its content, say so and say how to reach the rest.
		// A field that is not on screen because the box is too small is a different
		// statement from a field the daemon did not publish, and the screen must not
		// conflate them. Scrolling is the way out, so the note names the keys.
		if (clipped_rows > 0) {
			const string note = fmt::format("rows {}-{} of {}; j/k scroll, f resizes",
				scroll + 1, std::min(scroll + (last - y - 1), logical_lines),
				logical_lines);
			reason = reason.empty() ? note : reason + "  |  " + note;
		}
		if (not reason.empty()) {
			out += Mv::to(reason_row, x + 2) + colour("inactive_fg")
				+ fit(reason, inner - 1) + Fx::reset;
		}

		// #region agent log
		dbg("omafit_fabric.cpp:draw:exit", "rows consumed vs available",
			{{"logical_lines", std::to_string(logical)},
			 {"scroll", std::to_string(scroll)},
			 {"last", std::to_string(last)},
			 {"clipped_rows", std::to_string(clipped_rows)},
			 {"two_col", two_col ? "1" : "0"}},
			"H1");
		// #endregion

		return out + Fx::reset;
	}


} // namespace Fabric
