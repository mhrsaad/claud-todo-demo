#!/usr/bin/env python3
"""Build an offline usage dashboard (dashboard.html) from local Claude Code logs.

Standard library only. The logs are opened for reading and never changed.

    python usage_dashboard.py
    python usage_dashboard.py --logs PATH --out FILE
"""
import argparse
import datetime as dt
import json
import os
import re
import sys

MARKER = "<!-- claude-usage-dashboard -->"
FIELDS = ("input", "output", "cache_write", "cache_read")
RAW = {"input": "input_tokens", "output": "output_tokens",
       "cache_write": "cache_creation_input_tokens",
       "cache_read": "cache_read_input_tokens"}
NOT_TYPED_PREFIXES = ("<local-command-", "<task-notification", "<bash-stdout",
                      "<bash-stderr", "[Request interrupted", "Caveat: ",
                      "<teammate-message", "<agent-message")


def log_files(root):
    for folder, _, names in os.walk(root):
        for name in sorted(names):
            if name.endswith(".jsonl"):
                yield os.path.join(folder, name)


def snapshot(root):
    """Fix each file's size now, so both counting passes see the same bytes
    even if Claude Code is writing while we read."""
    files, failed = [], []
    for path in sorted(log_files(root)):
        try:
            files.append((path, os.path.getsize(path)))
        except OSError:
            failed.append(path)
    return files, failed


def raw_lines(path, size):
    """Yield (line bytes, is_complete) for the first `size` bytes."""
    with open(path, "rb") as handle:
        left = size
        while left > 0:
            line = handle.readline(left)
            if not line:
                return
            left -= len(line)
            yield line, line.endswith(b"\n")


def number(value):
    return value if isinstance(value, int) and value >= 0 else 0


def usage_of(usage):
    out = {f: number(usage.get(RAW[f])) for f in FIELDS}
    split = usage.get("cache_creation")
    if RAW["cache_write"] not in usage and isinstance(split, dict):
        out["cache_write"] = sum(number(v) for v in split.values())
    return out


def local_day(stamp):
    """ISO timestamp -> this computer's local date (DST aware)."""
    if not isinstance(stamp, str):
        return None
    try:
        text = re.sub(r"Z$", "+00:00", stamp)
        moment = dt.datetime.fromisoformat(text)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=dt.timezone.utc)
        return moment.astimezone().date().isoformat()
    except (ValueError, OverflowError, OSError):
        return None


def response_key(entry, message):
    mid, rid = message.get("id"), entry.get("requestId")
    if mid or rid:
        return (mid, rid)
    return ("uuid", entry.get("uuid") or id(entry))


def typed_text(entry):
    """Return 'typed', 'flagged' (marked as not typed) or None."""
    if any(entry.get(k) for k in ("isMeta", "isSidechain", "agentId",
                                  "isCompactSummary", "isVisibleInTranscriptOnly",
                                  "sourceToolAssistantUUID", "sourceToolUseID",
                                  "toolUseResult")):
        return None
    origin = entry.get("origin")
    if isinstance(origin, dict) and origin.get("kind") not in (None, "human"):
        return None
    if entry.get("turnOrigin") not in (None, "human"):
        return None
    if entry.get("promptSource") == "system":
        return None

    attachment = entry.get("attachment")
    if entry.get("type") == "attachment":
        # A message typed while Claude was still working is stored like this.
        if not isinstance(attachment, dict) or attachment.get("type") != "queued_command":
            return None
        if attachment.get("commandMode") not in (None, "prompt") or attachment.get("isMeta"):
            return None
        origin = attachment.get("origin")
        if isinstance(origin, dict) and origin.get("kind") not in (None, "human"):
            return None
        content = attachment.get("prompt")
    else:
        message = entry.get("message")
        content = message.get("content") if isinstance(message, dict) else None

    if isinstance(content, str):
        texts, other = [content], False
    elif isinstance(content, list):
        blocks = [b for b in content if isinstance(b, dict)]
        if any(b.get("type") == "tool_result" for b in blocks):
            return None
        texts = [b.get("text", "") for b in blocks if b.get("type") == "text"]
        other = any(b.get("type") in ("image", "document") for b in blocks)
    else:
        return None
    text = re.sub(r"<system-reminder>.*?</system-reminder>", "",
                  "\n".join(t for t in texts if isinstance(t, str)), flags=re.S).strip()
    if text.startswith(NOT_TYPED_PREFIXES) or (not text and not other):
        return None
    return "flagged" if entry.get("textNotTyped") else "typed"


def read_logs(files):
    """Main counting pass."""
    responses, messages = {}, {}
    notes = {k: 0 for k in (
        "files", "unreadable_files", "lines", "unreadable_lines", "unfinished_lines",
        "duplicate_lines", "no_usage", "no_time", "no_project", "no_model",
        "partial_usage", "no_id", "synthetic", "flagged_messages", "extra_iterations")}
    flagged, no_usage, synthetic, extra = set(), set(), set(), set()
    for path, size in files:
        try:
            lines = list(raw_lines(path, size))
        except OSError:
            notes["unreadable_files"] += 1
            continue
        notes["files"] += 1
        for number_in_file, (line, complete) in enumerate(lines):
            if not line.strip():
                continue
            notes["lines"] += 1
            try:
                entry = json.loads(line.decode("utf-8-sig"))
                if not isinstance(entry, dict):
                    raise ValueError
            except (ValueError, RecursionError):
                notes["unreadable_lines" if complete else "unfinished_lines"] += 1
                continue
            kind = entry.get("type")
            stamp = entry.get("timestamp") if isinstance(entry.get("timestamp"), str) else ""
            cwd = entry.get("cwd") if isinstance(entry.get("cwd"), str) else None
            uid = entry.get("uuid") or (path, number_in_file)
            if kind == "assistant":
                message = entry.get("message")
                if not isinstance(message, dict):
                    no_usage.add(uid)
                    continue
                usage = message.get("usage")
                if message.get("model") == "<synthetic>":
                    used = usage_of(usage) if isinstance(usage, dict) else {}
                    if not any(used.values()):
                        synthetic.add(uid)
                        continue
                if not isinstance(usage, dict):
                    no_usage.add(uid)
                    continue
                key = response_key(entry, message)
                tokens = usage_of(usage)
                record = {"tokens": tokens, "stamp": stamp, "first": stamp, "cwd": cwd,
                          "model": message.get("model"),
                          "partial": any(RAW[f] not in usage for f in ("input", "output"))}
                iterations = usage.get("iterations")
                if isinstance(iterations, list) and len(iterations) > 1:
                    extra.add(key)
                old = responses.get(key)
                if old is None:
                    responses[key] = record
                    continue
                notes["duplicate_lines"] += 1
                # Final values: the most complete line, then the latest one.
                newer = (tokens["output"], stamp) >= (old["tokens"]["output"], old["stamp"])
                keep = record if newer else old
                firsts = [s for s in (old["first"], stamp) if s]
                keep["first"] = min(firsts) if firsts else ""
                keep["cwd"] = old["cwd"] or cwd
                responses[key] = keep
            elif kind in ("user", "attachment"):
                what = typed_text(entry)
                if what == "typed":
                    messages.setdefault(uid, {"first": stamp, "cwd": cwd})
                elif what == "flagged":
                    flagged.add(uid)
    notes["no_id"] = sum(1 for k in responses if k[0] == "uuid")
    notes["no_usage"] = len(no_usage)
    notes["synthetic"] = len(synthetic)
    notes["flagged_messages"] = len(flagged)
    notes["extra_iterations"] = len(extra)
    notes["partial_usage"] = sum(1 for r in responses.values() if r["partial"])
    notes["no_model"] = sum(1 for r in responses.values() if not r["model"])
    records = list(responses.values()) + list(messages.values())
    notes["no_time"] = sum(1 for r in records if not local_day(r["first"]))
    notes["no_project"] = sum(1 for r in records if not r["cwd"])
    return responses, messages, notes


def recount(files):
    """Independent second pass: highest value seen per response and per field."""
    peak = {}
    for path, size in files:
        try:
            for line, _ in raw_lines(path, size):
                if b'"usage"' not in line:
                    continue
                try:
                    entry = json.loads(line.decode("utf-8-sig"))
                    message = entry["message"]
                    usage = message["usage"]
                    if entry["type"] != "assistant":
                        continue
                    values = usage_of(usage)
                except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
                    continue
                if message.get("model") == "<synthetic>" and not any(values.values()):
                    continue
                best = peak.setdefault(response_key(entry, message), dict.fromkeys(FIELDS, 0))
                for field in FIELDS:
                    best[field] = max(best[field], values[field])
        except OSError:
            continue
    return {f: sum(v[f] for v in peak.values()) for f in FIELDS}, len(peak)


def project_key(cwd):
    """Same folder, same key: Windows paths ignore case and slash direction."""
    if not cwd:
        return ""
    path = cwd.rstrip("/\\") or cwd
    if re.match(r"[A-Za-z]:|\\\\", path):
        return path.replace("/", "\\").casefold()
    return path


def project_names(paths):
    """Shortest folder suffix that tells the projects apart."""
    parts = {k: [p for p in re.split(r"[/\\]+", v) if p] or [v] for k, v in paths.items()}
    names = {}
    for key, own in parts.items():
        depth = 1
        while depth < len(own) and any(
                other != key and [s.casefold() for s in theirs[-depth:]] ==
                [s.casefold() for s in own[-depth:]] for other, theirs in parts.items()):
            depth += 1
        names[key] = "/".join(own[-depth:])
    return names


def blank():
    return dict({f: 0 for f in FIELDS}, total=0, responses=0, messages=0)


def add(bucket, tokens):
    for field in FIELDS:
        bucket[field] += tokens[field]
    bucket["total"] += sum(tokens.values())
    bucket["responses"] += 1


def streaks(active, today):
    days = sorted(dt.date.fromisoformat(d) for d in active)
    longest = run = 0
    previous = None
    for day in days:
        run = run + 1 if previous and (day - previous).days == 1 else 1
        longest = max(longest, run)
        previous = day
    present = set(days)
    # A streak stays alive until a whole day has passed without activity.
    cursor = today if today in present else today - dt.timedelta(days=1)
    current = 0
    while cursor in present:
        current += 1
        cursor -= dt.timedelta(days=1)
    return current, longest


def summarise(responses, messages, today):
    total, days, models, projects, paths = blank(), {}, {}, {}, {}

    def project_of(record):
        key = project_key(record["cwd"])
        if key:
            paths.setdefault(key, record["cwd"].rstrip("/\\") or record["cwd"])
        return projects.setdefault(key, blank())

    for record in responses.values():
        day = local_day(record["first"]) or "unknown"
        for bucket in (total, days.setdefault(day, blank()),
                       models.setdefault(record["model"] or "(unknown model)", blank()),
                       project_of(record)):
            add(bucket, record["tokens"])
    for record in messages.values():
        day = local_day(record["first"]) or "unknown"
        for bucket in (total, days.setdefault(day, blank()), project_of(record)):
            bucket["messages"] += 1

    names = project_names(paths)
    active = [d for d in days if d != "unknown"]
    current, longest = streaks(active, today)
    ranked = lambda rows: sorted(rows, key=lambda r: (-r["total"], -r["messages"], r["name"]))
    return {
        "total": total,
        "days": [dict(days[d], name=d) for d in sorted(days)],
        "models": ranked([dict(v, name=k) for k, v in models.items()]),
        "projects": ranked([dict(v, name=names.get(k, "(unknown project)"),
                                 path=paths.get(k, "")) for k, v in projects.items()]),
        "first": min(active) if active else None,
        "last": max(active) if active else None,
        "active_days": len(active),
        "current_streak": current,
        "longest_streak": longest,
        "today": today.isoformat(),
    }


def verify(data, responses, files):
    second, count = recount(files)
    checks = []
    for field in FIELDS:
        checks.append(("Independent recount: " + field.replace("_", " "),
                       data["total"][field], second[field]))
    checks.append(("Independent recount: responses", data["total"]["responses"], count))
    for label, rows in (("Sum of days", data["days"]), ("Sum of models", data["models"]),
                        ("Sum of projects", data["projects"])):
        checks.append((label + " = full total", sum(r["total"] for r in rows),
                       data["total"]["total"]))
    checks.append(("Sum of the four types = full total",
                   sum(data["total"][f] for f in FIELDS), data["total"]["total"]))
    checks.append(("Messages by day = total",
                   sum(r["messages"] for r in data["days"]), data["total"]["messages"]))
    checks.append(("Messages by project = total",
                   sum(r["messages"] for r in data["projects"]), data["total"]["messages"]))
    return [{"name": n, "a": a, "b": b, "ok": a == b} for n, a, b in checks]


def warnings_from(notes):
    texts = {
        "unreadable_files": "log files could not be opened",
        "unreadable_lines": "lines could not be read (damaged); they are not counted",
        "unfinished_lines": "lines were still being written while reading; not counted",
        "no_usage": "Claude responses had no token data; not counted",
        "partial_usage": "responses lacked an input or output figure (taken as 0)",
        "no_time": "items had no readable date (in totals, under 'unknown')",
        "no_project": "items had no 'cwd' (shown as unknown project)",
        "no_model": "responses had no model name",
        "no_id": "responses had no id, so duplicates could not be detected for them",
        "extra_iterations": "responses list several internal iterations; only the main usage figure is counted",
        "flagged_messages": "messages are marked by the app as not typed; not counted",
    }
    return ["{:,} {}".format(notes[k], v) for k, v in texts.items() if notes.get(k)]


def render(data):
    blob = json.dumps(data, ensure_ascii=True).replace("<", "\\u003c")
    return TEMPLATE.replace("__MARKER__", MARKER).replace("__DATA__", blob)


def main():
    default_home = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join("~", ".claude")
    parser = argparse.ArgumentParser(description="Claude Code usage dashboard")
    parser.add_argument("--logs", default=os.path.join(default_home, "projects"))
    parser.add_argument("--out", default="dashboard.html")
    parser.add_argument("--paid", type=float, help="amount you paid in USD, shown as entered")
    args = parser.parse_args()
    if args.paid is not None and not 0 <= args.paid < float("inf"):
        sys.exit("--paid must be zero or a positive number.")
    try:
        sys.stdout.reconfigure(errors="replace")
    except AttributeError:
        pass
    root = os.path.abspath(os.path.expanduser(args.logs))
    out = os.path.abspath(args.out)
    if not os.path.isdir(root):
        sys.exit("Log folder not found: " + root)
    if os.path.commonpath([os.path.realpath(root), os.path.realpath(out)]) == os.path.realpath(root):
        sys.exit("Choose an output file outside the logs folder.")
    if os.path.exists(out):
        with open(out, "rb") as handle:
            if MARKER.encode() not in handle.read(4096):
                sys.exit(out + " exists and was not made by this script; not overwriting it.")

    files, failed = snapshot(root)
    responses, messages, notes = read_logs(files)
    notes["unreadable_files"] += len(failed)
    if not responses and not messages:
        sys.exit("No usage found in " + root)

    data = summarise(responses, messages, dt.date.today())
    data["checks"] = verify(data, responses, files)
    data["warnings"] = warnings_from(notes)
    data["notes"] = notes
    data["paid"] = args.paid
    now = dt.datetime.now().astimezone()
    data["generated"] = now.strftime("%Y-%m-%d %H:%M")
    data["zone"] = "UTC" + now.strftime("%z")[:3] + ":" + now.strftime("%z")[3:]

    with open(out, "w", encoding="utf-8") as handle:
        handle.write(render(data))

    total = data["total"]
    print("Read {:,} files, {:,} lines from {}".format(notes["files"], notes["lines"], root))
    print("Covers {} to {}".format(data["first"], data["last"]))
    print("Total tokens   {:>16,}".format(total["total"]))
    for field in FIELDS:
        print("  {:<12} {:>16,}".format(field.replace("_", " "), total[field]))
    print("My messages    {:>16,}".format(total["messages"]))
    print("Responses      {:>16,}".format(total["responses"]))
    print("Active days {}, current streak {}, longest {}".format(
        data["active_days"], data["current_streak"], data["longest_streak"]))
    passed = sum(c["ok"] for c in data["checks"])
    print("Checks: {}/{} passed".format(passed, len(data["checks"])))
    for check in data["checks"]:
        if not check["ok"]:
            print("  FAILED {name}: {a:,} vs {b:,}".format(**check))
    for warning in data["warnings"]:
        print("Note: " + warning)
    print("Written: " + out)
    return 0 if passed == len(data["checks"]) else 1


TEMPLATE = r"""<!doctype html>
__MARKER__
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none';style-src 'unsafe-inline';script-src 'unsafe-inline'">
<title>Claude Code usage</title>
<style>
:root{color-scheme:light;--page:#f9f9f9;--card:#fff;--ink:#191919;--ink2:#666;--grid:#e7e7e7;--axis:#c2c2c2;--ring:rgba(11,11,11,.1);
--input:#257de0;--output:#f47230;--cache_write:#00b894;--cache_read:#f2a600;--bar:#257de0;
--h0:#ededed;--h1:#b6d5f8;--h2:#6aabf1;--h3:#257de0;--h4:#0f4a96}
@media (prefers-color-scheme:dark){:root{color-scheme:dark;--page:#0b0b0b;--card:#191919;--ink:#efefef;--ink2:#9c9c9c;--grid:#303030;--axis:#474747;--ring:rgba(255,255,255,.1);
--input:#338ced;--output:#e76624;--cache_write:#00a888;--cache_read:#d28e05;--bar:#338ced;
--h0:#2a2a2a;--h1:#0e3d7e;--h2:#1b64be;--h3:#338ced;--h4:#9dc8f7}}
*{box-sizing:border-box}
body{margin:0;background:var(--page);color:var(--ink);font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1080px;margin:0 auto;padding:24px 16px 48px}
h1{font-size:22px;margin:0}h2{font-size:15px;margin:0 0 12px}h3{font-size:13px;font-weight:600;margin:16px 0 4px}
.sub{color:var(--ink2);margin:4px 0 0}
.card{background:var(--card);border:1px solid var(--ring);border-radius:10px;padding:16px;margin-top:14px;min-width:0}
.hero{font-size:52px;font-weight:600;line-height:1.1}
.label{color:var(--ink2);font-size:12px}
.grid{display:grid;gap:14px;grid-template-columns:repeat(4,minmax(0,1fr))}
.split .v,.tile .v{font-size:24px;font-weight:600}
.split{margin-top:16px}
.key{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:6px}
.legend{display:flex;flex-wrap:wrap;gap:14px;color:var(--ink2);font-size:12px;margin-bottom:8px}
.scroll{overflow-x:auto}.plot{display:flex}.plot>svg{flex:none}.plot>.scroll{flex:1;min-width:0}
.tiles .card{margin-top:0}.tiles{margin-top:14px}
svg{display:block}svg text{fill:var(--ink2);font-size:11px}
[data-tip]:hover{opacity:.75}[data-tip]:focus{outline:2px solid var(--ink);outline-offset:-1px}
table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}
th,td{padding:7px 8px;border-bottom:1px solid var(--grid);text-align:right;white-space:nowrap}
th:first-child,td:first-child{text-align:left;position:sticky;left:0;background:var(--card);max-width:42vw;overflow:hidden;text-overflow:ellipsis}
th{color:var(--ink2);font-weight:500;font-size:12px}
.track{height:4px;margin-top:4px;min-width:90px}.fill{height:4px;border-radius:2px;background:var(--bar)}
summary{cursor:pointer;font-weight:600}
.ok{color:var(--ink2)}.bad{color:#dc3c3d;font-weight:600}
#tip{position:fixed;display:none;pointer-events:none;background:var(--card);color:var(--ink);border:1px solid var(--axis);border-radius:6px;padding:6px 9px;font-size:12px;white-space:pre;z-index:9}
@media (max-width:700px){.grid{grid-template-columns:repeat(2,minmax(0,1fr))}.hero{font-size:48px}}
</style></head><body><main>
<header><h1>Claude Code usage</h1><p class="sub" id="range"></p></header>
<section class="card"><div class="label">Total tokens</div><div class="hero" id="hero"></div><div class="label" id="exact"></div><div class="grid split" id="split"></div></section>
<div class="grid tiles" id="tiles"></div>
<section class="card"><h2>Activity calendar</h2><div class="scroll" id="cal"></div><div class="legend" id="callegend" style="margin:8px 0 0"></div></section>
<section class="card"><h2>Tokens per day</h2><div class="legend" id="legend"></div><div id="stack"></div>
<p class="label">Cache reads usually dwarf the other types, so each type also has its own scale below.</p><div id="small"></div></section>
<section class="card"><h2>By model</h2><div class="scroll" id="models"></div></section>
<section class="card"><h2>By project</h2><div class="scroll" id="projects"></div></section>
<section class="card"><details><summary>Daily table</summary><div class="scroll" id="daily"></div></details></section>
<section class="card"><details id="checkbox"><summary id="checksum"></summary><div class="scroll" id="checks"></div></details><ul id="warnings" class="label"></ul></section>
<noscript>This page needs JavaScript.</noscript>
</main><div id="tip" role="tooltip"></div>
<script type="application/json" id="data">__DATA__</script>
<script>
"use strict";
const D=JSON.parse(document.getElementById("data").textContent);
const F=["input","output","cache_write","cache_read"],NAMES={input:"Input",output:"Output",cache_write:"Cache write",cache_read:"Cache read"};
const $=id=>document.getElementById(id);
const full=n=>n.toLocaleString("en-US");
const short=n=>{for(const[d,s]of[[1e9,"B"],[1e6,"M"],[1e3,"K"]])if(n>=d*.9995)return +(n/d).toFixed(n/d<100?1:0)+s;return String(n)};
function el(tag,attrs,...kids){const svg=["svg","rect","line","text","path"].includes(tag);
 const e=svg?document.createElementNS("http://www.w3.org/2000/svg",tag):document.createElement(tag);
 for(const[k,v]of Object.entries(attrs||{}))e.setAttribute(k,v);e.append(...kids);return e}
const day=s=>new Date(s+"T00:00:00Z"),iso=d=>d.toISOString().slice(0,10),next=(d,n=1)=>new Date(d.getTime()+n*864e5);
const byDay=new Map(D.days.map(d=>[d.name,d]));
const span=[];if(D.first)for(let d=day(D.first);iso(d)<=D.last;d=next(d))span.push(iso(d));
const tipText=(name,r)=>name+"\nTotal  "+full(r?r.total:0)+F.map(f=>"\n"+NAMES[f]+"  "+full(r?r[f]:0)).join("")+"\nMy messages  "+full(r?r.messages:0);

$("range").textContent=(D.first?"Logs cover "+D.first+" to "+D.last:"No dated entries")+" \u00b7 local time "+D.zone+" \u00b7 generated "+D.generated;
$("hero").textContent=short(D.total.total);
$("exact").textContent=full(D.total.total)+" tokens in "+full(D.total.responses)+" responses";
for(const f of F){const share=D.total.total?(100*D.total[f]/D.total.total):0;
 $("split").append(el("div",{},el("div",{class:"label"},el("span",{class:"key",style:"background:var(--"+f+")"}),NAMES[f]),
  el("div",{class:"v"},short(D.total[f])),el("div",{class:"label"},full(D.total[f])+" \u00b7 "+(share&&share<.1?"<0.1":share.toFixed(1))+"%")))}
for(const[l,v,n]of[["My messages",full(D.total.messages),"typed by me"],["Active days",full(D.active_days),"of "+full(span.length)+" in range"],
 ["Current streak",D.current_streak+(D.current_streak===1?" day":" days"),"as of "+D.today],["Longest streak",D.longest_streak+(D.longest_streak===1?" day":" days"),"in these logs"]])
 $("tiles").append(el("section",{class:"card tile"},el("div",{class:"label"},l),el("div",{class:"v"},v),el("div",{class:"label"},n)));

(function calendar(){
 if(!D.first)return;
 // At least 53 weeks, so the grid reads as a year.
 let end=day(D.today>D.last?D.today:D.last),start=day(D.first),year=next(end,-364);if(year<start)start=year;
 start=next(start,-start.getUTCDay());
 const values=D.days.filter(d=>d.name!=="unknown"&&d.total>0).map(d=>d.total).sort((a,b)=>a-b);
 const q=p=>values[Math.min(values.length-1,Math.floor(p*values.length))],cuts=[q(.25),q(.5),q(.75)];
 const level=r=>!r?0:1+cuts.filter(c=>r.total>c).length;
 const S=14,weeks=Math.floor((end-start)/6048e5)+1,W=weeks*S,svg=el("svg",{width:W,height:18+7*S,viewBox:"0 0 "+W+" "+(18+7*S),role:"img","aria-label":"Daily activity calendar"});
 const days=el("svg",{width:34,height:18+7*S,"aria-hidden":"true"});
 ["Mon","Wed","Fri"].forEach((n,i)=>days.append(el("text",{x:0,y:18+(2*i+1)*S+10},n)));
 let month=-1,labelX=-40;
 for(let d=start,i=0;d<=end;d=next(d),i++){const w=Math.floor(i/7),x=w*S,k=iso(d),r=byDay.get(k);
  if(i%7===0&&d.getUTCMonth()!==month){month=d.getUTCMonth();if(x-labelX>=30&&(i||d.getUTCDate()<=14)){svg.append(el("text",{x:x,y:11},d.toLocaleString("en-US",{month:"short",timeZone:"UTC"})));labelX=x}}
  const c=el("rect",{x:x,y:18+d.getUTCDay()*S,width:S-3,height:S-3,rx:2,fill:"var(--h"+level(r)+")"});
  if(r){c.setAttribute("data-tip",tipText(k,r));c.setAttribute("tabindex","0");c.setAttribute("aria-label",tipText(k,r))}
  svg.append(c)}
 const scroller=el("div",{class:"scroll"},svg);$("cal").className="plot";$("cal").append(days,scroller);scroller.scrollLeft=1e6;
 $("callegend").append("Less tokens ",...[0,1,2,3,4].map(i=>el("span",{class:"key",style:"background:var(--h"+i+");margin:4px -8px 0 0"}))," More");
})();

function chart(host,fields,height){
 const box=el("div",{class:"scroll"}),plot=el("div",{class:"plot"});host.append(plot);
 const L=46,avail=Math.max(host.clientWidth-L,220),slot=Math.max(4,Math.min(40,avail/Math.max(span.length,1))),W=Math.max(avail,slot*span.length);
 const sum=k=>fields.reduce((a,f)=>a+(byDay.get(k)?byDay.get(k)[f]:0),0);
 let max=0;for(const k of span)max=Math.max(max,sum(k));
 const step=(()=>{if(!max)return 1;const raw=max/3,p=10**Math.floor(Math.log10(raw));return[1,2,2.5,5,10].map(m=>m*p).find(s=>s>=raw)})();
 const top=Math.max(step,Math.ceil(max/step)*step),H=height,y=v=>8+(H-28)*(1-v/top);
 const axis=el("svg",{width:L,height:H,"aria-hidden":"true"}),svg=el("svg",{width:W,height:H,viewBox:"0 0 "+W+" "+H,role:"img","aria-label":"Tokens per day: "+fields.map(f=>NAMES[f]).join(", ")});
 for(let v=0;v<=top+step/2;v+=step){svg.append(el("line",{x1:0,x2:W,y1:y(v),y2:y(v),stroke:v?"var(--grid)":"var(--axis)"}));axis.append(el("text",{x:L-6,y:y(v)+4,"text-anchor":"end"},short(v)))}
 const bw=Math.min(24,Math.max(2,slot-2));let lastLabel=-99;
 span.forEach((k,i)=>{const x=i*slot+(slot-bw)/2;let base=0;
  const present=fields.filter(f=>byDay.get(k)&&byDay.get(k)[f]>0);
  present.forEach((f,j)=>{const v=byDay.get(k)[f],y0=y(base),y1=y(base+v),gap=j?2:0,h=Math.max(y0-y1-gap,1),yy=y0-gap-h,r=j===present.length-1?Math.min(4,h,bw/2):0;
   svg.append(el("path",{fill:"var(--"+f+")",d:`M${x},${yy+h}V${yy+r}Q${x},${yy} ${x+r},${yy}H${x+bw-r}Q${x+bw},${yy} ${x+bw},${yy+r}V${yy+h}Z`}));base+=v});
  const hit=el("rect",{x:i*slot,y:8,width:slot,height:H-28,fill:"transparent","data-tip":tipText(k,byDay.get(k))});svg.append(hit);
  const cx=i*slot+slot/2;if(cx-lastLabel>=56&&cx>=16&&cx<W-14){svg.append(el("text",{x:cx,y:H-6,"text-anchor":"middle"},k.slice(5)));lastLabel=cx}});
 box.append(svg);plot.append(axis,box);box.scrollLeft=1e6}
function drawCharts(){$("stack").textContent="";$("small").textContent="";if(!span.length)return;
 chart($("stack"),F,230);
 for(const f of F){$("small").append(el("h3",{},el("span",{class:"key",style:"background:var(--"+f+")"}),NAMES[f]));chart($("small"),[f],120)}}
for(const f of F)$("legend").append(el("span",{},el("span",{class:"key",style:"background:var(--"+f+")"}),NAMES[f]));
drawCharts();let width=innerWidth,timer;addEventListener("resize",()=>{if(innerWidth===width)return;width=innerWidth;clearTimeout(timer);timer=setTimeout(drawCharts,150)});

function table(host,first,rows,messages){
 const cols=["Total",...F.map(f=>NAMES[f]),"Responses",...(messages?["My messages"]:[])];
 const max=Math.max(1,...rows.map(r=>r.total));
 const body=rows.map(r=>{const name=el("td",{title:r.path||r.name},r.name,el("div",{class:"track"},el("div",{class:"fill",style:"width:"+(100*r.total/max)+"%"})));
  return el("tr",{},name,...[r.total,...F.map(f=>r[f]),r.responses,...(messages?[r.messages]:[])].map(v=>el("td",{},full(v))))});
 $(host).append(el("table",{},el("thead",{},el("tr",{},el("th",{},first),...cols.map(c=>el("th",{},c)))),el("tbody",{},...body)))}
table("models","Model",D.models,false);table("projects","Project",D.projects,true);table("daily","Day",[...D.days].reverse(),true);

const passed=D.checks.filter(c=>c.ok).length,allOk=passed===D.checks.length;
$("checksum").textContent=(allOk?"\u2713 ":"\u2717 ")+passed+" of "+D.checks.length+" number checks passed";
$("checksum").className=allOk?"ok":"bad";$("checkbox").open=!allOk;
$("checks").append(el("table",{},el("tbody",{},...D.checks.map(c=>el("tr",{},el("td",{},c.name),el("td",{},full(c.a)),el("td",{},full(c.b)),el("td",{class:c.ok?"ok":"bad"},c.ok?"\u2713 match":"\u2717 differ"))))));
for(const w of D.warnings)$("warnings").append(el("li",{},w));

if(D.paid!==null)$("exact").after(el("div",{class:"split"},el("div",{class:"label"},"Cost (amount I entered, not read from the logs)"),el("div",{class:"hero"},"$"+D.paid.toLocaleString("en-US",{maximumFractionDigits:2}))));

const tip=$("tip");
function show(t,x,y){tip.textContent=t.getAttribute("data-tip");tip.style.display="block";
 tip.style.left=Math.max(4,Math.min(x+12,innerWidth-tip.offsetWidth-4))+"px";
 tip.style.top=(y+12+tip.offsetHeight>innerHeight?Math.max(4,y-tip.offsetHeight-12):y+12)+"px"}
const hide=()=>tip.style.display="none";
addEventListener("pointermove",e=>{const t=e.target.closest("[data-tip]");t?show(t,e.clientX,e.clientY):hide()});
addEventListener("focusin",e=>{const t=e.target.closest("[data-tip]");if(t){const r=t.getBoundingClientRect();show(t,r.left,r.bottom)}});
addEventListener("focusout",hide);addEventListener("scroll",hide,true);
</script></body></html>
"""

if __name__ == "__main__":
    sys.exit(main())
