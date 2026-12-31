// omafit 2.0 -- the execution plane, read from the omarchy-fit bundle.
//
// This is the box that makes omafit 2.0 more than btop++ with a new skin. btop++
// measures the machine: CPU time, memory, disk, network, processes. This box
// measures what the omarchy-fit daemon decided about that machine -- the reader's
// CPU budget, the siphon's transport, the boost's growth claim, the fabric's usable
// capacity, and the v-power gate.
//
// The two views sit side by side deliberately. A model quantity that never moves
// the real columns beside it is a number in a JSON file, and the whole point of
// showing them together is that the comparison is legible in one screen.
//
// Attribution: the surrounding program is btop++ (Apache-2.0), copyright
// Aristocratos. This file is original to omafit 2.0.

#pragma once

#include <array>
#include <deque>
#include <optional>
#include <string>
#include <unordered_map>

namespace Cpu {
	struct cpu_info;
}

namespace Mem {
	struct mem_info;
}

namespace Shared {
	struct Proc;
}

namespace Fabric {

	// One reading of the bundle. Every field is optional because the daemon may not
	// have written that layer yet, and a missing measurement must read as missing
	// rather than as zero -- a zero is a claim.
	struct Reading {
		bool present = false;
		std::string updated;
		int age_seconds = -1;

		// Reader: the daemon's own trace reader, against its window budget.
		std::optional<long long> reader_cpu_ns;
		std::optional<long long> reader_budget_ns;
		std::optional<double> reader_fraction;
		std::string reader_status;
		std::string reader_cell;
		std::optional<long long> reader_processed;
		std::string reader_reason;

		// Siphon: the transport that moves critical work into the fabric.
		std::string siphon_status;
		std::optional<double> siphon_sent;
		std::string siphon_cell;
		std::string siphon_reason;

		// Boost: whether the model claims growth, and whether it was observed.
		std::string boost_status;
		std::optional<double> boost_total;
		std::optional<bool> boost_autocatalytic;
		std::string boost_reason;

		// Fabric: the capacity the model says is usable before tau_2.
		std::optional<double> fabric_usable;
		std::optional<long long> fabric_peers;
		std::optional<bool> fabric_reachable;

		// Deadline and resource: what the machine was asked to meet.
		std::optional<long long> deadline_tasks;
		std::optional<long long> deadline_misses;
		std::optional<double> resource_units;

		// Self-overhead: the daemon's share of the machine against its bound.
		std::optional<double> overhead_ratio;
		std::optional<double> overhead_bound;

		// The daemon's own counters.
		std::optional<long long> switches;
		std::optional<double> predict_hit_rate;
		std::optional<double> hot_mb;

		// v-power: the probe's verdict, when one has been run.
		std::string vpower_status;
		std::string vpower_reason;
	};

	// Read `/var/lib/omarchy-fit/bundle.json`. Returns `present = false` with a
	// reason in `Reading::vpower_reason` when the file is absent or unparsable, so
	// the box can say why it is empty instead of drawing zeros.
	Reading read_bundle(const std::string& path = "/var/lib/omarchy-fit/bundle.json");

	// The box, in btop++'s own conventions: a namespace with a draw() that returns
	// a string of positioned escapes, registered with createBox.
	extern int width_p, height_p, min_width, min_height;
	extern int x, y, width, height;
	extern bool shown, redraw;
	extern std::string box;

	// How many rows the box should occupy on a terminal `rows` tall.
	//
	// A box that demands a fixed minimum is a box that disappears on the terminal
	// size the program is designed for: at 80x24 the machine panels need 18 rows and
	// a 10-row fabric box does not fit, so `validBoxSizes` rejected the whole layout
	// and startup fell back to the machine boxes with no error. This scales instead.
	//
	// Returns 0 when the terminal is too short to show anything useful, so the caller
	// can leave the box out rather than draw a title with no content.
	int rows_for(int rows);

	std::string draw(const Reading& reading, bool force_redraw, bool data_same);

	// The body of `draw`, separated so `draw` can guard it and report which lookup
	// failed rather than aborting the runner thread. Not part of the public surface.
	std::string draw_guarded(const Reading& reading);

	// History for the graphs. Kept here rather than in the drawing code so a redraw
	// does not lose it and so a resize does not restart the series.
	void push_history(const Reading& reading);
	void clear_history();

} // namespace Fabric
