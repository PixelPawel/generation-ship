"""Set the 'Printed Star' / 'Star Card' cells of cards in every card CSV (data/ and data/translations/), matched by the
card's Link (PNG name, the same in every language). Only the two cells' characters are replaced in the file text;
every other byte (BOM, line endings, quoting) stays as it is.

Usage: python tools/set_printed_stars.py "<Link>=<stars>" [...] [--apply]
       e.g. "GS Sector 1 67x44mm3.png=0"   (0 stars -> Printed Star empty, Star Card No)
Without --apply: report only. Rebake afterwards: python tools/bake_card_data.py
"""
import glob, os, sys

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data")
APPLY = "--apply" in sys.argv
STAR = "⭐"
BOM = b"\xef\xbb\xbf"
WANT = {}
for a in sys.argv[1:]:
    if a.startswith("--"): continue
    link, n = a.rsplit("=", 1)
    WANT[link] = int(n)


def records(text):
    """CSV records with each field's (start, end) span in text (quotes included)."""
    recs, fields, i, n, fs = [], [], 0, len(text), 0
    while i <= n:
        if i < n and text[i] == '"' and i == fs:
            i += 1
            while i < n:
                if text[i] == '"':
                    if i + 1 < n and text[i + 1] == '"': i += 2; continue
                    i += 1; break
                i += 1
            continue
        if i == n or text[i] in ",\r\n":
            fields.append((fs, i))
            if i == n or text[i] != ",":
                if not (len(fields) == 1 and fields[0][0] == fields[0][1]): recs.append(fields)
                fields = []
                if i < n and text[i] == "\r" and i + 1 < n and text[i + 1] == "\n": i += 1
            i += 1; fs = i; continue
        i += 1
    return recs


def val(text, sp):
    v = text[sp[0]:sp[1]]
    return v[1:-1].replace('""', '"') if v.startswith('"') else v


def files():
    return sorted(glob.glob(ROOT + "/*.csv") + glob.glob(ROOT + "/translations/*.csv"))


if __name__ == "__main__":
    for path in files():
        raw = open(path, "rb").read()
        bom = raw.startswith(BOM)
        text = raw.decode("utf-8-sig")
        recs = records(text)
        if not recs: continue
        h = [val(text, sp) for sp in recs[0]]
        if "Printed Star" not in h or "Link" not in h: continue
        iL, iP, iN = h.index("Link"), h.index("Printed Star"), h.index("Name")
        iS = h.index("Star Card") if "Star Card" in h else (h.index("Star card") if "Star card" in h else None)
        edits, changes = [], []
        for r in recs[1:]:
            if len(r) <= iP: continue
            link = val(text, r[iL])
            if link not in WANT: continue
            nm, n = val(text, r[iN]), WANT[link]
            p, s = STAR * n, ("Yes" if n else "No")
            if val(text, r[iP]) != p:
                changes.append(f"{link} {nm}: Printed Star {val(text, r[iP]).count(STAR)} -> {n}"); edits.append((r[iP], p))
            if iS is not None and val(text, r[iS]) != s and val(text, r[iS]) in ("Yes", "No", "", "None"):
                changes.append(f"{link} {nm}: Star Card {val(text, r[iS]) or '-'} -> {s}"); edits.append((r[iS], s))
        if not changes: continue
        print(os.path.relpath(path, ROOT)); [print("   " + c) for c in changes]
        if APPLY:
            for (a, b), new in sorted(edits, reverse=True): text = text[:a] + new + text[b:]
            open(path, "wb").write((BOM if bom else b"") + text.encode("utf-8"))
    print("applied" if APPLY else "dry run (add --apply)")
