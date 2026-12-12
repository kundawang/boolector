/*  Boolector: Satisfiability Modulo Theories (SMT) solver.
 *
 *  Copyright (C) 2007-2021 by the authors listed in the AUTHORS file.
 *
 *  This file is part of Boolector.
 *  See COPYING for more information on using this software.
 */

#ifndef BTORPRINTMODEL_H_INCLUDED
#define BTORPRINTMODEL_H_INCLUDED

#include "btornode.h"
#include "btortypes.h"

void btor_print_model (Btor* btor, const char* format, FILE* file);
void btor_print_node_model (Btor* btor,
                            BtorNode* input,
                            BtorNode* value,
                            const char* format,
                            FILE* file);
void btor_print_fun_model (
    Btor* btor, BtorNode* node, const char* format, uint32_t base, FILE* file);
void btor_print_bv_model (
    Btor* btor, BtorNode* node, const char* format, uint32_t base, FILE* file);
void btor_print_model_aufbv (Btor* btor, const char* format, FILE* file);

/* Print an SMT-LIB2 model block containing exactly the given nodes, using
 * the provided (source-level) symbol names. This is used by the SMT2 parser
 * for get-model in incremental push/pop sessions, where the active symbol
 * set is determined by the parser's scope stack rather than by the global
 * list of all input nodes ever created. */
void btor_print_model_smt2_for_symbols (Btor *btor,
                                        BtorNode *const *nodes,
                                        const char *const *names,
                                        uint32_t num_nodes,
                                        FILE *file);

void btor_print_value_smt2 (Btor* btor,
                            BtorNode* exp,
                            char* symbol_str,
                            FILE* file);

#endif
