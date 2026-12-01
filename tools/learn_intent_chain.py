"""Learn, offline, the thread of a conversation: which question naturally follows which (--intent_selection markov).

A human dialogue follows a thread: after "how are you?" one rarely asks "what is your name?". Before a run, this
script asks the LLM once per intent: "after a question of this kind, which kinds of question come naturally next, and
with what probability?", plus once "which kinds of question open a conversation?". Each question is asked REPEATS
times and the answers are averaged, so one odd answer does not decide. The result is a transition matrix
(resources/reference/intent_chain_<contract>.json) that intent_schedule.py samples from during the run.

Check against the contract (no LLM): an intent B "follows the thread" of A when B takes as precondition an entity A
creates or uses (RegisterPfasSubstance -> AssignFunctionalGroup). The report gives, for every intent, the share of the
learned probability that goes to such follow-ups, and lists the strongest transitions.

    python tools/learn_intent_chain.py --contract OntoPFAS_contract_v5.yaml          (VPN: uses the LIRIS server)
    python tools/learn_intent_chain.py --contract OntoPFAS_contract_v5.yaml --check  (report on an existing file)
"""
import argparse
import datetime
import json
import os
import re
import sys

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
START = "__start__"


def defaults_from_conf():
    """Host and key as written in conf.py (the generator's defaults), without importing it (it parses argv)."""
    text = open(os.path.join(ROOT, "conf.py")).read()
    host = re.search(r'--model_host".*?default=\'([^\']+)\'', text)
    key = re.search(r'--api_key".*?default=\'([^\']+)\'', text)
    return (host.group(1) if host else None), (key.group(1) if key else None)


def intent_list(ops):
    lines = []
    for name, d in ops.items():
        needs = ", ".join(s[:-3] for s in d["preconditions"]["slots"] if s.endswith("_id")) or "nothing"
        lines.append(f"- {name}: {d['preconditions']['description']} (needs an existing: {needs})")
    return "\n".join(lines)


def ask(client, model, ops, previous):
    names = list(ops)
    if previous == START:
        situation = "A new conversation is starting. Which kind of question would most naturally OPEN it?"
    else:
        situation = (f"The last question in the conversation was of kind {previous}: "
                     f"\"{ops[previous]['preconditions']['description']}\". Which kind of question would most "
                     f"naturally come NEXT, the way a human conversation follows a thread (one does not ask "
                     f"'what is your name?' right after 'how are you?')?")
    prompt = (f"Two people talk about PFAS (forever chemicals) monitoring data. These are the kinds of question "
              f"their conversation can contain:\n{intent_list(ops)}\n\n{situation}\n\nGive a probability to EVERY "
              f"kind ({', '.join(names)}), summing to 1. Give high probability to natural continuations, low or 0 to "
              f"abrupt jumps. Answer with one JSON object {{kind: probability}} and nothing else.")
    resp = client.chat(model=model, messages=[{"role": "user", "content": prompt}], format="json",
                       options={"temperature": 0.7})
    raw = json.loads(resp["message"]["content"])
    probs = {n: max(float(raw.get(n, 0) or 0), 0.0) for n in names}
    total = sum(probs.values())
    return {n: p / total for n, p in probs.items()} if total > 0 else None


def thread_followers(ops):
    """A -> intents taking as precondition an id slot that A creates or uses."""
    out = {}
    for a, da in ops.items():
        ids = {s for s in {**da["preconditions"]["slots"], **da["postconditions"]["slots"]} if s.endswith("_id")}
        out[a] = [b for b, db in ops.items() if ids & set(db["preconditions"]["slots"])]
    return out


def report(chain, ops):
    follow = thread_followers(ops)
    print("intent -> share of probability on thread follow-ups | strongest next intents")
    for a, row in chain["transitions"].items():
        top = sorted(row.items(), key=lambda kv: -kv[1])[:3]
        share = "" if a == START else f"{sum(row.get(b, 0) for b in follow[a]):.0%}"
        print(f"  {a:26} {share:>5} | " + ", ".join(f"{b} {p:.2f}" for b, p in top))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--contract", required=True)
    ap.add_argument("--model", default="gpt-oss:120b")
    ap.add_argument("--repeats", type=int, default=3)
    ap.add_argument("--check", action="store_true", help="only print the report of an existing chain")
    args = ap.parse_args()
    contract_path = args.contract if os.path.exists(args.contract) else os.path.join(ROOT, "resources/contracts", args.contract)
    ops = yaml.safe_load(open(contract_path))["intents"]
    out = os.path.join(ROOT, "resources/reference", f"intent_chain_{os.path.splitext(os.path.basename(contract_path))[0]}.json")
    if args.check:
        report(json.load(open(out)), ops)
        return
    from ollama import Client
    host, key = defaults_from_conf()
    client = Client(host=host, headers={"Authorization": f"Bearer {key}"}, timeout=600)
    transitions, raw = {}, {}
    for previous in [START] + list(ops):
        answers = []
        for r in range(args.repeats):
            try:
                p = ask(client, args.model, ops, previous)
            except Exception as e:                          # one bad answer is skipped, the others are averaged
                print(f"  {previous} #{r + 1}: {str(e)[:80]}", file=sys.stderr)
                continue
            if p:
                answers.append(p)
        if not answers:
            sys.exit(f"no usable answer for {previous}: try again (server down?)")
        transitions[previous] = {n: round(sum(a[n] for a in answers) / len(answers), 4) for n in ops}
        raw[previous] = answers
        print(f"{previous}: {len(answers)} answers")
    chain = {"contract": os.path.basename(contract_path), "model": args.model, "repeats": args.repeats,
             "made": datetime.datetime.now().isoformat(timespec="seconds"), "transitions": transitions, "raw": raw}
    json.dump(chain, open(out, "w"), indent=1)
    print(f"written {out}\n")
    report(chain, ops)


if __name__ == "__main__":
    main()
