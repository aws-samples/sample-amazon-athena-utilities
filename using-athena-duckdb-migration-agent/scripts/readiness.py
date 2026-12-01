#!/usr/bin/env python3
"""Helper for the using-athena-duckdb-migration-agent skill. Python 3.9+, standard library only.

Subcommands (run with --help for options):
  inventory  List the .sql files in a workspace, check each one, and create a new
             output folder for the readiness report.
  translate  Call translate_query for every file (translation, or validation after the user's
             confirmation) through the migration agent MCP server in the MCP configuration,
             many calls at a time, and write the results to translations/ or validations/.
  report     Build the readiness report: tables and a pie chart of classifications, as
             Markdown, HTML and CSV. For a workspace it also writes one result file (and
             translated SQL) per source file.
  select     Pick queries from a completed assessment by table name and classification.
  show       Print chosen files of a readiness report with their changes and SQL.
  reasons    The files that need review, grouped by the service's reason. Runs nothing.
  run        Run read queries on one Athena workgroup with the AWS CLI and time them.
  validations  Tables of validation results, one table of attempts per query.
  compare    Put Athena engine version 3, DuckDB (untranslated) and DuckDB (translated) runs side by side.

AWS calls go through the AWS CLI with the caller's own credentials, except `translate`, which
starts the MCP server command from the user's MCP configuration (the same command and profile
the agent's tools use) and talks to it over stdio. The script never reads or prints
credentials. It never
changes a workgroup, never runs a statement that can change data, and never writes
outside the output folder it is given.
"""

import argparse
import asyncio
import collections
import csv
import datetime
import hashlib
import html
import json
import math
import os
import random
import re
import shlex
import signal
import subprocess
import sys
import time

MAX_QUERY_BYTES = 100_000
OUT_PREFIX = "duckdb-readiness"
SELF = ["python3", os.path.abspath(__file__)]

CLASSES = [
    "NO_TRANSLATION_NEEDED",
    "TRANSLATED_TO_TARGET_DIALECT",
    "TRANSLATION_NEEDS_REVIEW",
    "FAILED",
    "NOT_SENT",
    "SKIPPED",
    "MISSING",
]
LABEL = {
    "NO_TRANSLATION_NEEDED": "No translation needed",
    "TRANSLATED_TO_TARGET_DIALECT": "Translated",
    "TRANSLATION_NEEDS_REVIEW": "Needs review",
    "FAILED": "Translation failed",
    "NOT_SENT": "Not sent",
    "SKIPPED": "Skipped",
    "MISSING": "Not translated yet",
}
COLOR = {
    "NO_TRANSLATION_NEEDED": "#2e7d32",
    "TRANSLATED_TO_TARGET_DIALECT": "#1565c0",
    "TRANSLATION_NEEDS_REVIEW": "#ef6c00",
    "FAILED": "#c62828",
    "NOT_SENT": "#9e9e9e",
    "SKIPPED": "#757575",
    "MISSING": "#bdbdbd",
}
# Older records and reports use these names for the same values.
ALIAS = {"TRANSLATION_NEEDS_HUMAN_REVIEW": "TRANSLATION_NEEDS_REVIEW"}
BREAKDOWN_KEY = {
    "no_translation_needed": "NO_TRANSLATION_NEEDED",
    "translated_to_target_dialect": "TRANSLATED_TO_TARGET_DIALECT",
    "translation_needs_review": "TRANSLATION_NEEDS_REVIEW",
    "translation_needs_human_review": "TRANSLATION_NEEDS_REVIEW",
    # status_breakdown keys of older assessment reports
    "translated": "TRANSLATED_TO_TARGET_DIALECT",
    "not_translated": "TRANSLATION_NEEDS_REVIEW",
}
SHORT = {
    "NO_TRANSLATION_NEEDED": "ntn",
    "TRANSLATED_TO_TARGET_DIALECT": "translated",
    "TRANSLATION_NEEDS_REVIEW": "review",
}


def fail(msg):
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(2)


def now_stamp():
    return datetime.datetime.now().strftime("%Y%m%d-%H%M%S")


def canon(value):
    value = (value or "").strip()
    return ALIAS.get(value, value)


# --------------------------------------------------------------------------- SQL checks

WRITE_WORDS = {
    "INSERT", "UPDATE", "DELETE", "MERGE", "CREATE", "ALTER", "DROP", "GRANT", "REVOKE",
    "COMMENT", "REFRESH", "MSCK", "EXECUTE", "PREPARE", "DEALLOCATE", "CALL", "LOAD",
    "EXPORT", "IMPORT", "UNLOAD", "VACUUM", "OPTIMIZE", "TRUNCATE", "REPAIR", "REPLACE",
    "UPSERT", "COPY", "ANALYZE",
}
READ_WORDS = {"SELECT", "WITH", "VALUES", "TABLE", "SHOW", "DESCRIBE", "DESC"}
SESSION_WORDS = {"USE", "SET", "RESET", "START", "COMMIT", "ROLLBACK", "BEGIN"}
DML_WORDS = {"INSERT", "UPDATE", "DELETE", "MERGE"}


def scan(sql):
    """Tokens outside comments, string literals and quoted identifiers.

    Words come back upper-cased; ';', '(' and ')' come back as themselves; a string
    literal is "'" and a quoted identifier is '"'.
    """
    return [t for t, _s, _e in scan_pos(sql)]


def scan_pos(sql):
    """scan() with each token's start and end offset in sql."""
    out, i, n = [], 0, len(sql)
    while i < n:
        c = sql[i]
        if sql.startswith("--", i):
            j = sql.find("\n", i)
            i = n if j < 0 else j + 1
        elif sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            i = n if j < 0 else j + 2
        elif c == "'":
            j = i + 1
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    break
                j += 1
            out.append(("'", i, j + 1))
            i = j + 1
        elif c in "\"`":
            j = sql.find(c, i + 1)
            out.append(('"', i, n if j < 0 else j + 1))
            i = n if j < 0 else j + 1
        elif c.isalpha() or c == "_":
            j = i
            while j < n and (sql[j].isalnum() or sql[j] in "_$"):
                j += 1
            out.append((sql[i:j].upper(), i, j))
            i = j
        elif c in ";()":
            out.append((c, i, i + 1))
            i += 1
        else:
            i += 1
    return out


QUERY_START = {"SELECT", "WITH", "VALUES", "TABLE"}
OTHER_DDL = {"ALTER", "DROP", "MSCK", "REPAIR", "COMMENT", "GRANT", "REVOKE", "REFRESH", "TRUNCATE", "VACUUM",
             "OPTIMIZE", "ANALYZE", "UNLOAD", "CALL", "EXECUTE", "PREPARE", "DEALLOCATE", "LOAD", "EXPORT", "IMPORT",
             "COPY", "REPLACE", "UPSERT"}


def statement_type(sql):
    """The statement's type for the report, from its first keywords."""
    toks = [t for t in scan(sql) if t != "("]
    if ";" in toks:
        toks = toks[: toks.index(";")]
    if not toks:
        return "Other"
    first = toks[0]
    if first == "EXPLAIN":
        return "EXPLAIN"
    if first in ("SHOW", "DESCRIBE", "DESC"):
        return "SHOW / DESCRIBE"
    if first in SESSION_WORDS:
        return "Session (USE, SET, ...)"
    if first == "WITH" and DML_WORDS & set(toks):
        return "UPDATE / DELETE / MERGE" if not {"INSERT"} & set(toks) else "INSERT"
    if first in QUERY_START:
        return "SELECT"
    if first == "INSERT":
        return "INSERT"
    if first in ("UPDATE", "DELETE", "MERGE"):
        return "UPDATE / DELETE / MERGE"
    if first == "CREATE":
        head = toks[1:4]
        if "VIEW" in head:
            return "CREATE VIEW"
        if "TABLE" in head:
            return "CREATE TABLE AS" if inner_select(sql) else "CREATE TABLE"
        return "Other DDL"
    if first in OTHER_DDL:
        return "Other DDL"
    return "Other"


def inner_select(sql):
    """The query part of CREATE TABLE ... AS, CREATE VIEW ... AS and INSERT INTO ... <query>, or None."""
    toks = scan_pos(sql)
    end = next((s for t, s, _e in toks if t == ";"), len(sql))
    toks = [x for x in toks if x[1] < end]
    words = [t for t, _s, _e in toks]
    if not words:
        return None
    start = None
    if words[0] == "CREATE" and ("TABLE" in words[1:6] or "VIEW" in words[1:6]):
        depth = 0
        for k, (t, _s, _e) in enumerate(toks):
            depth += 1 if t == "(" else -1 if t == ")" else 0
            if depth == 0 and t == "AS" and k + 1 < len(toks) and (toks[k + 1][0] in QUERY_START or toks[k + 1][0] == "("):
                start = toks[k + 1][1]
                break
        if start is not None and len(words) >= 3 and words[-1] == "DATA" and words[-2] in ("NO", "WITH"):
            cut = len(toks) - (3 if words[-2] == "NO" else 2)
            if toks[cut][0] == "WITH":
                end = toks[cut][1]
    elif words[0] == "INSERT" and "INTO" in words[1:3]:
        k = words.index("INTO") + 2
        while k < len(toks):
            t = toks[k][0]
            if t in QUERY_START:
                start = toks[k][1]
                break
            if t == "(":
                if k + 1 < len(toks) and toks[k + 1][0] in QUERY_START:
                    start = toks[k][1]
                    break
                depth = 0
                while k < len(toks):
                    depth += 1 if toks[k][0] == "(" else -1 if toks[k][0] == ")" else 0
                    if depth == 0:
                        break
                    k += 1
            k += 1
    if start is None:
        return None
    inner = sql[start:end].strip()
    return inner if inner and statement_kind(inner) == "read" else None


def statement_count(sql):
    count, has = 0, False
    for t in scan(sql):
        if t == ";":
            count += 1 if has else 0
            has = False
        else:
            has = True
    return count + (1 if has else 0)


def statement_kind(sql):
    """'read', 'write', 'session' or 'unknown', from the first keyword.

    Skips leading '(' and a leading EXPLAIN [ANALYZE] [VERBOSE] [(options)].
    A WITH that contains INSERT, UPDATE, DELETE or MERGE is a write.
    """
    toks = scan(sql)
    if ";" in toks:
        toks = toks[: toks.index(";")]
    k = 0
    while k < len(toks) and toks[k] == "(":
        k += 1
    if k < len(toks) and toks[k] == "EXPLAIN":
        k += 1
        while k < len(toks) and toks[k] in ("ANALYZE", "VERBOSE"):
            k += 1
        if k < len(toks) and toks[k] == "(" and k + 1 < len(toks) and toks[k + 1] in (
            "TYPE", "FORMAT"
        ):
            depth = 0
            while k < len(toks):
                if toks[k] == "(":
                    depth += 1
                elif toks[k] == ")":
                    depth -= 1
                    if depth == 0:
                        k += 1
                        break
                k += 1
        while k < len(toks) and toks[k] == "(":
            k += 1
    if k >= len(toks):
        return "unknown"
    first = toks[k]
    if first == "WITH":
        return "write" if DML_WORDS & set(toks[k:]) else "read"
    if first in READ_WORDS:
        return "read"
    if first in WRITE_WORDS:
        return "write"
    if first in SESSION_WORDS:
        return "session"
    return "unknown"


def check_sql(sql):
    """(kind, skip_reason or None) for one query file's text."""
    if not sql.strip() or not [t for t in scan(sql) if t != ";"]:
        return "unknown", "Empty: no SQL in the file"
    if len(sql.encode("utf-8")) > MAX_QUERY_BYTES:
        return statement_kind(sql), "Larger than 100,000 bytes (the translation limit)"
    if statement_count(sql) > 1:
        return statement_kind(sql), "More than one statement in the file"
    return statement_kind(sql), None


def explain_form(sql):
    """How run sends a statement that is not a read: (sql to send, skip reason or None).

    Plain EXPLAIN only plans a statement; it never runs it. A statement that already starts
    with EXPLAIN is sent as it is, unless it is EXPLAIN ANALYZE, which does run the statement.
    """
    toks = [t for t in scan(sql) if t != "("]
    if toks and toks[0] == "EXPLAIN":
        if len(toks) > 1 and toks[1] == "ANALYZE":
            return None, "EXPLAIN ANALYZE runs the statement; not run"
        return sql, None
    return "EXPLAIN\n" + sql, None




def one_line(sql, width=70):
    text = re.sub(r"--[^\n]*", " ", sql or "")
    return clip(" ".join(text.split()), width)


def clip(text, width):
    text = text or ""
    return text if len(text) <= width else text[: width - 1] + "…"


def md_cell(text):
    return (text or "").replace("|", "\\|").replace("\n", " ")


# --------------------------------------------------------------------------- AWS CLI

class AwsError(Exception):
    pass


CREDENTIAL_TEXT = ("expired or invalid aws credentials", "expiredtoken", "security token included in the request is expired",
                   "unable to locate credentials", "no aws credentials available", "invalidclienttokenid")
SAME_ERROR_STOP = 10


def credential_problem(message):
    low = str(message).lower()
    return any(t in low for t in CREDENTIAL_TEXT)


# Athena's "slow down" answers (TooManyRequestsException, ThrottlingException, "Rate exceeded").
ATHENA_THROTTLE_TEXT = ("toomanyrequests", "too many requests", "throttl", "rate exceeded", "slowdown")
RUN_THROTTLE_TRIES = 8  # tries of one Athena call that is throttled before it counts as an error


def athena_throttled(message):
    low = str(message).lower()
    return not credential_problem(message) and any(t in low for t in ATHENA_THROTTLE_TEXT)


def throttle_wait(n):
    """Seconds to wait before try n + 1 of a throttled call: doubling, capped at 30, with jitter."""
    return min(30.0, 2.0 ** n) * random.uniform(0.5, 1.0)


class SameError:
    """Counts the same final error in a row; a different outcome resets it."""

    def __init__(self, limit=SAME_ERROR_STOP):
        self.limit, self.last, self.count = limit, None, 0

    def ok(self):
        self.last, self.count = None, 0

    def failed(self, message):
        key = re.sub(r"\b[0-9a-f]{8}-[0-9a-f-]{27,}\b|\d+", "#", str(message))[:200]
        self.count = self.count + 1 if key == self.last else 1
        self.last = key
        return self.count >= self.limit


class Aws:
    def __init__(self, region, profile=None):
        if not region:
            fail("--region is required")
        self.region = region
        self.profile = profile

    def _base(self):
        base = ["--region", self.region, "--no-cli-pager"]
        if self.profile:
            base += ["--profile", self.profile]
        return base

    def athena(self, op, *args):
        cmd = ["aws", "athena", op, *args, *self._base(), "--output", "json"]
        p = subprocess.run(cmd, capture_output=True, text=True)
        if p.returncode != 0:
            raise AwsError((p.stderr or p.stdout).strip())
        return json.loads(p.stdout) if p.stdout.strip() else {}

    def s3_text(self, uri):
        p = subprocess.run(["aws", "s3", "cp", uri, "-", *self._base()], capture_output=True, text=True)
        if p.returncode != 0:
            raise AwsError((p.stderr or p.stdout).strip())
        return p.stdout

    def s3_download(self, prefix, folder):
        p = subprocess.run(
            ["aws", "s3", "cp", prefix, folder, "--recursive", "--only-show-errors", *self._base()],
            capture_output=True, text=True,
        )
        if p.returncode != 0:
            raise AwsError((p.stderr or p.stdout).strip())

    def workgroup(self, name):
        return self.athena(
            "get-work-group", "--work-group", name, "--query",
            "WorkGroup.{Name:Name,State:State,"
            "EffectiveEngine:Configuration.EngineVersion.EffectiveEngineVersion,"
            "Enforced:Configuration.EnforceWorkGroupConfiguration,"
            "ManagedResults:Configuration.ManagedQueryResultsConfiguration.Enabled,"
            "OutputLocation:Configuration.ResultConfiguration.OutputLocation}",
        )

    def supports_engine_version(self):
        """Whether the AWS CLI's Athena model has StartQueryExecution's EngineVersion. Local only, no AWS call."""
        try:
            return "EngineVersion" in self.athena("start-query-execution", "--generate-cli-skeleton", "input")
        except (AwsError, ValueError):
            return False


# --------------------------------------------------------------------------- charts

def svg_pie(items, title):
    """items: list of (key, label, count). Returns an inline SVG string."""
    total = sum(c for _, _, c in items)
    w, h, r = 560, 300, 120
    cx, cy = 150, 150
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" role="img" '
             f'aria-label="{html.escape(title)}">']
    if total == 0:
        parts.append(f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="#eeeeee"/>')
    angle = -math.pi / 2
    for key, label, count in items:
        if count <= 0:
            continue
        frac = count / total
        color = COLOR.get(key, "#90a4ae")
        if frac >= 0.9999:
            parts.append(f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="{color}"/>')
            continue
        end = angle + frac * 2 * math.pi
        x1, y1 = cx + r * math.cos(angle), cy + r * math.sin(angle)
        x2, y2 = cx + r * math.cos(end), cy + r * math.sin(end)
        large = 1 if frac > 0.5 else 0
        parts.append(
            f'<path d="M{cx},{cy} L{x1:.2f},{y1:.2f} A{r},{r} 0 {large} 1 {x2:.2f},{y2:.2f} Z" '
            f'fill="{color}" stroke="#ffffff" stroke-width="1"><title>{html.escape(label)}: {count}</title></path>'
        )
        angle = end
    y = 70
    for key, label, count in items:
        pct = round(100 * count / total) if total else 0
        parts.append(f'<rect x="300" y="{y - 12}" width="14" height="14" fill="{COLOR.get(key, "#90a4ae")}"/>')
        parts.append(f'<text x="322" y="{y}" font-family="sans-serif" font-size="14">'
                     f'{html.escape(label)}: {count} ({pct}%)</text>')
        y += 26
    parts.append("</svg>")
    return "".join(parts)


def md_full(text):
    """Full text in one Markdown table cell: line breaks as <br>."""
    return html.escape(text or "", quote=False).replace("|", "\\|").replace("\r\n", "<br>").replace("\n", "<br>")


def mermaid_pie(items, title):
    """Mermaid pie with a fixed color per class: pieN colors the Nth slice, so only drawn slices count."""
    items = [i for i in items if i[2] > 0]
    lines = ["```mermaid", "---", "config:", "  theme: base", "  themeVariables:"]
    lines += [f'    pie{n}: "{COLOR.get(k, "#90a4ae")}"' for n, (k, _, _) in enumerate(items, 1)]
    lines += ['    pieOpacity: "1"', '    pieSectionTextColor: "#ffffff"', "---",
              f"pie showData title {title.replace(chr(34), chr(39))}"]
    lines += [f'    "{label}" : {count}' for _, label, count in items]
    lines.append("```")
    return lines


def class_line(items, total):
    """Plain-text fallback for the classification pie: counts and percents on one line."""
    return "Classification: " + ", ".join(
        f"{label} {c} ({round(100 * c / total) if total else 0}%)" for _, label, c in items)


def html_page(title, body):
    return (
        "<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
        f"<title>{html.escape(title)}</title><style>"
        "body{font-family:sans-serif;margin:24px;color:#212121}"
        "table{border-collapse:collapse;margin:12px 0}"
        "td,th{border:1px solid #ccc;padding:4px 8px;vertical-align:top;font-size:13px}"
        "th{background:#f5f5f5;text-align:left}"
        "pre{margin:0;white-space:pre-wrap;font-size:12px;max-width:520px}"
        ".note{color:#555;font-size:13px}"
        "</style></head><body>" + body + "</body></html>"
    )


# --------------------------------------------------------------------------- inventory

def walk_sql(workspace):
    found = []
    for root, dirs, files in os.walk(workspace):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and not d.startswith(OUT_PREFIX)
                         and d != "node_modules")
        for f in sorted(files):
            if f.lower().endswith(".sql") and not f.lower().endswith(".duckdb.sql"):
                found.append(os.path.relpath(os.path.join(root, f), workspace))
    return sorted(found)


GITIGNORE = "# Written by readiness.py: this folder holds customer SQL and query results.\n*\n"


def private_folder(path):
    """Make an output folder private: only the user can read it (0700, with the 0077 umask set in main), and
    its .gitignore keeps git from committing it when it sits inside the user's repository. A folder the script
    creates gets both. An existing folder gets them only when it is one of ours (its name starts with
    duckdb-readiness), so a wrong --out never changes the mode of, or adds a .gitignore to, the user's own folder."""
    path = os.path.abspath(path)
    created = not os.path.exists(path)
    os.makedirs(path, mode=0o700, exist_ok=True)
    if created or os.path.basename(path).startswith(OUT_PREFIX):
        os.chmod(path, 0o700)  # makedirs does not change the mode of a folder that already exists
        ignore = os.path.join(path, ".gitignore")
        if not os.path.exists(ignore):
            with open(ignore, "w", encoding="utf-8") as fh:
                fh.write(GITIGNORE)
    return path


def new_folder(base):
    """A new private output folder (see private_folder): base, or base-2, base-3 ... if base exists."""
    path = base
    k = 2
    while os.path.exists(path):
        path = f"{base}-{k}"
        k += 1
    return private_folder(path)


def unique_stem(base, exts):
    """base, or base-2, base-3 ...: the first stem for which none of stem + ext exists, so files written
    together (a run's .json and .md, a report's .md and .html) never overwrite an earlier one."""
    stem, k = base, 1
    while any(os.path.exists(stem + e) for e in exts):
        k += 1
        stem = f"{base}-{k}"
    return stem


def unique_path(path):
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(path)
    k = 2
    while os.path.exists(f"{stem}-{k}{ext}"):
        k += 1
    return f"{stem}-{k}{ext}"


def cmd_inventory(a):
    ws = os.path.abspath(a.workspace)
    if not os.path.isdir(ws):
        fail(f"workspace folder not found: {ws}")
    files = walk_sql(ws)
    rows = []
    for rel in files:
        # The same read and checks as translate (read_source): raw bytes, strict UTF-8, the size of the bytes.
        raw, sql, reason = read_source(os.path.join(ws, rel))
        kind = check_sql(sql)[0] if sql is not None else "unknown"
        rows.append({"file": rel, "bytes": len(raw), "kind": kind,
                     "eligible": reason is None, "skip_reason": reason})
    out = None
    if not a.no_create:
        out = new_folder(os.path.join(ws, a.out_name or OUT_PREFIX))
        os.makedirs(os.path.join(out, "translations"))
        with open(os.path.join(out, "inventory.json"), "w") as fh:
            json.dump({"workspace": ws, "out": out, "created": datetime.datetime.now().isoformat(),
                       "files": rows}, fh, indent=1)
    eligible = [r for r in rows if r["eligible"]]
    print(f"Workspace: {ws}")
    print(f"SQL files: {len(rows)} ({len(eligible)} to translate, {len(rows) - len(eligible)} skipped)")
    kinds = {}
    for r in eligible:
        kinds[r["kind"]] = kinds.get(r["kind"], 0) + 1
    print("Statement types: " + ", ".join(f"{k} {v}" for k, v in sorted(kinds.items())))
    if out:
        print(f"Output folder (new): {out}")
        print(f"Next (references/workspace-readiness.md Step W2): {' '.join(map(shlex.quote, SELF + ['translate', '--out', out]))}")
    for r in rows:
        if not r["eligible"]:
            print(f"SKIP  {r['file']}: {r['skip_reason']}")
    print("FILES TO TRANSLATE (in this order):")
    for r in eligible:
        print(f"  {r['file']}  [{r['kind']}]")


# --------------------------------------------------------------------------- report

def load_records(out, sub="translations"):
    folder = os.path.join(out, sub)
    records, problems = {}, []
    if not os.path.isdir(folder):
        return records, problems
    for name in sorted(os.listdir(folder), key=lambda n: [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", n)]):
        if not name.endswith((".jsonl", ".json")):
            continue
        with open(os.path.join(folder, name), encoding="utf-8") as fh:
            text = fh.read().strip()
        items = []
        if text.startswith("["):
            try:
                items = json.loads(text)
            except ValueError as e:
                problems.append(f"{name}: not valid JSON ({e})")
        else:
            for n, line in enumerate(text.splitlines(), 1):
                if line.strip():
                    try:
                        items.append(json.loads(line))
                    except ValueError as e:
                        problems.append(f"{name} line {n}: not valid JSON ({e})")
        for item in items:
            if isinstance(item, dict) and item.get("file"):
                records[item["file"]] = item
    return records, problems


def classify_record(rec):
    if rec is None:
        return "MISSING"
    if rec.get("skipped"):  # the file cannot be sent as it is (empty, too large, several statements, not UTF-8)
        return "SKIPPED"
    if rec.get("not_sent"):  # the run stopped before this file was sent; a rerun sends it
        return "NOT_SENT"
    if rec.get("error"):
        return "FAILED"
    if canon(rec.get("translation_status")) == "FAILED":
        return "FAILED"
    conf = canon(rec.get("confidence"))
    return conf if conf in LABEL else "FAILED"


def shown_changes(r):
    """Query changes for the file table: every line the service returned, as it returned them."""
    return list(r["changes"])


def table_target(r, fmt):
    """Target query cell of the file table: only translated files show one."""
    if r["class"] == "NO_TRANSLATION_NEEDED":
        return "(same as source)"
    if r["class"] == "TRANSLATED_TO_TARGET_DIALECT" and r["target"]:
        return fmt(r["target"])
    return "—"


STATEMENT_ORDER = ["SELECT", "CREATE TABLE AS", "INSERT", "CREATE VIEW", "UPDATE / DELETE / MERGE", "CREATE TABLE",
                   "Other DDL", "SHOW / DESCRIBE", "EXPLAIN", "Session (USE, SET, ...)", "Other"]
STATEMENT_RUN = {
    "SELECT": "runs as it is",
    "SHOW / DESCRIBE": "runs as it is",
}


def statement_types_table(rows):
    """Markdown table: files per statement type, the classification split, and what run does with them."""
    lines = ["| Statement type | Files | No translation needed | Translated | Needs review | When run on Athena |",
             "|---|---|---|---|---|---|"]
    for t in STATEMENT_ORDER:
        rs = [r for r in rows if r["statement"] == t]
        if rs:
            n = {k: sum(1 for r in rs if r["class"] == k) for k in CLASSES[:3]}
            lines.append(f"| {t} | {len(rs)} | {n[CLASSES[0]]} | {n[CLASSES[1]]} | {n[CLASSES[2]]} | "
                         f"{STATEMENT_RUN.get(t, 'EXPLAIN only (nothing is changed)')} |")
    return lines


def cmd_report(a):
    if a.assessment_json or a.summary_report:
        return report_assessment(a)
    out = os.path.abspath(a.out)
    inv_path = os.path.join(out, "inventory.json")
    if not os.path.exists(inv_path):
        fail(f"{inv_path} not found: run 'inventory' first")
    inv = json.load(open(inv_path))
    ws = inv["workspace"]
    records, problems = load_records(out)
    known = {r["file"] for r in inv["files"]}
    rows = []
    for item in inv["files"]:
        rel = item["file"]
        unread = None
        try:
            with open(os.path.join(ws, rel), encoding="utf-8", errors="replace") as fh:
                source = fh.read()
        except OSError as e:  # moved, renamed or deleted since inventory: report it, don't stop the report
            source, unread = "", f"source file could not be read ({e.strerror or e})"
            problems.append(f"{rel}: {unread}")
        rec = records.get(rel)
        cls = "SKIPPED" if not item["eligible"] else classify_record(rec)
        rec = rec or {}
        target = rec.get("target_query") or ""
        changes = [c for c in (rec.get("query_changes") or []) if c]
        reason = unread or item.get("skip_reason") or rec.get("error") or (
            rec.get("summary") if cls in ("TRANSLATION_NEEDS_REVIEW", "FAILED") else None)
        rows.append({
            "file": rel, "class": cls, "label": LABEL[cls], "kind": item["kind"], "statement": statement_type(source),
            "translation_status": rec.get("translation_status"),
            "confidence": rec.get("confidence"), "translation_id": rec.get("compatibility_id"),
            "changes": changes, "reason": reason, "source": source,
            "target": target if cls in ("TRANSLATED_TO_TARGET_DIALECT", "TRANSLATION_NEEDS_REVIEW") else "",
        })
    extra = sorted(set(records) - known)

    # Per-file outputs, named after the source file.
    files_dir = os.path.join(out, "files")
    for r in rows:
        stem = r["file"][:-4] if r["file"].lower().endswith(".sql") else r["file"]
        sql_name = None
        if r["target"]:
            suffix = ".duckdb.sql" if r["class"] == "TRANSLATED_TO_TARGET_DIALECT" else ".review.duckdb.sql"
            sql_name = stem + suffix
            path = os.path.join(files_dir, sql_name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(r["target"])
        r["translated_file"] = os.path.join("files", sql_name) if sql_name else None
        result_path = os.path.join(files_dir, stem + ".result.json")
        os.makedirs(os.path.dirname(result_path), exist_ok=True)
        with open(result_path, "w", encoding="utf-8") as fh:
            json.dump({
                "file": r["file"], "classification": r["label"], "confidence": r["confidence"],
                "translation_status": r["translation_status"], "translation_id": r["translation_id"],
                "statement_type": r["kind"], "statement": r["statement"], "query_changes": r["changes"], "reason": r["reason"],
                "translated_sql_file": r["translated_file"],
            }, fh, indent=1)

    counts = {k: sum(1 for r in rows if r["class"] == k) for k in CLASSES}
    pie_items = [(k, LABEL[k], counts[k]) for k in CLASSES if counts[k] or k in CLASSES[:3]]
    total = len(rows)
    title = f"DuckDB readiness of {os.path.basename(ws.rstrip(os.sep))}: {total} SQL files"
    steps = class_steps(lambda c: ["--from-report", out, "--classification", c], out, counts, "<workgroup>",
                        a.region or "<region>", ["--database", "<database>", *(["--profile", a.profile] if a.profile else [])])
    steps = steps_text(steps) if steps else []
    types = statement_types_table(rows)

    # CSV
    csv_path = os.path.join(out, "readiness.csv")
    with open(csv_path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["file", "classification", "translation_status", "query_changes", "reason",
                    "translation_id", "translated_sql_file", "source_query", "target_query", "statement"])
        for r in rows:
            w.writerow([r["file"], r["label"], r["translation_status"] or "", " | ".join(r["changes"]),
                        r["reason"] or "", r["translation_id"] or "", r["translated_file"] or "",
                        r["source"], r["target"], r["statement"]])

    # Markdown
    md = [f"# {title}", "", "| Result | Files | Share |", "|---|---|---|"]
    for k, label, c in pie_items:
        md.append(f"| {label} | {c} | {round(100 * c / total) if total else 0}% |")
    md += ["", "## Classification", ""] + mermaid_pie(pie_items, f"Classification ({total} files)")
    md += ["", class_line(pie_items, total)]
    md += ["", "## Statement types", ""] + types
    md += ["", "## Files", "", "| File name | Classification | Source query | Target query | Query changes |",
           "|---|---|---|---|---|"]
    for r in rows:
        md.append(f"| {md_cell(r['file'])} | {r['label']} | {md_full(r['source'])} | {table_target(r, md_full)} | "
                  f"{md_full('; '.join(shown_changes(r)) or (r['reason'] or '')) or '—'} |")
    md += ["", "## Files by classification", ""]
    for k in CLASSES:
        names = [r["file"] for r in rows if r["class"] == k]
        if names:
            md.append(f"**{LABEL[k]} ({len(names)})**: " + ", ".join(f"`{n}`" for n in names))
            md.append("")
    if steps:
        md += ["## Next steps", "", "```text"] + steps + ["```", ""]
    md.append("This is a static translation. It does not confirm that the translated query returns "
              "the same data. Review it and test it before you use it in production.")
    md_path = os.path.join(out, "readiness.md")
    with open(md_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(md) + "\n")

    # HTML
    body = [f"<h1>{html.escape(title)}</h1>", "<h2>Classification</h2>",
            svg_pie(pie_items, "Classification"), "<h2>Statement types</h2><pre>" + html.escape("\n".join(types)) + "</pre>",
            "<h2>Files</h2><table><tr><th>File name</th><th>Classification</th>"
            "<th>Source query</th><th>Target query</th><th>Query changes</th></tr>"]
    for r in rows:
        body.append(
            f"<tr><td>{html.escape(r['file'])}</td>"
            f"<td style=\"color:{COLOR[r['class']]}\"><b>{html.escape(r['label'])}</b></td>"
            f"<td><pre>{html.escape(r['source'])}</pre></td>"
            f"<td><pre>{table_target(r, html.escape)}</pre></td>"
            f"<td>{'<br>'.join(html.escape(c) for c in shown_changes(r)) or html.escape(r['reason'] or '—')}</td></tr>")
    body.append("</table>")
    if steps:
        body.append("<h2>Next steps</h2><pre>" + html.escape("\n".join(steps)) + "</pre>")
    body.append("<p class=\"note\">This is a static translation. It does not confirm that the "
                "translated query returns the same data. Review it and test it before you use it in "
                "production.</p>")
    html_path = os.path.join(out, "readiness.html")
    with open(html_path, "w", encoding="utf-8") as fh:
        fh.write(html_page(title, "".join(body)))

    # Chat output
    print(title)
    print("")
    print("| Result | Files | Share |")
    print("|---|---|---|")
    for k, label, c in pie_items:
        print(f"| {label} | {c} | {round(100 * c / total) if total else 0}% |")
    print("")
    print("CLASSIFICATION (pie chart):")
    for line in mermaid_pie(pie_items, f"Classification ({total} files)"):
        print(line)
    print(class_line(pie_items, total))
    print("")
    print("STATEMENT TYPES:")
    for line in types:
        print(line)
    print("")
    print("| File name | Classification | Source query | Target query | Query changes |")
    print("|---|---|---|---|---|")
    for r in rows[: a.max_rows]:
        tgt = table_target(r, lambda t: one_line(t, a.width))
        chg = "; ".join(shown_changes(r)) or (r["reason"] or "—").split("Details: ")[-1]
        print(f"| {md_cell(r['file'])} | {r['label']} | {md_cell(one_line(r['source'], a.width))} | "
              f"{md_cell(tgt)} | {md_cell(clip(' '.join(chg.split()), a.width))} |")
    if len(rows) > a.max_rows:
        print(f"... {len(rows) - a.max_rows} more rows in readiness.md")
    print("")
    print("WRITTEN:")
    for p in (md_path, html_path, csv_path, files_dir + os.sep):
        print(f"  {p}")
    print(f"  ({sum(1 for r in rows if r['translated_file'])} translated SQL files and {len(rows)} result files "
          f"under files/, named after each source file)")
    if extra:
        print(f"WARNING: results for files not in the inventory were ignored: {', '.join(extra)}")
    if problems:
        print("WARNING: " + "; ".join(problems))
    missing = [r["file"] for r in rows if r["class"] == "MISSING"]
    if missing:
        print(f"WARNING: {len(missing)} files have no translation result yet: {', '.join(missing)}")


def load_assessment(a):
    if a.assessment_json:
        data = json.load(open(a.assessment_json))
    else:
        src = a.summary_report
        if src.startswith("s3://"):
            data = json.loads(Aws(a.region, a.profile).s3_text(src))
        else:
            data = json.load(open(src))
    return data


def report_assessment(a):
    data = load_assessment(a)
    wg = data.get("workgroup") or "workgroup"
    aid = data.get("assessment_id") or ""
    total = data.get("queries_assessed") or 0
    # Reports written before confidence_breakdown existed carry the same counts as status_breakdown.
    breakdown = data.get("confidence_breakdown") or data.get("status_breakdown") or {}
    counts = {k: 0 for k in CLASSES[:3]}
    for key, value in breakdown.items():
        cls = BREAKDOWN_KEY.get(key)
        if cls:
            counts[cls] += int(value or 0)
    pie_items = [(k, LABEL[k], counts[k]) for k in CLASSES[:3]]
    out = private_folder(a.out)
    title = f"DuckDB readiness for {wg} (assessment {aid}): {total} queries assessed"
    stem = unique_stem(os.path.join(out, f"assessment-{aid or wg}"), (".md", ".html"))
    md = [f"# {title}", "", "| Result | Queries | Share |", "|---|---|---|"]
    for _, label, c in pie_items:
        md.append(f"| {label} | {c} | {round(100 * c / total) if total else 0}% |")
    md += [""] + mermaid_pie(pie_items, f"Classification ({total} queries)")
    md += ["", class_line(pie_items, total), "", "These results come from a static translation of past queries. They do not confirm that a "
           "translated query returns the same data. Validate the queries you rely on before you move the "
           "workgroup to DuckDB."]
    with open(stem + ".md", "w", encoding="utf-8") as fh:
        fh.write("\n".join(md) + "\n")
    body = [f"<h1>{html.escape(title)}</h1><h2>Classification</h2>", svg_pie(pie_items, "Classification"),
            "<p class=\"note\">These results come from a static translation of past queries. They do not confirm "
            "that a translated query returns the same data. Validate the queries you rely on before you move the "
            "workgroup to DuckDB.</p>"]
    with open(stem + ".html", "w", encoding="utf-8") as fh:
        fh.write(html_page(title, "".join(body)))
    print(title)
    print("")
    print("CLASSIFICATION (pie chart):")
    for line in mermaid_pie(pie_items, f"Classification ({total} queries)"):
        print(line)
    print(class_line(pie_items, total))
    print("")
    print("WRITTEN:")
    print(f"  {stem}.md")
    print(f"  {stem}.html")
    return {"counts": counts}


def cmd_show(a):
    out = os.path.abspath(a.out)
    inv = json.load(open(os.path.join(out, "inventory.json")))
    wanted = {canon(c) for c in (a.classification or [])}
    shown = 0
    for item in inv["files"]:
        if a.only and item["file"] not in a.only:
            continue
        stem = item["file"][:-4] if item["file"].lower().endswith(".sql") else item["file"]
        rpath = os.path.join(out, "files", stem + ".result.json")
        if not os.path.exists(rpath):
            continue
        res = json.load(open(rpath))
        cls = {v: k for k, v in LABEL.items()}.get(res.get("classification"), canon(res.get("confidence")))
        if wanted and cls not in wanted:
            continue
        if shown >= a.max:
            print("... more files match; use --only or --max")
            break
        shown += 1
        src = open(os.path.join(inv["workspace"], item["file"]), encoding="utf-8", errors="replace").read()
        print(f"### {item['file']}: {res['classification']}")
        print(f"Translation ID: {res.get('translation_id') or '—'}")
        changes = res.get("query_changes") or []
        print("Changes:" + ("" if changes else " none"))
        for c in changes:
            print(f"- {c}")
        if res.get("reason") and cls != "NO_TRANSLATION_NEEDED":
            print(f"Reason: {res['reason']}")
        print("Source query:")
        print("```sql")
        print(src.rstrip())
        print("```")
        if res.get("translated_sql_file"):
            print(f"Target query ({res['translated_sql_file']}):")
            print("```sql")
            print(open(os.path.join(out, res["translated_sql_file"]), encoding="utf-8").read().rstrip())
            print("```")
        elif cls == "NO_TRANSLATION_NEEDED":
            print("Target query: same as the source query.")
        else:
            print("Target query: none was produced.")
        print("")
    if not shown:
        print("No files match.")


# --------------------------------------------------------------------------- select

def reads_table(sql, table):
    """True when the query reads or writes this table (tables_in with writes: FROM lists, JOIN, write and DDL
    targets; WITH names, columns and aliases don't count). "orders" matches orders in any database; "db.orders" (or "catalog.db.orders")
    must match the database (and catalog) too."""
    want = re.sub(r"\s+", "", table).replace('"', "").replace("`", "").lower()
    for name in tables_in(sql, writes=True):
        if "." in want:
            if name == want or name.endswith("." + want):
                return True
        elif name.split(".")[-1] == want:
            return True
    return False


def strip_literals(sql):
    """sql with comments removed and every string literal blanked to '', in one left-to-right pass (as
    scan_pos reads): a -- inside a string is not a comment, and an apostrophe inside a comment does not
    start a string. Quoted identifiers ("..." and `...`) are kept as they are."""
    sql, out, i = sql or "", [], 0
    n = len(sql)
    while i < n:
        c = sql[i]
        if sql.startswith("--", i):
            j = sql.find("\n", i)
            out.append(" ")
            i = n if j < 0 else j  # keep the newline
        elif sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            out.append(" ")
            i = n if j < 0 else j + 2
        elif c == "'":
            j = i + 1
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    break
                j += 1
            out.append("''")
            i = j + 1
        elif c in "\"`":
            j = sql.find(c, i + 1)
            j = n if j < 0 else j + 1
            out.append(sql[i:j])
            i = j
        else:
            out.append(c)
            i += 1
    return "".join(out)


def table_candidates(sqls, words):
    found = {}
    for sql in sqls:
        for m in re.finditer(r"(?i)\b(?:FROM|JOIN)\s+((?:[\w$\"`]+\s*\.\s*){0,2}[\w$\"`]+)", strip_literals(sql)):
            name = m.group(1).replace('"', "").replace("`", "").split(".")[-1].strip()
            if all(w.lower() in name.lower() for w in words):
                found[name] = found.get(name, 0) + 1
    return sorted(found.items(), key=lambda kv: -kv[1])


def cmd_reasons(a):
    """Needs-review files grouped by the service's reason. Runs nothing."""
    no_reason = ("No reason text from the service: it produced a translation and marked it "
                 "\"Translation needs review\". Check each file's query changes with show --only <file>")
    groups = collections.OrderedDict()
    if a.selection:
        for q in json.load(open(os.path.join(a.selection, "selection.json")))["queries"]:
            if canon(q.get("confidence")) == "TRANSLATION_NEEDS_REVIEW":
                reason = "; ".join(c for c in q.get("query_changes") or [] if c.strip()) or no_reason
                groups.setdefault(reason, []).append(q["query_execution_id"])
    else:
        out = os.path.abspath(a.out)
        for item in json.load(open(os.path.join(out, "inventory.json")))["files"]:
            stem = item["file"][:-4] if item["file"].lower().endswith(".sql") else item["file"]
            rpath = os.path.join(out, "files", stem + ".result.json")
            if not os.path.exists(rpath):
                continue
            res = json.load(open(rpath))
            if canon(res.get("confidence")) == "TRANSLATION_NEEDS_REVIEW":
                groups.setdefault(res.get("reason") or no_reason, []).append(item["file"])
    total = sum(len(v) for v in groups.values())
    print(f"NEEDS REVIEW: {total} files in {len(groups)} groups, by the service's reason text. Nothing was run.")
    print("")
    print("| # | Reason (from the service) | Files |")
    print("|---|---|---|")
    for n, (reason, names) in enumerate(sorted(groups.items(), key=lambda g: -len(g[1])), 1):
        print(f"| {n} | {md_cell(' '.join(reason.split()))} | {md_cell(', '.join(names))} |")
    return False


def cmd_select(a):
    aws = Aws(a.region, a.profile)
    out = private_folder(a.out)
    if a.results_dir:
        rdir = a.results_dir
        aid = os.path.basename(os.path.dirname(rdir.rstrip("/"))) or "assessment"
    else:
        if not a.summary_report or not a.summary_report.startswith("s3://"):
            fail("give --summary-report s3://.../summary_report.json or --results-dir")
        base = a.summary_report.rsplit("/", 1)[0]
        aid = base.rsplit("/", 1)[-1]
        rdir = os.path.join(out, f"assessment-{aid}", "results")
        if not os.path.isdir(rdir) or not os.listdir(rdir):
            os.makedirs(rdir, exist_ok=True)
            try:
                aws.s3_download(base + "/results/", rdir)
            except AwsError as e:
                fail(f"could not download the per-query results from {base}/results/: {e}")
    items = []
    for name in sorted(os.listdir(rdir)):
        if name.endswith(".json"):
            try:
                items.append(json.load(open(os.path.join(rdir, name))))
            except ValueError:
                pass
    wanted = {canon(c) for c in a.classification}
    picked = [i for i in items
              if canon(i.get("confidence_category")) in wanted and reads_table(i.get("original_sql", ""), a.table)]
    picked.sort(key=lambda i: i.get("submission_time") or "")
    words = re.split(r"[\s_.]+", a.table.strip())
    if not picked:
        print(f"No assessed query that references table {a.table} has classification "
              f"{', '.join(LABEL.get(c, c) for c in wanted)} ({len(items)} queries assessed).")
        cands = table_candidates([i.get("original_sql", "") for i in items], [w for w in words if w])
        if cands:
            print("Tables in the assessed queries whose names contain those words:")
            for name, n in cands[:10]:
                print(f"  {name}  (in {n} queries)")
        return False
    if a.limit:
        picked = picked[: a.limit]
    # Database and catalog of each execution, and its statement type.
    ctx = {}
    ids = [i["query_execution_id"] for i in picked]
    for k in range(0, len(ids), 50):
        try:
            resp = batch_get_retry(aws, ids[k:k + 50])
            for qe in resp.get("QueryExecutions", []):
                c = qe.get("QueryExecutionContext") or {}
                stats = qe.get("Statistics") or {}
                ctx[qe["QueryExecutionId"]] = {"database": c.get("Database"), "catalog": c.get("Catalog"),
                                               "statement_type": qe.get("StatementType"),
                                               "workgroup": qe.get("WorkGroup"),
                                               "scanned": stats.get("DataScannedInBytes"),
                                               "engine_ms": stats.get("EngineExecutionTimeInMillis")}
        except AwsError as e:
            # Skip only this chunk: the queries of the other chunks keep their database.
            print(f"WARNING: could not read {len(ids[k:k + 50])} of the query executions (their database is "
                  f"unknown, so run skips them): {e}")
            continue
    slug = re.sub(r"[^\w]+", "_", a.table.strip()).strip("_").lower()
    tag = "-".join(SHORT.get(c, c.lower()) for c in sorted(wanted))
    folder = new_folder(os.path.join(out, f"selection-{slug}-{tag}"))
    meta = []
    for i in picked:
        qid = i["query_execution_id"]
        sql = i.get("original_sql") or ""
        with open(os.path.join(folder, f"{qid}.sql"), "w", encoding="utf-8") as fh:
            fh.write(sql)
        tr = i.get("translated_sql") or ""
        cls = canon(i.get("confidence_category"))
        tfile = None
        if tr and cls != "NO_TRANSLATION_NEEDED":
            tfile = f"{qid}.duckdb.sql"
            with open(os.path.join(folder, tfile), "w", encoding="utf-8") as fh:
                fh.write(tr)
        c = ctx.get(qid, {})
        meta.append({"query_execution_id": qid, "classification": LABEL.get(cls, cls), "confidence": cls,
                     "query_changes": i.get("query_changes") or [], "file": f"{qid}.sql",
                     "translated_file": tfile, "kind": statement_kind(sql), **c})
    with open(os.path.join(folder, "selection.json"), "w") as fh:
        json.dump({"assessment": aid, "table": a.table, "classification": sorted(wanted), "queries": meta}, fh, indent=1)
    print(f"{len(meta)} assessed queries reference {a.table} and are "
          f"{' or '.join(LABEL.get(c, c) for c in sorted(wanted))} (out of {len(items)} assessed).")
    print(f"Folder: {folder}")
    print("")
    print("| # | Query execution ID | Classification | Type | Database | Query |")
    print("|---|---|---|---|---|---|")
    for n, m in enumerate(meta, 1):
        sql = open(os.path.join(folder, m["file"]), encoding="utf-8").read()
        print(f"| {n} | {m['query_execution_id']} | {m['classification']} | {m['kind']} | "
              f"{m.get('database') or '?'} | {md_cell(one_line(sql, a.width))} |")
    return {"folder": folder, "queries": meta}


# --------------------------------------------------------------------------- run

# Functions and clauses that can return other rows on every run. Like the migration agent's row_count check,
# compare does not compare the row counts of a query that uses one.
RANDOM_FUNCTION_RE = re.compile(r"(?i)\b(rand|random|uuid|gen_random_uuid|uuidv4|uuidv7|shuffle)\s*\(|"
                                r"\b(tablesample|using\s+sample)\b")


def random_functions(sql):
    """The names of the random functions and clauses the SQL uses (outside literals and comments)."""
    if not sql:
        return []
    return sorted({" ".join((m.group(1) or m.group(2)).lower().split())
                   for m in RANDOM_FUNCTION_RE.finditer(strip_literals(sql))})


def output_rows(aws, qid, rec):
    """The rows a query returned, from Athena's runtime statistics (OutputStage, then Rows), as the migration
    agent's row_count check reads them; else the rows read, when every row was read; else None."""
    stats = None
    for n in range(1, RUN_THROTTLE_TRIES + 1):
        try:
            stats = aws.athena("get-query-runtime-statistics", "--query-execution-id", qid).get(
                "QueryRuntimeStatistics") or {}
            break
        except AwsError as e:
            if n == RUN_THROTTLE_TRIES or not athena_throttled(e):
                break
            time.sleep(throttle_wait(n))
    for block in ("OutputStage", "Rows"):
        v = ((stats or {}).get(block) or {}).get("OutputRows")
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            return v
    return rec.get("rows_fetched") if rec.get("complete") else None


def row_count_text(r):
    """The Rows cell: the row count, or the rows read with + when there are more."""
    if r.get("output_rows") is not None:
        return f"{r['output_rows']:,}"
    if r.get("rows_fetched") is not None:
        return f"{r['rows_fetched']}{'' if r.get('complete') else '+'}"
    return ""


def fetch_rows(aws, qid, limit, statement_type=None):
    """Columns and the first rows of a result. For a DML statement (SELECT, WITH, and EXPLAIN too) the first
    row of the first page is always the header, even when a data row has the same values (seen live:
    SELECT 'id' AS id, 'name' AS name returns the header and then the same values as data). So the header is
    dropped by statement type. Only when the type is unknown does a first row equal to the labels count as it."""
    resp = aws.athena("get-query-results", "--query-execution-id", qid, "--max-items", str(limit + 2))
    rs = resp.get("ResultSet") or {}
    cols = [(c.get("Label") or c.get("Name"), c.get("Type")) for c in (rs.get("ResultSetMetadata") or {}).get("ColumnInfo", [])]
    rows = [[d.get("VarCharValue") for d in r.get("Data", [])] for r in rs.get("Rows", [])]
    if statement_type == "DML":
        rows = rows[1:]
    elif statement_type is None and rows and cols and [str(v) for v in rows[0]] == [str(c[0]) for c in cols]:
        rows = rows[1:]
    complete = not resp.get("NextToken") and len(rows) <= limit
    return cols, rows[:limit], complete


def batch_get_retry(aws, ids):
    """batch-get-query-execution, tried again with a wait when Athena throttles it: a throttled chunk must not
    lose the database of up to 50 selected queries."""
    for n in range(1, RUN_THROTTLE_TRIES + 1):
        try:
            return aws.athena("batch-get-query-execution", "--query-execution-ids", *ids)
        except AwsError as e:
            if n == RUN_THROTTLE_TRIES or not athena_throttled(e):
                raise
            time.sleep(throttle_wait(n))


def fetch_rows_retry(aws, qid, limit, statement_type=None):
    """fetch_rows, tried again with a wait when Athena throttles it."""
    for n in range(1, RUN_THROTTLE_TRIES + 1):
        try:
            return fetch_rows(aws, qid, limit, statement_type)
        except AwsError as e:
            if n == RUN_THROTTLE_TRIES or not athena_throttled(e):
                raise
            time.sleep(throttle_wait(n))


def gather_jobs(a, keep_untranslated=False):
    """List of dicts: name, path, orig_path, database, catalog, classification.

    With --translated, path is the translated file. A query with no translated file is left
    out, or kept with path None when keep_untranslated is set (run samples the original set
    first, so the runs of the original and the translated SQL pick the same queries).
    """
    jobs = []
    if a.files:
        for f in a.files:
            jobs.append({"name": f, "path": f, "orig_path": f, "database": a.database, "catalog": a.catalog})
    elif a.from_report:
        out = os.path.abspath(a.from_report)
        inv = json.load(open(os.path.join(out, "inventory.json")))
        wanted = {canon(c) for c in (a.classification or [])}
        for item in inv["files"]:
            stem = item["file"][:-4] if item["file"].lower().endswith(".sql") else item["file"]
            rpath = os.path.join(out, "files", stem + ".result.json")
            if not os.path.exists(rpath):
                continue
            res = json.load(open(rpath))
            if wanted and canon(res.get("confidence")) not in wanted:
                continue
            orig = os.path.join(inv["workspace"], item["file"])
            path = orig
            if a.translated:
                if not res.get("translated_sql_file") and not keep_untranslated:
                    continue
                path = os.path.join(out, res["translated_sql_file"]) if res.get("translated_sql_file") else None
            jobs.append({"name": item["file"], "path": path, "orig_path": orig, "database": a.database,
                         "catalog": a.catalog, "classification": canon(res.get("confidence"))})
    elif a.selection:
        sel = json.load(open(os.path.join(a.selection, "selection.json")))
        wanted = {canon(c) for c in (a.classification or [])}
        for q in sel["queries"]:
            if wanted and canon(q.get("confidence")) not in wanted:
                continue
            if a.translated and not q.get("translated_file") and not keep_untranslated:
                continue
            orig = os.path.join(a.selection, q["file"])
            path = orig
            if a.translated:
                path = os.path.join(a.selection, q["translated_file"]) if q.get("translated_file") else None
            jobs.append({"name": q["query_execution_id"], "path": path, "orig_path": orig,
                         "database": q.get("database") or a.database, "catalog": q.get("catalog") or a.catalog,
                         "classification": canon(q.get("confidence")),
                         "past_scanned": q.get("scanned"), "past_engine_ms": q.get("engine_ms")})
    else:
        fail("give --files, --from-report or --selection")
    if a.only:
        jobs = [j for j in jobs if j["name"] in set(a.only)]
    return jobs


# --------------------------------------------------------------------------- sample

# Above this many queries, run asks for --sample N or --all before it runs anything.
SAMPLE_ASK = 100
# Rows of the plan and result tables printed to the screen; the .md file has all of them.
PRINT_ROWS = 200

TABLE_NAME = r"(?:[\w$\"`]+\s*\.\s*){0,2}[\w$\"`]+"
TABLE_RE = re.compile(r"(?i)\bJOIN\s+(" + TABLE_NAME + ")")
# Tables a statement writes: INSERT INTO t, INSERT OVERWRITE [TABLE] t, UPDATE t, MERGE INTO t ... USING s
# (DELETE FROM t is a FROM list).
WRITE_RE = re.compile(r"(?i)\b(?:INSERT\s+INTO|INSERT\s+OVERWRITE(?:\s+TABLE)?|UPDATE|MERGE\s+INTO"
                      r"|CREATE\s+(?:OR\s+REPLACE\s+)?(?:EXTERNAL\s+)?(?:TABLE|VIEW)(?:\s+IF\s+NOT\s+EXISTS)?"
                      r"|(?:ALTER|DROP)\s+(?:TABLE|VIEW)(?:\s+IF\s+EXISTS)?)\s+(" + TABLE_NAME + ")")
MERGE_USING_RE = re.compile(r"(?i)\bMERGE\s+INTO\s+" + TABLE_NAME + r"(?:\s+(?:AS\s+)?[\w$]+)?\s+USING\s+(" + TABLE_NAME + ")")
CTE_RE = re.compile(r"(?i)(?:\bWITH|,)\s*([\w$]+)\s+AS\s*\(")
NOT_TABLES = {"select", "unnest", "lateral", "table", "values", "set"}  # set: MERGE ... THEN UPDATE SET
# Words that end a FROM list at its own level. JOIN ... ON does not: FROM a JOIN b ON ..., c lists c too.
FROM_LIST_END = {"WHERE", "GROUP", "ORDER", "HAVING", "LIMIT", "OFFSET", "FETCH", "UNION", "INTERSECT", "EXCEPT",
                 "WINDOW", "SELECT", "RETURNING", "WHEN", "SET", "VALUES"}


def function_call_froms(text):
    """Start offsets of every FROM inside a function's parentheses with no SELECT before it in them, as in
    EXTRACT(YEAR FROM d), SUBSTRING(s FROM 2) or TRIM(' ' FROM s); a subquery's parentheses hold a SELECT.
    One forward pass with a stack of open parentheses, so a long query stays linear."""
    found, stack = set(), []  # stack: [is a function call, has a SELECT been seen]
    for m in re.finditer(r"(?i)[()]|\bSELECT\b|\bFROM\b", text):
        tok = m.group(0)
        if tok == "(":
            stack.append([bool(re.search(r"[\w$]\s*$", text[max(0, m.start() - 64):m.start()])), False])
        elif tok == ")":
            if stack:
                stack.pop()
        elif tok.upper() == "SELECT":
            if stack:
                stack[-1][1] = True
        elif stack and stack[-1][0] and not stack[-1][1]:
            found.add(m.start())
    return found


def from_list_names(text):
    """The first name of every item in every FROM list: FROM a x, b, c y gives a, b and c. An item that is a
    subquery or a function call (UNNEST(...), a table function) gives none; its own FROM is read on its own."""
    names = []
    skip = function_call_froms(text)
    for m in re.finditer(r"(?i)\bFROM\b", text):
        if m.start() in skip:
            continue
        i = start = m.end()
        depth, items = 0, []
        while i < len(text):
            c = text[i]
            if c == "(":
                depth += 1
            elif c == ")":
                if depth == 0:
                    break  # the end of the subquery this FROM is in
                depth -= 1
            elif depth == 0 and c == ",":
                items.append(text[start:i])
                start = i + 1
            elif depth == 0 and c == ";":
                break
            elif depth == 0 and (c.isalpha() or c == "_") and (i == 0 or not (text[i - 1].isalnum()
                                                                               or text[i - 1] in "_$\"`.")):
                word = re.match(r"[\w$]+", text[i:]).group(0)
                if word.upper() in FROM_LIST_END:
                    break
                i += len(word)
                continue
            i += 1
        items.append(text[start:i])
        for item in items:
            hit = re.match(r"\s*(" + TABLE_NAME + r")\s*(\()?", item)
            if hit and not hit.group(2):
                names.append(hit.group(1))
    return names


def tables_in(sql, writes=False):
    """Table names a statement reads, lower-cased, without WITH names: every item of a FROM list (comma joins
    included), JOIN targets and MERGE ... USING sources. With writes, also the tables it writes or defines:
    INSERT INTO / INSERT OVERWRITE / UPDATE / MERGE INTO targets and CREATE / ALTER / DROP TABLE or VIEW names.
    The run sample uses reads only, so each CREATE TABLE AS target is not a table of its own."""
    text = strip_literals(sql)
    ctes = {m.group(1).lower() for m in CTE_RE.finditer(text)}
    found = from_list_names(text)
    for rx in (TABLE_RE, MERGE_USING_RE) + ((WRITE_RE,) if writes else ()):
        found += [m.group(1) for m in rx.finditer(text)]
    names = set()
    for raw in found:
        name = re.sub(r"\s+", "", raw).replace('"', "").replace("`", "").lower()
        if name not in ctes and name.split(".")[-1] not in NOT_TABLES:
            names.add(name)
    return names


def query_shape(sql):
    """The SQL with comments removed, literals and numbers blanked, and spaces and case evened out.

    Two queries with the same shape differ only in their values (dates, IDs, IN lists).
    """
    text = strip_literals(sql)
    text = re.sub(r"(?<![\w$])\d+(?:\.\d+)?(?![\w$])", "0", text)
    text = re.sub(r"\((?:\s*(?:''|0)\s*,)+\s*(?:''|0)\s*\)", "(0)", text)
    return " ".join(text.lower().split())


def describe_job(j):
    """Adds shape, tables and statement from the original SQL (used to sample)."""
    try:
        sql = open(j["orig_path"], encoding="utf-8").read()
    except (OSError, TypeError):
        sql = ""
    j["shape"], j["tables"], j["statement"] = query_shape(sql), sorted(tables_in(sql)), statement_type(sql)


def sample_keys(j):
    keys = {("table", t) for t in j["tables"]} | {("type", j["statement"])}
    if j.get("classification"):
        keys.add(("class", j["classification"]))
    return keys


def pick_sample(jobs, n, seed=0):
    """Up to n of the jobs, in their original order, and a summary of what the pick covers.

    1. Coverage: the query shapes, most repeated first; a shape is picked when it adds a table,
       statement type or classification not picked yet.
    2. One query of each other shape, most repeated first.
    3. Random others (from a fixed seed: the same inputs give the same pick).
    """
    groups = {}
    for j in sorted(jobs, key=lambda j: j["name"]):
        groups.setdefault(j["shape"], []).append(j)
    order = sorted(groups.values(), key=lambda g: (-len(g), g[0]["name"]))
    picked, covered = [], set()
    for g in order:
        if len(picked) < n and sample_keys(g[0]) - covered:
            picked.append(g[0])
            covered |= sample_keys(g[0])
    chosen = {id(j) for j in picked}
    for g in order:
        if len(picked) < n and id(g[0]) not in chosen:
            picked.append(g[0])
            chosen.add(id(g[0]))
    rest = sorted((j for j in jobs if id(j) not in chosen), key=lambda j: j["name"])
    if len(picked) < n and rest:
        extra = random.Random(seed).sample(rest, min(n - len(picked), len(rest)))
        picked += extra
        chosen |= {id(j) for j in extra}
    all_keys = set().union(*(sample_keys(j) for j in jobs)) if jobs else set()
    # Report what the whole sample covers: steps 2 and 3 can add a classification step 1 did not pick.
    covered = set().union(*(sample_keys(j) for j in picked)) if picked else set()
    shapes = {j["shape"] for j in picked}

    def count(kind, keys):
        return sum(1 for k in keys if k[0] == kind)
    summary = {"of": len(jobs), "picked": len(picked), "seed": seed,
               "tables": [count("table", covered), count("table", all_keys)],
               "statement_types": [count("type", covered), count("type", all_keys)],
               "classifications": [count("class", covered), count("class", all_keys)],
               "shapes": [len(shapes), len(groups)]}
    return [j for j in jobs if id(j) in chosen], summary


def set_summary(jobs):
    """Tables, statement types and query shapes in the whole set (no sample)."""
    tables = set().union(*(set(j["tables"]) for j in jobs)) if jobs else set()
    return (f"{len(tables):,} tables, {len({j['shape'] for j in jobs}):,} query shapes "
            f"(queries that differ only in values count once), statement types: "
            + ", ".join(f"{t} {n:,}" for t, n in collections.Counter(j["statement"] for j in jobs).most_common()))


def history_estimate(jobs, a):
    """A line on the data the queries scanned when they ran before, or why there is none."""
    known = [j for j in jobs if j.get("past_scanned") is not None]
    if not known:
        if a.selection:
            return "No estimate of data scanned: the selection has no run statistics (made before this version of select)."
        return "No estimate of data scanned: these are files, with no Athena run history."
    scanned = sum(int(j["past_scanned"] or 0) for j in known)
    engine_s = sum(int(j.get("past_engine_ms") or 0) for j in known) / 1000
    took = (f"{engine_s:,.1f} seconds" if engine_s < 120 else f"{engine_s / 60:,.1f} minutes" if engine_s < 7200
            else f"{engine_s / 3600:,.1f} hours")
    part = "" if len(known) == len(jobs) else f" ({len(known):,} of {len(jobs):,} have a record)"
    return (f"When these queries ran before on Athena, they scanned {fmt_bytes(scanned)} "
            f"and used {took} of engine time in total{part}.")


# The two engines a query can switch between with StartQueryExecution's EngineVersion.
ENGINES = ["Athena engine version 3", "DuckDB"]  # Athena's EngineVersion values
# Run states --rerun runs again: the query did not start, or its status was not read after a stop.
RERUN_STATES = {"NOT_STARTED", "UNKNOWN"}




def cmd_run(a):
    aws = Aws(a.region, a.profile)
    jobs = gather_jobs(a, keep_untranslated=True)
    if not jobs:
        fail("no queries match")
    for j in jobs:
        describe_job(j)
    sample, prev = None, None
    if a.sample and a.all:
        fail("give --sample N or --all, not both")
    if a.sample is not None and a.sample < 1:
        fail("--sample needs a number of queries, 1 or more")
    # 0 or less would start nothing and loop forever (--max-concurrent) or stop every query at once (--timeout).
    if a.max_concurrent < 1 or a.timeout < 1 or a.compare_rows < 1 or a.preview_rows < 0:
        fail("--max-concurrent, --timeout and --compare-rows must each be 1 or more, and --preview-rows 0 or more")
    if a.rerun:
        # Run again only the queries of an earlier run that did not start or whose status was not read.
        prev_path = run_file(os.path.abspath(a.out), a.rerun)
        with open(prev_path, encoding="utf-8") as fh:
            prev = json.load(fh)
        if prev.get("workgroup") != a.workgroup or prev.get("engine") != a.engine:
            fail(f"{os.path.basename(prev_path)} ran in {prev.get('workgroup')} on {prev.get('engine')}; "
                 "give --rerun the same --workgroup and --engine")
        again = [q["name"] for q in prev["queries"] if q.get("state") in RERUN_STATES]
        jobs = [j for j in jobs if j["name"] in set(again)]
        sample = prev.get("sample")
        print(f"RERUN: {len(again):,} of {len(prev['queries']):,} queries in {os.path.basename(prev_path)} did not "
              f"start or were not read; {len(jobs):,} of them run again, the others keep their result.")
        if len(jobs) < len(again):
            print(f"WARNING: {len(again) - len(jobs):,} of them are not in the queries this command selects; "
                  "give --rerun the same query options as the first run.")
        if not jobs:
            print("Nothing to run again.")
            return {"run": prev_path}
    if prev:
        pass
    elif len(jobs) > SAMPLE_ASK and not a.sample and not a.all:
        print(f"CHOOSE: {len(jobs):,} queries match: {set_summary(jobs)}.")
        print(history_estimate(jobs, a))
        print("Nothing was run. Run the same command again with --sample N (for example --sample 100 or "
              "--sample 1000) to run a sample that covers every table, statement type and query shape it can, "
              "or with --all to run every query.")
        sys.exit(3)
    elif a.sample and a.sample < len(jobs):
        jobs, sample = pick_sample(jobs, a.sample, a.seed)
        print(f"SAMPLE: {sample['picked']:,} of {sample['of']:,} queries. They cover "
              f"{sample['tables'][0]:,} of {sample['tables'][1]:,} tables, "
              f"{sample['statement_types'][0]} of {sample['statement_types'][1]} statement types"
              + (f", {sample['classifications'][0]} of {sample['classifications'][1]} classifications"
                 if sample["classifications"][1] else "")
              + f" and {sample['shapes'][0]:,} of {sample['shapes'][1]:,} query shapes. "
              f"The same command with the same --sample and --seed picks the same queries.")
    elif a.sample:
        print(f"SAMPLE: --sample {a.sample:,} is not less than the {len(jobs):,} queries that match; all of them run.")
    print(history_estimate(jobs, a))
    if a.translated:
        missing = sum(1 for j in jobs if not j["path"])
        jobs = [j for j in jobs if j["path"]]
        if missing:
            print(f"{missing:,} of these queries have no translated SQL (no translation needed, or none was "
                  "produced) and are not part of this run.")
        if not jobs:
            fail("none of these queries has translated SQL")
    try:
        wg = aws.workgroup(a.workgroup)
    except AwsError as e:
        fail(f"could not read workgroup {a.workgroup}: {e}")
    wg_engine = wg.get("EffectiveEngine")
    if wg.get("State") != "ENABLED":
        fail(f"workgroup {a.workgroup} is {wg.get('State')}. Nothing was run.")
    # A workgroup on the other engine runs the queries with the query-level engine override
    # (StartQueryExecution EngineVersion); the workgroup itself is not changed.
    override = wg_engine != a.engine
    if override and wg_engine not in ENGINES:
        fail(f"workgroup {a.workgroup} uses {wg_engine!r}; queries can run on {a.engine!r} only from an "
             f"{ENGINES[0]!r} or {ENGINES[1]!r} workgroup. Nothing was run.")
    if override and wg.get("Enforced"):
        fail(f"workgroup {a.workgroup} enforces its workgroup configuration, so Athena does not accept a "
             f"query-level engine override to {a.engine!r} on it. Nothing was run. "
             f"Run this pass with --workgroup set to a {a.engine} workgroup instead; it needs no override.")
    if override and not aws.supports_engine_version():
        fail("the AWS CLI's Athena model has no EngineVersion parameter for start-query-execution, which "
             f"running on {a.engine!r} from this workgroup needs. Nothing was run. "
             f"Run this pass with --workgroup set to a {a.engine} workgroup instead; it needs no override.")
    where = (f"{a.workgroup} ({wg_engine} workgroup, queries run on {a.engine} with the "
             "engine override)" if override else f"{a.workgroup} ({wg_engine})")
    for j in jobs:
        try:
            j["sql"] = open(j["path"], encoding="utf-8").read()
        except OSError as e:
            j["sql"], j["skip"] = "", f"cannot read file: {e}"
            continue
        # A selection names queries by execution ID; show the start of the SQL with it.
        j["display"] = f"{j['name'][:8]}… {one_line(j['sql'], 45)}" if a.selection else j["name"]
        kind, reason = check_sql(j["sql"])
        j["kind"] = kind
        j["run_sql"] = j["sql"]
        if reason:
            j["skip"] = reason
        elif not j.get("database"):
            j["skip"] = "no database given"
        elif kind != "read":
            # Not a read (CREATE TABLE AS, INSERT, CREATE VIEW, other DML and DDL): send it as plain EXPLAIN,
            # which plans the statement and changes nothing, as the migration agent's validation does.
            j["run_sql"], j["skip"] = explain_form(j["sql"])
            j["explain_only"] = True
    runnable = [j for j in jobs if not j.get("skip")]
    print(f"Workgroup: {where}, region {a.region}")
    print(f"CHARGES: these queries run in your workgroup {a.workgroup}, so normal Athena charges apply.")
    # The plan is printed on every run, then the run continues; --dry-run stops after the plan.
    n_explain = sum(1 for j in runnable if j.get("explain_only"))
    print(f"PLAN: {len(runnable)} queries will run ({n_explain} as EXPLAIN only), "
          f"{len(jobs) - len(runnable)} will be skipped.")
    print("")
    print("| # | Query | Type | Database | Runs? |")
    print("|---|---|---|---|---|")
    for n, j in enumerate(jobs, 1):
        if n > PRINT_ROWS:
            print(f"| … | {len(jobs) - PRINT_ROWS:,} more queries not shown | | | |")
            break
        runs = ("no: " + md_cell(j["skip"]) if j.get("skip") else
                "yes, as EXPLAIN only" if j.get("explain_only") else "yes")
        print(f"| {n} | {md_cell(j.get('display') or j['name'])} | {j.get('kind', '?')} | {j.get('database') or '?'} | "
              f"{runs} |")
    print("")
    if a.dry_run:
        return
    out = private_folder(a.out)
    os.makedirs(os.path.join(out, "runs"), exist_ok=True)
    pending, active, done = list(runnable), {}, []
    stop, starts, reads = None, SameError(), SameError()
    # When Athena throttles a start, the query goes back in line and fewer queries run at a time;
    # 20 starts in a row without a throttle add one back, up to --max-concurrent.
    limit, calm, throttled_starts, read_waits = a.max_concurrent, 0, 0, 0
    t0 = time.time()
    while pending or active:
        while pending and len(active) < limit and not stop:
            j = pending.pop(0)
            ctx = {"Database": j["database"]}
            if j.get("catalog"):
                ctx["Catalog"] = j["catalog"]
            try:
                engine_args = ["--engine-version", a.engine] if override else []
                resp = aws.athena("start-query-execution", "--work-group", a.workgroup, *engine_args,
                                  "--query-string=" + j["run_sql"], "--query-execution-context", json.dumps(ctx))
                j["id"], j["started"] = resp["QueryExecutionId"], time.time()
                active[j["id"]] = j
                starts.ok()
                calm += 1
                if calm >= 20 and limit < a.max_concurrent:
                    limit, calm = limit + 1, 0
            except AwsError as e:
                if athena_throttled(e) and j.get("throttled", 0) < RUN_THROTTLE_TRIES:
                    j["throttled"] = j.get("throttled", 0) + 1
                    throttled_starts, calm = throttled_starts + 1, 0
                    if limit > 1:
                        limit = max(1, limit // 2)
                        print(f"Athena throttled a query start; running {limit} at a time.", flush=True)
                    pending.insert(0, j)
                    time.sleep(throttle_wait(j["throttled"]))
                    break
                j["state"], j["error"] = "NOT_STARTED", str(e)
                done.append(j)
                if credential_problem(e):
                    stop = f"the AWS credentials expired or are not valid: {clip(str(e), 200)}"
                elif starts.failed(e):
                    stop = f"the same error for {starts.count} queries in a row: {clip(str(e), 200)}"
        if stop and pending:
            for j in pending:
                j["state"], j["error"] = "NOT_STARTED", f"not started: {stop}"
                done.append(j)
            pending = []
        if not active:
            continue
        time.sleep(2)
        try:
            resp = aws.athena("batch-get-query-execution", "--query-execution-ids", *list(active)[:50])
            reads.ok()
            read_waits = 0
        except AwsError as e:
            if athena_throttled(e) and read_waits < RUN_THROTTLE_TRIES:
                read_waits += 1
                time.sleep(throttle_wait(read_waits))
                continue
            if credential_problem(e) or reads.failed(e):
                stop = stop or (f"the AWS credentials expired or are not valid: {clip(str(e), 200)}"
                                if credential_problem(e) else f"query status could not be read: {clip(str(e), 200)}")
                for j in active.values():
                    j["state"], j["error"] = "UNKNOWN", f"status not read ({stop}); query execution {j['id']}"
                    done.append(j)
                active = {}
                continue
            print(f"WARNING: status read failed, retrying: {e}", file=sys.stderr)
            continue
        for qe in resp.get("QueryExecutions", []):
            j = active.get(qe["QueryExecutionId"])
            st = qe["Status"]["State"]
            # Athena can accept EngineVersion and still run the workgroup's own engine (for example where the
            # override is not turned on for the account). Like the migration agent's validation, check the engine
            # each query runs on, stop a query on the wrong engine, and start no more queries.
            ran_on = (qe.get("EngineVersion") or {}).get("EffectiveEngineVersion")
            if ran_on and ran_on != a.engine:
                if st not in ("SUCCEEDED", "FAILED", "CANCELLED"):
                    try:
                        aws.athena("stop-query-execution", "--query-execution-id", j["id"])
                    except AwsError:
                        pass
                j.update(state="WRONG_ENGINE", engine=ran_on,
                         error=f"ran on {ran_on}, not {a.engine}: Athena did not apply the engine choice")
                stop = stop or (f"a query ran on {ran_on}, not {a.engine}, in {a.workgroup}. Run this pass with "
                                f"--workgroup set to a {a.engine} workgroup instead")
                done.append(j)
                del active[j["id"]]
                continue
            if st in ("SUCCEEDED", "FAILED", "CANCELLED"):
                stats = qe.get("Statistics") or {}
                j.update(state=st, engine_ms=stats.get("EngineExecutionTimeInMillis"),
                         total_ms=stats.get("TotalExecutionTimeInMillis"),
                         queue_ms=stats.get("QueryQueueTimeInMillis"),
                         scanned=stats.get("DataScannedInBytes"),
                         reused=((stats.get("ResultReuseInformation") or {}).get("ReusedPreviousResult")),
                         statement_type=qe.get("StatementType"),
                         engine=(qe.get("EngineVersion") or {}).get("EffectiveEngineVersion"),
                         error=(qe["Status"].get("AthenaError") or {}).get("ErrorMessage")
                         or qe["Status"].get("StateChangeReason"))
                done.append(j)
                del active[j["id"]]
            elif time.time() - j["started"] > a.timeout:
                try:
                    aws.athena("stop-query-execution", "--query-execution-id", j["id"])
                except AwsError:
                    pass
                j.update(state="STOPPED_TIMEOUT", error=f"still running after {a.timeout} s; stopped")
                done.append(j)
                del active[j["id"]]
    for j in done:
        if j.get("state") == "SUCCEEDED":
            try:
                cols, rows, complete = fetch_rows_retry(aws, j["id"], a.compare_rows, j.get("statement_type"))
                j.update(columns=[c[0] for c in cols], column_types=[c[1] for c in cols],
                         rows_fetched=len(rows), complete=complete, preview=rows[: a.preview_rows])
            except AwsError as e:
                j["results_error"] = str(e)
            j["output_rows"] = output_rows(aws, j["id"], j)
            j["random_functions"] = random_functions(j.get("sql"))
    by_name = {j["name"]: j for j in jobs}
    order = [j["name"] for j in jobs]
    label = a.label or (prev["label"] if prev else re.sub(r"[^\w]+", "-", a.workgroup))
    stamp = now_stamp()
    path = unique_stem(os.path.join(out, "runs", f"{label}-{stamp}"), (".json", ".md"))
    records = []
    for name in order:
        j = by_name[name]
        records.append({k: j.get(k) for k in (
            "name", "display", "path", "database", "catalog", "classification", "statement", "kind", "explain_only",
            "skip", "id", "state", "error", "engine",
            "engine_ms", "total_ms", "queue_ms", "scanned", "reused", "columns", "column_types",
            "output_rows", "random_functions", "rows_fetched", "complete", "preview",
            "results_error")})
    if prev:
        # One run file with every query: the new results, and the earlier ones for the rest.
        fresh = {r["name"]: r for r in records}
        records = [fresh.get(q["name"], q) for q in prev["queries"]]
    meta = {"label": label, "workgroup": a.workgroup, "engine": a.engine, "workgroup_engine": wg_engine,
            "engine_override": override, "sample": sample, "throttled_starts": throttled_starts,
            "rerun_of": os.path.basename(prev_path) if prev else None,
            "region": a.region, "finished": datetime.datetime.now().isoformat(), "queries": records}
    with open(path + ".json", "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=1)
    ok = sum(1 for r in records if r["state"] == "SUCCEEDED")
    bad = sum(1 for r in records if r["state"] and r["state"] != "SUCCEEDED")
    skipped = sum(1 for r in records if r["skip"])
    explained = sum(1 for r in records if r.get("explain_only") and r["state"])
    lines = [f"Ran {ok + bad} queries on {where}: {ok} succeeded, "
             f"{bad} failed, {skipped} skipped"
             + (f" ({explained} not a read query, run as EXPLAIN only)" if explained else "")
             + f". Wall time {int(time.time() - t0)} s."
             + (f" Athena throttled {throttled_starts} query starts; they waited and ran with fewer queries at a time."
                if throttled_starts else "")
             + (f" {len(jobs)} queries ran again; the others keep their result from {meta['rerun_of']}." if prev else ""),
             "",
             "| # | Query | Status | Engine time (ms) | Total time (ms) | Data scanned | Rows | Error or reason |",
             "|---|---|---|---|---|---|---|---|"]
    for n, r in enumerate(records, 1):
        status = r["state"] or "Skipped"
        if r.get("explain_only") and r["state"]:
            status += " (EXPLAIN only)"
        rows = row_count_text(r)
        lines.append(f"| {n} | {md_cell(r.get('display') or r['name'])} | {status} | {fmt_int(r.get('engine_ms'))} | "
                     f"{fmt_int(r.get('total_ms'))} | {fmt_bytes(r.get('scanned'))} | {rows} | "
                     f"{md_cell(clip(r.get('error') or r.get('skip') or r.get('results_error') or '', 140))} |")
    if any(r.get("reused") for r in records):
        lines.append("")
        lines.append("Some results were reused from an earlier run (Athena query result reuse); their times are not comparable.")
    with open(path + ".md", "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    head = 3 + PRINT_ROWS  # summary line, blank line, table header and separator, then rows
    shown = lines[: head + 1]
    if len(records) > PRINT_ROWS:
        shown.append(f"| … | {len(records) - PRINT_ROWS:,} more queries: see {path}.md | | | | | | |")
        shown += [ln for ln in lines[head + 1:] if not ln.startswith("|")]
    else:
        shown = lines
    print("\n".join(shown))
    print("")
    print("WRITTEN:")
    print(f"  {path}.json  (status, times, and the first {a.preview_rows} rows of each result)")
    print(f"  {path}.md")
    if stop:
        print(f"STOPPED: {stop}. Queries not started or not read are marked in the table; fix the cause and run "
              f"the same command again with --rerun {label} to run only those queries.")
        sys.exit(2)
    return {"run": path + ".json"}


def fmt_int(v):
    return "" if v is None else f"{int(v):,}"


def fmt_bytes(v):
    if v is None:
        return ""
    v = float(v)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if v < 1024 or unit == "TB":
            return f"{v:.0f} {unit}" if unit == "B" else f"{v:.1f} {unit}"
        v /= 1024


# --------------------------------------------------------------------------- validations

def cmd_validations(a):
    out = os.path.abspath(a.out)
    folder = os.path.join(out, "validations")
    if not os.path.isdir(folder):
        fail(f"{folder} not found: write the manage_translations 'get' responses there first")
    recs = {}
    for name in sorted(os.listdir(folder)):
        if name.endswith(".jsonl"):
            for line in open(os.path.join(folder, name), encoding="utf-8"):
                if line.strip():
                    d = json.loads(line)
                    if d.get("file"):
                        recs[d["file"]] = d
    if a.only:
        recs = {k: v for k, v in recs.items() if k in set(a.only)}
    lines = [f"Validation results: {len(recs)} queries", "",
             "| Query | Validation | Confidence (final) | Data quality | Attempts | Translation ID |",
             "|---|---|---|---|---|---|"]
    cases = []
    for f, d in recs.items():
        if d.get("error"):
            lines.append(f"| {md_cell(f)} | Error: {md_cell(clip(d.get('message') or str(d.get('error')), 80))} | | | | |")
            continue
        attempts = d.get("validation_attempts") or []
        conf = canon(d.get("confidence"))
        lines.append(f"| {md_cell(f)} | {d.get('validation_status')} | {LABEL.get(conf, conf or 'N/A')} | "
                     f"{d.get('data_quality_status')} | {len(attempts)} | {d.get('compatibility_id')} |")
        last_ok = [x for x in attempts if x.get("status") == "SUCCEEDED" and x.get("target_query_execution_id")]
        target = (last_ok[-1]["target_query_execution_id"] if last_ok else d.get("target_query_execution_id"))
        if d.get("source_query_execution_id") or target:
            cases.append({"name": f, "v3": d.get("source_query_execution_id"), "translated": target})
    for f, d in recs.items():
        if d.get("error"):
            continue
        lines += ["", f"### {f}", "",
                  f"Validation: {d.get('validation_status')}. Translation status: {d.get('translation_status')}. "
                  f"Workgroup the translated query ran on: {d.get('target_validation_workgroup') or '—'}.",
                  f"Athena engine version 3 baseline execution: {d.get('source_query_execution_id') or '—'}", "",
                  "| Attempt | Status | Target query execution | Error |", "|---|---|---|---|"]
        attempts = d.get("validation_attempts") or []
        if not attempts:
            lines.append("| — | no attempts recorded | — | — |")
        for x in attempts:
            lines.append(f"| {x.get('attempt')} | {x.get('status')} | {x.get('target_query_execution_id') or '—'} | "
                         f"{md_cell(clip(x.get('error_message') or '', 160)) or '—'} |")
        lines.append("")
        lines.append(f"Data quality: {d.get('data_quality_status')}. "
                     f"Passed: {', '.join(d.get('data_quality_checks_success') or []) or 'none'}. "
                     f"Passed with a tolerated difference: {', '.join(d.get('data_quality_checks_warning') or []) or 'none'}. "
                     f"Failed: {', '.join(d.get('data_quality_checks_failed') or []) or 'none'}. "
                     f"Skipped: {', '.join(d.get('data_quality_checks_skipped') or []) or 'none'}"
                     + (f" ({d.get('data_quality_skip_reason')})" if d.get("data_quality_skip_reason") else "") + ".")
        for title, key in (("Warnings", "data_quality_warning_list"), ("Errors", "data_quality_error_list")):
            items = list(d.get(key) or [])
            if key == "data_quality_error_list" and d.get("error_message"):
                items.append(d["error_message"])
            lines.append(f"{title}: " + ("none" if not items else ""))
            for it in items:
                lines.append(f"- {it}")
        changes = d.get("query_changes") or []
        if changes:
            lines.append("Changes: " + "; ".join(changes))
    lines += ["", "Validation compared the two engines' results for this run only. Review the translated "
              "query and test it before you use it in production."]
    path = unique_path(os.path.join(out, f"validations-{now_stamp()}.md"))
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    cpath = unique_path(os.path.join(out, f"cases-{now_stamp()}.json"))
    with open(cpath, "w") as fh:
        json.dump(cases, fh, indent=1)
    print("\n".join(lines))
    print("")
    print("WRITTEN:")
    print(f"  {path}")
    print(f"  {cpath}  (Athena engine version 3 baseline and translated executions, for compare --cases)")
    return {"cases": cpath}


# --------------------------------------------------------------------------- compare

def same_shape(base, other):
    """The checks the migration agent's validation makes on result metadata, in its order: both ran, the column
    count, the column names (exact, by position), the row count. Values are not compared, and neither are
    column types (each engine names them its own way; validation judges them)."""
    if not base or base.get("state") != "SUCCEEDED":
        return "no Athena engine version 3 result to compare"
    if not other or other.get("state") is None:
        return "not run"
    if other.get("state") != "SUCCEEDED":
        return "No: did not succeed"
    if base.get("columns") is None or other.get("columns") is None:
        return "unknown (columns not read)"
    bc, oc = base["columns"], other["columns"]
    if len(bc) != len(oc):
        return f"No: {len(bc)} vs {len(oc)} columns"
    for n, (x, y) in enumerate(zip(bc, oc), 1):
        if x != y:
            return f"No: column {n} is named {x!r} on Athena engine version 3 and {y!r} on DuckDB"
    names = f"the same {len(bc)} column names"
    rnd = base.get("random_functions")
    if rnd is None:
        rnd = random_functions(base.get("query"))
    if rnd:
        return f"Yes: {names}; row count not compared ({', '.join(rnd)} can return other rows on every run)"
    rb, ro = base.get("output_rows"), other.get("output_rows")
    if rb is None or ro is None:
        return f"{names}; row count not available"
    if rb != ro:
        return f"No: {rb:,} vs {ro:,} rows"
    return f"Yes: {names} and the same row count ({rb:,})"


def exec_record(aws, qid, rows_limit, preview_rows):
    rec = {"id": qid}
    try:
        qe = aws.athena("get-query-execution", "--query-execution-id", qid)["QueryExecution"]
    except AwsError as e:
        rec.update(state="UNKNOWN", error=str(e))
        return rec
    st = qe.get("Status") or {}
    stats = qe.get("Statistics") or {}
    rec.update(state=st.get("State"), workgroup=qe.get("WorkGroup"),
               engine=(qe.get("EngineVersion") or {}).get("EffectiveEngineVersion"),
               error=(st.get("AthenaError") or {}).get("ErrorMessage") or st.get("StateChangeReason"),
               engine_ms=stats.get("EngineExecutionTimeInMillis"), total_ms=stats.get("TotalExecutionTimeInMillis"),
               scanned=stats.get("DataScannedInBytes"), statement_type=qe.get("StatementType"),
               query=qe.get("Query"))
    if rec["state"] == "SUCCEEDED":
        try:
            cols, rows, complete = fetch_rows_retry(aws, qid, rows_limit, rec.get("statement_type"))
            rec.update(columns=[c[0] for c in cols], column_types=[c[1] for c in cols], rows_fetched=len(rows),
                       complete=complete, preview=rows[:preview_rows])
        except AwsError as e:
            rec["results_error"] = str(e)
        rec["output_rows"] = output_rows(aws, qid, rec)
        rec["random_functions"] = random_functions(rec.get("query"))
    return rec


def run_file(out, value):
    """A run JSON path, or a run label: the newest runs/<label>-<stamp>.json in out."""
    if os.path.isfile(value):
        return value
    # <label>-<stamp>.json, or <label>-<stamp>-<k>.json for a later run in the same second (unique_stem).
    rx = re.compile(re.escape(value) + r"-(\d{8}-\d{6})(?:-(\d+))?\.json$")
    runs = os.path.join(out, "runs")
    found = []
    for n in os.listdir(runs) if os.path.isdir(runs) else []:
        m = rx.match(n)
        if m:
            found.append(((m.group(1), int(m.group(2) or 1)), n))
    if not found:
        fail(f"{value}: no such run file, and no run with that label in {runs}")
    return os.path.join(runs, max(found)[1])


def cmd_compare(a):
    cases = {}
    order = []
    displays = {}
    out = os.path.abspath(a.out)
    if a.cases:
        aws = Aws(a.region, a.profile)
        for entry in json.load(open(a.cases)):
            name = entry["name"]
            if a.only and name not in a.only:
                continue
            if name not in cases:
                order.append(name)
            if entry.get("display"):
                displays[name] = entry["display"]
            c = cases.setdefault(name, {})
            for key in ("v3", "duckdb", "translated"):
                if entry.get(key):
                    c[key] = exec_record(aws, entry[key], a.compare_rows, a.preview_rows)
    for path, key in ((a.v3_run, "v3"), (a.duckdb_run, "duckdb"), (a.translated_run, "translated")):
        if not path:
            continue
        for q in json.load(open(run_file(out, path)))["queries"]:
            name = q["name"]
            if a.only and name not in a.only:
                continue
            if name not in cases:
                order.append(name)
            cases.setdefault(name, {}).setdefault(key, q)
    if not order:
        fail("nothing to compare")
    private_folder(out)
    os.makedirs(os.path.join(out, "comparisons"), exist_ok=True)

    def cell(r, base, expected):
        if not r:
            return "—"
        if r.get("skip"):
            return "skipped: " + md_cell(clip(r["skip"], 60))
        # Athena engine version 3 and DuckDB runs can share one workgroup (engine override), so check the engine each one ran on.
        wrong = (f"ran on {r['engine']}, not {expected}; "
                 if r.get("engine") and r["engine"] != expected else "")
        if r.get("explain_only"):
            wrong = "EXPLAIN only; " + wrong
        if r.get("inner_select"):  # run files written before write statements ran as EXPLAIN
            wrong = "inner SELECT only; " + wrong
        if r.get("state") != "SUCCEEDED":
            return f"{wrong}{r.get('state')}: {md_cell(clip(r.get('error') or '', 90))}"
        if r.get("explain_only"):
            return f"{wrong}SUCCEEDED (query plan, not compared), {fmt_int(r.get('engine_ms'))} ms"
        txt = f"{wrong}SUCCEEDED, {row_count_text(r) or '?'} rows, {fmt_int(r.get('engine_ms'))} ms"
        if base is not None:
            txt += f"; same shape as Athena engine version 3: {same_shape(base, r)}"
        return txt

    lines = ["# Athena engine version 3 baseline vs DuckDB", "",
             "Case 1: the original query on Athena engine version 3. Case 2: the original query, not "
             "translated, on DuckDB. Case 3: the translated query on DuckDB. Times are "
             "engine execution times. — means not run, or not needed (a query that needs no translation "
             "has no separate translated run).", "",
             "| Query | 1. Athena engine version 3 baseline | 2. DuckDB, not translated | 3. DuckDB, translated |",
             "|---|---|---|---|"]
    for n in order:
        c = cases[n]
        shown = next((r.get("display") for r in c.values() if isinstance(r, dict) and r.get("display")), None) \
            or displays.get(n) or n
        lines.append(f"| {md_cell(shown)} | {cell(c.get('v3'), None, ENGINES[0])} | {cell(c.get('duckdb'), c.get('v3'), ENGINES[1])} | "
                     f"{cell(c.get('translated'), c.get('v3'), ENGINES[1])} |")
    summary_len = len(lines)
    for n in order:
        c = cases[n]
        lines += ["", f"## {n}", ""]
        for title, key in (("1. Athena engine version 3 baseline", "v3"), ("2. DuckDB, not translated", "duckdb"),
                           ("3. DuckDB, translated", "translated")):
            r = c.get(key)
            lines.append(f"**{title}**" + (f" (execution {r.get('id')}, {r.get('engine') or '?'})" if r and r.get("id") else "")
                         + f": {cell(r, None if key == 'v3' else c.get('v3'), ENGINES[0] if key == 'v3' else ENGINES[1])}")
            if r and r.get("state") == "SUCCEEDED" and r.get("column_types"):
                lines += ["", "Column types: " + ", ".join(
                    f"{md_cell(str(c))} {md_cell(str(t))}" for c, t in zip(r.get("columns") or [], r["column_types"]))]
            if r and r.get("state") == "SUCCEEDED" and r.get("preview") is not None:
                cols = r.get("columns") or []
                lines += ["", "| " + " | ".join(md_cell(str(x)) for x in cols) + " |", "|" + "---|" * len(cols)]
                for row in r["preview"]:
                    lines.append("| " + " | ".join(md_cell("NULL" if v is None else str(v)) for v in row) + " |")
            lines.append("")
    lines.append("'Same shape as Athena engine version 3' makes the checks the migration agent's validation makes on "
                 "result metadata: both queries ran, the same number of columns, the same column names, and the same "
                 "row count (from Athena's runtime statistics). It does not compare values or column types; the "
                 "first rows of each result are shown side by side. For the migration agent's own verdict, validate "
                 "the query (references/translate-and-validate.md).")
    path = unique_path(os.path.join(out, "comparisons", f"compare-{now_stamp()}.md"))
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    print("\n".join(lines[:summary_len]))
    print("")
    print(f"WRITTEN: {path}  (the table above, and the first {a.preview_rows} rows of each result)")


# --------------------------------------------------------------------------- translate (migration agent over MCP)

MCP_PROTOCOL = "2025-03-26"
# translate starts the command of an MCP server entry with the user's environment and AWS credentials, so by
# default it reads only the user's own configuration files. A project-level file (which a cloned repository
# can ship) is used only when the user names it with --mcp-config.
MCP_CONFIGS = ["~/.kiro/settings/mcp.json", "~/.claude.json"]
PROJECT_MCP_CONFIGS = [".kiro/settings/mcp.json", ".mcp.json", "mcp.json"]
THROTTLE_CODES = {"CONCURRENCY_LIMIT_EXCEEDED", "THROTTLING", "THROTTLING_EXCEPTION"}
RETRY_CODES = THROTTLE_CODES | {"INTERNAL_SERVICE_EXCEPTION"}
THROTTLE_TEXT = ("429", "too many requests", "rate exceeded", "throttl")
BUSY_TEXT = ("server returned an error response", "unknown tool")
PER_QUERY_CODES = ("INVALID_INPUT_EXCEPTION", "VALIDATION_EXCEPTION")
NOT_ENROLLED = "not yet supported by the sql mcp"
PENDING = {"IN_PROGRESS", "STARTED"}
MIN_START_CONCURRENCY = 16
MAX_CONCURRENCY = 100
# Default number of MCP server processes (sessions) that translate starts; --sessions changes it.
DEFAULT_SESSIONS = 16
BACKOFF_BASE, BACKOFF_CAP = 1.0, 30.0
PROBE_TRIES = 3  # tries of the account probe (manage_translations list) before translate gives up
RECOVER_PAGES = 3


class McpError(Exception):
    """kind: throttle, busy, retry, timeout, transport, fatal (stop the run) or error (final for the file)."""

    def __init__(self, kind, message):
        super().__init__(message)
        self.kind = kind


def error_kind(message):
    """Classify a tool or JSON-RPC error message: tool errors read '<CODE>: <text>'."""
    head = message.split(":", 1)[0].strip()
    low = message.lower()
    if NOT_ENROLLED in low or credential_problem(message):
        return "fatal"
    if re.fullmatch(r"[A-Z_]+", head):
        return "throttle" if head in THROTTLE_CODES else "retry" if head in RETRY_CODES else "error"
    if any(t in low for t in THROTTLE_TEXT):
        return "throttle"
    return "busy" if any(t in low for t in BUSY_TEXT) else "error"


def tool_body(result):
    """The JSON object a tools/call result carries; raises McpError for a tool error."""
    texts = [c.get("text", "") for c in result.get("content") or [] if c.get("type") == "text"]
    body = result.get("structuredContent")
    if body is None:
        for t in texts:
            try:
                body = json.loads(t)
                break
            except ValueError:
                pass
    if isinstance(body, dict) and list(body) == ["result"] and isinstance(body["result"], dict):
        body = body["result"]
    if result.get("isError") or not isinstance(body, dict):
        msg = (body.get("message") if isinstance(body, dict) else None) or " ".join(texts) or "tool call failed"
        raise McpError(error_kind(msg), msg)
    if body.get("error"):
        msg = str(body.get("message") or body.get("error"))
        raise McpError(error_kind(msg), msg)
    return body


DEFAULT_SERVER = "athena-migration"
UPGRADE_AGENT_PATH = "/sql-migration/mcp"


def migration_agent_servers(servers):
    """Names of the enabled servers in one MCP configuration that point at the migration agent endpoint."""
    found = []
    for name, cfg in servers.items():
        if not isinstance(cfg, dict) or cfg.get("disabled"):
            continue
        text = " ".join(str(x) for x in [cfg.get("command"), cfg.get("url")] + list(cfg.get("args") or []))
        if UPGRADE_AGENT_PATH in text:
            found.append(name)
    return found


def mcp_command(a):
    """(command, env, config path) of the migration agent server in the user's MCP configuration.

    With --server, that server. Without it: a server named athena-migration, or else the one
    enabled server whose endpoint is the migration agent (.../sql-migration/mcp). Several such
    servers stop the run: pass --server with the name of the one to use.
    """
    paths = [a.mcp_config] if a.mcp_config else MCP_CONFIGS
    for p in paths:
        p = os.path.abspath(os.path.expanduser(p))
        if not os.path.exists(p):
            continue
        try:
            servers = json.load(open(p)).get("mcpServers") or {}
        except ValueError as e:
            fail(f"{p} is not valid JSON ({e})")
        name = a.server
        if not name:
            if DEFAULT_SERVER in servers:
                name = DEFAULT_SERVER
            else:
                found = migration_agent_servers(servers)
                if len(found) > 1:
                    fail(f"{p} has several MCP servers for the migration agent ({', '.join(found)}); pass "
                         "--server with the name of the server whose translate_query tool you use")
                name = found[0] if found else None
        if name and name in servers:
            cfg = servers[name]
            if cfg.get("type", "stdio") != "stdio" or not cfg.get("command"):
                fail(f"server '{name}' in {p} is not a stdio server with a command")
            a.server = name
            env = dict(os.environ)
            env.update({k: os.path.expandvars(str(v)) for k, v in (cfg.get("env") or {}).items()})
            return [cfg["command"]] + [str(x) for x in cfg.get("args") or []], env, p
    want = f"'{a.server}'" if a.server else f"'{DEFAULT_SERVER}' or one with {UPGRADE_AGENT_PATH} in its endpoint"
    local = [p for p in PROJECT_MCP_CONFIGS if not a.mcp_config and os.path.exists(p)]
    hint = (f" A project-level configuration is not read unless you name it, because its command would run with "
            f"your AWS credentials: if you trust {local[0]}, pass --mcp-config {local[0]}." if local else "")
    fail(f"no MCP server {want} in {', '.join(paths)}; pass --mcp-config and --server.{hint}")


class McpSession:
    """One MCP server process over stdio, with many JSON-RPC requests in flight."""

    def __init__(self, cmd, env, timeout):
        self.cmd, self.env, self.timeout = cmd, env, timeout
        self.pending, self.next_id, self.dead = {}, 0, False
        self.err = collections.deque(maxlen=20)

    async def start(self):
        self.proc = await asyncio.create_subprocess_exec(
            *self.cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env=self.env, limit=64 * 1024 * 1024, start_new_session=True)
        self.tasks = [asyncio.ensure_future(self._read()), asyncio.ensure_future(self._stderr())]
        await self.request("initialize", {"protocolVersion": MCP_PROTOCOL, "capabilities": {},
                                          "clientInfo": {"name": "readiness.py", "version": "1"}}, self.timeout)
        await self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def tail(self):
        return clip(" | ".join(self.err), 300)

    async def _send(self, msg):
        try:
            self.proc.stdin.write((json.dumps(msg) + "\n").encode("utf-8"))
            await self.proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as e:
            self.dead = True
            raise McpError("transport", f"MCP server stopped ({e}): {self.tail()}")

    async def _read(self):
        try:
            while True:
                line = await self.proc.stdout.readline()
                if not line:
                    break
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if "method" in msg:  # a request or notification from the server
                    if msg.get("method") == "ping" and "id" in msg:
                        await self._send({"jsonrpc": "2.0", "id": msg["id"], "result": {}})
                    continue
                fut = self.pending.pop(msg.get("id"), None)
                if fut and not fut.done():
                    fut.set_result(msg)
        except (McpError, ValueError, asyncio.LimitOverrunError) as e:
            self.err.append(f"read failed: {e}")
        finally:
            self.dead = True
            for fut in self.pending.values():
                if not fut.done():
                    fut.set_exception(McpError("transport", f"MCP server stopped: {self.tail()}"))
            self.pending.clear()

    async def _stderr(self):
        while True:
            line = await self.proc.stderr.readline()
            if not line:
                return
            self.err.append(line.decode("utf-8", "replace").rstrip())

    async def request(self, method, params, timeout):
        if self.dead:
            raise McpError("transport", f"MCP server stopped: {self.tail()}")
        self.next_id += 1
        rid = self.next_id
        fut = asyncio.get_running_loop().create_future()
        self.pending[rid] = fut
        await self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        try:
            msg = await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            self.pending.pop(rid, None)
            raise McpError("timeout", f"no response from the MCP server in {timeout} s")
        if "error" in msg:
            text = json.dumps(msg["error"], ensure_ascii=False)
            raise McpError(error_kind(text), text)
        return msg.get("result") or {}

    async def close(self):
        """Close stdin, then stop the server's process group: uvx starts the proxy as a child,
        and a child left holding the pipes would make wait() hang."""
        try:
            self.proc.stdin.close()
            await asyncio.wait_for(self.proc.wait(), 2)
        except (asyncio.TimeoutError, OSError):
            # Windows has no SIGKILL (and no killpg: the except below falls back to proc.kill()).
            for sig in (signal.SIGTERM, getattr(signal, "SIGKILL", signal.SIGTERM)):
                try:
                    os.killpg(self.proc.pid, sig)
                except (OSError, AttributeError):
                    if self.proc.returncode is None:
                        self.proc.kill()
                try:
                    await asyncio.wait_for(self.proc.wait(), 3)
                    break
                except asyncio.TimeoutError:
                    pass
        for t in self.tasks:
            t.cancel()
        transport = getattr(self.proc, "_transport", None)  # shortcut: avoids a warning at exit on Python 3.7/3.8
        if transport is not None:
            transport.close()


class McpClient:
    """A few MCP sessions; each call goes to the least busy one, and a stopped one is restarted."""

    def __init__(self, cmd, env, timeout, sessions, max_restarts=3):
        self.cmd, self.env, self.timeout = cmd, env, timeout
        self.n, self.restarts, self.max_restarts = sessions, 0, max_restarts
        self.sessions = []

    async def _new(self):
        s = McpSession(self.cmd, self.env, self.timeout)
        try:
            await s.start()
        except (McpError, OSError) as e:
            if getattr(s, "proc", None):
                await s.close()
            raise McpError("fatal", f"could not start the MCP server ({' '.join(self.cmd[:2])} ...): {e}")
        return s

    async def start(self):
        self.lock = asyncio.Lock()
        results = await asyncio.gather(*(self._new() for _ in range(self.n)), return_exceptions=True)
        self.sessions = [r for r in results if not isinstance(r, BaseException)]
        failed = [r for r in results if isinstance(r, BaseException)]
        if failed:
            await self.close()
            raise failed[0]

    async def call_tool(self, name, arguments, timeout):
        s = min(self.sessions, key=lambda x: (x.dead, len(x.pending)))
        if s.dead:
            async with self.lock:
                if s.dead and s in self.sessions:
                    if self.restarts >= self.max_restarts:
                        raise McpError("fatal", f"the MCP server stopped {self.restarts + 1} times: {s.tail()}")
                    self.restarts += 1
                    await s.close()
                    self.sessions[self.sessions.index(s)] = await self._new()
            s = min(self.sessions, key=lambda x: (x.dead, len(x.pending)))
        return tool_body(await s.request("tools/call", {"name": name, "arguments": arguments}, timeout))

    async def close(self):
        for s in self.sessions:
            await s.close()


class Limiter:
    """Calls in flight: halved once per throttle wave, +5 after 20 calls in a row without one."""

    def __init__(self, start, ceiling, log):
        self.limit, self.ceiling, self.log = start, ceiling, log
        self.inflight, self.epoch, self.streak = 0, 0, 0
        self.cond = asyncio.Condition()

    async def acquire(self):
        async with self.cond:
            await self.cond.wait_for(lambda: self.inflight < self.limit)
            self.inflight += 1
            return self.epoch

    async def release(self, epoch, outcome, why=""):
        async with self.cond:
            self.inflight -= 1
            if outcome == "throttle":
                self.streak = 0
                if epoch == self.epoch and self.limit > 1:  # one decrease per wave of throttles
                    old, self.limit = self.limit, max(1, self.limit // 2)
                    self.epoch += 1
                    self.log(f"CONCURRENCY {old} -> {self.limit}: the service throttled a call ({clip(why, 120)})")
            elif outcome == "ok":
                self.streak += 1
                if self.streak >= 20 and self.limit < self.ceiling:
                    old, self.limit, self.streak = self.limit, min(self.ceiling, self.limit + 5), 0
                    self.log(f"CONCURRENCY {old} -> {self.limit}: 20 calls in a row without throttling")
            self.cond.notify_all()


def read_source(path):
    """(raw bytes, text or None, reason it is not sent or None)."""
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except OSError as e:
        return b"", None, f"cannot read the file ({e.strerror})"
    try:
        sql = raw.decode("utf-8")  # bytes as-is: no newline translation, BOM kept
    except UnicodeDecodeError:
        return raw, None, "not UTF-8 text, so it cannot be sent unchanged"
    return raw, sql, check_sql(sql)[1]


def is_pending(rec):
    return rec.get("translation_status") in PENDING or rec.get("validation_status") in PENDING


def created_epoch(rec):
    """created_at as epoch seconds, or None. Python 3.9 and 3.10 fromisoformat reject a trailing Z and a
    fraction that is not 3 or 6 digits, so both are normalised first."""
    raw = str(rec.get("created_at")).strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    raw = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], raw, count=1)
    try:
        d = datetime.datetime.fromisoformat(raw)
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=datetime.timezone.utc)
    return d.timestamp()


class TranslateRun:
    def __init__(self, a, client, validate):
        self.a, self.client, self.validate = a, client, validate
        self.stop = None
        self.retries = self.throttled = 0
        self.lost = []  # (record, sql) whose response never came back
        # A validation call starts real Athena queries, so validations never ramp above --concurrency (5 by
        # default); translations ramp up to MAX_CONCURRENCY.
        self.limiter = Limiter(a.concurrency, a.concurrency if validate else MAX_CONCURRENCY, self.log)
        self.poll_sem = asyncio.Semaphore(20)
        # The limiter covers only the translate_query call, and a validation returns IN_PROGRESS at once while
        # its Athena queries keep running. So a validation also holds one of these slots from its start until
        # its result settles: at most --concurrency validations run at a time.
        self.running = asyncio.Semaphore(a.concurrency) if validate else None
        self.in_progress = self.most_in_progress = 0
        self.same = SameError()

    def log(self, line):
        print(line, flush=True)

    def tool_args(self, job, sql):
        args = {"source_query": sql, "source_dialect": "AthenaV3", "target_dialect": "DuckDB",
                "mode": self.a.mode}
        if self.a.kms_arn:
            args["kms_arn"] = self.a.kms_arn
        if self.validate:
            cfg = {"athena_v3_workgroup": self.a.workgroup, "database": job.get("database"),
                   "catalog": job.get("catalog"), "result_location_path": self.a.result_location}
            args["config"] = {k: v for k, v in cfg.items() if v}
            if self.a.target_workgroup:
                args["target_workgroup"] = self.a.target_workgroup
        return args

    async def get(self, cid):
        async with self.poll_sem:
            return await self.client.call_tool(
                "manage_translations", {"operation": "get", "compatibility_id": cid}, self.a.timeout)

    async def poll(self, body):
        """manage_translations get until the record settles or the ceiling is reached."""
        delay, cap = (5.0, 60.0) if self.validate else (2.0, 30.0)
        deadline = time.monotonic() + self.a.poll_ceiling
        last = body
        while True:
            if time.monotonic() + delay > deadline:
                return dict(last, still_in_progress=True)
            await asyncio.sleep(delay)
            try:
                g = await self.get(body["compatibility_id"])
            except McpError as e:
                if e.kind not in ("throttle", "busy", "retry", "timeout", "transport"):
                    return dict(last, poll_error=f"manage_translations get: {e}", still_in_progress=True)
                g = None
            if g is not None:
                last = g
                if not is_pending(g):
                    return g
            delay = min(cap, delay * 2)

    async def one(self, job):
        rec = {"file": job["name"]}
        raw, sql, reason = read_source(job["path"])
        rec["source_sha256"] = hashlib.sha256(raw).hexdigest()
        if reason or self.stop:
            rec["error"] = f"not sent: {reason or self.stop}"
            if reason:
                rec["skipped"] = True  # empty, too large, several statements or not UTF-8: never sent
            else:
                rec["not_sent"] = True
            return rec
        if self.running is None:
            return await self.send(job, rec, sql)
        async with self.running:
            self.in_progress += 1
            self.most_in_progress = max(self.most_in_progress, self.in_progress)
            try:
                return await self.send(job, rec, sql)
            finally:
                self.in_progress -= 1

    async def send(self, job, rec, sql):
        """translate_query for one file, with retries, then manage_translations get until it settles."""
        body, err, n, t0 = None, None, 0, time.monotonic()
        if job.get("compatibility_id"):  # a validation still running from an earlier run
            body = {"compatibility_id": job["compatibility_id"], "translation_status": "IN_PROGRESS"}
        # "busy" (the proxy's "Server returned an error response") is not retried for a validation: the
        # validation may have started, and a second call would start another one.
        retryable = ("throttle", "retry") if self.validate else ("throttle", "busy", "retry", "timeout", "transport")
        while body is None and n < self.a.attempts and not self.stop:
            n += 1
            epoch = await self.limiter.acquire()
            if self.stop:
                await self.limiter.release(epoch, "skip")
                n -= 1
                break
            outcome, t0 = "error", time.monotonic()
            try:
                body = await self.client.call_tool("translate_query", self.tool_args(job, sql), self.a.timeout)
                outcome = "ok"
            except McpError as e:
                err = e
                outcome = "throttle" if e.kind in ("throttle", "busy") else "error"
            finally:
                await self.limiter.release(epoch, outcome, str(err) if err else "")
            if body is not None:
                break
            if err.kind in ("throttle", "busy"):
                self.throttled += 1
            if err.kind == "fatal":
                self.stop = (f"the AWS credentials expired or are not valid: {clip(str(err), 200)}"
                             if credential_problem(err) else str(err))
                break
            if err.kind not in retryable or n >= self.a.attempts:
                break
            self.retries += 1
            await asyncio.sleep(random.uniform(0, min(BACKOFF_CAP, BACKOFF_BASE * 2 ** (n - 1))))
        rec["attempts"] = n
        if body is None:
            rec["error"] = str(err) if err else f"not sent: {self.stop}"
            if not err:
                rec["not_sent"] = True
            if err and err.kind in ("timeout", "transport"):
                self.lost.append((rec, sql))
            if (err and err.kind != "fatal" and not str(err).startswith(PER_QUERY_CODES)
                    and self.same.failed(err) and not self.stop):
                self.stop = f"the same error for {self.same.count} files in a row: {clip(str(err), 200)}"
            return rec
        self.same.ok()
        rec["call_ms"] = int((time.monotonic() - t0) * 1000)
        if self.validate or is_pending(body):
            body = await self.poll(body)
        rec.update({k: v for k, v in body.items() if k != "file"})
        return rec

    async def recover(self, since):
        """Results of calls whose response was lost: newest translations first, matched by exact text."""
        want = {}
        for rec, sql in self.lost:
            want.setdefault(sql, []).append(rec)
        token, found = None, 0
        for _ in range(RECOVER_PAGES):
            if not want:
                break
            args = {"operation": "list", "max_results": 100}
            if token:
                args["next_token"] = token
            try:
                page = await self.client.call_tool("manage_translations", args, self.a.timeout)
            except McpError as e:
                self.log(f"RECOVERY stopped: manage_translations list: {clip(str(e), 200)}")
                break
            ids = [t.get("compatibility_id") for t in page.get("translations") or [] if t.get("compatibility_id")]
            gets = await asyncio.gather(*(self.get(i) for i in ids), return_exceptions=True)
            older = False
            for g in gets:
                if not isinstance(g, dict):
                    continue
                c = created_epoch(g)
                if c is not None and c < since:
                    older = True
                    continue
                recs = want.get(g.get("original_query"))
                if recs:
                    rec = recs.pop(0)
                    if not recs:
                        del want[g["original_query"]]
                    rec.pop("error", None)
                    rec.update({k: v for k, v in g.items() if k not in ("file", "operation")}, recovered=True)
                    found += 1
            token = page.get("next_token")
            if older or not page.get("has_more") or not token:
                break
        if self.lost:
            self.log(f"RECOVERY: {found} of {len(self.lost)} lost responses found with manage_translations")


def translate_jobs(a, out):
    if a.files or a.from_report or a.selection:
        a.translated = False
        jobs = gather_jobs(a)
    else:
        inv_path = os.path.join(out, "inventory.json")
        if not os.path.exists(inv_path):
            fail(f"{inv_path} not found: run 'inventory' first, or give --files, --from-report or --selection")
        inv = json.load(open(inv_path))
        jobs = [{"name": f["file"], "path": os.path.join(inv["workspace"], f["file"]),
                 "database": a.database, "catalog": a.catalog} for f in inv["files"] if f["eligible"]]
        if a.only:
            jobs = [j for j in jobs if j["name"] in set(a.only)]
    seen, unique = set(), []
    for j in jobs:
        if j["name"] not in seen:
            seen.add(j["name"])
            unique.append(j)
    return unique


async def run_translate(a, jobs, folder, first_batch, validate, cmd, env):
    client = McpClient(cmd, env, a.timeout, min(a.sessions, len(jobs)))
    t_start, since = time.monotonic(), time.time() - 300
    await client.start()
    run = TranslateRun(a, client, validate)
    print(f"MCP server ready in {time.monotonic() - t_start:.1f} s ({len(client.sessions)} session(s)). "
          f"Starting {len(jobs)} files, {a.concurrency} calls at a time.", flush=True)
    batches = [jobs[i: i + a.batch_size] for i in range(0, len(jobs), a.batch_size)]
    tasks = [None] * len(batches)

    def launch(k):
        if k < len(batches) and tasks[k] is None:
            tasks[k] = [asyncio.ensure_future(run.one(j)) for j in batches[k]]

    done_files = failed = 0
    written = {}
    try:
        # The account probe is tried again on a throttle or a lost connection, like a file's call.
        account, probe_error = None, None
        for n in range(1, PROBE_TRIES + 1):
            try:
                probe = await client.call_tool("manage_translations", {"operation": "list", "max_results": 1},
                                               a.timeout)
                account, probe_error = probe.get("account_id"), None
                break
            except McpError as e:
                if e.kind == "fatal":
                    raise
                probe_error = e
                if e.kind not in ("throttle", "busy", "retry", "timeout", "transport") or n == PROBE_TRIES:
                    break
                await asyncio.sleep(random.uniform(0, min(BACKOFF_CAP, BACKOFF_BASE * 2 ** (n - 1))))
        print(f"Migration agent account: {account or 'not reported'}", flush=True)
        if a.account and account is None:
            # Not a mismatch: the account could not be read, so --account was not checked. Stop rather than guess.
            why = f"manage_translations list failed: {clip(str(probe_error), 200)}" if probe_error else \
                "manage_translations list did not report it"
            raise McpError("fatal", f"could not read the account the migration agent signs as ({why}), so it was not "
                                    f"checked against --account {a.account}. Nothing was sent; run the same command again.")
        if a.account and account != a.account:
            raise McpError("fatal", f"the migration agent signs as account {account}, not {a.account}: "
                                    "check the profile in the MCP configuration. Nothing was sent.")
        launch(0)
        launch(1)
        for k, batch in enumerate(batches):
            recs = list(await asyncio.gather(*tasks[k]))
            launch(k + 2)
            path = os.path.join(folder, f"batch-{first_batch + k:03d}.jsonl")
            write_jsonl(path, recs)  # checkpoint: a rerun keeps the files that have a result
            written[path] = recs
            done_files += len(recs)
            bad = sum(1 for r in recs if r.get("error") and not r.get("not_sent"))
            unsent = sum(1 for r in recs if r.get("not_sent"))
            failed += bad
            print(f"Batch {k + 1} of {len(batches)} (batch-{first_batch + k:03d}.jsonl): {len(recs)} files, "
                  f"{bad} failed" + (f", {unsent} not sent" if unsent else "") + f". Total {done_files} of {len(jobs)}, "
                  f"{run.retries} retries, {run.throttled} throttled, concurrency {run.limiter.limit}, "
                  f"{time.monotonic() - t_start:.1f} s", flush=True)
        if run.lost:
            await run.recover(since)
            lost_ids = {id(r) for r, _ in run.lost}
            for path, recs in written.items():
                if any(id(r) in lost_ids for r in recs):
                    write_jsonl(path, recs)
            failed = sum(1 for recs in written.values() for r in recs if r.get("error") and not r.get("not_sent"))
    finally:
        await client.close()
    if run.running is not None:
        print(f"Validations running at the same time: at most {run.most_in_progress} (limit {a.concurrency}).",
              flush=True)
    return {"seconds": time.monotonic() - t_start, "failed": failed, "retries": run.retries,
            "throttled": run.throttled, "concurrency": run.limiter.limit, "stop": run.stop}


def write_jsonl(path, recs):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        for r in recs:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def split_duplicates(todo, existing):
    """(jobs to send, [(job, file name whose result it gets)]): the same bytes are sent once."""
    done = {}
    for rec in existing.values():
        if rec.get("source_sha256") and not rec.get("error") and not is_pending(rec) and not rec.get("still_in_progress"):
            done.setdefault(rec["source_sha256"], rec["file"])
    first, send, copies = {}, [], []
    for j in todo:
        raw, sql, reason = read_source(j["path"])
        sha = hashlib.sha256(raw).hexdigest() if sql is not None and not reason else None
        if sha and sha in done:
            copies.append((j, done[sha]))
        elif sha and sha in first:
            copies.append((j, first[sha]))
        else:
            if sha:
                first[sha] = j["name"]
            send.append(j)
    return send, copies


def write_copies(copies, folder, first_batch, batch_size, recs):
    """One record per duplicate file: the result of the file with the same bytes, with duplicate_of."""
    out = []
    for j, src in copies:
        base = recs.get(src) or {}
        rec = {k: v for k, v in base.items() if k not in ("file", "attempts", "call_ms", "recovered")}
        rec.update(file=j["name"], duplicate_of=src, attempts=0)
        if not base or base.get("error") or is_pending(base) or base.get("still_in_progress"):
            rec = {"file": j["name"], "source_sha256": base.get("source_sha256"), "duplicate_of": src, "attempts": 0,
                   "error": f"not sent: same content as {src}, which has no result yet", "not_sent": True}
        out.append(rec)
    for k in range(0, len(out), batch_size):
        write_jsonl(os.path.join(folder, f"batch-{first_batch + k // batch_size:03d}.jsonl"), out[k: k + batch_size])


def cmd_translate(a):
    validate = a.mode == "TRANSLATION_AND_VALIDATION"
    if validate and not a.workgroup:
        fail("validation needs --workgroup (the Athena engine version 3 workgroup the user confirmed)")
    if a.concurrency is None:
        a.concurrency = 5 if validate else MIN_START_CONCURRENCY
    if not validate and a.concurrency < MIN_START_CONCURRENCY:
        fail(f"--concurrency must be at least {MIN_START_CONCURRENCY} for translation")
    a.concurrency = min(a.concurrency, MAX_CONCURRENCY)
    if a.sessions is None:
        a.sessions = DEFAULT_SESSIONS
        print(f"Connections to the migration agent: {a.sessions}. Set --sessions to change it.", flush=True)
    else:
        print(f"Connections to the migration agent: {a.sessions} (set by --sessions).", flush=True)
    if a.batch_size < 1 or a.attempts < 1 or a.sessions < 1 or a.concurrency < 1:
        fail("--batch-size, --attempts, --sessions, --concurrency must each be 1 or more")
    out = os.path.abspath(a.out)
    jobs = translate_jobs(a, out)
    sub = "validations" if validate else "translations"
    folder = os.path.join(private_folder(out), sub)
    os.makedirs(folder, exist_ok=True)
    existing, _ = load_records(out, sub)
    todo, kept = [], 0
    for j in jobs:
        rec = existing.get(j["name"])
        if rec and not rec.get("error") and not is_pending(rec) and not rec.get("still_in_progress"):
            kept += 1
            continue
        if validate and rec and rec.get("compatibility_id") and not rec.get("error"):
            j["compatibility_id"] = rec["compatibility_id"]  # poll it instead of starting it again
        todo.append(j)
    nums = [int(m.group(1)) for n in os.listdir(folder) for m in [re.match(r"batch-(\d+)\.jsonl$", n)] if m]
    first = max(nums, default=0) + 1
    send, copies = todo, []
    if not validate:
        send, copies = split_duplicates(todo, existing)
    print(f"{len(jobs)} files; {kept} already have a result in {sub}/ and are kept; {len(todo)} to "
          f"{'validate' if validate else 'translate'} in batches of {a.batch_size}.")
    if copies:
        print(f"{len(copies)} of them have the same content as another file and get its result; "
              f"{len(send)} distinct contents are sent.")
    if not todo:
        return
    s = {"seconds": 0.0, "retries": 0, "throttled": 0, "concurrency": a.concurrency, "stop": None}
    if send:
        cmd, env, cfg_path = mcp_command(a)
        print(f"MCP server: '{a.server}' from {cfg_path}: {' '.join(shlex.quote(x) for x in cmd)}")
        try:
            s = asyncio.run(run_translate(a, send, folder, first, validate, cmd, env))
        except McpError as e:
            fail(str(e))
    if copies:
        write_copies(copies, folder, first + -(-len(send) // a.batch_size), a.batch_size, load_records(out, sub)[0])
    recs, _ = load_records(out, sub)
    counts = collections.Counter(classify_record(recs.get(j["name"])) for j in todo)
    print(f"DONE: {len(todo)} files in {s['seconds']:.1f} s. " + ", ".join(
        f"{LABEL[k]} {counts[k]}" for k in CLASSES if counts[k]) +
        f". Retries {s['retries']}, throttled {s['throttled']}, concurrency at the end {s['concurrency']}.")
    if counts["NOT_SENT"]:
        print(f"NOT SENT: {counts['NOT_SENT']} files were not sent because the run stopped. They are not failures: "
              "fix the cause and run the same command again to send only them (files with a result are kept).")
    if validate:
        still = [j["name"] for j in todo if (recs.get(j["name"]) or {}).get("still_in_progress")]
        if still:
            print(f"STILL IN PROGRESS after {a.poll_ceiling} s: {', '.join(still)}")
    if s["stop"]:
        print(f"STOPPED: {s['stop']}")
        sys.exit(2)

# --------------------------------------------------------------------------- next steps

def without(argv, flag, takes_value=True):
    """argv without flag (and its value)."""
    res, skip = [], False
    for x in argv:
        if skip:
            skip = False
        elif x == flag:
            skip = takes_value
        elif not x.startswith(flag + "="):
            res.append(x)
    return res


def amount(n, unit):
    """'1 file', '2 files', '1 query', '6,140 queries'."""
    return f"{n:,} " + (unit if n == 1 else unit[:-1] + "ies" if unit.endswith("y") else unit + "s")


def class_steps(src, out, counts, wg, region, extra, unit="file"):
    """The three steps after a translation: (label, count, reference, [(when, args), ...]).

    src: how run finds the files of one class, e.g. ["--from-report", out, "--classification", cls].
    extra: flags every run gets (--database, --profile). A step with no files is left out.
    """
    def runs(cls, engine, label, translated=False):
        many = ["--sample", "<N>"] if counts.get(cls, 0) > SAMPLE_ASK else []
        args = ["run", *src(cls), *(["--translated"] if translated else []), "--workgroup", wg, "--engine", engine,
                *extra, *many, "--out", out, "--region", region, "--label", label]
        return [(None, args)]

    def size(cls):
        c = counts.get(cls, 0)
        if c > SAMPLE_ASK:
            return (f"{amount(c, unit)}; ask the user once how many to run, for example 100 or 1,000, and give "
                    "the same --sample <N> to each run, or replace --sample <N> with --all to run every one")
        return amount(c, unit)
    n, m, k = (counts.get(c, 0) for c in CLASSES[:3])
    steps = []
    if n:
        steps.append(("Compare no-translation files on both engines", size("NO_TRANSLATION_NEEDED"), "references/run-on-duckdb.md Steps R1 to R3",
                      runs("NO_TRANSLATION_NEEDED", ENGINES[1], "duckdb-ntn")
                      + runs("NO_TRANSLATION_NEEDED", ENGINES[0], "v3-ntn")
                      + [("then", ["compare", "--v3-run", "v3-ntn", "--duckdb-run", "duckdb-ntn", "--out", out])]))
    if m:
        steps.append(("Verify translated files on DuckDB", size("TRANSLATED_TO_TARGET_DIALECT"), "references/run-on-duckdb.md \"Compare engines\"",
                      runs("TRANSLATED_TO_TARGET_DIALECT", ENGINES[0], "v3-translated")
                      + runs("TRANSLATED_TO_TARGET_DIALECT", ENGINES[1], "duckdb-translated", translated=True)
                      + [("then", ["compare", "--v3-run", "v3-translated", "--translated-run", "duckdb-translated",
                                   "--out", out])]))
    if k:
        where = src("TRANSLATION_NEEDS_REVIEW")
        where = ["--selection", where[1]] if where[0] == "--selection" else ["--out", out]
        steps.append(("Explain the Needs review files", amount(k, unit), "references/workspace-readiness.md Step W4",
                      [("runs no query", ["reasons", *where])]))
    return steps


def workspace_counts(out):
    inv_path = os.path.join(out, "inventory.json")
    if not os.path.exists(inv_path):
        return {}
    with open(inv_path) as fh:
        files = [f["file"] for f in json.load(fh)["files"] if f.get("eligible")]
    recs, _ = load_records(out)
    return collections.Counter(classify_record(recs.get(f)) for f in files)


def next_steps(a, argv, ctx):
    """Print what comes next in the skill: the reference to read and the exact command for each step."""
    out = os.path.abspath(a.out) if getattr(a, "out", None) else None
    wg = getattr(a, "workgroup", None) or "<workgroup>"
    region = getattr(a, "region", None) or "<region>"
    prof = ["--profile", a.profile] if getattr(a, "profile", None) else []
    then, offers = None, []  # then: (reference, args) to run now; offers: (label, count, reference, [(when, args)])
    if a.cmd == "translate":
        if a.mode == "TRANSLATION_AND_VALIDATION":
            then = ("references/translate-and-validate.md Step V3", ["validations", "--out", out])
        elif os.path.exists(os.path.join(out, "inventory.json")):
            then = ("references/workspace-readiness.md Step W3", ["report", "--out", out])
    elif a.cmd == "report" and (a.summary_report or a.assessment_json):
        sr = a.summary_report or "<summary_report_path>"
        for label, cls in (("Compare no-translation files on both engines", "NO_TRANSLATION_NEEDED"),
                           ("Verify translated files on DuckDB", "TRANSLATED_TO_TARGET_DIALECT"),
                           ("Explain the Needs review files", "TRANSLATION_NEEDS_REVIEW")):
            if ctx.get("counts", {}).get(cls):
                offers.append((label, amount(ctx["counts"][cls], "query"), "references/assessment.md Phase 4",
                               [("pick the queries of one table; then follow the NEXT STEPS it prints",
                                 ["select", "--summary-report", sr, "--table", "<table>", "--classification", cls,
                                  "--out", out, "--region", region, *prof])]))
    elif a.cmd in ("report", "show"):
        offers = class_steps(lambda c: ["--from-report", out, "--classification", c], out, workspace_counts(out),
                             wg, region, ["--database", "<database>", *prof])
    elif a.cmd == "select":
        counts = collections.Counter(canon(q.get("confidence")) for q in ctx["queries"])
        offers = class_steps(lambda c: ["--selection", ctx["folder"], "--classification", c], out, counts,
                             wg, region, prof, unit="query")
    elif a.cmd == "run" and a.dry_run:
        parts = ["duckdb" if a.engine == ENGINES[1] else "v3",
                 "selection" if a.selection else SHORT.get(canon((a.classification or [""])[0]), "files")]
        label = a.label or "-".join(parts + (["translated"] if a.translated and "translated" not in parts else []))
        args = without(without(argv, "--dry-run", False), "--label") + ["--label", label]
        offers.append((f"Run them on {wg}", None, "references/run-on-duckdb.md Step R2", [(None, args)]))
    elif a.cmd == "run" and a.engine == ENGINES[1] and not a.translated:
        args = without(without(argv, "--engine"), "--label") + ["--engine", ENGINES[0], "--label",
                                                                 a.label.replace("duckdb", "v3") if a.label else "v3"]
        offers.append(("Run them on Athena engine version 3 too", None, "references/run-on-duckdb.md Step R3",
                       [(None, args)]))
        offers.append(("Compare the two runs", None, "references/run-on-duckdb.md Step R3, after the "
                       "Athena engine version 3 run",
                       [(None, ["compare", "--v3-run", "<runs/v3-....json>", "--duckdb-run", ctx["run"], "--out", out])]))
    elif a.cmd == "run" and a.engine == ENGINES[0]:
        offers.append(("Compare with the DuckDB run", None, "references/run-on-duckdb.md Step R3",
                       [(None, ["compare", "--v3-run", ctx["run"], "--duckdb-run", "<runs/duckdb-....json>",
                                "--out", out])]))
    elif a.cmd == "run":
        offers.append(("Compare the three cases", None, "references/run-on-duckdb.md \"Compare engines\"",
                       [(None, ["compare", "--translated-run", ctx["run"], "--v3-run", "<runs/v3-....json>",
                                "--duckdb-run", "<runs/duckdb-....json>", "--out", out])]))
    elif a.cmd == "validations":
        offers.append(("Compare the three cases", None, "references/run-on-duckdb.md \"Compare engines\" steps 1 to 3: "
                       f"run the untranslated queries on DuckDB, add their IDs as \"duckdb\" to {ctx['cases']} "
                       "in a new file, then compare",
                       [(None, ["compare", "--out", out, "--region", "<region>", "--cases",
                                "<cases file with duckdb IDs>"])]))
    if not then and not offers:
        return
    print("")
    if then:
        print(f"NEXT STEP (using-athena-duckdb-migration-agent skill): read {then[0]}, then run:")
        print(f"  {command_line(then[1])}")
        return
    print("\n".join(steps_text(offers, within_step=a.cmd == "run")))


def command_line(args):
    return " ".join(map(shlex.quote, SELF + args))


def steps_text(offers, within_step=False):
    """The NEXT STEPS block: one numbered step per offer, its commands as a), b), ... in order.

    within_step: printed after a run, which is part of a step the user already asked for.
    """
    if within_step:
        head = ("NEXT STEPS (using-athena-duckdb-migration-agent skill). The user already asked for this step: continue with "
                "the commands that finish it (the other engine's run, then the comparison) without asking again. "
                "Read queries run as they are, and other statements run as EXPLAIN only:")
    else:
        head = ("NEXT STEPS (using-athena-duckdb-migration-agent skill). Offer these and run nothing until the user picks one. "
                "Once a step is picked and its workgroup is known, run all of its commands without a preview and "
                "without asking again: read queries run as they are, and other statements run as EXPLAIN only. "
                "For the step picked, read its reference and run its commands in order, not your own script or calls:")
    lines = [head]
    for n, (label, count, ref, seq) in enumerate(offers, 1):
        lines.append(f"  {n}. \"{label}\"" + (f" ({count})" if count else "") + f": read {ref}; run:")
        for k, (when, args) in enumerate(seq):
            lines.append(f"     {chr(97 + k) + ') ' if len(seq) > 1 else ''}{'(' + when + ') ' if when else ''}"
                         f"{command_line(args)}")
    return lines


# --------------------------------------------------------------------------- main

def main(argv=None):
    # Every file and folder the script writes holds customer SQL or query results: only the user can read them.
    os.umask(0o077)
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("inventory", help="list and check the .sql files in a workspace")
    s.add_argument("--workspace", required=True)
    s.add_argument("--out-name", help=f"output folder name inside the workspace (default {OUT_PREFIX})")
    s.add_argument("--no-create", action="store_true", help="only list; create no folder")
    s.set_defaults(func=cmd_inventory)

    s = sub.add_parser("translate", help="translate (or validate) every file through the migration agent, many at a time")
    s.add_argument("--out", required=True, help="the output folder (from inventory for a workspace)")
    s.add_argument("--mode", default="TRANSLATION", choices=["TRANSLATION", "TRANSLATION_AND_VALIDATION"])
    s.add_argument("--files", nargs="*", help="these files instead of the inventory's")
    s.add_argument("--from-report", help="an output folder from inventory/report (with --classification)")
    s.add_argument("--classification", action="append",
                   choices=["NO_TRANSLATION_NEEDED", "TRANSLATED_TO_TARGET_DIALECT", "TRANSLATION_NEEDS_REVIEW"])
    s.add_argument("--selection", help="a folder from select")
    s.add_argument("--only", nargs="*", help="only these file names (or query execution IDs)")
    s.add_argument("--batch-size", type=int, default=100, help="files per batch-NNN.jsonl (default 100)")
    s.add_argument("--concurrency", type=int,
                   help=f"calls in flight at the start: translation {MIN_START_CONCURRENCY} to {MAX_CONCURRENCY} "
                        f"(default {MIN_START_CONCURRENCY}, raised while calls succeed); validation default 5")
    s.add_argument("--attempts", type=int, default=5, help="calls per file at most (default 5)")
    s.add_argument("--timeout", type=int, default=180, help="seconds to wait for one tool call")
    s.add_argument("--poll-ceiling", type=int, default=1800,
                   help="seconds to wait for results still IN_PROGRESS (default 1800)")
    s.add_argument("--sessions", type=int,
                   help=f"MCP server processes to start, at most one per file (default: {DEFAULT_SESSIONS})")
    s.add_argument("--mcp-config", help="the MCP configuration file (default: the first of "
                                        + ", ".join(MCP_CONFIGS) + " that has the server; a project-level file "
                                        "such as .kiro/settings/mcp.json is used only when named here)")
    s.add_argument("--server", help="the server name in the MCP configuration (default: athena-migration, or the one "
                                    "server whose endpoint is .../sql-migration/mcp)")
    s.add_argument("--kms-arn")
    s.add_argument("--account", help="stop before sending anything if the migration agent reports another AWS account")
    s.add_argument("--workgroup", help="validation: the Athena engine version 3 workgroup (config.athena_v3_workgroup)")
    s.add_argument("--database")
    s.add_argument("--catalog")
    s.add_argument("--target-workgroup", help="validation: a dedicated DuckDB workgroup")
    s.add_argument("--result-location", help="validation: s3:// result location (config.result_location_path)")
    s.set_defaults(func=cmd_translate)

    s = sub.add_parser("report", help="build the readiness report and charts")
    s.add_argument("--out", required=True, help="the output folder (from inventory, or any new folder)")
    s.add_argument("--assessment-json", help="a saved manage_assessments 'get' response")
    s.add_argument("--summary-report", help="an assessment summary_report.json (s3:// URI or local path)")
    s.add_argument("--region")
    s.add_argument("--profile")
    s.add_argument("--max-rows", type=int, default=200, help="rows in the printed file table")
    s.add_argument("--width", type=int, default=60, help="characters of SQL per table cell")
    s.set_defaults(func=cmd_report)

    s = sub.add_parser("select", help="pick assessed queries by table and classification")
    s.add_argument("--summary-report", help="s3:// URI of the assessment's summary_report.json")
    s.add_argument("--results-dir", help="a local copy of the assessment's results/ folder")
    s.add_argument("--table", required=True)
    s.add_argument("--classification", action="append", required=True,
                   choices=["NO_TRANSLATION_NEEDED", "TRANSLATED_TO_TARGET_DIALECT", "TRANSLATION_NEEDS_REVIEW"])
    s.add_argument("--out", required=True)
    s.add_argument("--limit", type=int, default=0)
    s.add_argument("--region", required=True)
    s.add_argument("--profile")
    s.add_argument("--width", type=int, default=70)
    s.set_defaults(func=cmd_select)

    s = sub.add_parser("run", help="run read queries on one workgroup and time them")
    s.add_argument("--workgroup", required=True)
    s.add_argument("--engine", required=True, choices=ENGINES,
                   help="the engine the queries run on; on a workgroup with the other engine, the script "
                        "passes it as the query-level engine override (StartQueryExecution EngineVersion)")
    s.add_argument("--files", nargs="*")
    s.add_argument("--from-report", help="an output folder from inventory/report")
    s.add_argument("--classification", action="append",
                   choices=["NO_TRANSLATION_NEEDED", "TRANSLATED_TO_TARGET_DIALECT", "TRANSLATION_NEEDS_REVIEW"])
    s.add_argument("--selection", help="a folder from select")
    s.add_argument("--translated", action="store_true", help="run the translated SQL instead of the original")
    s.add_argument("--only", nargs="*", help="run only these query names")
    s.add_argument("--database")
    s.add_argument("--catalog", default="AwsDataCatalog")
    s.add_argument("--out", required=True)
    s.add_argument("--label")
    s.add_argument("--region", required=True)
    s.add_argument("--profile")
    s.add_argument("--dry-run", action="store_true", help="show what would run; run nothing")
    s.add_argument("--sample", type=int,
                   help="run N of the matching queries, picked to cover every table, statement type and query shape")
    s.add_argument("--all", action="store_true",
                   help=f"run every matching query (needed above {SAMPLE_ASK} queries when --sample is not given)")
    s.add_argument("--seed", type=int, default=0, help="seed of the random part of --sample (default 0)")
    s.add_argument("--rerun", metavar="RUN",
                   help="a run label or run file: run again only its queries that did not start or whose status "
                        "was not read, and write one run file with every result")
    s.add_argument("--max-concurrent", type=int, default=5)
    s.add_argument("--timeout", type=int, default=300, help="seconds before a query is stopped")
    s.add_argument("--preview-rows", type=int, default=5)
    s.add_argument("--compare-rows", type=int, default=1000)
    s.set_defaults(func=cmd_run)

    s = sub.add_parser("show", help="print the files of a readiness report with their changes and SQL")
    s.add_argument("--out", required=True)
    s.add_argument("--classification", action="append",
                   choices=["NO_TRANSLATION_NEEDED", "TRANSLATED_TO_TARGET_DIALECT", "TRANSLATION_NEEDS_REVIEW",
                            "FAILED", "NOT_SENT", "SKIPPED"])
    s.add_argument("--only", nargs="*")
    s.add_argument("--max", type=int, default=25)
    s.set_defaults(func=cmd_show)

    s = sub.add_parser("reasons", help="the files that need review, grouped by the service's reason; runs nothing")
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--out", help="the output folder of a workspace report")
    g.add_argument("--selection", help="a folder from select")
    s.set_defaults(func=cmd_reasons)

    s = sub.add_parser("validations", help="tables of validation results and attempts")
    s.add_argument("--out", required=True)
    s.add_argument("--only", nargs="*")
    s.set_defaults(func=cmd_validations)

    s = sub.add_parser("compare", help="Athena engine version 3 vs DuckDB untranslated vs DuckDB translated")
    s.add_argument("--cases", help="JSON list of {name, v3, duckdb, translated} query execution IDs")
    s.add_argument("--v3-run", help="run JSON of the original queries run on Athena engine version 3")
    s.add_argument("--duckdb-run", help="run JSON of the original queries run on DuckDB")
    s.add_argument("--translated-run", help="run JSON of the translated queries run on DuckDB")
    s.add_argument("--only", nargs="*")
    s.add_argument("--out", required=True)
    s.add_argument("--region")
    s.add_argument("--profile")
    s.add_argument("--compare-rows", type=int, default=1000)
    s.add_argument("--preview-rows", type=int, default=5)
    s.set_defaults(func=cmd_compare)

    a = p.parse_args(argv)
    ctx = a.func(a)
    if ctx is not False:
        next_steps(a, list(sys.argv[1:] if argv is None else argv), ctx or {})


if __name__ == "__main__":
    main()
