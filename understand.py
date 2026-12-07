"""Reads a plain-text Slack answer from Julio or Franyeska with Claude (headless `claude -p`).

Claude only turns the message into a list of proposed actions. answers.py checks every one
against the run's questions and the tab before changing anything, and anything Claude isn't sure
about comes back as a question for the thread. Claude has no tools here: it can't touch the sheet,
Slack or anything else.
"""
import json
import os
import shutil
import subprocess
from pathlib import Path

CLAUDE = shutil.which("claude") or str(Path.home() / ".local/bin/claude")
MODEL = "sonnet"
# Long-lived token from `claude setup-token`, saved by Julio (chmod 600). Never print it.
TOKEN_FILE = Path.home() / ".config/tunerite-accrual/claude-token"

SCHEMA = {
    "type": "object",
    "properties": {
        "shops": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "shop": {"type": "string"},
                "answers": {"type": "array", "items": {"type": "object", "properties": {
                    "q": {"type": "integer"}, "answer": {"type": "string", "enum": ["yes", "no"]},
                    "quote": {"type": "string"}}, "required": ["q", "answer", "quote"]}},
                "remove_ros": {"type": "array", "items": {"type": "object", "properties": {
                    "ro": {"type": "integer"}, "quote": {"type": "string"}}, "required": ["ro", "quote"]}},
                "remove_amounts": {"type": "array", "items": {"type": "object", "properties": {
                    "ro": {"type": "integer"}, "amount": {"type": "number"}, "quote": {"type": "string"}},
                    "required": ["ro", "amount", "quote"]}},
                "ask_back": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["shop", "answers", "remove_ros", "remove_amounts", "ask_back"]}},
        "status_request": {"type": "boolean"},
        "ask_back": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["shops", "status_request", "ask_back"],
}

RULES = """You read Slack replies for Tune Rite Auto's monthly Parts AJE (parts accrual), closing {month}.
The bot posted numbered questions per shop asking whether one-off part purchases were paid in {month}.
Julio (owner) or Franyeska (bookkeeper) answered in plain text. Turn the message into actions.
Return JSON only, matching the schema. Every action needs "quote": the exact words it came from.

How to read answers:
- People often answer by RO number ("#53355: yes", "RO 47492 all paid in november") instead of the
  question number. Map those to every open question on that RO.
- "paid in {month}", "yes" => answer yes. "paid in <another month>", "no" => answer no.
- An answer can split an RO: "driveshaft $650 remove, paid in december; transfer case paid in november"
  => no for the driveshaft question, yes for the transfer case question. Match parts by name or amount.
- "remove it" / "delete it" said about a question's purchase means answer no (don't add it). It does NOT
  mean removing the RO's existing row, unless the message clearly says to take the RO off the chart.
- remove_ros: only when the message clearly says to take an RO off the chart/tab (e.g. "remove these
  tickets from the chart"). The RO must be on that shop's tab.
- remove_amounts: when the message says one specific amount already on an RO's row should come off
  (e.g. "this sublet was paid in december so delete it"). Use a term shown in that row's amount.
  If you can't tell which term, use ask_back instead.
- If the message conflicts with itself (an RO is both removed and "paid in {month}", or yes and no for
  the same purchase), do not act on it: put a short, plain question in ask_back naming the RO.
- Anything else you can't place with confidence goes in ask_back. Never guess. Never answer a question
  the message doesn't address. Leave out shops the message doesn't mention.
- Which shop: a reply inside a shop's report thread is for that shop unless it says otherwise. A top-level
  message says the shop by name ("Boca", "Davie") before its answers; RO numbers can also tell you
  (each RO appears in only one shop's list below).
- status_request: true if they ask whether it's done, the status, the total, or what's still open.
- ask_back items are short questions for Julio, in plain shop/accounting words, no code.

Open shops:
{shops}

Message ({where}):
<<<
{text}
>>>"""


def _shop_block(shop, name, questions, rows, added=()):
    lines = [f"## {name} (shop key \"{shop}\")", "Open questions (q #, RO, customer, part, vendor, amount):"]
    for i, q in enumerate(questions, 1):
        if q.get("answer"):
            continue
        amt = f"${q['amount']:,.2f}" if "amount" in q else ""
        lines.append(f"  {i}. RO {q['ro']} {str(q['desc']).strip()} | {q.get('part', '').strip()} | "
                     f"{q.get('vendor', '')} | {amt} | {q['ask']}")
    lines.append("Rows on the tab now (RO, customer, amount as typed):")
    lines += [f"  RO {x['ro']} {str(x['desc']).strip()} | {x['amount']}" for x in rows]
    if added:
        lines.append("What the tool itself put on those rows this month (part, vendor, type, amount):")
        for a in added:
            for pt in a.get("parts") or []:
                lines.append(f"  RO {a['ro']} | {str(pt.get('part', '')).strip()} | {pt.get('vendor', '')} | "
                             f"{pt.get('type', '')} | ${pt.get('amount', 0):,.2f}")
    return "\n".join(lines)


def read(text, month, shops, thread_shop=None):
    """shops: {shop: (name, questions, tab rows, parts the tool added)}. Returns Claude's parsed proposal (dict).
    Raises on any failure, so the caller can retry later."""
    block = "\n\n".join(_shop_block(s, *v) for s, v in shops.items())
    where = f"a reply in the {shops[thread_shop][0]} report thread" if thread_shop in shops else "a top-level channel message"
    prompt = RULES.format(month=month, shops=block, where=where, text=text)
    env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE_CODE_")}
    if TOKEN_FILE.exists():   # launchd jobs can't reach the keychain sign-in
        env["CLAUDE_CODE_OAUTH_TOKEN"] = TOKEN_FILE.read_text().strip()
    out = subprocess.run(
        [CLAUDE, "-p", "--model", MODEL, "--output-format", "json", "--tools", "", "--no-session-persistence",
         "--setting-sources", "", "--json-schema", json.dumps(SCHEMA)],
        input=prompt, capture_output=True, text=True, timeout=300, env=env, cwd=str(Path.home()))
    if out.returncode != 0:
        raise RuntimeError(f"claude exited {out.returncode}: {(out.stderr or out.stdout)[-300:]}")
    d = json.loads(out.stdout)
    if d.get("is_error") or not isinstance(d.get("structured_output"), dict):
        raise RuntimeError(f"claude gave no answer: {str(d.get('result'))[:300]}")
    return d["structured_output"]
