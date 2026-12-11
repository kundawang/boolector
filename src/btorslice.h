/*  Boolector: Satisfiability Modulo Theories (SMT) solver.
 *
 *  Copyright (C) 2007-2021 by the authors listed in the AUTHORS file.
 *
 *  This file is part of Boolector.
 *  See COPYING for more information on using this software.
 */

#ifndef BTORSLICE_H_INCLUDED
#define BTORSLICE_H_INCLUDED

#include <stdint.h>

/* Entry point for the opt-in bounded slice-session protocol.
 *
 * Invoked from boolector_main() when argv[1] == "--slice-session".
 * The default `boolector [options] <input>` entry point is untouched; this
 * protocol is an additional front end for streaming, checkpointed ingestion
 * of large SMT-LIB v2 assertion batches.
 *
 * Protocol (all state lives in a session directory, so resuming never relies
 * on previous process memory):
 *
 *   boolector --slice-session init     --input F --dir D [--buffer N]
 *   boolector --slice-session scan     --input F [--buffer N]
 *                                      [--points A,B,...] [--manifest P]
 *   boolector --slice-session advance  --dir D (--stop-assert A |
 *                                      --stop-ordinal O) [--cancel]
 *   boolector --slice-session finalize  --dir D
 *
 * `advance` streams the new input segment from the checkpoint byte offset
 * through a fixed-size uncommitted window, splits top-level S-expressions,
 * appends every committed command verbatim to D/committed.smt2 and persists
 * D/checkpoint.state at every command boundary.  With `--cancel` it stops at
 * the requested fixed point and exits with BTOR_SLICE_CANCELED_EXIT (75).
 * `finalize` reconstructs the formula from the committed journal plus the
 * still-unprocessed input tail and solves it with the real SMT2 parser and
 * solver, printing `sat`/`unsat` and the SMT2 model exactly like the
 * single-command entry point (`boolector -m F`).
 *
 * Returns a process exit code (0 success, 1 failure, 2 usage, 75 canceled at
 * a reproducible boundary).
 */
int32_t btorslice_main (int argc, char **argv);

#define BTOR_SLICE_CANCELED_EXIT 75

/* Hard ceiling for the default uncommitted read window (bytes).  The fixed
 * high-density acceptance workload is ~10 KiB of short repeated assertions;
 * its application-level uncommitted buffer never exceeds this value. */
#define BTOR_SLICE_DEFAULT_BUFFER 4096u
#define BTOR_SLICE_MIN_BUFFER 256u
#define BTOR_SLICE_MAX_BUFFER (1u << 20)

#endif
