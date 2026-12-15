"""Benchmark helper: the STIXnet dataset (Marchiori et al., ARES 2023) as STIX references.

STIXnet (github.com/Mhackiori/STIXnet) annotates 52 reports, one per MITRE ATT&CK group,
in LabelStudio: ``Dataset/Annotations.json``, one task per report with its text
(``data.text``), character spans labelled with a STIX type and relations between spans.
The repository states no license: the data stays out of this repository, and a dataset
built from it is for an internal evaluation, not for redistribution.

Each report becomes the doccano document ``stix_benchmark_doccano.doccano_to_stix`` reads,
so it is built under the rules of the other research datasets (one object per kind and
folded name, relationships through the extraction's relationship matrix):

- labels: intrusion-set and threat-actor → intrusion set, malware, tool, campaign,
  attack-pattern, vulnerability (a CVE id when it is one), url, domain-name, sha256s →
  SHA-256, file_paths → file name. ``location`` → region when the name is one (OpenCTI's
  regions, the STIX region vocabulary, a continent), else country, named as OpenCTI's
  geography names it ("Russia", "Russian" → Russian Federation): ``build_bundle`` leaves
  out a country it cannot tell, and the script lists any left. ``identity`` → sector when OpenCTI's sectors name it or it is written in lower
  case ("healthcare", "universities"), else organization. ``tactic``, ``indicator``
  (``certificate``, ``screenshot``) and unlabelled spans are left out;
- a ``url`` span holding several links is one url per link;
- relations: a passive verb is the active one the other way (``used-by``, ``used-in`` →
  uses, ``targeted-by`` → targets), a ``left`` relation is read from its target,
  ``deliver`` → delivers, ``have`` → has.

Download (from ``backend/``)::

    curl -sSfLo /tmp/stixnet.json \\
      https://raw.githubusercontent.com/Mhackiori/STIXnet/main/Dataset/Annotations.json
    uv run --no-sync python scripts/stix_benchmark_stixnet.py /tmp/stixnet.json stixnet.zip \\
      [--jsonl stixnet.jsonl]

The ZIP is a ``filigran-dataset-v1`` package (family ``STIX_BUNDLE``, each report attached
as text, its reference as the expected answer), imported on an instance from Datasets →
Import. ``--jsonl`` also writes ``{"id", "text", "reference"}`` lines for
``stix_extraction_benchmark.py --ground-truth``.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import sys
import uuid
import zipfile
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.evaluation.metric_package.quality_adapter import \
    stix_reference_error
from app.services.stix_extraction.bundle import (REGION_VOCABULARY,
                                                 _country_code)
from app.services.stix_extraction.grounding import surface_key
from app.services.stix_extraction.ontology import resolve_relation
from stix_benchmark_doccano import doccano_to_stix, label_kind

PROMPT = "Extract the report as a STIX 2.1 bundle."
SOURCE = "https://github.com/Mhackiori/STIXnet/blob/main/Dataset/Annotations.json"
_NAMESPACE = uuid.UUID("3f6b2c1e-8d4a-4f7e-9b0c-5a1d2e3f4b6c")
_DATA = Path(__file__).resolve().parents[1] / "app/services/stix_extraction/data"

#: STIXnet label → a label ``stix_benchmark_doccano.label_kind`` reads; location and
#: identity are told apart by name (:func:`_label`).
_LABELS = {
    "intrusion-set": "intrusion-set",
    "threat-actor": "intrusion-set",
    "malware": "malware",
    "tool": "tool",
    "campaign": "campaign",
    "attack-pattern": "attack-pattern",
    "url": "url",
    "domain-name": "domain-name.value",
    "sha256s": "file.hashes.sha-256",
    "file_paths": "file.name",
}
#: A place as the annotators wrote it (a common name, an abbreviation, a demonym) → OpenCTI's
#: name of it: ``build_bundle`` tells a country by OpenCTI's name only and leaves out one
#: it cannot tell.
_PLACES = {
    "russia": "Russian Federation",
    "russian": "Russian Federation",
    "iran": "Iran (Islamic Republic of)",
    "iranian": "Iran (Islamic Republic of)",
    "north korea": "Democratic People's Republic of Korea",
    "north korean": "Democratic People's Republic of Korea",
    "south korea": "Republic of Korea",
    "south korean": "Republic of Korea",
    "us": "United States of America",
    "u.s.": "United States of America",
    "u.s": "United States of America",
    "usa": "United States of America",
    "united states": "United States of America",
    "american": "United States of America",
    "uk": "United Kingdom of Great Britain and Northern Ireland",
    "united kingdom": "United Kingdom of Great Britain and Northern Ireland",
    "british": "United Kingdom of Great Britain and Northern Ireland",
    "vietnam": "Viet Nam",
    "vietnamese": "Viet Nam",
    "laos": "Lao People's Democratic Republic",
    "syria": "Syrian Arab Republic",
    "turkish": "Turkey",
    "czech republic": "Czechia",
    "hong kong": "Hong Kong Special Administrative Region",
    "swiss": "Switzerland",
    "uae": "United Arab Emirates",
    "emirati": "United Arab Emirates",
    "chinese": "China",
    "japanese": "Japan",
    "israeli": "Israel",
    "saudi": "Saudi Arabia",
    "pakistani": "Pakistan",
    "indian": "India",
    "ukrainian": "Ukraine",
    "middle eastern": "Middle East",
    "european": "Europe",
    "north american": "North America",
}
_CONTINENTS = (
    "asia",
    "europe",
    "africa",
    "america",
    "americas",
    "oceania",
    "middle east",
    "asean",
    "caribbean",
    "caucasus",
)
#: (from, to) swapped, verb: STIXnet's passive verbs and its own spellings.
_VERBS = {
    "used-by": (True, "uses"),
    "used-in": (True, "uses"),
    "targeted-by": (True, "targets"),
    "deliver": (False, "delivers"),
    "have": (False, "has"),
}
_CVE = re.compile(r"^CVE-\d{4}-\d{4,7}$", re.IGNORECASE)
#: A link starting a token: ``www.`` inside a percent-encoded fragment is not one.
_LINK = re.compile(r"(?<!\S)(?:https?://|www\.)\S+", re.IGNORECASE)


def _regions() -> set[str]:
    names = json.loads((_DATA / "opencti_geography.json").read_text(encoding="utf-8"))["regions"]
    return {surface_key(n) for n in names} | {surface_key(v.replace("-", " ")) for v in REGION_VOCABULARY}


def _sectors() -> set[str]:
    data = json.loads((_DATA / "opencti_sectors.json").read_text(encoding="utf-8"))["sectors"]
    return {surface_key(w) for name, aliases in data.items() for w in (name, *aliases)}


_REGIONS = _regions()
_SECTORS = _sectors()


def place(surface: str) -> str:
    """The place a location span names, by OpenCTI's name when :data:`_PLACES` has it."""
    written = " ".join(surface.split())
    return _PLACES.get(written.casefold(), written)


def _label(label: str, surface: str) -> str | None:
    """The doccano label of a STIXnet span, ``None`` when it is left out."""
    if label == "location":
        name = place(surface).casefold()
        if _country_code("", name) is not None:
            return "country"
        regional = surface_key(name) in _REGIONS or any(name == c or name.endswith(" " + c) for c in _CONTINENTS)
        return "region" if regional else "country"
    if label == "identity":
        written = surface.strip()
        return "sector" if surface_key(written) in _SECTORS or written[:1].islower() else "organization"
    if label == "vulnerability":
        return "vulnerability" if _CVE.match(" ".join(surface.split()).replace(" ", "")) else "vulnerability name"
    return _LABELS.get(label)


def _annotation(task: dict) -> dict | None:
    """The task's annotation: its ground truth, else its first one not cancelled."""
    kept = [a for a in task.get("annotations", []) if not a.get("was_cancelled")]
    return next((a for a in kept if a.get("ground_truth")), kept[0] if kept else None)


def task_document(task: dict, left_out: Counter) -> dict:
    """The doccano document of one LabelStudio task."""
    text = task["data"]["text"]
    annotation = _annotation(task) or {"result": []}
    entities: list[dict] = []
    first_part: dict[str, str] = {}
    for result in annotation["result"]:
        if result.get("type") != "labels":
            continue
        value = result["value"]
        label = (value.get("labels") or [""])[0]
        start, end = value["start"], value["end"]
        surface = text[start:end]
        kind = _label(label, surface)
        if kind is None:
            left_out[f"entity:{label or '<unlabelled>'}"] += 1
            continue
        parts = [(start, end)]
        if label == "url":
            parts = [
                (start + m.start(), start + m.start() + len(m.group().rstrip(".,;)'\"")))
                for m in _LINK.finditer(surface)
            ]
            if not parts:
                left_out["entity:url-without-link"] += 1
                continue
        for index, (s, e) in enumerate(parts):
            entity_id = result["id"] if index == 0 else f"{result['id']}#{index}"
            first_part.setdefault(result["id"], entity_id)
            if kind in ("country", "region") and place(text[s:e]) != " ".join(text[s:e].split()):
                # Another name of the place: the span is kept, the object takes OpenCTI's
                # name (:func:`_with_places`).
                entities.append(
                    {"id": entity_id, "label": kind, "start_offset": s, "end_offset": e, "name": place(text[s:e])}
                )
            else:
                entities.append({"id": entity_id, "label": kind, "start_offset": s, "end_offset": e})
    relations: list[dict] = []
    for result in annotation["result"]:
        if result.get("type") != "relation":
            continue
        verb = ((result.get("labels") or [""])[0]).strip().lower()
        swapped, verb = _VERBS.get(verb, (False, verb))
        source, target = first_part.get(result["from_id"]), first_part.get(result["to_id"])
        if result.get("direction") == "left":
            swapped = not swapped
        if swapped:
            source, target = target, source
        if not verb or source is None or target is None:
            left_out[f"relation:{verb or '<unlabelled>'}"] += 1
            continue
        relations.append({"from_id": source, "to_id": target, "type": verb})
    return {"id": task["file_upload"].split("-", 1)[-1], "text": text, "entities": entities, "relations": relations}


def _with_places(document: dict) -> dict:
    """The document with each renamed place's span replaced by OpenCTI's name, offsets
    kept consistent, so ``doccano_to_stix`` names the object as OpenCTI does."""
    text = document["text"]
    renamed = sorted((e for e in document["entities"] if "name" in e), key=lambda e: e["start_offset"])
    if not renamed:
        return document
    shift, pieces, cursor, moved = 0, [], 0, {}
    for entity in renamed:
        pieces.append(text[cursor : entity["start_offset"]])
        start = entity["start_offset"] + shift
        pieces.append(entity["name"])
        shift += len(entity["name"]) - (entity["end_offset"] - entity["start_offset"])
        moved[entity["id"]] = (start, start + len(entity["name"]))
        cursor = entity["end_offset"]
    pieces.append(text[cursor:])

    def shifted(entity: dict) -> tuple[int, int]:
        start = entity["start_offset"] + sum(
            len(r["name"]) - (r["end_offset"] - r["start_offset"])
            for r in renamed
            if r["end_offset"] <= entity["start_offset"]
        )
        return start, start + entity["end_offset"] - entity["start_offset"]

    entities = []
    for entity in document["entities"]:
        start, end = moved.get(entity["id"]) or shifted(entity)
        entities.append({"id": entity["id"], "label": entity["label"], "start_offset": start, "end_offset": end})
    return {**document, "text": "".join(pieces), "entities": entities}


def reference(document: dict) -> dict:
    """The reference STIX bundle of a converted document, without its evidence offsets
    (they point into the rewritten text, not the report)."""
    bundle = doccano_to_stix(_with_places(document))
    for obj in bundle["objects"]:
        obj.pop("x_xtm_mentions", None)
    return bundle


def _unresolved(document: dict) -> Counter:
    """Relations the relationship matrix does not hold, kept as annotated: a gold no
    extraction can produce under the ontology."""
    kinds = {e["id"]: label_kind(e["label"]) for e in document["entities"]}
    counts: Counter = Counter()
    for relation in document["relations"]:
        source, target = kinds.get(relation["from_id"]), kinds.get(relation["to_id"])
        if source and target and resolve_relation(source, relation["type"], target) is None:
            counts[f"{source} {relation['type']} {target}"] += 1
    return counts


#: How the description names a kind of span left out.
_DROPPED = {"<unlabelled>": "unlabelled span(s)", "url-without-link": "url span(s) holding no link"}


def description(entries: list[dict], left_out: Counter, unresolved: Counter) -> str:
    """The dataset's description: its source, its license, and every way the reference
    departs from the published annotations, with this build's counts."""
    bundles = [json.loads(e["expected_answer"])["objects"] for e in entries]
    relationships = sum(1 for objects in bundles for o in objects if o["type"] == "relationship")
    objects = sum(len(o) for o in bundles) - relationships
    dropped = {k.split(":", 1)[1]: n for k, n in left_out.items() if k.startswith("entity:")}
    dropped_relations = sum(n for k, n in left_out.items() if k.startswith("relation:"))
    unnamed = sorted(k.split(":", 1)[1] for k in left_out if k.startswith("country-not-in-opencti:"))
    lines = [
        f"STIXnet (Marchiori et al., ARES 2023): {len(entries)} reports, one per MITRE ATT&CK group, "
        f"manually annotated in LabelStudio ({SOURCE}). Each entry attaches the report as text; its "
        f"expected answer is a STIX 2.1 bundle built from the annotations ({objects} objects, "
        f"{relationships} relationships in all).",
        "",
        "License: the STIXnet repository states none. Internal evaluation only; do not redistribute.",
        "",
        "How the annotations were converted (scripts/stix_benchmark_stixnet.py):",
        "- Mentions are merged: one object per annotated entity (same type and folded name), whatever "
        "the number of its spans; a link annotated on several mentions is one relationship.",
        "- Relationships go through the STIX extraction's relationship matrix, as for the other research "
        "datasets (doccano_to_stix).",
        "- Locations are typed region (OpenCTI's regions, the STIX region vocabulary, a continent) or "
        'country, and named as OpenCTI\'s geography names them: "Russia" and "Russian" become '
        '"Russian Federation", "US" becomes "United States of America", a demonym the country it names.',
        "- Identities are typed sector when OpenCTI's sectors name them or they are written in lower case "
        '("healthcare", "universities"), else organization.',
        "- Passive relations are read the active way (used-by and used-in become uses, targeted-by becomes "
        "targets), a relation annotated right-to-left is read from its target, deliver becomes delivers, "
        "have becomes has.",
        "- intrusion-set and threat-actor are both intrusion sets; a vulnerability is a CVE when it is one; "
        "sha256s become files by SHA-256, file_paths files by name; a url span holding several links is "
        "one url per link.",
        "- Left out: "
        + ", ".join(f"{n} {_DROPPED.get(label, label + ' span(s)')}" for label, n in sorted(dropped.items()))
        + f", and the {dropped_relations} relation(s) that pointed to them."
        + (f" Not named as a country by OpenCTI, hence left out: {', '.join(unnamed)}." if unnamed else ""),
        f"- Kept as annotated although outside the relationship matrix: {sum(unresolved.values())} of "
        f"{relationships} relationships (e.g. tool delivers malware); an extraction under the ontology "
        "cannot produce them, which caps relationship recall.",
        "- The annotations are not corrected otherwise: some software (Windows, Microsoft Office) is "
        "annotated as an identity and kept as an organization.",
    ]
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("annotations", type=Path, help="STIXnet Dataset/Annotations.json")
    parser.add_argument("out", type=Path, help="the filigran-dataset-v1 ZIP to write")
    parser.add_argument("--jsonl", type=Path, help="also write {id, text, reference} lines")
    args = parser.parse_args()

    tasks = sorted(
        json.loads(args.annotations.read_text(encoding="utf-8")), key=lambda t: t["file_upload"].split("-", 1)[-1]
    )
    left_out: Counter = Counter()
    unresolved: Counter = Counter()
    entries, files, blobs, lines = [], [], {}, []
    for position, task in enumerate(tasks):
        document = task_document(task, left_out)
        bundle = reference(document)
        bundle["id"] = f"bundle--{uuid.uuid5(_NAMESPACE, document['id'])}"
        if error := stix_reference_error(json.dumps(bundle)):
            raise SystemExit(f"{document['id']}: {error}")
        unresolved += _unresolved(document)
        for entity in document["entities"]:
            name = entity.get("name") or " ".join(
                document["text"][entity["start_offset"] : entity["end_offset"]].split()
            )
            if entity["label"] == "country" and _country_code("", name) is None:
                left_out[f"country-not-in-opencti:{name}"] += 1
        data = document["text"].encode("utf-8")
        fid, filename = f"f{position}", document["id"]
        blobs[f"files/{fid}_{filename}"] = data
        files.append(
            {
                "id": fid,
                "filename": filename,
                "content_type": "text/plain",
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
                "path": f"files/{fid}_{filename}",
            }
        )
        objects = [o for o in bundle["objects"] if o["type"] != "relationship"]
        relationships = len(bundle["objects"]) - len(objects)
        entries.append(
            {
                "position": position,
                "input_prompt": PROMPT,
                "expected_answer": json.dumps(bundle),
                "description": f"{Path(filename).stem}: {len(objects)} objects, {relationships} relationships",
                "files": [fid],
            }
        )
        lines.append({"id": document["id"], "text": document["text"], "reference": bundle})

    manifest = {
        "format": "filigran-dataset-v1",
        "version": 2,
        "dataset": {
            "name": f"STIX extraction - STIXnet ({len(entries)} ATT&CK group reports)",
            "family": "STIX_BUNDLE",
            "description": description(entries, left_out, unresolved),
        },
        "entries": entries,
        "files": files,
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as z:
        # A fixed member time: the same data gives the same ZIP, digest included.
        for path, data in {"manifest.json": json.dumps(manifest, ensure_ascii=False).encode(), **blobs}.items():
            z.writestr(zipfile.ZipInfo(path, date_time=(2023, 8, 29, 0, 0, 0)), data, zipfile.ZIP_DEFLATED)
    args.out.write_bytes(buffer.getvalue())
    if args.jsonl:
        args.jsonl.write_text("".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines), encoding="utf-8")
    print(f"{args.out}: {len(entries)} reports, sha256 {hashlib.sha256(buffer.getvalue()).hexdigest()[:16]}")
    print("left out:", dict(sorted(left_out.items())))
    print("kept outside the relationship matrix:", dict(unresolved.most_common()))


if __name__ == "__main__":
    main()
