"""Strategy names with their timeframe - one place for the desk cards and the Pine titles.

    python pine_deployed/_1m_staging/set_titles.py            # dry run: prints old -> new
    python pine_deployed/_1m_staging/set_titles.py --write

Name rule: the card's name + " <tf>m" when the name does not already say its timeframe
(e.g. "Nasdaq Active Flag" -> "Nasdaq Active Flag 5m"; "Dow 15m Box Breakout" stays).
Writes:
  * strategies/<engine>/<id>.yaml and backtest/strategies/<engine>/<id>.yaml: `name:` (+ the header comment)
  * pine_deployed/<MKT>/<file>.pine: strategy(title = "<name> (<cap text>) [1m chart]", shorttitle = "<name>"),
    the file renamed to "<name>.pine" ("/" -> "-"), index.csv card_name / pine_file updated.
Run it again after any 1m generator (make_*_1m.py, make_new.py --stage1m): the generators write the old titles.
Only names and titles change - no input, rule or setting.
"""
from __future__ import annotations

import csv
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]          # pattern_desk
PD = ROOT / "pine_deployed"
WRITE = "--write" in sys.argv
TF_IN_NAME = re.compile(r"\b\d+m\b")


def card_files(cid: str):
    out = []
    for base in (ROOT / "strategies", ROOT / "backtest" / "strategies"):
        out += list(base.glob(f"*/{cid}.yaml"))
    return out


def card_tf(path: Path) -> int:
    m = re.search(r"^\s+timeframe:\s*(\d+)", path.read_text(encoding="utf-8"), re.M)
    assert m, f"no timeframe in {path}"
    return int(m.group(1))


def new_name(name: str, tf: int) -> str:
    return name if TF_IN_NAME.search(name) else f"{name} {tf}m"


def main():
    rows = list(csv.reader(open(PD / "index.csv", newline="", encoding="utf-8")))
    h = rows[0]
    ci, cn, pf = h.index("card_id"), h.index("card_name"), h.index("pine_file")
    changes = 0
    for r in rows[1:]:
        cid = r[ci]
        files = card_files(cid)
        assert files, f"no card yaml for {cid}"
        main_card = [f for f in files if f.parts[-3] == "strategies" and f.parents[2] == ROOT][0]
        text = main_card.read_text(encoding="utf-8")
        old = re.search(r"^name:[ \t]*([^\r\n]+)", text, re.M).group(1).strip()
        tf = card_tf(main_card)
        name = new_name(old, tf)
        # ---- cards
        for f in files:
            t = f.read_bytes().decode("utf-8")
            m = re.search(r"^name:[ \t]*([^\r\n]+)", t, re.M)
            if not m:
                continue
            t2 = t[:m.start()] + f"name: {name}" + t[m.end():]
            t2 = t2.replace(f"# {m.group(1).strip()}  -  generated", f"# {name}  -  generated", 1)
            if t2 != t:
                changes += 1
                print(f"card  {f.relative_to(ROOT)}: {m.group(1).strip()!r} -> {name!r}")
                if WRITE:
                    f.write_bytes(t2.encode("utf-8"))
        # ---- pine title + file name
        src = PD / r[pf]
        p = src.read_bytes().decode("utf-8")
        m = re.search(r'strategy\(\s*"([^"]*)"', p)
        assert m, f"no strategy() title in {src}"
        cap = re.search(r"\(([^()]*(?:cap|stop|skip)[^()]*)\)", m.group(1))
        title = f"{name}" + (f" ({cap.group(1)})" if cap else "") + " [1m chart]"
        p2 = p[:m.start(1)] + title + p[m.end(1):]
        if re.search(r'shorttitle\s*=\s*"[^"]*"', p2):
            p2 = re.sub(r'shorttitle\s*=\s*"[^"]*"', f'shorttitle = "{name}"', p2, count=1)
        else:
            p2 = p2.replace(f'"{title}"', f'"{title}", shorttitle = "{name}"', 1)
        dst = src.with_name(name.replace("/", "-") + ".pine")
        if p2 != p or dst != src:
            changes += 1
            print(f"pine  {r[pf]}: {m.group(1)!r} -> {title!r}" + (f"  file -> {dst.name}" if dst != src else ""))
            if WRITE:
                src.write_bytes(p2.encode("utf-8"))
                if dst != src:
                    assert not dst.exists(), dst
                    src.rename(dst)
        r[cn] = name
        r[pf] = dst.relative_to(PD).as_posix()
    if WRITE:
        csv.writer(open(PD / "index.csv", "w", newline="", encoding="utf-8"), lineterminator="\n").writerows(rows)
    print(f"\n{changes} changes" + ("" if WRITE else " (dry run - add --write)"))


if __name__ == "__main__":
    main()
