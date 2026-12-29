"""A visit-level source in which one person's rows would pass a limit that counted rows.

400 adults and their visits, clinic cards, diagnoses and ward stays. One of them (``THE_PERSON``) has
twelve visits, each repeating a name, a card number, an exact birth date, a diagnosis and a weight
that nobody else has. No column name says what it holds, except the birth date's.
"""

from __future__ import annotations

import csv
from pathlib import Path

THE_PERSON = {"study": "ST0007", "jina": "Zawadi Nyambura", "card": "KC-900123", "dob": "1951-03-17",
              "problem": "Takayasu arteritis", "weight": "187.4", "ward": "Isolation 9"}
CANARIES = [THE_PERSON[k] for k in ("jina", "card", "dob", "problem", "weight", "ward")]
FEW = "Whipple disease"  # three people, five visits each: fifteen rows, too few people
N_PEOPLE = 400
SHARED_NAME = "Grace Achieng"  # ten different people: common, but a name


def write_source(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    people, cards, visits, diagnoses, stays = [], [], [], [], []
    problems = ["Malaria", "Pneumonia", "Hypertension", "Diarrhoea"]
    visit = 5000
    for i in range(1, N_PEOPLE + 1):
        study = f"ST{i:04d}"
        me = study == THE_PERSON["study"]
        born = THE_PERSON["dob"] if me else f"{1950 + i % 50}-{1 + i % 12:02d}-{1 + i % 28:02d}"
        jina = THE_PERSON["jina"] if me else SHARED_NAME if i <= 10 or i > 396 else f"Person{i:03d} Alias{i:03d}"
        own = [THE_PERSON["card"]] if me else [f"KC-{i:06d}"] + ([f"KC-{100000 + i}"] if i % 2 else [])
        people.append([study, "FM"[i % 2], born])
        cards += [[c, study] for c in own]
        n = 12 if me else 15 if 20 <= i < 23 else 1 + i % 4
        for v in range(n):
            visit += 1
            problem = (THE_PERSON["problem"] if me else FEW if 20 <= i < 23 and v < 5 else problems[(i + v) % 4])
            seen = f"2023-{1 + v % 12:02d}-{1 + i % 28:02d}"
            visits.append([visit, study, own[v % len(own)], jina, born, seen,
                           THE_PERSON["weight"] if me else str(50 + i % 30)])
            diagnoses.append([visit, problem])
            if v == 0 or me:
                stays.append([own[0], THE_PERSON["ward"] if me else ["Medical", "Surgical"][i % 2]])
    clinics = [["A1", "Kisumu"], ["B2", "Siaya"]]
    for name, header, rows in [
        ("people", ["study", "sex", "dob"], people),
        ("cards", ["card", "study"], cards),
        ("visits", ["visit_id", "study", "card", "jina", "dob", "seen", "weight"], visits),
        ("diagnoses", ["visit_id", "problem"], diagnoses),
        ("stays", ["card", "ward"], stays),
        ("clinics", ["code", "place"], clinics),
    ]:
        with open(folder / f"{name}.csv", "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(header)
            w.writerows(rows)
    return folder
