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
#include <cmath>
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
			const double span = (hi - lo) < 1e-9 ? 1.0 : (hi - lo);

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
			return uresize(s, static_cast<size_t>(cells));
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
	} // namespace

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
			r.align_gate = Bundle::boolean(*o, "gate");
		}

		// ---- self_overhead
		if (const auto o = Bundle::sub_object(*doc, "self_overhead")) {
			r.overhead_ratio = Bundle::number(*o, "ratio");
			r.overhead_bound = Bundle::number(*o, "bound");
			r.overhead_gate = Bundle::boolean(*o, "gate");
			r.overhead_daemon_s = Bundle::number(*o, "daemon_s");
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
		}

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
		// of the screen rather than a strip at the bottom. The bundle publishes far
		// more than fits in seven lines: reader alone has status, cell, loss, retry,
		// n_max, budget, rate, window, cutoff, latency, log_loss, processed, selected
		// and rejected. At eleven rows the last of those were clipped mid-word.
		//
		// The machine panels need 24 rows at their own minimums; above that the plane
		// takes 40% of the screen, which is what makes the two views comparable rather
		// than one being a footnote to the other.
		constexpr int machine_floor = 24;
		constexpr int min_plane = 11;
		const int spare = rows - machine_floor;
		if (spare < 4) return 0;
		if (spare < min_plane) return spare;
		// 40% of the screen, capped so the machine panels keep enough for their graphs.
		return std::min(spare, std::max(min_plane, static_cast<int>(rows * 40 / 100)));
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
		// One row is reserved for the reason at the bottom, so the field rows cannot
		// consume it and leave the reason overwriting the border.
		const int last = y + height - 3;
		int row = y + 1;
		const auto at = [&](const int rr) { return Mv::to(rr, x + 2); };

		// Two columns when the box is wide enough, one otherwise. The bundle publishes
		// far more than fits in a single column, and a monitor that silently drops
		// half its fields is the failure this whole box exists to avoid.
		const bool two_col = inner >= 76;
		const int col_w = two_col ? inner / 2 : inner;
		int col = 0;
		const auto next = [&]() {
			if (two_col and col == 0) { col = 1; row = y + 1; return; }
			col = 0;
			++row;
		};
		const auto line_at = [&](const int rr, const int cc) {
			return Mv::to(rr, x + 2 + cc * col_w);
		};
		// A labelled value in the bundle's own vocabulary: `name` is the JSON key.
		const auto kv = [&](const string& name, const string& value, const string& color) {
			if (row > last) return;
			out += line_at(row, col) + colour("inactive_fg") + name + ": " + Fx::reset
				+ colour(color) + value + Fx::reset;
			next();
		};
		const auto kv_if = [&](const std::optional<double>& v, const string& name,
		                       const string& fmt_spec) {
			if (v) kv(name, fmt::format(fmt::runtime(fmt_spec), *v), "main_fg");
		};

		// ---- freshness and the machine's own identity. The first line is the one
		// that decides whether anything below it is a measurement or a memory.
		{
			constexpr int kStaleAfterSeconds = 6;
			const bool stale = r.age_seconds < 0 or r.age_seconds > kStaleAfterSeconds;
			out += at(row) + (stale ? colour("temp_end") : colour("cpu_start"))
				+ Fx::b + (stale ? "STALE" : "LIVE") + Fx::ub + Fx::reset;
			if (r.age_seconds >= 0)
				out += colour("inactive_fg") + fmt::format("  {}s", r.age_seconds) + Fx::reset;
			if (not r.foreground.empty())
				out += colour("inactive_fg") + "  foreground: " + Fx::reset
					+ colour("main_fg") + r.foreground + Fx::reset;
			if (not r.foreground_class.empty())
				out += colour("inactive_fg") + " (" + r.foreground_class + ")" + Fx::reset;
			if (r.k_pi)
				out += colour("inactive_fg") + fmt::format("  k_pi: {}", *r.k_pi) + Fx::reset;
			if (not r.scheduler_backend.empty())
				out += colour("inactive_fg") + "  scheduler: " + Fx::reset
					+ colour("main_fg") + fit(r.scheduler_backend, 24) + Fx::reset;
			++row;
		}

		// ---- reader, in the daemon's terms: status, cell, the F-049/F-050 pair, and
		// the window the numbers were measured over.
		if (not r.reader_status.empty()) {
			const string cell_color = r.reader_cell == "LG" ? colour("cpu_start")
				: r.reader_cell == "LN" ? colour("temp_mid") : colour("temp_end");
			out += at(row) + colour("main_fg") + "reader" + Fx::reset
				+ "  status: " + colour("main_fg") + r.reader_status + Fx::reset
				+ "  cell: " + cell_color + r.reader_cell + Fx::reset;
			if (not r.reader_loss.empty())
				out += "  loss: " + colour("main_fg") + r.reader_loss + Fx::reset;
			if (r.reader_retry)
				out += "  retry: " + colour("main_fg") + fmt::format("{}", *r.reader_retry) + Fx::reset;
			if (r.reader_n_max)
				out += "  n_max: " + colour("main_fg") + fmt::format("{}", *r.reader_n_max) + Fx::reset;
			++row;
		}
		// The budget, and the bar that makes the fraction readable without arithmetic.
		if (r.reader_cpu_ns and r.reader_budget_ns and *r.reader_budget_ns > 0) {
			const double frac = static_cast<double>(*r.reader_cpu_ns)
				/ static_cast<double>(*r.reader_budget_ns);
			const string color = frac >= 1.0 ? colour("temp_end")
				: frac >= 0.8 ? colour("temp_mid") : colour("cpu_start");
			out += at(row) + colour("inactive_fg") + "  cpu_ns: " + Fx::reset
				+ colour("main_fg") + ms_or_s(static_cast<double>(*r.reader_cpu_ns)) + Fx::reset
				+ colour("inactive_fg") + "  budget_ns: " + Fx::reset
				+ colour("main_fg") + ms_or_s(static_cast<double>(*r.reader_budget_ns)) + Fx::reset;
			if (r.reader_budget_rate_ns)
				out += colour("inactive_fg") + " (rate " + ms_or_s(static_cast<double>(*r.reader_budget_rate_ns))
					+ "/s)" + Fx::reset;
			if (r.reader_window_s)
				out += colour("inactive_fg") + fmt::format("  window: {:.1f}s", *r.reader_window_s) + Fx::reset;
			++row;
			if (row <= last) {
				out += at(row) + meter(frac, std::max(8, std::min(inner - 24, 60)), color)
					+ colour("main_fg") + fmt::format("  fraction: {:.3f}", frac) + Fx::reset;
				if (r.reader_cutoff_ns)
					out += colour("inactive_fg") + "  cutoff_ns: " + Fx::reset
						+ colour("main_fg") + ms_or_s(static_cast<double>(*r.reader_cutoff_ns)) + Fx::reset;
				if (r.reader_latency_ns)
					out += colour("inactive_fg") + "  latency_ns: " + Fx::reset
						+ colour("main_fg") + ms_or_s(static_cast<double>(*r.reader_latency_ns)) + Fx::reset;
				++row;
			}
		}
		if (r.reader_processed or r.reader_log_loss or r.reader_rejected) {
			out += at(row) + colour("inactive_fg") + "  processed: " + Fx::reset;
			if (r.reader_processed) out += colour("main_fg") + fmt::format("{}", *r.reader_processed) + Fx::reset;
			if (r.reader_log_loss)
				out += colour("inactive_fg") + "  log_loss: " + Fx::reset
					+ colour("main_fg") + fmt::format("{:.4f}", *r.reader_log_loss) + Fx::reset;
			if (r.reader_rejected)
				out += colour("inactive_fg") + fmt::format("  rejected: {}", *r.reader_rejected) + Fx::reset;
			++row;
		}
		if (not r.reader_selected.empty() and row <= last) {
			out += at(row) + colour("inactive_fg") + "  selected: " + Fx::reset
				+ colour("main_fg") + fit(r.reader_selected, inner - 12) + Fx::reset;
			++row;
		}

		// ---- siphon: transport, with the capacity it saw before and after.
		if (not r.siphon_status.empty()) {
			const string color = r.siphon_status == "sent" ? colour("cpu_start")
				: r.siphon_status == "refused" ? colour("temp_mid") : colour("inactive_fg");
			out += at(row) + colour("main_fg") + "siphon" + Fx::reset
				+ "  status: " + color + r.siphon_status + Fx::reset
				+ "  cell: " + colour("main_fg") + r.siphon_cell + Fx::reset;
			if (r.siphon_ok) out += colour("inactive_fg") + "  ok: " + Fx::reset
				+ colour(*r.siphon_ok ? "cpu_start" : "temp_end")
				+ (*r.siphon_ok ? "true" : "false") + Fx::reset;
			++row;
		}
		if (r.siphon_units or r.siphon_sent or r.siphon_refused) {
			out += at(row) + colour("inactive_fg") + "  units: " + Fx::reset;
			if (r.siphon_units) out += colour("main_fg") + fmt::format("{:.0f}", *r.siphon_units) + Fx::reset;
			if (r.siphon_sent) out += colour("inactive_fg") + "  sent_units: " + Fx::reset
				+ colour("main_fg") + fmt::format("{:.0f}", *r.siphon_sent) + Fx::reset;
			if (r.siphon_refused) out += colour("inactive_fg") + "  refused: " + Fx::reset
				+ colour("main_fg") + fmt::format("{}", *r.siphon_refused) + Fx::reset;
			if (r.siphon_capacity_before)
				out += colour("inactive_fg") + "  capacity: " + Fx::reset
					+ colour("main_fg") + fmt::format("{:.2f}", *r.siphon_capacity_before) + Fx::reset;
			if (r.siphon_peers_before or r.siphon_peers_after)
				out += colour("inactive_fg") + fmt::format("  peers: {}->{}",
					r.siphon_peers_before.value_or(0), r.siphon_peers_after.value_or(0)) + Fx::reset;
			++row;
		}

		// ---- boost: the growth claim, and whether the fabric actually moved.
		if (not r.boost_status.empty()) {
			const bool fired = r.boost_status == "fired";
			out += at(row) + colour("main_fg") + "boost" + Fx::reset
				+ "  status: " + (fired ? colour("proc_misc") : colour("inactive_fg"))
				+ r.boost_status + Fx::reset;
			if (r.boost_autocatalytic)
				out += colour("inactive_fg") + "  autocatalytic: " + Fx::reset
					+ colour(*r.boost_autocatalytic ? "cpu_start" : "temp_mid")
					+ (*r.boost_autocatalytic ? "true" : "false") + Fx::reset;
			if (r.boost_cap_imposed)
				out += colour("inactive_fg") + "  cap_imposed: " + Fx::reset
					+ colour(*r.boost_cap_imposed ? "temp_mid" : "main_fg")
					+ (*r.boost_cap_imposed ? "true" : "false") + Fx::reset;
			++row;
		}
		if (r.boost_rate_total or r.boost_fabric_growth or r.boost_displaced) {
			out += at(row) + colour("inactive_fg") + "  rate.total: " + Fx::reset;
			if (r.boost_rate_total) out += colour("main_fg") + fmt::format("{:.2f}", *r.boost_rate_total) + Fx::reset;
			if (r.boost_rate_fabric) out += colour("inactive_fg") + "  rate.fabric: " + Fx::reset
				+ colour("main_fg") + fmt::format("{:.2f}", *r.boost_rate_fabric) + Fx::reset;
			if (r.boost_rate_local) out += colour("inactive_fg") + "  rate.local: " + Fx::reset
				+ colour("main_fg") + fmt::format("{:.2f}", *r.boost_rate_local) + Fx::reset;
			if (r.boost_fabric_growth) out += colour("inactive_fg") + "  fabric_growth: " + Fx::reset
				+ colour("main_fg") + fmt::format("{:.3f}", *r.boost_fabric_growth) + Fx::reset;
			if (r.boost_displaced) out += colour("inactive_fg") + "  displaced: " + Fx::reset
				+ colour("main_fg") + fmt::format("{:.2f}", *r.boost_displaced) + Fx::reset;
			++row;
		}

		// ---- fabric: the capacity the model says is usable before tau_2.
		if (r.fabric_usable) {
			out += at(row) + colour("main_fg") + "fabric" + Fx::reset
				+ colour("net_box") + fmt::format("  usable: {:.2f}", *r.fabric_usable) + Fx::reset;
			if (r.fabric_peers) out += colour("inactive_fg") + fmt::format("  peers: {}", *r.fabric_peers) + Fx::reset;
			if (r.fabric_reachable) out += colour("inactive_fg") + "  reachable: " + Fx::reset
				+ colour(*r.fabric_reachable ? "cpu_start" : "temp_end")
				+ (*r.fabric_reachable ? "true" : "false") + Fx::reset;
			if (not r.fabric_backend.empty())
				out += colour("inactive_fg") + "  backend: " + Fx::reset
					+ colour("main_fg") + r.fabric_backend + Fx::reset;
			++row;
		}

		// ---- deadline: t2, tasks, misses, worst.
		if (r.deadline_tasks) {
			const auto misses = r.deadline_misses.value_or(0);
			out += at(row) + colour("main_fg") + "deadline" + Fx::reset
				+ colour("main_fg") + fmt::format("  tasks: {}", *r.deadline_tasks) + Fx::reset
				+ colour(misses > 0 ? "temp_end" : "inactive_fg")
				+ fmt::format("  misses: {}", misses) + Fx::reset;
			if (r.deadline_t2_ns) out += colour("inactive_fg") + "  t2_ns: " + Fx::reset
				+ colour("main_fg") + ms_or_s(static_cast<double>(*r.deadline_t2_ns)) + Fx::reset;
			if (r.deadline_worst_ns) out += colour("inactive_fg") + "  worst: " + Fx::reset
				+ colour("main_fg") + ms_or_s(static_cast<double>(*r.deadline_worst_ns)) + Fx::reset;
			++row;
		}

		// ---- resource, npc, alignment: three short rows.
		if (r.resource_units or not r.resource_kind.empty()) {
			out += at(row) + colour("main_fg") + "resource" + Fx::reset;
			if (not r.resource_kind.empty()) out += colour("inactive_fg") + "  kind: " + Fx::reset
				+ colour("main_fg") + r.resource_kind + Fx::reset;
			if (r.resource_units) out += colour("inactive_fg") + "  units: " + Fx::reset
				+ colour("main_fg") + fmt::format("{:.1f}", *r.resource_units) + Fx::reset;
			if (r.resource_reachable) out += colour("inactive_fg") + "  reachable: " + Fx::reset
				+ colour(*r.resource_reachable ? "cpu_start" : "temp_end")
				+ (*r.resource_reachable ? "true" : "false") + Fx::reset;
			++row;
		}
		if (r.npc_generation) {
			out += at(row) + colour("main_fg") + "npc" + Fx::reset
				+ colour("inactive_fg") + fmt::format("  generation: {}", *r.npc_generation) + Fx::reset
				+ colour("inactive_fg") + fmt::format("  resident: {}", r.npc_resident.value_or(0)) + Fx::reset
				+ colour("inactive_fg") + fmt::format("  retired: {}", r.npc_retired.value_or(0)) + Fx::reset;
			if (r.npc_pinned) out += colour("inactive_fg") + "  pinned: " + Fx::reset
				+ colour("main_fg") + (*r.npc_pinned ? "true" : "false") + Fx::reset;
			++row;
		}
		if (not r.align_last_cell.empty()) {
			out += at(row) + colour("main_fg") + "alignment_distribution" + Fx::reset
				+ "  last_cell: " + colour("cpu_start") + r.align_last_cell + Fx::reset;
			if (r.align_total) out += colour("inactive_fg") + fmt::format("  total: {}", *r.align_total) + Fx::reset;
			if (r.align_gate) out += colour("inactive_fg") + "  gate: " + Fx::reset
				+ colour(*r.align_gate ? "cpu_start" : "temp_end")
				+ (*r.align_gate ? "true" : "false") + Fx::reset;
			++row;
		}

		// ---- self_overhead: the daemon's share of the machine against its bound.
		if (r.overhead_ratio and r.overhead_bound) {
			const double frac = *r.overhead_bound > 0 ? *r.overhead_ratio / *r.overhead_bound : 0.0;
			out += at(row) + colour("main_fg") + "self_overhead" + Fx::reset
				+ colour(frac >= 1.0 ? "temp_end" : "main_fg")
				+ fmt::format("  ratio: {:.4f}", *r.overhead_ratio) + Fx::reset
				+ colour("inactive_fg") + fmt::format("  bound: {:.2f}", *r.overhead_bound) + Fx::reset;
			if (r.overhead_gate) out += colour("inactive_fg") + "  gate: " + Fx::reset
				+ colour(*r.overhead_gate ? "temp_end" : "cpu_start")
				+ (*r.overhead_gate ? "true" : "false") + Fx::reset;
			++row;
		}

		// ---- counters: what the daemon measures about itself.
		if (r.switches) {
			out += at(row) + colour("main_fg") + "counters" + Fx::reset
				+ colour("inactive_fg") + fmt::format("  switches: {}", *r.switches) + Fx::reset;
			if (r.predict_hit_rate) out += colour("inactive_fg") + fmt::format("  predict_hit_rate: {:.4f}",
				*r.predict_hit_rate) + Fx::reset;
			if (r.predict_tables) out += colour("inactive_fg") + fmt::format("  predict_tables: {}",
				*r.predict_tables) + Fx::reset;
			++row;
		}
		if (r.coupling_density or r.hot_mb) {
			out += at(row) + colour("inactive_fg") + "  coupling_density: " + Fx::reset;
			if (r.coupling_density) out += colour("main_fg") + fmt::format("{:.2f}", *r.coupling_density) + Fx::reset;
			if (r.coupling_edges) out += colour("inactive_fg") + fmt::format("  coupling_edges: {}",
				*r.coupling_edges) + Fx::reset;
			if (r.hot_mb) out += colour("inactive_fg") + fmt::format("  hot_mb: {:.1f}", *r.hot_mb) + Fx::reset;
			if (r.prestage_issued) out += colour("inactive_fg") + fmt::format("  prestage: {}",
				*r.prestage_issued) + Fx::reset;
			++row;
		}

		// ---- ceiling, induction, nas, energy, upgrade: the remaining layers, one
		// line each, only when the daemon published them.
		if (not r.ceiling.empty()) {
			string names;
			for (size_t i = 0; i < r.ceiling.size() and i < 4; ++i)
				names += (i ? ", " : "") + r.ceiling[i];
			if (r.ceiling.size() > 4) names += fmt::format(" +{}", r.ceiling.size() - 4);
			out += at(row) + colour("main_fg") + "ceiling" + Fx::reset
				+ colour("inactive_fg") + fmt::format("  {}: ", r.ceiling.size()) + Fx::reset
				+ colour("main_fg") + fit(names, inner - 16) + Fx::reset;
			++row;
		}
		if (r.induction_p95_ns) {
			out += at(row) + colour("main_fg") + "induction" + Fx::reset
				+ colour("inactive_fg") + "  p50: " + Fx::reset
				+ colour("main_fg") + ms_or_s(static_cast<double>(r.induction_p50_ns.value_or(0))) + Fx::reset
				+ colour("inactive_fg") + "  p95: " + Fx::reset
				+ colour("main_fg") + ms_or_s(static_cast<double>(*r.induction_p95_ns)) + Fx::reset
				+ colour("inactive_fg") + "  p99: " + Fx::reset
				+ colour("main_fg") + ms_or_s(static_cast<double>(r.induction_p99_ns.value_or(0))) + Fx::reset;
			++row;
		}
		if (r.nas_generations) {
			out += at(row) + colour("main_fg") + "nas" + Fx::reset
				+ colour("inactive_fg") + fmt::format("  generations: {}", *r.nas_generations) + Fx::reset
				+ colour("inactive_fg") + fmt::format("  evaluated: {}", r.nas_evaluated.value_or(0)) + Fx::reset
				+ colour("inactive_fg") + fmt::format("  best_fitness: {:.3f}",
					r.nas_best_fitness.value_or(0.0)) + Fx::reset;
			++row;
		}
		if (r.energy_ok) {
			out += at(row) + colour("main_fg") + "energy_per_class" + Fx::reset
				+ colour("inactive_fg") + "  ok: " + Fx::reset
				+ colour(*r.energy_ok ? "cpu_start" : "temp_mid")
				+ (*r.energy_ok ? "true" : "false") + Fx::reset
				+ colour("inactive_fg") + fmt::format("  package_j: {:.3f}",
					r.energy_package_j.value_or(0.0)) + Fx::reset;
			++row;
		}
		if (not r.upgrade_phase.empty()) {
			out += at(row) + colour("main_fg") + "upgrade_state" + Fx::reset
				+ colour("inactive_fg") + "  phase: " + Fx::reset
				+ colour("main_fg") + r.upgrade_phase + Fx::reset;
			if (r.upgrade_skew) out += colour("inactive_fg") + "  skew: " + Fx::reset
				+ colour(*r.upgrade_skew ? "temp_end" : "main_fg")
				+ (*r.upgrade_skew ? "true" : "false") + Fx::reset;
			++row;
		}

		// ---- the reason, on the last usable row. A status without a reason is the
		// silent default this project exists to avoid, and the daemon writes excellent
		// reasons -- the boost one explains why its arithmetic and the observation
		// disagree. They belong on screen, not only in the JSON.
		// The reason goes on the last row inside the border, and only if the field
		// rows did not already reach it. `fit` uses `uresize`, which counts display
		// cells rather than bytes, so a reason full of em-dashes and box glyphs is
		// trimmed to the actual width instead of overflowing onto the border.
		const int reason_row = y + height - 2;
		string reason;
		if (not r.boost_reason.empty()) reason = "boost: " + r.boost_reason;
		else if (not r.reader_reason.empty()) reason = "reader: " + r.reader_reason;
		else if (not r.reason_siphon.empty()) reason = "siphon: " + r.reason_siphon;
		else if (not r.energy_reason.empty()) reason = "energy: " + r.energy_reason;
		if (not reason.empty() and reason_row >= row) {
			out += Mv::to(reason_row, x + 2) + colour("inactive_fg")
				+ fit(reason, inner - 1) + Fx::reset;
		}

		return out + Fx::reset;
	}

} // namespace Fabric
