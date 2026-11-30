"""Kontrola pobranych paczek: czy są kompletne, puste lub uszkodzone."""
from __future__ import annotations

import csv
import logging
import zipfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd
import pyogrio
from tqdm import tqdm

from .processor import GEOM_FROM_TYPE, ReadError, geometry_key, read_zip

log = logging.getLogger(__name__)

# Statusy paczek (kolejność = waga w podsumowaniu)
OK = "OK"
EMPTY = "PUSTA"
NO_SHP = "BRAK_SHP"
BAD_ZIP = "USZKODZONY_ZIP"
READ_ERROR = "BLAD_ODCZYTU"
MISSING = "BRAK_PLIKU"
STATUSES = (OK, EMPTY, NO_SHP, BAD_ZIP, READ_ERROR, MISSING)
# statusy oznaczające problem z danymi lub pobraniem (pusta paczka bywa poprawna: brak obiektów w gminie)
FAILED = {NO_SHP, BAD_ZIP, READ_ERROR, MISSING}

REPORT_COLUMNS = ["poziom", "rejestr", "paczka", "status", "obiekty", "warstwy", "rozmiar_b", "uwagi"]


@dataclass
class PackageInfo:
    poziom: str
    rejestr: str
    paczka: str
    status: str = OK
    obiekty: int = 0
    warstwy: dict[str, int] = field(default_factory=dict)
    rozmiar_b: int = 0
    uwagi: str = ""

    def row(self) -> list[str]:
        layers = ";".join(f"{k}:{v}" for k, v in sorted(self.warstwy.items()))
        return [self.poziom, self.rejestr, self.paczka, self.status, str(self.obiekty), layers,
                str(self.rozmiar_b), self.uwagi]


def _layout(zip_path: Path, indir: Path) -> tuple[str, str]:
    """(poziom, rejestr) z układu <indir>/<poziom>/<rejestr>/<paczka>.zip."""
    parts = zip_path.parent.relative_to(indir).parts
    rejestr = parts[-1] if parts else ""
    poziom = parts[-2] if len(parts) >= 2 else ""
    return poziom, rejestr


def inspect_zip(zip_path: Path | str, deep: bool = False, poziom: str = "", rejestr: str = "") -> PackageInfo:
    """Sprawdza jedną paczkę: integralność ZIP, obecność warstw SHP i liczbę obiektów.

    Liczby obiektów pochodzą z nagłówków (szybko, bez czytania atrybutów). Z deep=True każda warstwa jest
    dodatkowo odczytywana w całości tak jak w `convert`, co wykrywa m.in. błędy kodowania znaków.
    """
    zip_path = Path(zip_path)
    info = PackageInfo(poziom, rejestr, zip_path.stem, rozmiar_b=zip_path.stat().st_size)
    try:
        with zipfile.ZipFile(zip_path) as archive:
            bad = archive.testzip()
            shps = [n for n in archive.namelist() if n.lower().endswith(".shp")]
    except (zipfile.BadZipFile, OSError) as e:
        info.status, info.uwagi = BAD_ZIP, str(e)
        return info
    if bad is not None:
        info.status, info.uwagi = BAD_ZIP, f"błąd CRC: {bad}"
        return info
    if not shps:
        info.status, info.uwagi = NO_SHP, "brak plików .shp w archiwum"
        return info

    problems: list[str] = []
    for inner in shps:
        try:
            meta = pyogrio.read_info(f"/vsizip/{zip_path.resolve().as_posix()}/{inner}")
        except Exception as e:  # noqa: BLE001
            problems.append(f"{inner}: {e}")
            continue
        key = geometry_key(inner)
        if key == "other":
            key = GEOM_FROM_TYPE.get(meta.get("geometry_type") or "", "other")
        info.warstwy[key] = info.warstwy.get(key, 0) + int(meta["features"])
    info.obiekty = sum(info.warstwy.values())

    if deep and not problems:
        errors: list[ReadError] = []
        read_zip(zip_path, errors)
        problems += [f"{e.layer}: {e.message}" for e in errors]

    if problems:
        info.status, info.uwagi = READ_ERROR, " | ".join(problems)
    elif info.obiekty == 0:
        info.status = EMPTY
    return info


def expected_packages(list_paths: list[Path], indir: Path) -> dict[Path, tuple[str, str]]:
    """Oczekiwane pliki wg list archiwów (ta sama reguła ścieżek co w `fetch`)."""
    expected: dict[Path, tuple[str, str]] = {}
    for path in list_paths:
        df = pd.read_csv(path, sep="\t", dtype=str)
        if "poziom" not in df.columns:
            df["poziom"] = "gminy"
        for row in df.itertuples(index=False):
            target = indir / row.poziom / row.typ_rejestru / row.link_do_pobrania.rsplit("/", 1)[-1]
            expected[target.resolve()] = (row.poziom, row.typ_rejestru)
    return expected


def check_packages(
    indir: Path | str,
    lists: list[Path] | None = None,
    deep: bool = False,
    workers: int = 4,
) -> list[PackageInfo]:
    """Sprawdza wszystkie paczki ZIP w `indir` (oraz - z `lists` - czy pobrano wszystkie z list archiwów)."""
    indir = Path(indir)
    zips = sorted(p for p in indir.rglob("*.zip") if p.is_file())
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [executor.submit(inspect_zip, z, deep, *_layout(z, indir)) for z in zips]
        results = [f.result() for f in tqdm(futures, desc="Kontrola paczek")]
    if lists:
        present = {z.resolve() for z in zips}
        for target, (poziom, rejestr) in sorted(expected_packages(lists, indir).items()):
            if target not in present:
                results.append(PackageInfo(poziom, rejestr, target.stem, status=MISSING,
                                           uwagi="plik z listy archiwów nie został pobrany"))
    return results


def write_report(results: list[PackageInfo], output: Path | str) -> Path:
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with open(output, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter="\t", lineterminator="\n")
        w.writerow(REPORT_COLUMNS)
        w.writerows(r.row() for r in results)
    return output


def summarize(results: list[PackageInfo], limit: int = 20) -> str:
    """Tabela: poziom/rejestr x status, liczba obiektów oraz lista paczek z problemami."""
    counts: Counter[tuple[str, str, str]] = Counter((r.poziom, r.rejestr, r.status) for r in results)
    objects: Counter[tuple[str, str]] = Counter()
    for r in results:
        objects[(r.poziom, r.rejestr)] += r.obiekty
    groups = sorted({(r.poziom, r.rejestr) for r in results})
    header = ["poziom", "rejestr", *STATUSES, "obiekty"]
    rows = [[p, rej, *(str(counts[(p, rej, s)]) for s in STATUSES), f"{objects[(p, rej)]:,}".replace(",", " ")]
            for p, rej in groups]
    widths = [max(len(x) for x in col) for col in zip(header, *rows)]
    lines = ["  ".join(x.ljust(w) for x, w in zip(line, widths)) for line in [header, *rows]]
    failed = [r for r in results if r.status in FAILED]
    if failed:
        lines.append(f"\nPaczki z problemami ({len(failed)}):")
        lines += [f"  {r.poziom}/{r.rejestr}/{r.paczka}: {r.status} {r.uwagi}" for r in failed[:limit]]
        if len(failed) > limit:
            lines.append(f"  ... i {len(failed) - limit} więcej (pełna lista w raporcie)")
    return "\n".join(lines)
