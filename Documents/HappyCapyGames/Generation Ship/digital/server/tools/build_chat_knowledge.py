"""Builds the dashboards' chat knowledge pack (English rules, card texts, product facts) from the game folders and
uploads it to the HCG server (PUT /v1/hub/chat/knowledge, the hub token from ~/.hcg_hub_token). Runs on the PC.

    python tools/build_chat_knowledge.py              # build + upload (replaces the whole pack)
    python tools/build_chat_knowledge.py --dry-run    # build only, write the markdown to tools/_knowledge/
    python tools/build_chat_knowledge.py --api URL    # another server (default https://api.happycapygames.com)

Rerun after rules, cards or products change. A source that is missing is skipped with a warning; the pack keeps
what was found. The chat looks rules up by tool (search_knowledge / read_knowledge); nothing here goes into the
always-loaded prompt except each document's name and title.
"""
import csv
import io
import json
import re
import sys
import tomllib
import urllib.request
from pathlib import Path

HCG = Path.home() / "Documents" / "HappyCapyGames"
GS = HCG / "Generation Ship"
GS_DATA = GS / "digital" / "generation-ship" / "data"
RULEBOOK = GS / "Layout" / "InDesign" / "_automation" / "rulebook_redesign" / "l10n" / "strings_EN.json"
SUC = HCG / "Heir_to_the_Throne"
RR = HCG / "Rink Rumble"
UPR = HCG / "Uprising Digital" / "uprising"
HYB = HCG / "Hubris"
OUT = Path(__file__).resolve().parent / "_knowledge"
API = "https://api.happycapygames.com"

missing: list[str] = []


def need(p: Path) -> Path | None:
    if p.is_file():
        return p
    missing.append(str(p))
    print("  missing:", p)
    return None


def read_csv(p: Path, delimiter: str = ",") -> list[dict]:
    text = p.read_text(encoding="utf-8-sig")
    return list(csv.DictReader(io.StringIO(text), delimiter=delimiter))


def card_sections(rows: list[dict], name_col: str = "Name", skip: tuple = (), level: str = "###") -> str:
    out = []
    for r in rows:
        name = (r.get(name_col) or "").strip()
        if not name:
            continue
        lines = [f"{level} {name}"]
        for k, v in r.items():
            if not k or k == name_col or k in skip or v is None:
                continue
            v = re.sub(r"\s*\n\s*", " / ", str(v).strip())
            if v:
                lines.append(f"- {k.strip()}: {v}")
        out.append("\n".join(lines))
    return "\n\n".join(out)


def pdf_text(p: Path) -> str:
    from pypdf import PdfReader
    pages = PdfReader(str(p)).pages
    return "\n\n".join(f"## Page {i}\n\n{(pg.extract_text() or '').strip()}" for i, pg in enumerate(pages, 1))


# ---------------------------------------------------------------- Generation Ship

ICON = {"cdust": "Dust", "cliquids": "Liquids", "cmetals": "Metals", "corganix": "Organix", "celectrix": "Electrix",
        "cthrust": "Thrust", "cany": "any supply", "cstar": "Star", "redshirt": "Red Shirt"}


def rule_markup(s: str) -> str:
    s = re.sub(r"\{([a-z]+)\}", lambda m: f"[{ICON.get(m.group(1), m.group(1).capitalize())}]", s)
    s = re.sub(r"\*([^*\n]+)\*", r"**\1**", s)            # game terms
    s = re.sub(r"%([^%\n]+)%", r"**\1**", s)              # red emphasis
    s = re.sub(r"~([^~\n]+)~", r"\1", s)                  # gold text
    s = re.sub(r"_([A-Za-z]+)_", r"\1", s)                # small words in titles
    return s.replace("^", " ").replace("\\n", "\n")


def gs_rules() -> str | None:
    if not need(RULEBOOK):
        return None
    items = json.loads(RULEBOOK.read_text(encoding="utf-8"))
    pages: dict = {}
    for it in items:
        for w in it.get("where") or ["?"]:
            pages.setdefault(w, []).append(rule_markup(it.get("en", "")).strip())
    def order(w):
        m = re.search(r"p(\d+)", w)
        return (0, int(m.group(1))) if m else (1, 0)
    out = ["# Generation Ship: From Dust to Thrust - rule book (redesigned, 26 pages) and player aid",
           "Source: the redesigned English rule book's text (rulebook_redesign/l10n/strings_EN.json). [Dust], [Star]... "
           "are the icons printed in the text. Pages 18-19 are the Generation Fleet solo/co-op mode. Pages 20-23 "
           "(the app, generation ships, thank you) are only titles here."]
    for w in sorted(pages, key=order):
        out.append(f"\n## {'Player aid' if w == 'aid' else 'Rule book ' + w.replace('book ', '')}")
        for s in pages[w]:
            short = len(s) < 50 and "\n" not in s and not s.endswith((".", ":", "!", "?")) and not s.startswith("- ")
            out.append(f"\n### {s}" if short else s)
    return "\n".join(out) + "\n"


GS_DECKS = [("Techs", "Generation Ship Full Card Details - Techs.csv"),
            ("Advanced Sectors", "Generation Ship Full Card Details - Advanced Sectors.csv"),
            ("Dust Sectors", "Generation Ship Full Card Details - Dust Sectors.csv"),
            ("Expeditions", "Generation Ship Full Card Details - Expeditions.csv"),
            ("Promos", "Generation Ship Full Card Details - Promos.csv"),
            ("Dangers (Generation Fleet)", "Generation Ship Full Card Details - Dangers.EN.csv"),
            ("Destinations (Generation Fleet)", "Generation Ship Full Card Details - Destinations.EN.csv")]


def gs_cards() -> str | None:
    out = ["# Generation Ship - every card's printed text",
           "Source: the game's card CSVs (the app reads the same files). Code = the card's id in the app."]
    for deck, fn in GS_DECKS:
        p = need(GS_DATA / fn)
        if p:
            out.append(f"\n## {deck}\n\n" + card_sections(read_csv(p), skip=("Language", "Link")))
    return "\n".join(out) + "\n" if len(out) > 2 else None


def gs_glossary() -> str | None:
    p = need(GS_DATA / "GLOSSARY.md")
    return p.read_text(encoding="utf-8") if p else None


# ---------------------------------------------------------------- products and campaign texts

def products() -> str | None:
    out = ["# Products: SKUs, GTINs, box sizes, ages",
           "Source: the GTIN lists (Marketing/Render/product_shots/GTIN_Produkte.csv per game). Box size in mm "
           "(width x height x depth). Prices, stock and store data are in the dashboards' Products table, not here."]
    for game, folder in [("Generation Ship", GS), ("Succession", SUC), ("Rink Rumble", RR)]:
        p = need(folder / "Marketing" / "Render" / "product_shots" / "GTIN_Produkte.csv")
        if not p:
            continue
        out.append(f"\n## {game}\n")
        out.append("| SKU | GTIN | Product | Box (mm) | Age | Markets |")
        out.append("|---|---|---|---|---|---|")
        for r in read_csv(p, ";"):
            out.append(f"| {r.get('SKU', '')} | {r.get('GTIN', '')} | {r.get('Produktname', '')} | "
                       f"{r.get('Breite (mm)', '')} x {r.get('Höhe (mm)', '')} x {r.get('Tiefe (mm)', '')} | "
                       f"{r.get('Altersempfehlung', '')} | {r.get('Zielmarkt', '')}; {r.get('Weitere Zielmärkte', '')} |")
    return "\n".join(out) + "\n" if len(out) > 2 else None


def campaign_page(title: str, p: Path) -> str:
    d = tomllib.loads(p.read_text(encoding="utf-8"))
    out = [f"## {title}"]
    for sec in d.get("section", []):
        texts = [b.get("alt") or b.get("text") for b in sec.get("block", []) if b.get("alt") or b.get("text")]
        if texts:
            out.append(f"\n### {sec.get('name', '')}\n\n" + "\n\n".join(t.strip() for t in texts))
    return "\n".join(out)


def marketing() -> str | None:
    out = ["# Marketing texts: Gamefound campaign pages and the Steam store page",
           "Source: the campaign page drafts (Marketing/Gamefound/Preview/page.toml, the text on each graphic) and "
           "the Steam store texts. Drafts: the live pages may differ."]
    for title, p in [("Generation Ship Gamefound campaign page", GS / "Marketing" / "Gamefound" / "Preview" / "page.toml"),
                     ("Succession Gamefound campaign page", SUC / "Marketing" / "Gamefound" / "Preview" / "page.toml")]:
        if need(p):
            out.append("\n" + campaign_page(title, p))
    p = need(GS / "Marketing" / "Steam" / "description" / "texts" / "EN.txt")
    if p:
        text = re.sub(r"^=====\s*(.+?)\s*=====\s*$", r"### \1", p.read_text(encoding="utf-8"), flags=re.M)
        out.append("\n## Generation Ship Steam store page (English)\n\n" + text)
    return "\n".join(out) + "\n" if len(out) > 2 else None


# ---------------------------------------------------------------- the other games

def succession_rules() -> str | None:
    p = need(SUC / "digital" / "succession" / "docs" / "RULES.md")
    return p.read_text(encoding="utf-8") if p else None


def succession_cards() -> str | None:
    p = need(SUC / "digital" / "succession" / "data" / "citizens.csv")
    if not p:
        return None
    rows = read_csv(p)
    keep = ("title", "type_key", "copies", "points", "ability_keyword", "printed_text", "notes")
    rows = [{k: r.get(k, "") for k in keep} for r in rows]
    return ("# Succession - Citizen cards\nSource: the digital game's card list (data/citizens.csv): title, copies "
            "in the deck, points, printed text and rulings notes.\n\n" + card_sections(rows, name_col="title") + "\n")


def rink_rumble() -> str | None:
    p = need(RR / "Print" / "EN" / "Rink_Rumble_Manual_EN_V3.pdf")
    if not p:
        return None
    return ("# Rink Rumble - rule book (English, V3)\nSource: text extracted from the print PDF "
            "(Print/EN/Rink_Rumble_Manual_EN_V3.pdf); the page layout is lost, so boxes and captions may run "
            "together.\n\n" + pdf_text(p) + "\n")


def uprising_rules() -> str | None:
    p = need(UPR / "docs" / "rulebook_en.txt")
    if not p:
        return None
    text = re.sub(r"^=====\s*PAGE\s+(\d+)\s*=====\s*$", r"## Page \1", p.read_text(encoding="utf-8"), flags=re.M)
    return ("# Uprising - Reforged rule book (English)\nSource: Uprising Digital's docs/rulebook_en.txt (text from "
            "the PDF; some words run together).\n\n" + text + "\n")


def uprising_cards() -> str | None:
    folder = UPR / "assets" / "data"
    files = sorted(folder.glob("UPRISING _ FULL CARD DETAILS - *.csv")) if folder.is_dir() else []
    if not files:
        missing.append(str(folder / "UPRISING _ FULL CARD DETAILS - *.csv"))
        return None
    out = ["# Uprising - card texts (English)", "Source: Uprising Digital's card sheets (assets/data/*.csv)."]
    for f in files:
        deck = f.stem.split(" - ", 1)[-1].strip()
        rows = [r for r in read_csv(f) if (r.get("Lang") or "EN").strip().upper() == "EN"]
        out.append(f"\n## {deck}\n\n" + card_sections(rows, skip=("Lang",)))
    return "\n".join(out) + "\n"


def hybris() -> str | None:
    out = ["# Hybris: Boom or Bust - playtest rules (draft 0.1) and reference data",
           "Source: Hubris/Docs (the playtest rule book PDF, reference_card.txt, gods/suits/bust lines CSVs). "
           "A game in playtest: the rules may change."]
    p = need(HYB / "Docs" / "Playtest 0.1" / "Hybris_Boom_or_Bust_Rulebook.pdf")
    if p:
        out.append("\n## Playtest rule book\n\n" + pdf_text(p).replace("## Page", "### Page"))
    p = need(HYB / "Docs" / "Data" / "reference_card.txt")
    if p:
        out.append("\n## Reference card\n\n" + p.read_text(encoding="utf-8"))
    for fn, title in [("gods.csv", "Gods"), ("suits.csv", "Suits"), ("bust_lines.csv", "Bust lines by player count")]:
        p = need(HYB / "Docs" / "Data" / fn)
        if p:
            rows = read_csv(p)
            if rows:
                cols = list(rows[0].keys())
                out.append(f"\n## {title}\n\n| " + " | ".join(cols) + " |\n|" + "---|" * len(cols) + "\n" +
                           "\n".join("| " + " | ".join(str(r.get(c, "")) for c in cols) + " |" for r in rows))
    return "\n".join(out) + "\n" if len(out) > 2 else None


DOCS = [  # name, title (the chat's prompt lists these), builder
    ("gs-rules", "Generation Ship rule book (redesigned) + player aid, incl. Generation Fleet co-op", gs_rules),
    ("gs-cards", "Generation Ship card texts: techs, sectors, expeditions, promos, Fleet dangers and destinations", gs_cards),
    ("gs-glossary", "Generation Ship glossary (terms in EN/DE/IT/PL/ES/FR)", gs_glossary),
    ("products", "Products: SKUs, GTINs, box sizes and ages (Generation Ship, Succession, Rink Rumble)", products),
    ("marketing", "Gamefound campaign page texts (Generation Ship, Succession) and the Steam store text", marketing),
    ("succession-rules", "Succession rules specification (with designer rulings)", succession_rules),
    ("succession-cards", "Succession Citizen cards", succession_cards),
    ("rink-rumble-rules", "Rink Rumble rule book (from the print PDF)", rink_rumble),
    ("uprising-rules", "Uprising Reforged rule book", uprising_rules),
    ("uprising-cards", "Uprising card texts (heroes, items, mercs, quests, hexes...)", uprising_cards),
    ("hybris", "Hybris: Boom or Bust playtest rules and reference data", hybris),
]


def build() -> list[dict]:
    docs = []
    for name, title, fn in DOCS:
        print(name)
        try:
            text = fn()
        except Exception as e:  # noqa: BLE001  (one broken source must not stop the rest)
            print(f"  FAILED: {type(e).__name__}: {e}")
            missing.append(f"{name} ({type(e).__name__})")
            text = None
        if text:
            docs.append({"name": name, "title": title, "text": text})
            print(f"  {len(text):,} characters")
    return docs


def upload(docs: list[dict], api: str) -> dict:
    token = (Path.home() / ".hcg_hub_token").read_text(encoding="utf-8").strip()
    req = urllib.request.Request(api.rstrip("/") + "/v1/hub/chat/knowledge", method="PUT",
                                 data=json.dumps({"docs": docs, "replace": True}).encode(),
                                 headers={"X-Hub-Token": token, "X-Hub-User": "build_chat_knowledge",
                                          "Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(req, timeout=120).read())


def main() -> None:
    docs = build()
    OUT.mkdir(exist_ok=True)
    for d in docs:
        (OUT / f"{d['name']}.md").write_text(d["text"], encoding="utf-8")
    print(f"\n{len(docs)} documents, {sum(len(d['text']) for d in docs):,} characters, written to {OUT}")
    if missing:
        print("Not found (skipped):\n  " + "\n  ".join(missing))
    if "--dry-run" in sys.argv:
        return
    api = sys.argv[sys.argv.index("--api") + 1] if "--api" in sys.argv else API
    print("uploaded:", upload(docs, api)["docs"])


if __name__ == "__main__":
    main()
