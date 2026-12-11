/*  Boolector: Satisfiability Modulo Theories (SMT) solver.
 *
 *  Copyright (C) 2007-2021 by the authors listed in the AUTHORS file.
 *
 *  This file is part of Boolector.
 *  See COPYING for more information on using this software.
 */

/* Bounded, resumable slice-session front end for SMT-LIB v2 assertion
 * batches.  See btorslice.h for the protocol and the acceptance contract.
 *
 * The module has three layers:
 *   1. SliceWindowReader: a fixed-capacity read window (default 4096 bytes)
 *      over the input file.  At no point does the pipeline hold a whole
 *      file; the only per-command working storage is the text of the single
 *      top-level command currently being scanned.
 *   2. A small S-expression boundary scanner that tracks parentheses together
 *      with SMT-LIB string literals, |quoted symbols| and ; line comments,
 *      and reports exact [start,end) byte spans and source lines.
 *   3. The session protocol (init/scan/advance/finalize) with a durable
 *      key=value checkpoint and a verbatim committed-command journal.
 *      finalize feeds journal + unprocessed tail to the real SMT2 parser and
 *      solver, so sliced and whole-file runs solve the identical formula.
 */

#include "btorslice.h"

#include "boolector.h"
#include "btoropt.h"
#include "btorparse.h"

#include <ctype.h>
#include <errno.h>
#include <inttypes.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <time.h>

#ifdef _WIN32
#include <direct.h>
#define slice_mkdir(path) _mkdir (path)
#else
#define slice_mkdir(path) mkdir ((path), 0755)
#endif

/*------------------------------------------------------------------------*/
/* small helpers                                                          */
/*------------------------------------------------------------------------*/

static void *
slice_xmalloc (size_t n)
{
  void *p = malloc (n ? n : 1);
  if (!p)
    {
      fprintf (stderr, "boolector-slice: out of memory (%zu bytes)\n", n);
      exit (1);
    }
  return p;
}

static char *
slice_xstrdup (const char *s)
{
  size_t n = strlen (s) + 1;
  char *p  = slice_xmalloc (n);
  memcpy (p, s, n);
  return p;
}

/* Append a JSON-escaped string (without surrounding quotes) to FILE. */
static void
json_escape (FILE *out, const char *s)
{
  const unsigned char *p = (const unsigned char *) s;
  for (; *p; p++)
    {
      unsigned char c = *p;
      switch (c)
        {
          case '"': fputs ("\\\"", out); break;
          case '\\': fputs ("\\\\", out); break;
          case '\b': fputs ("\\b", out); break;
          case '\f': fputs ("\\f", out); break;
          case '\n': fputs ("\\n", out); break;
          case '\r': fputs ("\\r", out); break;
          case '\t': fputs ("\\t", out); break;
          default:
            if (c < 0x20)
              fprintf (out, "\\u%04x", c);
            else
              fputc (c, out);
        }
    }
}

static uint64_t
fnv1a64_bytes (const unsigned char *p, size_t n, uint64_t h)
{
  size_t i;
  for (i = 0; i < n; i++)
    {
      h ^= p[i];
      h *= 0x100000001b3ULL;
    }
  return h;
}

static int
file_size_of (const char *path, uint64_t *size)
{
  struct stat st;
  if (stat (path, &st) != 0) return -1;
  *size = (uint64_t) st.st_size;
  return 0;
}

/* Hash a file in fixed chunks; used by `init` for the checkpoint identity. */
static uint64_t
hash_file (const char *path, uint64_t *size_out)
{
  FILE *fp;
  unsigned char buf[BTOR_SLICE_DEFAULT_BUFFER];
  size_t n;
  uint64_t h = 0xcbf29ce484222325ULL, total = 0;

  fp = fopen (path, "rb");
  if (!fp) return UINT64_MAX;
  while ((n = fread (buf, 1, sizeof buf, fp)) > 0)
    {
      h = fnv1a64_bytes (buf, n, h);
      total += n;
    }
  if (ferror (fp))
    {
      fclose (fp);
      return UINT64_MAX;
    }
  fclose (fp);
  if (size_out) *size_out = total;
  return h;
}

/* Argument access: supports "--key value" and "--key=value". */
static const char *
arg_value (int argc, char **argv, const char *key)
{
  int i;
  size_t klen = strlen (key);
  for (i = 0; i < argc; i++)
    {
      if (strcmp (argv[i], key) == 0)
        return (i + 1 < argc) ? argv[i + 1] : NULL;
      if ((size_t) strlen (argv[i]) > klen + 1
          && !strncmp (argv[i], key, klen) && argv[i][klen] == '=')
        return argv[i] + klen + 1;
    }
  return NULL;
}

static int
arg_has (int argc, char **argv, const char *key)
{
  int i;
  for (i = 0; i < argc; i++)
    if (strcmp (argv[i], key) == 0) return 1;
  return 0;
}

static int
parse_buffer_limit (const char *s, size_t *out)
{
  char *end = NULL;
  long v;
  if (!s || !*s) return -1;
  errno = 0;
  v = strtol (s, &end, 10);
  if (errno || end == s || *end != '\0' || v < (long) BTOR_SLICE_MIN_BUFFER
      || v > (long) BTOR_SLICE_MAX_BUFFER)
    return -1;
  *out = (size_t) v;
  return 0;
}

/*------------------------------------------------------------------------*/
/* dynamic byte buffer (one command fragment)                             */
/*------------------------------------------------------------------------*/

typedef struct
{
  char *data;
  size_t len;
  size_t cap;
} SliceBuf;

static void
slice_buf_init (SliceBuf *b)
{
  b->data = NULL;
  b->len  = 0;
  b->cap  = 0;
}

static int
slice_buf_reserve (SliceBuf *b, size_t need)
{
  size_t ncap;
  char *p;
  if (need <= b->cap) return 0;
  ncap = b->cap ? b->cap : 256;
  while (ncap < need) ncap *= 2;
  p = realloc (b->data, ncap);
  if (!p) return -1;
  b->data = p;
  b->cap  = ncap;
  return 0;
}

static int
slice_buf_putc (SliceBuf *b, char c)
{
  if (slice_buf_reserve (b, b->len + 2) != 0) return -1;
  b->data[b->len++] = c;
  b->data[b->len]   = '\0';
  return 0;
}

static void
slice_buf_reset (SliceBuf *b)
{
  b->len          = 0;
  if (b->data) b->data[0] = '\0';
}

static void
slice_buf_free (SliceBuf *b)
{
  free (b->data);
  b->data = NULL;
  b->len  = b->cap = 0;
}

/*------------------------------------------------------------------------*/
/* bounded window reader + S-expression boundary scanner                  */
/*------------------------------------------------------------------------*/

typedef struct
{
  FILE *fp;
  char *win;          /* fixed-capacity read window */
  size_t cap;         /* window capacity in bytes (the 4 KiB bound) */
  size_t wlen;        /* valid bytes in win */
  size_t wpos;        /* consumed bytes in win */
  uint64_t off;       /* absolute file offset of the next delivered char */
  uint64_t read_bytes;
  size_t window_hw;   /* high-water mark of staged-but-unconsumed bytes */
  uint32_t line;      /* 1-based source line of the next delivered char */
  int saved;          /* one-char pushback */
  int saved_ch;

  /* scanner state */
  int depth;          /* parenthesis depth of the current top-level command */
  int in_string;      /* inside a "..." literal */
  int in_quoted;      /* inside a |...| quoted symbol */
  int in_comment;     /* inside a ; line comment (until '\n') */
  int escape;         /* previous char was backslash inside a string */
  uint64_t cmd_start; /* absolute offset of the current command's '(' */
  uint32_t cmd_line;  /* source line of that '(' */
  uint32_t cmd_ord;   /* global top-level command ordinal (1-based) */
  uint32_t assert_idx;/* assert ordinal among all assert commands */
  SliceBuf cmd;       /* verbatim text of the current command */
  size_t fragment_max;

  /* error / boundary report */
  char err[320];
  uint64_t err_start;
  uint64_t err_end;
  uint32_t err_line;
} SliceReader;

typedef struct
{
  uint32_t ord;        /* global command ordinal */
  uint32_t assert_idx; /* 0 unless kind == assert */
  const char *kind;    /* command name, points into text/kind storage */
  uint64_t start;
  uint64_t end;
  uint32_t line;
  char kind_buf[40];
  char *text;          /* owned verbatim command text (scan keeps NULL) */
} SliceCommand;

static void
reader_init (SliceReader *r, FILE *fp, size_t cap, uint32_t start_ord,
             uint32_t start_assert, uint32_t start_line)
{
  memset (r, 0, sizeof *r);
  r->fp        = fp;
  r->cap       = cap;
  r->win       = slice_xmalloc (cap);
  r->line      = start_line ? start_line : 1;
  r->cmd_ord   = start_ord;
  r->assert_idx = start_assert;
  slice_buf_init (&r->cmd);
}

static void
reader_free (SliceReader *r)
{
  free (r->win);
  slice_buf_free (&r->cmd);
}

static int
reader_getc (SliceReader *r)
{
  int ch;
  size_t staged;
  if (r->saved)
    {
      r->saved = 0;
      ch       = r->saved_ch;
    }
  else
    {
      if (r->wpos >= r->wlen)
        {
          size_t n = fread (r->win, 1, r->cap, r->fp);
          r->wlen = n;
          r->wpos = 0;
          r->read_bytes += n;
          if (n > r->window_hw) r->window_hw = n;
          if (n == 0) return EOF;
        }
      ch = (unsigned char) r->win[r->wpos++];
    }

  r->off++;
  if (ch == '\n') r->line++;
  staged = r->wlen - r->wpos;
  if (!r->saved && staged > r->window_hw) r->window_hw = staged;
  return ch;
}

static void
reader_ungetc (SliceReader *r, int ch)
{
  /* Only one pushback slot is needed (SMT string "" lookahead). */
  r->saved    = 1;
  r->saved_ch = ch;
  r->off--;
  if (ch == '\n') r->line--;
}

/* Extract the command name immediately after the opening parenthesis. */
static void
command_kind (SliceCommand *c)
{
  const char *s = c->text ? c->text : "";
  size_t i = 1, k = 0;
  c->kind_buf[0] = '\0';
  if (s[0] != '(') return;
  while (s[i] && isspace ((unsigned char) s[i])) i++;
  while (s[i] && !isspace ((unsigned char) s[i]) && s[i] != '('
         && s[i] != ')' && k + 1 < sizeof c->kind_buf)
    c->kind_buf[k++] = s[i++];
  c->kind_buf[k] = '\0';
  c->kind = c->kind_buf;
}

/* Read the next complete top-level command.
 * Returns 1 and fills *c on success, 0 at clean EOF, -1 on a lexical
 * boundary error (r->err carries the unconfirmed fragment span). */
static int
next_command (SliceReader *r, SliceCommand *c)
{
  int ch;

  memset (c, 0, sizeof *c);
  c->kind = "";
  slice_buf_reset (&r->cmd);

  for (;;)
    {
      ch = reader_getc (r);
      if (ch == EOF)
        {
          if (r->depth > 0 || r->in_string || r->in_quoted)
            {
              r->err_start = r->cmd_start;
              r->err_end   = r->off;
              r->err_line  = r->cmd_line;
              if (r->in_string)
                snprintf (r->err, sizeof r->err,
                          "unterminated string literal in command starting "
                          "at line %u (unconfirmed fragment byte range "
                          "[%" PRIu64 ",%" PRIu64 "))",
                          r->cmd_line, r->cmd_start, r->off);
              else if (r->in_quoted)
                snprintf (r->err, sizeof r->err,
                          "unterminated |quoted symbol| in command starting "
                          "at line %u (unconfirmed fragment byte range "
                          "[%" PRIu64 ",%" PRIu64 "))",
                          r->cmd_line, r->cmd_start, r->off);
              else
                snprintf (r->err, sizeof r->err,
                          "unterminated parenthesized command starting at "
                          "line %u (unconfirmed fragment byte range "
                          "[%" PRIu64 ",%" PRIu64 "), %d unclosed '(')",
                          r->cmd_line, r->cmd_start, r->off, r->depth);
              return -1;
            }
          return 0;
        }

      if (r->in_comment)
        {
          if (ch == '\n') r->in_comment = 0;
          if (r->depth > 0 && slice_buf_putc (&r->cmd, (char) ch) != 0)
            return -1;
          continue;
        }

      if (r->in_string)
        {
          if (slice_buf_putc (&r->cmd, (char) ch) != 0) return -1;
          if (r->escape)
            r->escape = 0;
          else if (ch == '\\')
            r->escape = 1;
          else if (ch == '"')
            {
              int nxt = reader_getc (r);
              if (nxt == '"')
                {
                  if (slice_buf_putc (&r->cmd, '"') != 0) return -1;
                }
              else
                {
                  r->in_string = 0;
                  if (nxt != EOF) reader_ungetc (r, nxt);
                }
            }
          continue;
        }

      if (r->in_quoted)
        {
          if (slice_buf_putc (&r->cmd, (char) ch) != 0) return -1;
          if (ch == '|') r->in_quoted = 0;
          continue;
        }

      if (r->depth == 0)
        {
          if (ch == ';')
            {
              r->in_comment = 1;
              continue;
            }
          if (isspace ((unsigned char) ch)) continue;
          if (ch != '(')
            {
              snprintf (r->err, sizeof r->err,
                        "unexpected character '%c' at line %u outside a "
                        "command (byte %" PRIu64 "); expected '('",
                        isprint (ch) ? ch : '?', r->line, r->off - 1);
              r->err_start = r->off - 1;
              r->err_end   = r->off;
              r->err_line  = r->line;
              return -1;
            }
          /* start of a top-level command */
          r->depth      = 1;
          r->cmd_start  = r->off - 1;
          r->cmd_line   = r->line;
          r->cmd_ord++;
          slice_buf_reset (&r->cmd);
          if (slice_buf_putc (&r->cmd, '(') != 0) return -1;
          continue;
        }

      /* inside a top-level command */
      if (ch == ';')
        {
          r->in_comment = 1;
          if (slice_buf_putc (&r->cmd, ';') != 0) return -1;
          continue;
        }
      if (ch == '"')
        {
          r->in_string = 1;
          r->escape    = 0;
          if (slice_buf_putc (&r->cmd, '"') != 0) return -1;
          continue;
        }
      if (ch == '|')
        {
          r->in_quoted = 1;
          if (slice_buf_putc (&r->cmd, '|') != 0) return -1;
          continue;
        }
      if (ch == '(') r->depth++;
      else if (ch == ')')
        {
          r->depth--;
          if (r->depth == 0)
            {
              if (slice_buf_putc (&r->cmd, ')') != 0) return -1;
              if (r->cmd.len > r->fragment_max)
                r->fragment_max = r->cmd.len;
              c->ord       = r->cmd_ord;
              c->start     = r->cmd_start;
              c->end       = r->off;
              c->line      = r->cmd_line;
              c->text      = r->cmd.data;
              command_kind (c);
              if (!strcmp (c->kind, "assert"))
                {
                  r->assert_idx++;
                  c->assert_idx = r->assert_idx;
                }
              else
                c->assert_idx = 0;
              return 1;
            }
        }
      if (slice_buf_putc (&r->cmd, (char) ch) != 0) return -1;
    }
}

/*------------------------------------------------------------------------*/
/* checkpoint (key=value state file + human readable JSON snapshot)       */
/*------------------------------------------------------------------------*/

typedef struct
{
  char dir[4096];
  char input[4096];
  uint64_t input_size;
  uint64_t input_fnv;
  size_t buffer_limit;
  uint64_t offset;     /* next unconsumed byte in the input */
  uint32_t commands;  /* committed top-level commands */
  uint32_t asserts;    /* committed assert commands */
  uint32_t last_line;  /* source line of the last committed command */
  char status[24];    /* open | advanced | canceled | complete | error */
} SliceCheckpoint;

static void
cp_path_state (const SliceCheckpoint *cp, char *buf, size_t n)
{
  snprintf (buf, n, "%s/checkpoint.state", cp->dir);
}

static void
cp_path_json (const SliceCheckpoint *cp, char *buf, size_t n)
{
  snprintf (buf, n, "%s/checkpoint.json", cp->dir);
}

static void
cp_path_journal (const SliceCheckpoint *cp, char *buf, size_t n)
{
  snprintf (buf, n, "%s/committed.smt2", cp->dir);
}

static void
cp_path_events (const SliceCheckpoint *cp, char *buf, size_t n)
{
  snprintf (buf, n, "%s/events.jsonl", cp->dir);
}

static int
cp_load (const char *dir, SliceCheckpoint *cp)
{
  char path[4200], line[1024];
  FILE *fp;
  memset (cp, 0, sizeof *cp);
  snprintf (cp->dir, sizeof cp->dir, "%s", dir);
  cp->buffer_limit = BTOR_SLICE_DEFAULT_BUFFER;
  snprintf (path, sizeof path, "%s/checkpoint.state", dir);
  fp = fopen (path, "r");
  if (!fp) return -1;
  while (fgets (line, sizeof line, fp))
    {
      char *eq = strchr (line, '=');
      if (!eq) continue;
      *eq = '\0';
      const char *k = line;
      const char *v = eq + 1;
      size_t vl = strlen (v);
      while (vl && (v[vl - 1] == '\n' || v[vl - 1] == '\r'))
        ((char *) v)[--vl] = '\0';
      if (!strcmp (k, "input")) snprintf (cp->input, sizeof cp->input, "%s", v);
      else if (!strcmp (k, "input_size")) cp->input_size = strtoull (v, NULL, 10);
      else if (!strcmp (k, "input_fnv1a")) cp->input_fnv = strtoull (v, NULL, 16);
      else if (!strcmp (k, "buffer_limit")) cp->buffer_limit = (size_t) strtoul (v, NULL, 10);
      else if (!strcmp (k, "offset")) cp->offset = strtoull (v, NULL, 10);
      else if (!strcmp (k, "commands")) cp->commands = (uint32_t) strtoul (v, NULL, 10);
      else if (!strcmp (k, "asserts")) cp->asserts = (uint32_t) strtoul (v, NULL, 10);
      else if (!strcmp (k, "last_line")) cp->last_line = (uint32_t) strtoul (v, NULL, 10);
      else if (!strcmp (k, "status")) snprintf (cp->status, sizeof cp->status, "%s", v);
    }
  fclose (fp);
  if (!cp->input[0]) return -1;
  return 0;
}

/* Write state atomically (tmp + rename) so a killed process never leaves a
 * half-written checkpoint. */
static int
cp_write_state (const SliceCheckpoint *cp)
{
  char path[4200], tmp[4260];
  FILE *fp;
  cp_path_state (cp, path, sizeof path);
  snprintf (tmp, sizeof tmp, "%s.tmp", path);
  fp = fopen (tmp, "w");
  if (!fp) return -1;
  fprintf (fp,
           "version=1\n"
           "input=%s\n"
           "input_size=%" PRIu64 "\n"
           "input_fnv1a=%016" PRIx64 "\n"
           "buffer_limit=%zu\n"
           "offset=%" PRIu64 "\n"
           "commands=%u\n"
           "asserts=%u\n"
           "last_line=%u\n"
           "status=%s\n",
           cp->input, cp->input_size, cp->input_fnv, cp->buffer_limit,
           cp->offset, cp->commands, cp->asserts, cp->last_line, cp->status);
  if (fclose (fp) != 0) return -1;
  if (rename (tmp, path) != 0) return -1;
  return 0;
}

static void
cp_write_json (const SliceCheckpoint *cp)
{
  char path[4200];
  FILE *fp;
  cp_path_json (cp, path, sizeof path);
  fp = fopen (path, "w");
  if (!fp) return;
  fprintf (fp, "{\n");
  fprintf (fp, "  \"input\": \""); json_escape (fp, cp->input); fputs ("\",\n", fp);
  fprintf (fp, "  \"input_size\": %" PRIu64 ",\n", cp->input_size);
  fprintf (fp, "  \"input_fnv1a\": \"%016" PRIx64 "\",\n", cp->input_fnv);
  fprintf (fp, "  \"buffer_limit\": %zu,\n", cp->buffer_limit);
  fprintf (fp, "  \"offset\": %" PRIu64 ",\n", cp->offset);
  fprintf (fp, "  \"commands\": %u,\n", cp->commands);
  fprintf (fp, "  \"asserts\": %u,\n", cp->asserts);
  fprintf (fp, "  \"last_line\": %u,\n", cp->last_line);
  fprintf (fp, "  \"status\": \"%s\"\n", cp->status);
  fputs ("}\n", fp);
  fclose (fp);
}

static void
cp_persist (const SliceCheckpoint *cp)
{
  cp_write_state (cp);
  cp_write_json (cp);
}

static void
event_append (const SliceCheckpoint *cp, const char *event_json_body)
{
  char path[4200];
  FILE *fp;
  cp_path_events (cp, path, sizeof path);
  fp = fopen (path, "a");
  if (!fp) return;
  fprintf (fp, "{\"at_unix\":%ld,%s}\n", (long) time (NULL), event_json_body);
  fclose (fp);
}

/*------------------------------------------------------------------------*/
/* JSON envelopes                                                         */
/*------------------------------------------------------------------------*/

static void
print_error_envelope (const char *phase, const char *message,
                      const SliceReader *r)
{
  fputs ("{\"ok\":false,\"phase\":\"", stdout);
  json_escape (stdout, phase);
  fputs ("\",\"error\":\"", stdout);
  json_escape (stdout, message ? message : (r ? r->err : "unknown error"));
  fputc ('"', stdout);
  if (r && r->err[0])
    {
      fputs (",\"unconfirmed_fragment\":{", stdout);
      fprintf (stdout, "\"start_offset\":%" PRIu64 ",\"end_offset\":%" PRIu64
               ",\"start_line\":%u,\"bytes\":%" PRIu64 "}",
               r->err_start, r->err_end, r->err_line,
               r->err_end > r->err_start ? r->err_end - r->err_start : 0);
    }
  fputs ("}\n", stdout);
  fflush (stdout);
}

/* Copy src→dst in fixed chunks; returns 0 on success. */
static int
copy_stream_chunks (FILE *src, FILE *dst, size_t chunk, uint64_t *copied)
{
  unsigned char *buf = slice_xmalloc (chunk);
  size_t n;
  uint64_t total = 0;
  while ((n = fread (buf, 1, chunk, src)) > 0)
    {
      if (fwrite (buf, 1, n, dst) != n)
        {
          free (buf);
          return -1;
        }
      total += n;
    }
  free (buf);
  if (ferror (src)) return -1;
  if (copied) *copied = total;
  return 0;
}

/*------------------------------------------------------------------------*/
/* subcommand: init                                                      */
/*------------------------------------------------------------------------*/

static int
cmd_init (int argc, char **argv)
{
  const char *input = arg_value (argc, argv, "--input");
  const char *dir   = arg_value (argc, argv, "--dir");
  const char *bs    = arg_value (argc, argv, "--buffer");
  size_t cap        = BTOR_SLICE_DEFAULT_BUFFER;
  SliceCheckpoint cp;
  uint64_t size = 0, hash;
  char state_path[4200];
  FILE *jfp;

  if (!input || !dir)
    {
      fprintf (stderr, "usage: boolector --slice-session init "
                       "--input FILE --dir DIR [--buffer N]\n");
      return 2;
    }
  if (bs && parse_buffer_limit (bs, &cap) != 0)
    {
      fprintf (stderr, "boolector-slice: invalid --buffer '%s'\n", bs);
      return 2;
    }
  if (file_size_of (input, &size) != 0)
    {
      fprintf (stderr, "boolector-slice: cannot stat input '%s': %s\n",
               input, strerror (errno));
      return 1;
    }
  hash = hash_file (input, NULL);
  if (hash == UINT64_MAX)
    {
      fprintf (stderr, "boolector-slice: cannot read input '%s'\n", input);
      return 1;
    }

  if (slice_mkdir (dir) != 0 && errno != EEXIST)
    {
      fprintf (stderr, "boolector-slice: cannot create session dir '%s': %s\n",
               dir, strerror (errno));
      return 1;
    }

  memset (&cp, 0, sizeof cp);
  snprintf (cp.dir, sizeof cp.dir, "%s", dir);
  snprintf (cp.input, sizeof cp.input, "%s", input);
  cp.input_size   = size;
  cp.input_fnv    = hash;
  cp.buffer_limit  = cap;
  cp.offset        = 0;
  cp.commands      = 0;
  cp.asserts       = 0;
  cp.last_line     = 0;
  snprintf (cp.status, sizeof cp.status, "open");

  cp_path_journal (&cp, state_path, sizeof state_path);
  jfp = fopen (state_path, "w"); /* committed journal starts empty */
  if (!jfp)
    {
      fprintf (stderr, "boolector-slice: cannot create journal '%s': %s\n",
               state_path, strerror (errno));
      return 1;
    }
  fclose (jfp);

  if (cp_write_state (&cp) != 0)
    {
      fprintf (stderr, "boolector-slice: cannot write checkpoint in '%s'\n",
               dir);
      return 1;
    }
  cp_write_json (&cp);
  event_append (&cp, "\"type\":\"init\"");

  printf ("{\"ok\":true,\"mode\":\"init\",\"dir\":\"");
  json_escape (stdout, dir);
  printf ("\",\"input\":\"");
  json_escape (stdout, input);
  printf ("\",\"input_size\":%" PRIu64 ",\"input_fnv1a\":\"%016" PRIx64
          "\",\"buffer_limit\":%zu,\"checkpoint\":\"%s/checkpoint.state\"}\n",
          size, hash, cap, dir);
  return 0;
}

/*------------------------------------------------------------------------*/
/* subcommand: scan (deterministic boundary manifest + buffer accounting) */
/*------------------------------------------------------------------------*/

typedef struct
{
  SliceCommand *cmds;
  size_t n, cap;
} CmdList;

static int
cmd_scan (int argc, char **argv)
{
  const char *input    = arg_value (argc, argv, "--input");
  const char *bs       = arg_value (argc, argv, "--buffer");
  const char *points_s = arg_value (argc, argv, "--points");
  const char *manifest = arg_value (argc, argv, "--manifest");
  size_t cap           = BTOR_SLICE_DEFAULT_BUFFER;
  FILE *fp;
  SliceReader r;
  CmdList list;
  SliceCommand c;
  int rc = 0, got;
  size_t i;

  if (!input)
    {
      fprintf (stderr, "usage: boolector --slice-session scan --input FILE "
                       "[--buffer N] [--points A,B,...] [--manifest P]\n");
      return 2;
    }
  if (bs && parse_buffer_limit (bs, &cap) != 0)
    {
      fprintf (stderr, "boolector-slice: invalid --buffer '%s'\n", bs);
      return 2;
    }
  fp = fopen (input, "rb");
  if (!fp)
    {
      fprintf (stderr, "boolector-slice: cannot open '%s': %s\n", input,
               strerror (errno));
      return 1;
    }

  memset (&list, 0, sizeof list);
  reader_init (&r, fp, cap, 0, 0, 1);

  for (;;)
    {
      got = next_command (&r, &c);
      if (got < 0)
        {
          print_error_envelope ("scan", NULL, &r);
          rc = 1;
          goto out;
        }
      if (got == 0) break;
      if (list.n == list.cap)
        {
          list.cap = list.cap ? list.cap * 2 : 128;
          list.cmds = realloc (list.cmds, list.cap * sizeof *list.cmds);
          if (!list.cmds)
            {
              fprintf (stderr, "boolector-slice: out of memory\n");
              rc = 1;
              goto out;
            }
        }
      /* Keep only metadata.  The kind name is stored inline in kind_buf;
       * never keep the kind pointer (it would point into the single reused
       * local `c` or, after a realloc move, into a freed array). */
      list.cmds[list.n++] = c;
      list.cmds[list.n - 1].text = NULL;
      list.cmds[list.n - 1].kind = NULL;
    }

  printf ("{\"ok\":true,\"mode\":\"scan\",\"input\":\"");
  json_escape (stdout, input);
  printf ("\",\"input_size\":%" PRIu64 ",\"buffer_limit\":%zu,"
          "\"uncommitted_buffer_max\":%zu,\"read_window_max\":%zu,"
          "\"fragment_max\":%zu,\"commands\":%zu,\"asserts\":%u,"
          "\"commands_list\":[",
          r.off, cap, r.window_hw, r.window_hw, r.fragment_max, list.n,
          r.assert_idx);
  for (i = 0; i < list.n; i++)
    {
      SliceCommand *q = &list.cmds[i];
      if (i) fputc (',', stdout);
      printf ("{\"o\":%u,\"a\":%u,\"k\":\"", q->ord, q->assert_idx);
      json_escape (stdout, q->kind_buf);
      printf ("\",\"s\":%" PRIu64 ",\"e\":%" PRIu64 ",\"l\":%u}",
              q->start, q->end, q->line);
    }
  fputs ("]", stdout);

  if (points_s)
    {
      char *dup = slice_xstrdup (points_s);
      char *tok = strtok (dup, ",");
      fputs (",\"points\":[", stdout);
      int first = 1;
      while (tok)
        {
          char *endp = NULL;
          unsigned long want = strtoul (tok, &endp, 10);
          SliceCommand *match = NULL;
          if (endp == tok || *endp != '\0')
            {
              fprintf (stderr, "boolector-slice: invalid point '%s'\n", tok);
              free (dup);
              rc = 2;
              goto out;
            }
          for (i = 0; i < list.n; i++)
            if (list.cmds[i].assert_idx == (uint32_t) want)
              {
                match = &list.cmds[i];
                break;
              }
          if (!match)
            {
              fprintf (stderr,
                       "boolector-slice: fixed slice point assert #%lu does "
                       "not exist (file has %u asserts)\n",
                       want, r.assert_idx);
              free (dup);
              rc = 1;
              goto out;
            }
          if (!first) fputc (',', stdout);
          first = 0;
          printf ("{\"assert\":%lu,\"ordinal\":%u,\"start_offset\":%"
                  PRIu64 ",\"end_offset\":%" PRIu64 ",\"line\":%u}",
                  want, match->ord, match->start, match->end, match->line);
          tok = strtok (NULL, ",");
        }
      fputs ("]", stdout);
      free (dup);
    }
  fputs ("}\n", stdout);
  fflush (stdout);

  if (manifest)
    {
      /* The gate mainly consumes stdout; persist the same manifest by
       * re-emitting is unnecessary: callers pass --manifest to get a file.
       * We wrote JSON to stdout only; write a compact manifest here. */
      FILE *mf = fopen (manifest, "w");
      if (!mf)
        {
          fprintf (stderr, "boolector-slice: cannot write manifest '%s': %s\n",
                   manifest, strerror (errno));
          rc = 1;
          goto out;
        }
      fprintf (mf, "{\"input\":\""); json_escape (mf, input);
      fprintf (mf, "\",\"input_size\":%" PRIu64 ",\"buffer_limit\":%zu,"
                   "\"uncommitted_buffer_max\":%zu,\"fragment_max\":%zu,"
                   "\"commands\":%zu,\"asserts\":%u}\n",
               r.off, cap, r.window_hw, r.fragment_max, list.n, r.assert_idx);
      fclose (mf);
    }

out:
  for (i = 0; i < list.n; i++) free (list.cmds[i].text);
  free (list.cmds);
  reader_free (&r);
  fclose (fp);
  return rc;
}

/*------------------------------------------------------------------------*/
/* subcommand: advance (stream one segment, commit journal + checkpoint)   */
/*------------------------------------------------------------------------*/

static int
cmd_advance (int argc, char **argv)
{
  const char *dir          = arg_value (argc, argv, "--dir");
  const char *bs           = arg_value (argc, argv, "--buffer");
  const char *stop_ord_s   = arg_value (argc, argv, "--stop-ordinal");
  const char *stop_assert_s = arg_value (argc, argv, "--stop-assert");
  int do_cancel            = arg_has (argc, argv, "--cancel");
  SliceCheckpoint cp;
  size_t cap;
  uint32_t stop_ord = 0, stop_assert = 0;
  FILE *fp, *journal;
  char jpath[4200];
  SliceReader r;
  SliceCommand c;
  uint64_t start_offset;
  int got, reached = 0;

  if (!dir)
    {
      fprintf (stderr, "usage: boolector --slice-session advance --dir D "
                       "(--stop-assert A | --stop-ordinal O) [--cancel]\n");
      return 2;
    }
  if (cp_load (dir, &cp) != 0)
    {
      fprintf (stderr, "boolector-slice: no valid checkpoint in '%s'\n", dir);
      return 1;
    }
  cap = cp.buffer_limit ? cp.buffer_limit : BTOR_SLICE_DEFAULT_BUFFER;
  if (bs && parse_buffer_limit (bs, &cap) != 0)
    {
      fprintf (stderr, "boolector-slice: invalid --buffer '%s'\n", bs);
      return 2;
    }
  if (stop_ord_s) stop_ord = (uint32_t) strtoul (stop_ord_s, NULL, 10);
  if (stop_assert_s) stop_assert = (uint32_t) strtoul (stop_assert_s, NULL, 10);
  if (!stop_ord && !stop_assert)
    {
      fprintf (stderr, "boolector-slice: advance requires --stop-assert or "
                       "--stop-ordinal\n");
      return 2;
    }

  fp = fopen (cp.input, "rb");
  if (!fp)
    {
      fprintf (stderr, "boolector-slice: cannot open input '%s': %s\n",
               cp.input, strerror (errno));
      return 1;
    }
  if (cp.offset && fseek (fp, (long) cp.offset, SEEK_SET) != 0)
    {
      fprintf (stderr, "boolector-slice: cannot seek input to boundary %"
                       PRIu64 "\n", cp.offset);
      fclose (fp);
      return 1;
    }

  cp_path_journal (&cp, jpath, sizeof jpath);
  journal = fopen (jpath, "a");
  if (!journal)
    {
      fprintf (stderr, "boolector-slice: cannot append journal '%s': %s\n",
               jpath, strerror (errno));
      fclose (fp);
      return 1;
    }

  start_offset = cp.offset;
  reader_init (&r, fp, cap, cp.commands, cp.asserts, cp.last_line);
  /* reader_init zeroed off; align it with the seek position. */
  r.off     = cp.offset;

  for (;;)
    {
      got = next_command (&r, &c);
      if (got < 0)
        {
          fclose (journal);
          fclose (fp);
          /* Checkpoint deliberately keeps the last clean boundary. */
          print_error_envelope ("advance", NULL, &r);
          reader_free (&r);
          return 1;
        }
      if (got == 0)
        {
          snprintf (cp.status, sizeof cp.status, "complete");
          cp_persist (&cp);
          break;
        }

      /* Commit this command verbatim to the durable journal. */
      if (fputs (c.text, journal) == EOF || fputc ('\n', journal) == EOF)
        {
          fprintf (stderr, "boolector-slice: journal write failed: %s\n",
                   strerror (errno));
          fclose (journal);
          fclose (fp);
          reader_free (&r);
          return 1;
        }
      fflush (journal);

      cp.commands  = c.ord;
      cp.asserts   = r.assert_idx;
      cp.offset    = c.end;
      cp.last_line = c.line;
      snprintf (cp.status, sizeof cp.status, "advanced");
      cp_persist (&cp); /* durable at every command boundary */

      if ((stop_ord && c.ord >= stop_ord)
          || (stop_assert && c.assert_idx >= stop_assert))
        {
          reached = 1;
          if (do_cancel)
            {
              char body[220];
              snprintf (cp.status, sizeof cp.status, "canceled");
              cp_persist (&cp);
              snprintf (body, sizeof body,
                        "\"type\":\"cancel\",\"at_ordinal\":%u,"
                        "\"at_assert\":%u,\"boundary_offset\":%" PRIu64
                        ",\"line\":%u",
                        c.ord, c.assert_idx, c.end, c.line);
              event_append (&cp, body);
            }
          break;
        }
    }

  if (fclose (journal) != 0)
    {
      fprintf (stderr, "boolector-slice: journal close failed\n");
      fclose (fp);
      reader_free (&r);
      return 1;
    }
  fclose (fp);

  if (!reached && (stop_ord || stop_assert))
    {
      /* EOF before the requested fixed point: report the shortfall against
       * the last committed boundary. */
      fputs ("{\"ok\":false,\"phase\":\"advance\",\"error\":\"requested "
             "slice point was not reached before end of input\",\"last_"
             "boundary\":{", stdout);
      fprintf (stdout, "\"offset\":%" PRIu64 ",\"commands\":%u,\"asserts\":%u}",
               cp.offset, cp.commands, cp.asserts);
      fputs ("}\n", stdout);
      reader_free (&r);
      return 1;
    }

  printf ("{\"ok\":true,\"mode\":\"advance\",\"canceled\":%s,"
          "\"start_offset\":%" PRIu64 ",\"end_offset\":%" PRIu64
          ",\"segment_bytes\":%" PRIu64 ",\"commands\":%u,\"asserts\":%u,"
          "\"last_line\":%u,\"buffer_limit\":%zu,"
          "\"uncommitted_buffer_max\":%zu,\"fragment_max\":%zu,"
          "\"status\":\"%s\"}\n",
          do_cancel && reached ? "true" : "false",
          start_offset, cp.offset, cp.offset - start_offset,
          cp.commands, cp.asserts, cp.last_line, cap,
          r.window_hw, r.fragment_max, cp.status);
  fflush (stdout);
  reader_free (&r);

  if (do_cancel && reached) return BTOR_SLICE_CANCELED_EXIT;
  return 0;
}

/*------------------------------------------------------------------------*/
/* subcommand: finalize (reconstruct + real solve + model)                */
/*------------------------------------------------------------------------*/

static int
cmd_finalize (int argc, char **argv)
{
  const char *dir = arg_value (argc, argv, "--dir");
  SliceCheckpoint cp;
  char jpath[4200], fpath[4200], jout[4200];
  FILE *journal, *input, *combined, *in;
  uint64_t journal_bytes = 0, tail_bytes = 0, combined_bytes = 0;
  Btor *btor;
  char *err = NULL;
  int pstatus = BOOLECTOR_UNKNOWN;
  int pres;

  if (!dir)
    {
      fprintf (stderr, "usage: boolector --slice-session finalize --dir D\n");
      return 2;
    }
  if (cp_load (dir, &cp) != 0)
    {
      fprintf (stderr, "boolector-slice: no valid checkpoint in '%s'\n", dir);
      return 1;
    }

  cp_path_journal (&cp, jpath, sizeof jpath);
  snprintf (fpath, sizeof fpath, "%s/final.smt2", dir);

  journal = fopen (jpath, "rb");
  if (!journal)
    {
      fprintf (stderr, "boolector-slice: missing committed journal '%s'\n",
               jpath);
      return 1;
    }
  input = fopen (cp.input, "rb");
  if (!input)
    {
      fprintf (stderr, "boolector-slice: cannot open input '%s': %s\n",
               cp.input, strerror (errno));
      fclose (journal);
      return 1;
    }
  combined = fopen (fpath, "wb");
  if (!combined)
    {
      fprintf (stderr, "boolector-slice: cannot create '%s': %s\n", fpath,
               strerror (errno));
      fclose (journal);
      fclose (input);
      return 1;
    }

  /* Reconstruct the formula stream: committed journal (event-sourced from
   * disk, never from this process's memory) followed by the unprocessed
   * input tail starting exactly at the checkpoint boundary. */
  if (copy_stream_chunks (journal, combined, BTOR_SLICE_DEFAULT_BUFFER,
                          &journal_bytes) != 0)
    {
      fprintf (stderr, "boolector-slice: failed copying journal\n");
      goto fail_copy;
    }
  if (cp.offset && fseek (input, (long) cp.offset, SEEK_SET) != 0)
    {
      fprintf (stderr, "boolector-slice: cannot seek input to %" PRIu64 "\n",
               cp.offset);
      goto fail_copy;
    }
  if (copy_stream_chunks (input, combined,
                          cp.buffer_limit ? cp.buffer_limit
                                          : BTOR_SLICE_DEFAULT_BUFFER,
                          &tail_bytes) != 0)
    {
      fprintf (stderr, "boolector-slice: failed copying input tail\n");
      goto fail_copy;
    }
  if (fclose (combined) != 0)
    {
      fprintf (stderr, "boolector-slice: cannot close '%s'\n", fpath);
      goto closed_files;
    }
  combined = NULL;
  fclose (journal);
  fclose (input);
  combined_bytes = journal_bytes + tail_bytes;

  /* Solve the reconstructed stream with the production parser/solver. */
  btor = boolector_new ();
  boolector_set_opt (btor, BTOR_OPT_MODEL_GEN, 1);

  in = fopen (fpath, "rb");
  if (!in)
    {
      fprintf (stderr, "boolector-slice: cannot reopen '%s': %s\n", fpath,
               strerror (errno));
      boolector_delete (btor);
      return 1;
    }

  pres = btor_parse_smt2 (btor, in, "slice-session", stdout, &err, &pstatus);
  fclose (in);

  if (pres == BOOLECTOR_PARSE_ERROR)
    {
      fprintf (stderr, "boolector: %s\n", err ? err : "parse error");
      snprintf (jout, sizeof jout, "%s/final.json", dir);
      FILE *jf = fopen (jout, "w");
      if (jf)
        {
          fprintf (jf, "{\"ok\":false,\"phase\":\"finalize\",\"error\":\"");
          json_escape (jf, err ? err : "parse error");
          fprintf (jf, "\",\"checkpoint_offset\":%" PRIu64
                       ",\"commands_committed\":%u,\"asserts_committed\":%u}\n",
                   cp.offset, cp.commands, cp.asserts);
          fclose (jf);
        }
      boolector_delete (btor);
      return 1;
    }

  if (pres == BOOLECTOR_SAT)
    boolector_print_model (btor, "smt2", stdout);
  fflush (stdout);

  snprintf (jout, sizeof jout, "%s/final.json", dir);
  FILE *jf = fopen (jout, "w");
  if (jf)
    {
      const char *result = pres == BOOLECTOR_SAT ? "sat"
                         : pres == BOOLECTOR_UNSAT ? "unsat"
                         : "unknown";
      fprintf (jf,
               "{\"ok\":true,\"result\":\"%s\",\"parse_res\":%d,"
               "\"parse_status\":%d,\"journal_bytes\":%" PRIu64
               ",\"tail_bytes\":%" PRIu64 ",\"assembled_bytes\":%" PRIu64
               ",\"checkpoint_offset\":%" PRIu64
               ",\"commands_committed\":%u,\"asserts_committed\":%u,"
               "\"status\":\"%s\"}\n",
               result, pres, pstatus, journal_bytes, tail_bytes,
               combined_bytes, cp.offset, cp.commands, cp.asserts, cp.status);
      fclose (jf);
    }

  {
    char body[160];
    snprintf (body, sizeof body, "\"type\":\"finalize\",\"result\":\"%s\"",
              pres == BOOLECTOR_SAT ? "sat"
              : pres == BOOLECTOR_UNSAT ? "unsat" : "unknown");
    event_append (&cp, body);
  }
  boolector_delete (btor);
  return 0;

fail_copy:
  if (combined) fclose (combined);
closed_files:
  fclose (journal);
  fclose (input);
  return 1;
}

/*------------------------------------------------------------------------*/
/* dispatch                                                               */
/*------------------------------------------------------------------------*/

static void
print_slice_usage (FILE *out)
{
  fputs ("Boolector bounded slice-session protocol\n\n"
         "Usage:\n"
         "  boolector --slice-session init     --input FILE --dir DIR "
         "[--buffer N]\n"
         "  boolector --slice-session scan     --input FILE [--buffer N] "
         "[--points A,B,...] [--manifest FILE]\n"
         "  boolector --slice-session advance  --dir DIR "
         "(--stop-assert A | --stop-ordinal O) [--cancel] [--buffer N]\n"
         "  boolector --slice-session finalize --dir DIR\n\n"
         "The default `boolector [options] FILE` entry point is unchanged.\n",
         out);
}

int32_t
btorslice_main (int argc, char **argv)
{
  const char *sub;
  if (argc < 3 || strcmp (argv[1], "--slice-session") != 0)
    {
      print_slice_usage (stderr);
      return 2;
    }
  sub = argv[2];
  if (!strcmp (sub, "init")) return cmd_init (argc - 2, argv + 2);
  if (!strcmp (sub, "scan")) return cmd_scan (argc - 2, argv + 2);
  if (!strcmp (sub, "advance")) return cmd_advance (argc - 2, argv + 2);
  if (!strcmp (sub, "finalize")) return cmd_finalize (argc - 2, argv + 2);
  if (!strcmp (sub, "-h") || !strcmp (sub, "--help"))
    {
      print_slice_usage (stdout);
      return 0;
    }
  fprintf (stderr, "boolector-slice: unknown subcommand '%s'\n", sub);
  print_slice_usage (stderr);
  return 2;
}
