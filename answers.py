"""Reads Julio's and Franyeska's answers in #parts-accrual and applies them
(launchd com.tunerite.parts-accrual-answers, every 15 minutes).

Only does anything while a monthly report (runs/YYYY-MM-<shop>.json) still has open questions.
It reads replies in the report's thread, and also top-level messages posted after the report.

Two ways to answer:
  - Numbered lines, "<question #>. yes/no ..." (read directly, no AI):
      yes / "paid in <closing month>"          -> add that part to the tab
      no / "<another month>"                   -> leave it out
  - Plain text, e.g. "#53355: yes, paid in november", "remove 53556 from the chart",
    "RO 47492: the sublet was paid in december, delete it", "done?". understand.py has Claude turn
    it into proposed actions; this file checks each one against the questions and the tab before
    changing anything, and asks in the thread about anything unclear or contradictory.
Every message it reads gets a reply in the thread: what it changed, what it couldn't tell, the new
total and what's still open. When every question of a shop is answered, the chart is final: it says
so and posts "Chart is ready for JE" on monday.com.
"""
import json
import re
import sys
import traceback
from collections import Counter
from datetime import datetime

import accrual
import monday
import tekmetric_db
import understand
from accrual import MONTHS, money, parse_tab
from config import RUNS_DIR, SHOPS, SLACK_FRANYESKA, SLACK_JULIO, TZ
from notify import history, replies, slack
from sheets import Sheet

PEOPLE = {SLACK_JULIO, SLACK_FRANYESKA}
LINE = re.compile(r"^\s*(?:#|q)?\s*(\d{1,3})\s*[\.\)\-:]\s*(.+)$", re.I)
MAX_READ_TRIES = 3   # Claude failures on one message before asking for numbered answers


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
    """Strict reader for numbered answers. Returns ({shop: {question #: raw answer}}, unplaced lines,
    plain) where plain is True when the message has other text that needs the smart reader."""
    out, unplaced, plain = {}, [], False
    shop = thread_shop
    for line in text.splitlines():
        if not line.strip():
            continue
        low = line.lower()
        m = LINE.match(line)
        if not m:
            named = [s for s in SHOPS if s in low or SHOPS[s]["name"].lower() in low]
            if named:
                shop = named[0]
            if not named or len(re.sub(r"[^a-z]", "", low)) > 12:   # more than a "Boca:" header
                plain = True
            continue
        target = shop or (shops_open[0] if len(shops_open) == 1 else None)
        if target is None:
            unplaced.append(line.strip())
            continue
        out.setdefault(target, {})[int(m.group(1))] = m.group(2).strip()
    return out, unplaced, plain


def open_runs():
    runs = {}
    for p in sorted(RUNS_DIR.glob("*-*.json")):
        r = json.loads(p.read_text())
        if r.get("questions") and not r.get("final"):
            runs[r["shop"]] = (p, r)
    return runs


def closing_month(r):
    return MONTHS[int(r["month"].split("-")[1]) - 1]


def terms(v):
    """The numbers added up in an amount cell, in order and with repeats: '=35+35+9' -> [35.0, 35.0, 9.0]."""
    if isinstance(v, (int, float)):
        return [round(float(v), 2)]
    out = []
    for t in str(v or "").lstrip("=").split("+"):
        try:
            out.append(round(float(t), 2))
        except ValueError:
            pass
    return out


def tab(r):
    year = int(r["month"].split("-")[0])
    sheet = Sheet(SHOPS[r["shop"]]["sheets"][year])
    layout = parse_tab(sheet.grid(r["new_tab"]))
    return sheet, sheet.tabs()[r["new_tab"]], layout


def apply_changes(r, yes_items, remove_ros=(), remove_amounts=()):
    """Remove ROs / amounts, then add the confirmed one-off parts. Returns the new total."""
    year, month = map(int, r["month"].split("-"))
    start, end = accrual.month_bounds(year, month)
    sheet, sid, layout = tab(r)
    rows = [dict(x) for x in layout["rows"] if x["ro"] not in set(remove_ros)]
    by_ro = {x["ro"]: x for x in rows}
    for ro, amt in remove_amounts:
        row = by_ro[ro]
        t = terms(row["amount"])
        t.remove(round(amt, 2))
        row["amount"] = "=" + "+".join(money(x) for x in t)
    ros = {ro["number"]: ro for ro in tekmetric_db.ros(SHOPS[r["shop"]]["shop_id"])}
    # Repeated prices are real (two carpets at $458.26): count how many times each price is
    # already on the row, and only skip as many as are already there.
    typed = {x["ro"]: Counter(terms(x["amount"])) for x in rows}
    for q in yes_items:
        if "amount" not in q:            # "...Remove it?" answered yes
            rows = [x for x in rows if x["ro"] != q["ro"]]
            by_ro.pop(q["ro"], None)
            continue
        add = round(q["amount"], 2)
        row = by_ro.get(q["ro"])
        if row:
            if typed.get(q["ro"], Counter())[add] > 0:
                typed[q["ro"]][add] -= 1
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


def status_lines(r):
    name = SHOPS[r["shop"]]["name"]
    left = [i + 1 for i, q in enumerate(r["questions"]) if not q.get("answer")]
    if r.get("final") or not left:
        return [f"*{name}: final, total {r.get('total_shown') or '?'}*"]
    return [f"*{name} total so far: {r.get('total_shown') or '?'}*",
            f"Still open ({len(left)}): " + ", ".join(f"{n} (RO {r['questions'][n - 1]['ro']})" for n in left)]


def handle(shop, path, r, decided, thread_ts, remove_ros=(), remove_amounts=(), ask_back=(), status=False):
    """Apply one message's checked answers to a shop and reply in the thread.
    decided: {question #: ('yes'|'no'|None, raw text)}; None means unclear."""
    qs = r["questions"]
    yes, no, unclear, unknown = [], [], [], []
    for num, (d, raw) in sorted(decided.items()):
        if not 1 <= num <= len(qs):
            unknown.append(num)
            continue
        q = qs[num - 1]
        if q.get("answer"):
            continue   # answered before
        if d is None or (d == "yes" and "amount" not in q and "remove" not in q["ask"].lower()):
            unclear.append((num, raw))
            continue
        q["answer"], q["answer_text"] = d, raw
        (yes if d == "yes" else no).append((num, q))
    if not (yes or no or unclear or unknown or remove_ros or remove_amounts or ask_back or status):
        return
    name = SHOPS[shop]["name"]
    lines = []
    if yes or remove_ros or remove_amounts:
        r["total_shown"] = apply_changes(r, [q for _, q in yes], remove_ros, remove_amounts)
        r.setdefault("text_changes", []).append({"removed_ros": list(remove_ros), "removed_amounts": list(remove_amounts),
                                                 "at": datetime.now(TZ).isoformat()})
        lines.append(f"Applied to {r['new_tab']} ({name}):")
        lines += [f"• Took RO {ro} off the tab" for ro in remove_ros]
        lines += [f"• RO {ro}: removed ${amt:,.2f}" for ro, amt in remove_amounts]
        lines += [f"• {n}. RO {q['ro']} {str(q['desc']).strip()}: " +
                  (f"{q.get('vendor', '')} ${q['amount']:,.2f}" if "amount" in q else "removed from the tab") for n, q in yes]
    if no:
        lines.append("Left out: " + ", ".join(f"{n} (RO {q['ro']})" for n, q in no))
    for n, raw in unclear:
        lines.append(f"Question {n}: I couldn't tell from \"{raw}\". Was it paid in {closing_month(r)}?")
    if unknown:
        lines.append(f"There's no question {', '.join(map(str, unknown))} for {name}.")
    lines += [f"❓ {a}" for a in ask_back]
    left = [i + 1 for i, q in enumerate(qs) if not q.get("answer")]
    if left:
        lines += status_lines(r)
    else:
        r["final"] = True
        lines.append(f"*{name} total: {r.get('total_shown') or '?'}*")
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


def check(shop, r, rows, proposal):
    """Turn Claude's proposal for one shop into actions this file trusts.
    Returns (decided, remove_ros, remove_amounts, ask_back)."""
    qs = r["questions"]
    on_tab = {x["ro"]: x for x in rows}
    decided, ask = {}, list(proposal.get("ask_back") or [])
    for a in proposal.get("answers") or []:
        n = a.get("q")
        if not isinstance(n, int) or not 1 <= n <= len(qs) or qs[n - 1].get("answer"):
            continue
        if n in decided and decided[n][0] != a["answer"]:
            decided.pop(n)
            ask.append(f"Question {n} (RO {qs[n - 1]['ro']}): I read both yes and no. Was it paid in {closing_month(r)}?")
            continue
        decided[n] = (a["answer"], a.get("quote", ""))
    yes_ros = {qs[n - 1]["ro"] for n, (d, _) in decided.items() if d == "yes"}
    remove_ros = []
    for x in proposal.get("remove_ros") or []:
        ro = x.get("ro")
        if ro in yes_ros:
            ask.append(f"RO {ro}: you said to take it off the chart, and also that a purchase on it was paid in "
                       f"{closing_month(r)}. Remove the whole RO, or keep it and add the purchase?")
            decided = {n: v for n, v in decided.items() if qs[n - 1]["ro"] != ro}
        elif ro not in on_tab:
            ask.append(f"RO {ro} isn't on the {r['new_tab']} tab, so there was nothing to remove.")
        elif ro not in remove_ros:
            remove_ros.append(ro)
    # Questions on a removed RO that weren't answered: the RO is gone, so they're a no.
    for n, q in enumerate(qs, 1):
        if q["ro"] in remove_ros and not q.get("answer") and n not in decided:
            decided[n] = ("no", f"RO {q['ro']} taken off the chart")
    remove_amounts = []
    for x in proposal.get("remove_amounts") or []:
        ro, amt = x.get("ro"), round(float(x.get("amount") or 0), 2)
        row = on_tab.get(ro)
        if ro in remove_ros:
            continue
        if not row or amt not in terms(row["amount"]):
            ask.append(f"RO {ro}: I couldn't find ${amt:,.2f} on its row, so I left it. Which amount should come off?")
        elif len(terms(row["amount"])) == 1:
            ask.append(f"RO {ro}: ${amt:,.2f} is the whole row. Should the RO come off the chart?")
        else:
            remove_amounts.append((ro, amt))
    return decided, remove_ros, remove_amounts, ask


def mark_read(runs, ts):
    for _, (path, r) in runs.items():
        if ts not in r.setdefault("processed_ts", []):
            r["processed_ts"].append(ts)
        path.write_text(json.dumps(r, indent=1, default=str))


def read_plain(m, thread_shop, runs):
    """Smart path for one plain-text message. Returns True when it was handled (or given up on);
    False when Claude couldn't be reached and it should be tried again next run."""
    any_r = next(iter(runs.values()))[1]
    ctx, rows_by = {}, {}
    for s, (_, r) in runs.items():
        rows = tab(r)[2]["rows"]
        rows_by[s] = rows
        ctx[s] = (SHOPS[s]["name"], r["questions"], rows, (r.get("updated") or []) + (r.get("added") or []))
    try:
        prop = understand.read(m.get("text", ""), closing_month(any_r), ctx, thread_shop)
    except Exception as e:
        print(f"{datetime.now(TZ):%Y-%m-%d %H:%M} couldn't read {m['ts']}: {e}", file=sys.stderr)
        for s, (path, r) in runs.items():
            tries = r.setdefault("read_tries", {})
            tries[m["ts"]] = tries.get(m["ts"], 0) + 1
            path.write_text(json.dumps(r, indent=1, default=str))
        if max(r.get("read_tries", {}).get(m["ts"], 0) for _, r in runs.values()) < MAX_READ_TRIES:
            return False   # try again next run
        mark_read(runs, m["ts"])
        slack("Sorry, I couldn't read that message. Please answer with the question numbers, like `1. yes` or `2. no`.",
              thread_ts=m.get("thread_ts") or m["ts"])
        return True
    mark_read(runs, m["ts"])   # before changing anything, so a crash can't apply it twice
    thread_for = {s: (m.get("thread_ts") if thread_shop == s else None) or r.get("slack_ts") or m["ts"]
                  for s, (_, r) in runs.items()}
    done = set()
    for sp in prop.get("shops") or []:
        s = sp.get("shop")
        if s not in runs or s in done:
            continue
        done.add(s)
        path, r = runs[s]
        decided, rm_ros, rm_amts, ask = check(s, r, rows_by[s], sp)
        handle(s, path, r, decided, thread_for[s], rm_ros, rm_amts, ask, status=prop.get("status_request"))
    if prop.get("status_request"):
        for s, (path, r) in runs.items():
            if s not in done:
                slack("\n".join(status_lines(r)), thread_ts=thread_for[s])
                done.add(s)
    if prop.get("ask_back") or not done:
        extra = list(prop.get("ask_back") or []) or [
            "I didn't find any answers in that message. Reply in a shop's thread, e.g. `#53355: paid in "
            f"{closing_month(any_r).lower()}` or `4. yes`."]
        slack("\n".join(f"❓ {a}" for a in extra), thread_ts=m.get("thread_ts") or m["ts"])
    return True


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
        parsed, unplaced, plain = parse(m.get("text", ""), sorted(runs), thread_shop=shop)
        if plain or not parsed:
            read_plain(m, shop, runs)
            continue
        for s, answers in parsed.items():
            if s in runs:
                path, r = runs[s]
                r.setdefault("processed_ts", []).append(m["ts"])
                path.write_text(json.dumps(r, indent=1, default=str))
                closing = closing_month(r)
                handle(s, path, r, {n: (decide(raw, closing), raw) for n, raw in answers.items()}, thread)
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
