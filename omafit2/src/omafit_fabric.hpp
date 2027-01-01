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
#include <map>
#include <optional>
#include <string>
#include <unordered_map>
#include <vector>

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

	// One reading of the bundle, using the daemon's own vocabulary.
	//
	// Every label on screen has to be a word the bundle actually uses. An earlier
	// version showed "reader / siphon / boost / overhead" and invented synonyms for
	// fields that already have names, so a reader who knows the bundle could not
	// recognise what was on screen. The field names below are the bundle's, not
	// mine, and the box prints them as-is.
	//
	// Every field is optional because the daemon may not have written that layer
	// yet, and a missing measurement must read as missing rather than as zero -- a
	// zero is a claim about the machine.
	struct Reading {
		bool present = false;
		std::string updated;
		int age_seconds = -1;

		// ---- reader: the daemon's own trace reader, under F-049/F-050/F-053.
		std::string reader_status;
		std::string reader_cell;
		std::optional<double> reader_fraction;
		std::optional<long long> reader_cpu_ns;
		std::optional<long long> reader_budget_ns;
		std::optional<long long> reader_budget_rate_ns;
		std::optional<double> reader_window_s;
		std::optional<long long> reader_cutoff_ns;
		std::optional<long long> reader_latency_ns;
		std::optional<double> reader_log_loss;
		std::optional<long long> reader_processed;
		std::optional<long long> reader_n_max;
		std::string reader_loss;     // "0" or the bottom sentinel
		std::optional<long long> reader_retry;
		std::string reader_selected;
		std::string reader_reason;
		std::optional<long long> reader_rejected;  // count of refused candidates

		// ---- siphon: the transport that moves critical work into the fabric.
		std::string siphon_status;
		std::optional<bool> siphon_ok;
		std::string siphon_cell;
		std::optional<double> siphon_units;
		std::optional<double> siphon_sent;
		std::optional<long long> siphon_refused;
		std::optional<long long> siphon_peers_before;
		std::optional<long long> siphon_peers_after;
		std::optional<double> siphon_capacity_before;
		std::optional<double> siphon_capacity_after;
		std::string siphon_reason;

		// ---- policy: the calm claim. `cpu.weight` as the kernel reports it, and the
		// bounded experiment that shows the weight arbitrates. `share` is the fraction
		// of one contended core the high-weight cgroup actually won; `binds` is whether
		// that matched the weight's prediction. Both are optional because the experiment
		// is run once at startup and may not have completed on the first tick.
		std::map<std::string, long long> policy_weights;
		std::optional<double> policy_arbitration_share;
		std::optional<double> policy_arbitration_predicted;
		std::optional<bool> policy_arbitration_binds;
		std::string policy_arbitration_verdict;
		std::optional<long long> policy_arbitration_heavy_usec;
		std::optional<long long> policy_arbitration_light_usec;
		std::optional<long long> policy_arbitration_heavy_weight;
		std::optional<long long> policy_arbitration_light_weight;
		std::optional<double> policy_arbitration_error;
		std::string policy_arbitration_heavy;
		std::string policy_arbitration_light;
		std::string policy_reason;

		// ---- upgrade_state: the package-transaction bracket. Published by the daemon
		// and previously drawn as only `phase`/`skew`/`paused`, so a held pacman lock and
		// a finished transaction looked the same.
		std::string upgrade_kernel;
		// `pacman_lock` is a sentence ("/var/lib/pacman/db.lck is not held"), not a bool,
		// and `txid` is a string that is empty between transactions. Reading them as
		// bool/int silently produced nothing, which is why they were the last two fields
		// still reported missing after everything else was drawn.
		std::string upgrade_pacman_lock;
		std::optional<bool> upgrade_pacman_active;
		std::optional<bool> upgrade_reloaded;
		std::string upgrade_txid;
		std::string upgrade_reason;

		// ---- self_overhead, in full. `ratio`/`bound`/`daemon_s` were drawn; the
		// interval and the total are what let a reader check the ratio arithmetic rather
		// than take it on trust.
		std::optional<double> overhead_total_s;
		std::optional<double> overhead_interval_s;

		// ---- boost.window: the window the boost opened, and why. A fired boost with a
		// closed window and a fired boost with an open one are different machines.
		std::optional<bool> boost_window_open;
		std::optional<bool> boost_window_fabric_reachable;
		std::optional<double> boost_window_fabric_density;
		std::optional<long long> boost_window_slack_ns;
		std::string boost_window_alignment_cell;
		std::string boost_window_reason;
		std::optional<bool> boost_trajectory_monotone;

		// ---- energy_per_class totals, and the per-class shares as text.
		std::optional<double> energy_total_usage_us;
		std::string energy_classes;
		std::string induction_profile;

		// ---- counters.memory, which is what `hot_mb` is derived from.
		std::optional<bool> memory_available;
		std::optional<long long> memory_probes;
		// `counters.prestage` is a nested object, not the flat `prestage_issued`.
		std::optional<long long> prestage_issued_nested;

		// ---- boost: whether the model claims growth, and whether it was observed.
		std::string boost_status;
		std::optional<bool> boost_autocatalytic;
		std::optional<bool> boost_cap_imposed;
		std::optional<double> boost_displaced;
		std::optional<double> boost_fabric_growth;
		std::optional<double> boost_sustain_threshold;
		std::optional<double> boost_rate_total;
		std::optional<double> boost_rate_fabric;
		std::optional<double> boost_rate_local;
		std::string boost_reason;

		// ---- fabric: the capacity the model says is usable before tau_2.
		std::optional<double> fabric_usable;
		std::optional<long long> fabric_peers;
		std::optional<bool> fabric_reachable;
		std::string fabric_backend;
		// The pair that makes clipping observable: every unit measured, and how much
		// arrived after the deadline and contributed nothing. A zero `clipped` at the
		// configured 1500 ms tau is a fact about loopback, not a success -- and without
		// these two rows the screen could not tell "clipped correctly" from "the bound
		// never bit".
		std::optional<double> fabric_total;
		std::optional<double> fabric_clipped;
		std::optional<long long> fabric_tau_ns;
		std::optional<long long> fabric_derived_tau_ns;

		// ---- deadline: what the machine was asked to meet.
		std::optional<long long> deadline_t2_ns;
		std::optional<long long> deadline_tasks;
		std::optional<long long> deadline_misses;
		std::optional<long long> deadline_worst_ns;

		// ---- resource: the provider behind the capacity.
		std::string resource_kind;
		std::string resource_provider;
		std::string resource_scope;
		std::optional<double> resource_units;
		std::optional<bool> resource_reachable;

		// ---- npc: the identity map.
		std::optional<long long> npc_generation;
		std::optional<long long> npc_resident;
		std::optional<long long> npc_retired;
		std::optional<bool> npc_pinned;

		// ---- alignment_distribution: the cell ledger.
		std::string align_last_cell;
		std::optional<long long> align_total;
		std::optional<bool> align_gate;

		// ---- self_overhead: the daemon's share of the machine against its bound.
		std::optional<double> overhead_ratio;
		std::optional<double> overhead_bound;
		std::optional<bool> overhead_gate;
		std::optional<double> overhead_daemon_s;

		// ---- counters: the daemon's own instrumentation.
		std::optional<long long> switches;
		std::optional<double> predict_hit_rate;
		std::optional<long long> predict_tables;
		std::optional<double> coupling_density;
		std::optional<long long> coupling_edges;
		std::optional<double> hot_mb;
		std::optional<double> cold_mb;
		std::optional<long long> prestage_issued;
		// The nine alignment cells as a list. `last_cell` was drawn; the whole set was
		// not, so a reader could not see which cells the machine has actually occupied.
		std::vector<std::string> align_cells;

		// ---- scalar and list fields the bundle publishes at the top level.
		std::optional<long long> k_pi;
		std::string scheduler_backend;
		std::optional<bool> feed;
		std::string foreground;
		std::string foreground_class;
		std::string transport_scope;
		std::vector<std::string> ceiling;
		std::optional<long long> ceiling_total;
		std::vector<std::string> active_failure_modes;

		// ---- plane_reasons: why a plane did not run, in the daemon's words.
		std::string reason_siphon;
		std::string reason_npc;
		std::string reason_negotiation;
		std::string reason_thermal;
		std::string reason_self_overhead;
		std::string reason_scheduler;

		// ---- induction: the deadline-induction profile.
		std::optional<long long> induction_p50_ns;
		std::optional<long long> induction_p95_ns;
		std::optional<long long> induction_p99_ns;
		std::optional<long long> induction_misses;

		// ---- nas: the genome search.
		std::optional<long long> nas_generations;
		std::optional<long long> nas_evaluated;
		std::optional<double> nas_best_fitness;

		// ---- energy_per_class: whether energy was measured or only shares.
		std::optional<bool> energy_ok;
		std::optional<double> energy_package_j;
		std::string energy_reason;

		// ---- upgrade_state: whether a package upgrade is in progress.
		std::string upgrade_phase;
		std::optional<bool> upgrade_paused;
		std::optional<bool> upgrade_skew;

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
	// Whether the plane owns the whole screen. Set by the `f` key and by the launch
	// path, because 76 field rows plus btop++'s 24-row machine floor cannot both fit
	// on a 44-row terminal. A focused plane draws full-screen and the machine boxes get
	// zero rows until focus moves.
	extern bool focused;
	// 0 = half the spare rows, 1 = all of them, 2 = the minimum. Cycled by `f`.
	extern int height_mode;
	// Scrolling: `scroll` is the first logical content line shown, `logical_lines` is how
	// many the last draw produced. `j`/`k` move it, clamped to the content.
	extern int scroll;
	extern int logical_lines;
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

	// The v-power probe, called from the input handler when the user presses `v`.
	//
	// Declared here rather than kept in the anonymous namespace because the key
	// binding lives in btop_input.cpp, which is upstream's file: adding one case there
	// is the smallest possible edit to it, and the work stays here.
	void probe_vpower();

	// The last probe verdict, for the box to print. Empty until a probe has run.
	std::string vpower_status_line();
	std::string vpower_reason_line();

	// History for the graphs. Kept here rather than in the drawing code so a redraw
	// does not lose it and so a resize does not restart the series.
	void push_history(const Reading& reading);
	void clear_history();

} // namespace Fabric
