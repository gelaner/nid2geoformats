"""Porównanie paczek wojewódzkich z paczkami gminnymi (czy zawierają te same obiekty)."""
from __future__ import annotations

import csv
import logging
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import shapely

from .config import REGISTERS, TARGET_CRS
from .converter import collect_dataset, drop_duplicates, merge_frames
from .processor import ReadError

log = logging.getLogger(__name__)

LEVEL_WOJ, LEVEL_GMINY = "wojewodztwa", "gminy"

# Klasy różnic
COMMON = "wspolny"
ONLY_WOJ = "tylko_wojewodztwa"
ONLY_GMINY = "tylko_gminy"
GEOM_DIFF = "rozna_geometria"
ATTR_DIFF = "rozne_atrybuty"

SUMMARY_COLUMNS = ["rejestr", "geometria", "wojewodztwo", "brak_paczek_gminnych", "obiekty_wojewodztwa",
                   "obiekty_gminy", COMMON, ONLY_WOJ, "tylko_wojewodztwa_poza_gminami", ONLY_GMINY, GEOM_DIFF,
                   ATTR_DIFF]

# Kolumny dodawane przez narzędzie lub obecne tylko w paczkach gminnych - pomijane przy porównaniu atrybutów
_SKIP_ATTRS = {"nid_jednostka"}


def voivodeship_of(package: str) -> str:
    """Kod województwa z nazwy paczki: ZRN_16 -> 16 (wojewódzka), 1601011 -> 16 (gminna)."""
    tail = package.rsplit("_", 1)[-1]
    return tail[:2] if tail[:2].isdigit() else ""


class CompareError(RuntimeError):
    pass


def load_level(ds_dir: Path, scope: set[str] | None, workers: int, label: str) -> dict[str, gpd.GeoDataFrame]:
    """Wczytuje paczki jednego rejestru (opcjonalnie tylko z województw `scope`) -> {geometria: dane}."""
    zips = sorted(z for z in ds_dir.glob("*.zip") if scope is None or voivodeship_of(z.stem) in scope)
    errors: list[ReadError] = []
    aggregated = collect_dataset(zips, workers, label, errors)
    if errors:
        raise CompareError(f"{label}: {len(errors)} błędów odczytu, np. {errors[0]} - porównanie byłoby "
                           "niewiarygodne (sprawdź paczki komendą check --deep)")
    out = {}
    for geometry, frames in aggregated.items():
        gdf = drop_duplicates(merge_frames(frames), f"{label}_{geometry}")
        gdf["wojewodztwo"] = gdf["nid_jednostka"].map(voivodeship_of)
        out[geometry] = gdf
    return out


def _keys(gdf: gpd.GeoDataFrame) -> pd.Series:
    if "INSPIRE_ID" in gdf.columns:
        ids = gdf["INSPIRE_ID"].astype("string")
        return ids.fillna(pd.Series(gdf.geometry.to_wkb(hex=True), index=gdf.index).astype("string"))
    return pd.Series(gdf.geometry.to_wkb(hex=True), index=gdf.index, dtype="string")


def _collapse(gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Jeden wiersz na klucz: obiekty o tym samym ID i różnych geometriach są scalane (union)."""
    gdf = gdf.assign(_k=_keys(gdf).values)
    dup = gdf["_k"].duplicated(keep=False)
    if not dup.any():
        return gdf.set_index("_k")
    single = gdf.loc[~dup]
    multi = gdf.loc[dup]
    geoms = multi.groupby("_k").geometry.agg(lambda s: shapely.union_all(s.values))
    first = multi.drop_duplicates("_k").set_index("_k")
    first = first.set_geometry(gpd.GeoSeries(geoms.reindex(first.index).values, index=first.index, crs=gdf.crs))
    return pd.concat([single.set_index("_k"), first])


def _norm(series: pd.Series) -> pd.Series:
    """Wartości do porównania: tekst bez skrajnych spacji, puste -> NA."""
    if pd.api.types.is_datetime64_any_dtype(series):
        s = series.dt.strftime("%Y-%m-%d")
    else:
        s = series.map(lambda v: None if v is None or (isinstance(v, float) and np.isnan(v)) else str(v).strip())
    return s.astype("string").replace("", pd.NA)


def _geom_equal(a: np.ndarray, b: np.ndarray, tolerance: float) -> np.ndarray:
    """Równość geometrii: identyczne wierzchołki (z tolerancją), a w drugiej kolejności równość topologiczna
    (inna kolejność wierzchołków / punkt startowy pierścienia)."""
    equal = shapely.equals_exact(a, b, tolerance=tolerance)
    equal |= shapely.is_missing(a) & shapely.is_missing(b)
    for i in np.flatnonzero(~equal):
        try:
            equal[i] = bool(shapely.equals(a[i], b[i]))
        except shapely.errors.GEOSException:  # niepoprawne geometrie
            equal[i] = False
    return equal


def compare_frames(
    woj: gpd.GeoDataFrame, gminy: gpd.GeoDataFrame, tolerance: float = 0.01
) -> tuple[pd.Series, gpd.GeoDataFrame]:
    """Porównuje obiekty obu poziomów po INSPIRE_ID.

    Zwraca (klasa dla każdego klucza, GeoDataFrame różnic). Różnice mają kolumny: roznica, zrodlo
    (wojewodztwa/gminy), rozne_kolumny; obiekty z różną geometrią lub atrybutami występują dwukrotnie
    (wersja z każdego poziomu).
    """
    w, g = _collapse(woj), _collapse(gminy)
    only_w = w.index.difference(g.index)
    only_g = g.index.difference(w.index)
    common = w.index.intersection(g.index)

    geom_ok = _geom_equal(w.loc[common].geometry.values, g.loc[common].geometry.values, tolerance)
    attrs = [c for c in w.columns if c in g.columns and c != w.geometry.name and c not in _SKIP_ATTRS
             and c != "wojewodztwo"]
    diff_cols = pd.Series("", index=common, dtype=object)
    for col in attrs:
        a, b = _norm(w.loc[common, col]), _norm(g.loc[common, col])
        neq = ~((a == b).fillna(False) | (a.isna() & b.isna()))
        diff_cols[neq.values] = diff_cols[neq.values] + col + ","
    diff_cols = diff_cols.str.rstrip(",")

    cls = pd.Series(COMMON, index=common, dtype=object)
    cls[(diff_cols != "").values] = ATTR_DIFF
    cls[~geom_ok] = GEOM_DIFF  # różnica geometrii ważniejsza niż atrybutów
    classes = pd.concat([cls, pd.Series(ONLY_WOJ, index=only_w), pd.Series(ONLY_GMINY, index=only_g)])

    changed = cls.index[cls != COMMON]
    parts = []
    for frame, keys, source in ((w, only_w, LEVEL_WOJ), (g, only_g, LEVEL_GMINY),
                                (w, changed, LEVEL_WOJ), (g, changed, LEVEL_GMINY)):
        if len(keys):
            part = frame.loc[keys].copy()
            part.insert(0, "zrodlo", source)
            part.insert(0, "rozne_kolumny", diff_cols.reindex(keys).fillna("").values)
            part.insert(0, "roznica", classes.loc[keys].values)
            parts.append(part)
    if parts:
        diffs = pd.concat(parts).rename_axis("klucz").reset_index()
        diffs = gpd.GeoDataFrame(diffs, geometry=w.geometry.name, crs=w.crs or TARGET_CRS)
    else:
        diffs = gpd.GeoDataFrame({"roznica": []}, geometry=gpd.GeoSeries([], crs=TARGET_CRS))
    return classes, diffs


def missing_gmina_packages(gminy_list: Path | str, register: str, gminy_dir: Path, scope: set[str]) -> list[str]:
    """Paczki gminne z listy archiwów (init --level gminy) dla województw `scope`, których nie pobrano."""
    df = pd.read_csv(gminy_list, sep="	", dtype=str)
    if "poziom" in df.columns:
        df = df[df["poziom"] == LEVEL_GMINY]
    expected = {link.rsplit("/", 1)[-1][:-4] for link in df.loc[df["typ_rejestru"] == register, "link_do_pobrania"]}
    present = {z.stem for z in gminy_dir.glob("*.zip")}
    return sorted(u for u in expected - present if voivodeship_of(u) in scope)


def load_prg_units(path: Path | str) -> gpd.GeoDataFrame:
    """Granice jednostek ewidencyjnych z PRG (plik pobierany przez komendę `units`) z kodem TERYT7 paczki."""
    from .initializer import teryt7
    g = gpd.read_file(path).to_crs(TARGET_CRS)
    return gpd.GeoDataFrame({"jednostka_prg": g["JPT_KOD_JE"].map(teryt7)}, geometry=g.geometry.values,
                            crs=TARGET_CRS)


def annotate_units(diffs: gpd.GeoDataFrame, units: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Dodaje jednostka_prg (paczka gminna, w której obiekt powinien się znaleźć) i poza_gminami
    (obiekt nie przecina żadnej jednostki, np. leży na morzu)."""
    if diffs.empty:
        return diffs.assign(jednostka_prg=pd.Series(dtype=object), poza_gminami=pd.Series(dtype=bool))
    probe = gpd.GeoDataFrame(geometry=diffs.geometry.values, index=diffs.index, crs=diffs.crs)
    hits = gpd.sjoin(probe, units, how="left", predicate="intersects")
    joined = hits.groupby(level=0)["jednostka_prg"].agg(
        lambda s: ",".join(sorted(s.dropna().unique())) or None)
    diffs = diffs.copy()
    diffs["jednostka_prg"] = joined.reindex(diffs.index).values
    diffs["poza_gminami"] = diffs["jednostka_prg"].isna()
    return diffs


def compare_levels(
    woj_dir: Path | str,
    gminy_dir: Path | str,
    outdir: Path | str,
    registers: list[str] | None = None,
    voivodeships: list[str] | None = None,
    prg_path: Path | str | None = None,
    gminy_list: Path | str | None = None,
    workers: int = 4,
    tolerance: float = 0.01,
) -> pd.DataFrame:
    """Porównuje paczki wojewódzkie (<woj_dir>/<rejestr>/*.zip) z gminnymi (<gminy_dir>/<rejestr>/*.zip).

    Porównywane są województwa obecne w obu katalogach (obiekt należy do województwa paczki wojewódzkiej,
    a gdy go w nich nie ma - do województwa paczki gminnej). Z `gminy_list` (lista archiwów gminnych)
    sprawdzane jest, czy pobrano wszystkie paczki gminne - brakujące zawyżają liczbę tylko_wojewodztwa.
    Zapisuje <outdir>/podsumowanie.tsv i <outdir>/roznice.gpkg (warstwa <rejestr>_<geometria>).
    Zwraca podsumowanie.
    """
    woj_dir, gminy_dir, outdir = Path(woj_dir), Path(gminy_dir), Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    gpkg = outdir / "roznice.gpkg"
    gpkg.unlink(missing_ok=True)
    units = None
    if prg_path and Path(prg_path).exists():
        units = load_prg_units(prg_path)
    else:
        log.warning("Brak granic PRG (%s) - pominięto kolumny jednostka_prg i poza_gminami; "
                    "pobierz je komendą: nid2geoformats units", prg_path)

    rows = []
    for register in registers or REGISTERS:
        wd, gd = woj_dir / register, gminy_dir / register
        if not wd.is_dir() or not gd.is_dir():
            (log.warning if registers else log.debug)("%s: brak katalogu %s lub %s - pomijam", register, wd, gd)
            continue
        scope = ({voivodeship_of(z.stem) for z in wd.glob("*.zip")}
                 & {voivodeship_of(z.stem) for z in gd.glob("*.zip")})
        if voivodeships:
            scope &= set(voivodeships)
        if not scope:
            log.warning("%s: brak województw obecnych na obu poziomach - pomijam", register)
            continue
        log.info("%s: porównuję województwa %s", register, ", ".join(sorted(scope)))
        missing: list[str] = []
        if gminy_list and Path(gminy_list).exists():
            missing = missing_gmina_packages(gminy_list, register, gd, scope)
            if missing:
                log.warning("%s: brak %d paczek gminnych z listy %s (np. %s) - ich obiekty pojawią się jako %s; "
                            "pobierz je komendą fetch", register, len(missing), gminy_list,
                            ", ".join(missing[:5]), ONLY_WOJ)
        else:
            log.warning("Brak listy archiwów gminnych (%s) - nie sprawdzono, czy pobrano wszystkie paczki gminne",
                        gminy_list)
        # paczki wojewódzkie: wszystkie dostępne, bo obiekty przecinające granicę województw trafiają też
        # do paczek gmin sąsiedniego województwa; paczki gminne: tylko z porównywanych województw
        w_layers = load_level(wd, None, workers, f"{LEVEL_WOJ}/{register}")
        g_layers = load_level(gd, scope, workers, f"{LEVEL_GMINY}/{register}")

        for geometry in sorted(set(w_layers) | set(g_layers)):
            empty = gpd.GeoDataFrame({"nid_jednostka": [], "wojewodztwo": []},
                                     geometry=gpd.GeoSeries([], crs=TARGET_CRS))
            w = w_layers.get(geometry, empty)
            g = g_layers.get(geometry, empty)
            classes, diffs = compare_frames(w, g, tolerance)
            # województwo obiektu: z paczki wojewódzkiej, a gdy go tam nie ma - z paczki gminnej
            woj_of = pd.concat([
                pd.Series(w["wojewodztwo"].values, index=_keys(w).values),
                pd.Series(g["wojewodztwo"].values, index=_keys(g).values),
            ])
            woj_of = woj_of[~woj_of.index.duplicated()]
            in_scope = woj_of.reindex(classes.index).isin(scope).values
            classes = classes[in_scope]
            frame = pd.DataFrame({"klasa": classes.values, "wojewodztwo": woj_of.reindex(classes.index).values})
            if not diffs.empty:
                diffs = diffs[diffs["klucz"].map(woj_of).isin(scope).values].copy()
                diffs["wojewodztwo"] = diffs["klucz"].map(woj_of).values
            if units is not None:
                diffs = annotate_units(diffs, units)
            outside = set()
            if units is not None and not diffs.empty:
                outside = set(diffs.loc[(diffs["roznica"] == ONLY_WOJ) & diffs["poza_gminami"], "klucz"])
            frame["poza"] = classes.index.isin(list(outside))
            g_keys = pd.Series(_keys(g).values).drop_duplicates()
            g_woj = g_keys.map(woj_of)
            for code in sorted(scope):
                f = frame[frame["wojewodztwo"] == code]
                counts = f["klasa"].value_counts()
                rows.append({
                    "rejestr": register, "geometria": geometry, "wojewodztwo": code,
                    "brak_paczek_gminnych": sum(voivodeship_of(u) == code for u in missing),
                    "obiekty_wojewodztwa": int((w["wojewodztwo"] == code).sum()),
                    "obiekty_gminy": int((g_woj == code).sum()),
                    **{k: int(counts.get(k, 0)) for k in (COMMON, ONLY_WOJ, ONLY_GMINY, GEOM_DIFF, ATTR_DIFF)},
                    "tylko_wojewodztwa_poza_gminami": int((f["poza"] & (f["klasa"] == ONLY_WOJ)).sum())
                    if units is not None else "",
                })
            if not diffs.empty:
                diffs.to_file(gpkg, layer=f"{register}_{geometry}", driver="GPKG")
                log.info("%s_%s: %d różnic zapisano do %s", register, geometry, int((classes != COMMON).sum()),
                         gpkg)

    summary = pd.DataFrame(rows, columns=SUMMARY_COLUMNS)
    summary.to_csv(outdir / "podsumowanie.tsv", sep="\t", index=False, quoting=csv.QUOTE_MINIMAL)
    return summary


def format_summary(summary: pd.DataFrame) -> str:
    """Podsumowanie zbiorcze (rejestr x geometria) do wypisania w konsoli."""
    if summary.empty:
        return "Brak danych do porównania."
    cols = ["brak_paczek_gminnych", "obiekty_wojewodztwa", "obiekty_gminy", COMMON, ONLY_WOJ, ONLY_GMINY, GEOM_DIFF, ATTR_DIFF]
    s = summary.copy()
    if (s["tylko_wojewodztwa_poza_gminami"] != "").any():
        s["tylko_wojewodztwa_poza_gminami"] = pd.to_numeric(s["tylko_wojewodztwa_poza_gminami"])
        cols.insert(5, "tylko_wojewodztwa_poza_gminami")
    agg = s.groupby(["rejestr", "geometria"])[cols].sum().reset_index()
    return agg.to_string(index=False)
