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

		if (const auto o = Bundle::sub_object(*doc, "reader")) {
			r.reader_cpu_ns = Bundle::integer(*o, "cpu_ns");
			r.reader_budget_ns = Bundle::integer(*o, "budget_ns");
			r.reader_fraction = Bundle::number(*o, "fraction");
			r.reader_status = Bundle::text(*o, "status").value_or("");
			r.reader_cell = Bundle::text(*o, "cell").value_or("");
			r.reader_processed = Bundle::integer(*o, "processed");
			r.reader_reason = Bundle::text(*o, "reason").value_or("");
		}
		if (const auto o = Bundle::sub_object(*doc, "siphon")) {
			r.siphon_status = Bundle::text(*o, "status").value_or("");
			r.siphon_sent = Bundle::number(*o, "sent_units");
			r.siphon_cell = Bundle::text(*o, "cell").value_or("");
			r.siphon_reason = Bundle::text(*o, "reason").value_or("");
		}
		if (const auto o = Bundle::sub_object(*doc, "boost")) {
			r.boost_status = Bundle::text(*o, "status").value_or("");
			r.boost_autocatalytic = Bundle::boolean(*o, "autocatalytic");
			r.boost_reason = Bundle::text(*o, "reason").value_or("");
			if (const auto rate = Bundle::sub_object(*o, "rate")) {
				r.boost_total = Bundle::number(*rate, "total");
			}
		}
		if (const auto o = Bundle::sub_object(*doc, "fabric")) {
			r.fabric_usable = Bundle::number(*o, "usable");
			r.fabric_peers = Bundle::integer(*o, "peers");
			r.fabric_reachable = Bundle::boolean(*o, "reachable");
		}
		if (const auto o = Bundle::sub_object(*doc, "deadline")) {
			r.deadline_tasks = Bundle::integer(*o, "tasks");
			r.deadline_misses = Bundle::integer(*o, "misses");
		}
		if (const auto o = Bundle::sub_object(*doc, "resource")) {
			r.resource_units = Bundle::number(*o, "units");
		}
		if (const auto o = Bundle::sub_object(*doc, "self_overhead")) {
			r.overhead_ratio = Bundle::number(*o, "ratio");
			r.overhead_bound = Bundle::number(*o, "bound");
		}
		if (const auto o = Bundle::sub_object(*doc, "counters")) {
			r.switches = Bundle::integer(*o, "switches");
			r.predict_hit_rate = Bundle::number(*o, "predict_hit_rate");
			r.hot_mb = Bundle::number(*o, "hot_mb");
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
		push(siphon_history, r.siphon_sent);
		push(boost_history, r.boost_total);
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
		// The box takes what is left after the machine panels, never a fixed slice.
		//
		// A fixed minimum is what made omafit2 refuse to draw entirely at 100x30: the
		// machine panels need 24 rows, the box asked for 7, and `validBoxSizes` then
		// rejected the whole layout -- so the screen showed "Terminal size too small
		// ... Needed for current config: Height = 31" instead of the UI. One row short
		// and nothing rendered at all.
		//
		// The machine panels' own minimums, from btop_draw.cpp: cpu 8, proc 10, net 6,
		// mem 6. Cpu and proc are always present when this box is, so 24 is the floor
		// before the fabric box gets a single row.
		constexpr int machine_floor = 24;
		const int spare = rows - machine_floor;
		// The box's own content is seven lines plus two border rows, so nine is what it
		// needs to say everything it knows. Giving it fewer made the coverage check
		// fail: `usable` and `peers` were drawn past the bottom border and clipped, so
		// two measured fields appeared on no screen at all.
		//
		// Nine is the *content* height. The caller draws a border above and below, so
		// the box occupies eleven rows; asking for nine total gave ten and the last two
		// lines fell outside, which is why the fabric line vanished again after the
		// sparklines were added.
		constexpr int content_rows = 11;
		if (spare < 4) return 0;              // no room for a box worth drawing
		if (spare < content_rows) return spare;  // whatever is left, down to four
		// Plenty of room: at most a quarter of the screen. The CPU box needs 40% to
		// draw its graph at a readable height, and taking more leaves the left third
		// blank because the graph has nowhere to go.
		return std::min(spare, std::clamp(rows / 4, content_rows, 14));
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

		// The box is drawn once and the interior is repainted each tick, which is
		// what every other btop++ box does: redrawing the frame every time is a lot
		// of escape traffic for no visible change.
		if (redraw or box.empty()) {
			box = Draw::createBox(x, y, width, height, colour("proc_box"), true, "fabric", "", 0);
			redraw = false;
		}

		string out = box;

		if (not r.present) {
			out += Mv::to(y + 2, x + 2) + colour("inactive_fg")
				+ "no bundle" + Fx::reset;
			out += Mv::to(y + 3, x + 2) + colour("inactive_fg")
				+ fit(r.vpower_reason, width - 4) + Fx::reset;
			return out;
		}

		const int inner = width - 4;
		int row = y + 1;
		const auto at = [&](const int r_) { return Mv::to(r_, x + 2); };

		// -- freshness. A stale bundle is the single most important thing to say,
		// because every number below it is then a historical claim.
		//
		// The threshold is three daemon ticks, not a minute. The daemon writes every
		// 2 s, so anything past ~6 s means it has stopped -- and at 60 s the box
		// reported "LIVE 4s ago" with the service stopped, which is the exact failure
		// this label exists to prevent: numbers presented as current when nothing is
		// measuring.
		{
			constexpr int kStaleAfterSeconds = 6;
			const bool stale = r.age_seconds < 0 or r.age_seconds > kStaleAfterSeconds;
			const string state = stale ? "STALE" : "LIVE";
			const string color = stale ? colour("temp_end") : colour("cpu_start");
			out += at(row) + color + Fx::b + state + Fx::ub;
			if (r.age_seconds >= 0)
				out += colour("inactive_fg") + fmt::format("  {}s ago", r.age_seconds);
			out += Fx::reset;
			++row;
		}

		// -- reader: the daemon's own cost, against its budget. This is the number
		// the whole project is about, so it gets the bar.
		if (r.reader_cpu_ns and r.reader_budget_ns and *r.reader_budget_ns > 0) {
			const double frac = static_cast<double>(*r.reader_cpu_ns) / static_cast<double>(*r.reader_budget_ns);
			const string color = frac >= 1.0 ? colour("temp_end")
				: frac >= 0.8 ? colour("temp_mid") : colour("cpu_start");
				out += at(row) + colour("main_fg") + "reader" + Fx::reset
					+ colour("inactive_fg") + " " + ms_or_s(static_cast<double>(*r.reader_cpu_ns))
					+ " of " + ms_or_s(static_cast<double>(*r.reader_budget_ns)) + Fx::reset;
				// The cell is the alignment verdict, and it belongs on the reader line
				// because the reader is what earns it. It was in the bundle and on no
				// screen.
				if (not r.reader_cell.empty())
					out += colour("hi_fg") + "  " + r.reader_cell + Fx::reset;
				++row;
			out += at(row) + meter(frac, std::max(8, inner - 12), color)
				+ colour("main_fg") + fmt::format(" {:>5.1f}%", frac * 100.0) + Fx::reset;
			++row;
		}
		else {
			out += at(row) + colour("inactive_fg") + "reader unmeasured" + Fx::reset;
			++row;
		}

		// -- siphon and boost, side by side on one line each. These are the two
		// paths that move work; one transports, one claims growth.
		if (not r.siphon_status.empty()) {
			const string color = r.siphon_status == "sent" ? colour("cpu_start")
				: r.siphon_status == "refused" ? colour("temp_mid") : colour("inactive_fg");
			out += at(row) + colour("main_fg") + "siphon" + Fx::reset
				+ color + " " + r.siphon_status + Fx::reset;
			if (r.siphon_sent)
				out += colour("inactive_fg") + fmt::format("  {:.0f} units", *r.siphon_sent) + Fx::reset;
			// The shape beside the number: units moved per window, so a siphon that
			// says "sent" but is flat reads as idle rather than busy.
			out += spark(siphon_history, spark_cells(inner, 30), "net_box");
			++row;
		}
		if (not r.boost_status.empty()) {
			const bool fired = r.boost_status == "fired";
			const string color = fired ? colour("proc_misc") : colour("inactive_fg");
			out += at(row) + colour("main_fg") + "boost" + Fx::reset
				+ color + " " + r.boost_status + Fx::reset;
			if (r.boost_total)
				out += colour("inactive_fg") + fmt::format("  rate {:.2f}", *r.boost_total) + Fx::reset;
			// The growth claim over time. A boost that fires every window with a flat
			// rate is the "consumption without production" case the daemon's own reason
			// text describes, and the shape makes that visible without reading it.
			//
			// The width is clamped to what is left on the line. Without the clamp the
			// sparkline wrote past the right border and wrapped onto the *next* row,
			// overwriting the fabric line -- which is why `usable` and `peers` were in
			// the bundle, drawn, and on no screen.
			out += spark(boost_history, spark_cells(inner, 34), "proc_misc");
			++row;
		}

		// -- fabric capacity, with its graph. This is the model quantity, and the
		// graph is what distinguishes "growing" from "high".
		//
		// Drawn before the sparkline rows below, because the box may be shorter than
		// the number of lines it wants: the fields that identify *what* is being
		// measured come first, and the extra shapes go last. The coverage check caught
		// this -- `usable` and `peers` were in the bundle and on no screen, because the
		// sparklines had already used the last rows.
		if (r.fabric_usable) {
			out += at(row) + colour("main_fg") + "fabric" + Fx::reset
				+ colour("net_box") + fmt::format(" {:.2f} usable", *r.fabric_usable) + Fx::reset;
			if (r.fabric_peers)
				out += colour("inactive_fg") + fmt::format("  {} peers", *r.fabric_peers) + Fx::reset;
			++row;
		}

		// -- deadline and overhead, the machine-facing pair.
		if (r.deadline_tasks) {
			const auto misses = r.deadline_misses.value_or(0);
			const string color = misses > 0 ? colour("temp_end") : colour("main_fg");
			out += at(row) + colour("main_fg") + "deadline" + Fx::reset
				+ color + fmt::format(" {} tasks", *r.deadline_tasks) + Fx::reset
				+ colour("inactive_fg") + fmt::format("  {} misses", misses) + Fx::reset;
			// Misses over time. A deadline row that says "0 misses" is a claim about the
			// past, and the shape is what shows whether that has been true throughout.
			out += spark(deadline_history, spark_cells(inner, 36), "proc_box");
			++row;
		}
		if (r.overhead_ratio and r.overhead_bound) {
			const double frac = *r.overhead_bound > 0 ? *r.overhead_ratio / *r.overhead_bound : 0.0;
			const string color = frac >= 1.0 ? colour("temp_end") : colour("main_fg");
			out += at(row) + colour("main_fg") + "overhead" + Fx::reset
				+ color + fmt::format(" {:.1f}%", *r.overhead_ratio * 100.0) + Fx::reset
				+ colour("inactive_fg") + fmt::format(" of {:.0f}% bound", *r.overhead_bound * 100.0) + Fx::reset;
			// The daemon's own cost over time: the number that says whether this
			// monitor is the problem it is watching for.
			out += spark(overhead_history, spark_cells(inner, 42), "title");
			++row;
		}

		// -- the model's own history, drawn as a graph so a trend is visible rather
		// than inferred from a number that changes between glances.
		// The graph is the first thing to go when the box is short. It is the least
		// load-bearing part: a trend is nice, but the six facts above it are what the
		// box exists to state, and at seven rows the graph would take the row the
		// deadline line needs.
		const int graph_rows = (y + height - 1) - row - 1;
		if (graph_rows >= 3 and fabric_history.size() >= 2) {
			// Scaled by the series' own range so a fabric that grows from 5.5 to 8.2
			// shows the growth instead of a flat line at the top of a 0-10 axis.
			std::deque<long long> scaled;
			const double lo = *std::min_element(fabric_history.begin(), fabric_history.end());
			const double hi = *std::max_element(fabric_history.begin(), fabric_history.end());
			const double span = (hi - lo) < 1e-9 ? 1.0 : (hi - lo);
			for (const double v : fabric_history)
				scaled.push_back(static_cast<long long>(((v - lo) / span) * 1000.0));
			Draw::Graph g{ width - 4, graph_rows, "net", scaled, "default", false, false, 1000 };
			out += Mv::to(row, x + 2) + g(scaled);
			++row;
		}

		// -- the reason, on the last usable row, because a status without a reason
		// is the silent default this project exists to avoid.
		const int reason_row = y + height - 2;
		string reason;
		if (not r.boost_reason.empty() and r.boost_status == "fired") reason = r.boost_reason;
		else if (not r.reader_reason.empty()) reason = r.reader_reason;
		else if (not r.siphon_reason.empty() and r.siphon_status != "sent") reason = r.siphon_reason;
		if (not reason.empty() and reason_row > row) {
			out += Mv::to(reason_row, x + 2) + colour("inactive_fg")
				+ fit(reason, inner) + Fx::reset;
		}

		return out + Fx::reset;
	}

} // namespace Fabric
