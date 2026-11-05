"""Reads Julio's and Franyeska's answers in #parts-accrual and applies them
(launchd com.tunerite.parts-accrual-answers, every 15 minutes).

Only does anything while a monthly report (runs/YYYY-MM-<shop>.json) still has open questions.
It reads replies in the report's thread, and also top-level messages posted after the report
("For boca: 1. yes ..."). Each answer line is "<question #>. yes/no ...":
  yes / "paid in <closing month>"          -> add that part to the tab
  no / "<another month>"                   -> leave it out
  anything else, or yes + another month    -> asks again, changes nothing
Then it replies in the thread with what it changed and the new total. When every question of a
shop is answered, the chart is final: it says so and posts "Chart is ready for JE" on monday.com.
"""
import json
import re
import sys
import traceback
from datetime import datetime

import accrual
import monday
import tekmetric_db
from accrual import MONTHS, amount_terms, money, parse_tab
from config import RUNS_DIR, SHOPS, SLACK_FRANYESKA, SLACK_JULIO, TZ
from notify import history, replies, slack
from sheets import Sheet

PEOPLE = {SLACK_JULIO, SLACK_FRANYESKA}
LINE = re.compile(r"^\s*(?:#|q)?\s*(\d{1,3})\s*[\.\)\-:]\s*(.+)$", re.I)


def decide(text, closing):
    """'yes' / 'no' / None (unclear) for one answer line."""
    t = text.lower()
    named = [m.lower() for m in MONTHS if re.search(rf"\b({m.lower()}|{m.lower()[:3]})\b", t)]
    closing = closing.lower()
    if re.match(r"\s*(yes|y|si|sí|yep|correct)\b", t):
        return "yes" if not named or closing in named else None
    if re.match(r"\s*(no|n|nope)\b", t):
        return "no"
    if named:
        return "yes" if named == [closing] else "no" if closing not in named else None
    return None


def parse(text, shops_open, thread_shop=None):
    """{shop: {question #: raw answer}} from one message, plus lines it couldn't place."""
    out, unplaced = {}, []
    shop = thread_shop
    for line in text.splitlines():
        low = line.lower()
        m = LINE.match(line)
        if not m:
            for s in SHOPS:
                if s in low or SHOPS[s]["name"].lower() in low:
                    shop = s
            continue
        target = shop or (shops_open[0] if len(shops_open) == 1 else None)
        if target is None:
            unplaced.append(line.strip())
            continue
        out.setdefault(target, {})[int(m.group(1))] = m.group(2).strip()
    return out, unplaced


def open_runs():
    runs = {}
    for p in sorted(RUNS_DIR.glob("*-*.json")):
        r = json.loads(p.read_text())
        if r.get("questions") and not r.get("final"):
            runs[r["shop"]] = (p, r)
    return runs


def apply_yes(r, items):
    """Add the confirmed one-off parts to the shop's tab. items: [(question, ...)]. Returns the new total."""
    year, month = map(int, r["month"].split("-"))
    start, end = accrual.month_bounds(year, month)
    sheet = Sheet(SHOPS[r["shop"]]["sheets"][year])
    sid = sheet.tabs()[r["new_tab"]]
    layout = parse_tab(sheet.grid(r["new_tab"]))
    rows = [dict(x) for x in layout["rows"]]
    by_ro = {x["ro"]: x for x in rows}
    ros = {ro["number"]: ro for ro in tekmetric_db.ros(SHOPS[r["shop"]]["shop_id"])}
    for q in items:
        if "amount" not in q:            # "...Remove it?" answered yes
            rows = [x for x in rows if x["ro"] != q["ro"]]
            by_ro.pop(q["ro"], None)
            continue
        add = round(q["amount"], 2)
        row = by_ro.get(q["ro"])
        if row:
            if add in amount_terms(row["amount"]):
                continue   # already typed in
            a = row["amount"]
            row["amount"] = (a if isinstance(a, str) and a.startswith("=") else f"={a}") + f"+{money(add)}"
        else:
            ro = ros.get(q["ro"])
            note = ""
            if ro and ro["posted"] and ro["posted"] >= end:
                note = f"Posted {ro['posted']:%m/%d/%y}: remove when starting {MONTHS[end.month - 1]}"
            row = {"ro": q["ro"], "desc": str(q["desc"]).strip(), "amount": f"={money(add)}", "note": note}
            rows.append(row)
            by_ro[q["ro"]] = row
    rows.sort(key=lambda x: bool(x["note"]))   # posted ROs stay at the bottom
    return accrual.write_rows(sheet, sid, r["new_tab"], layout, rows)


def handle(shop, path, r, answers, thread_ts):
    closing = MONTHS[int(r["month"].split("-")[1]) - 1]
    qs = r["questions"]
    yes, no, unclear, unknown = [], [], [], []
    for num, raw in sorted(answers.items()):
        if not 1 <= num <= len(qs):
            unknown.append(num)
            continue
        q = qs[num - 1]
        if q.get("answer"):
            continue   # answered before
        d = decide(raw, closing)
        if d is None or (d == "yes" and "amount" not in q and "remove" not in q["ask"].lower()):
            unclear.append((num, raw))
            continue
        q["answer"], q["answer_text"] = d, raw
        (yes if d == "yes" else no).append((num, q))
    if not (yes or no or unclear or unknown):
        return
    name = SHOPS[shop]["name"]
    lines = []
    if yes:
        r["total_shown"] = apply_yes(r, [q for _, q in yes])
        lines.append(f"Applied to {r['new_tab']} ({name}):")
        lines += [f"• {n}. RO {q['ro']} {str(q['desc']).strip()}: " +
                  (f"{q.get('vendor', '')} ${q['amount']:,.2f}" if "amount" in q else "removed from the tab") for n, q in yes]
    if no:
        lines.append("Left out: " + ", ".join(f"{n} (RO {q['ro']})" for n, q in no))
    for n, raw in unclear:
        lines.append(f"Question {n}: I couldn't tell from \"{raw}\". Please answer `{n}. yes` or `{n}. no`.")
    if unknown:
        lines.append(f"There's no question {', '.join(map(str, unknown))} for {name}.")
    left = [i + 1 for i, q in enumerate(qs) if not q.get("answer")]
    lines.append(f"*{name} total: {r.get('total_shown') or '?'}*")
    if left:
        lines.append("Still open: " + ", ".join(map(str, left)))
    else:
        r["final"] = True
        try:
            r["monday"] = monday.post_ready(shop)
            lines.append(f"All questions answered: the chart is final. Posted \"Chart is ready for JE\" on <{r['monday']}|monday.com>, "
                         f"<@{SLACK_FRANYESKA}>.")
        except Exception as e:
            r["monday_error"] = f"{type(e).__name__}: {e}"
            lines.append(f"All questions answered: the chart is final, <@{SLACK_FRANYESKA}>. "
                         f"(Couldn't post on monday.com: {str(e)[:150]}. <@{SLACK_JULIO}>, please post it by hand.)")
    path.write_text(json.dumps(r, indent=1, default=str))
    slack("\n".join(lines), thread_ts=thread_ts)


def main():
    runs = open_runs()
    if not runs:
        return
    oldest = min(float(r.get("slack_ts") or datetime.fromisoformat(r["run_at"]).timestamp()) for _, r in runs.values())
    msgs = []   # (shop the message is about, or None, message, thread to reply in)
    for shop, (_, r) in runs.items():
        if r.get("slack_ts"):
            msgs += [(shop, m, r["slack_ts"]) for m in replies(r["slack_ts"])]
    msgs += [(None, m, m["ts"]) for m in history(str(oldest)) if not m.get("thread_ts") or m.get("thread_ts") == m["ts"]]
    seen = set()
    for shop, m, thread in sorted(msgs, key=lambda x: float(x[1]["ts"])):
        if m.get("user") not in PEOPLE or m.get("bot_id") or m["ts"] in seen:
            continue
        seen.add(m["ts"])
        runs = open_runs()
        if not runs:
            return
        done = set().union(*[set(r.get("processed_ts", [])) for _, r in runs.values()])
        if m["ts"] in done:
            continue
        parsed, unplaced = parse(m.get("text", ""), sorted(runs), thread_shop=shop)
        for s, answers in parsed.items():
            if s in runs:
                path, r = runs[s]
                r.setdefault("processed_ts", []).append(m["ts"])
                path.write_text(json.dumps(r, indent=1, default=str))
                handle(s, path, r, answers, thread)
        if unplaced:
            for s, (path, r) in runs.items():
                r.setdefault("processed_ts", []).append(m["ts"])
                path.write_text(json.dumps(r, indent=1, default=str))
            slack("Which shop are these answers for? Please start the message with *Boca* or *Davie* "
                  "(or reply in that shop's report thread).", thread_ts=thread)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc()
        sys.exit(1)
