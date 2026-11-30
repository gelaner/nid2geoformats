# nid2geoformats/processor.py
"""Odczyt pojedynczego archiwum ZIP NID do GeoDataFrame'ów (bez rozpakowywania na dysk)."""
from __future__ import annotations

import codecs
import logging
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import geopandas as gpd
from pyproj import CRS

from .config import TARGET_CRS

log = logging.getLogger(__name__)

# Normalizacja typu geometrii na podstawie nazwy pliku: *_area_*, *_Areal, *_line_*, *_Linear, *_point_*, ...
_GEOM_TOKENS = {
    "area": "area", "areal": "area", "polygon": "area",
    "line": "line", "linear": "line",
    "point": "point",
}
_TOKEN_SPLIT = re.compile(r"[_\-.]")
_GEOM_FROM_TYPE = {"Polygon": "area", "MultiPolygon": "area", "LineString": "line",
                   "MultiLineString": "line", "Point": "point", "MultiPoint": "point"}

_TARGET = CRS.from_user_input(TARGET_CRS)


def geometry_key(shp_name: str, gdf: gpd.GeoDataFrame | None = None) -> str:
    for token in _TOKEN_SPLIT.split(PurePosixPath(shp_name).stem.lower()):
        if token in _GEOM_TOKENS:
            return _GEOM_TOKENS[token]
    if gdf is not None and len(gdf):
        return _GEOM_FROM_TYPE.get(gdf.geom_type.dropna().iloc[0], "other")
    return "other"


def normalize_crs(gdf: gpd.GeoDataFrame, source: str = "") -> gpd.GeoDataFrame:
    """Ustala układ EPSG:2180.

    Pliki .prj NID opisują PUWG 1992 bez kodu EPSG (GDAL zwraca wtedy brak CRS lub CRS "Transverse_Mercator").
    Układ równoważny 2180 jest tylko oznaczany kodem; inny układ - przeliczany.
    """
    if gdf.crs is None:
        return gdf.set_crs(_TARGET, allow_override=True)
    if gdf.crs.equals(_TARGET, ignore_axis_order=True) or _is_puwg1992(gdf.crs):
        return gdf.set_crs(_TARGET, allow_override=True)
    log.warning("%s: układ %s różny od %s - przeliczam", source, gdf.crs.name, TARGET_CRS)
    return gdf.to_crs(_TARGET)


def _is_puwg1992(crs: CRS) -> bool:
    try:
        params = {p.name.lower(): p.value for p in crs.coordinate_operation.params}
    except AttributeError:
        return False
    def near(key: str, value: float) -> bool:
        return any(key in k and abs(v - value) < 1e-6 for k, v in params.items())
    return (near("central meridian", 19.0) or near("longitude of natural origin", 19.0)) and \
        near("scale factor", 0.9993) and near("false easting", 500000.0) and near("false northing", -5300000.0)


def _read_layer(zip_path: Path, inner: str, encoding: str | None) -> gpd.GeoDataFrame:
    vsi = f"/vsizip/{zip_path.resolve().as_posix()}/{inner}"
    return gpd.read_file(vsi, encoding=encoding) if encoding else gpd.read_file(vsi)


@dataclass
class ReadError:
    """Warstwa, której nie udało się odczytać (lub całe archiwum, gdy layer jest pusty)."""
    zip_path: Path
    layer: str
    message: str

    def __str__(self) -> str:
        return f"{self.zip_path}!{self.layer}: {self.message}" if self.layer else f"{self.zip_path}: {self.message}"


_CPG_ALIASES = {"utf8": "utf-8", "utf-8": "utf-8", "1250": "cp1250", "cp1250": "cp1250",
                "windows-1250": "cp1250", "ansi 1250": "cp1250", "iso-8859-2": "iso-8859-2", "88592": "iso-8859-2"}


def cpg_encoding(text: str) -> str:
    """Nazwa kodowania Pythona dla zawartości pliku .cpg (domyślnie UTF-8)."""
    key = text.strip().lower()
    if key in _CPG_ALIASES:
        return _CPG_ALIASES[key]
    try:
        return codecs.lookup(key).name
    except LookupError:
        return "utf-8"


def decode_truncated(raw: bytes, encoding: str) -> tuple[str, bool]:
    """Dekoduje tekst, tolerując wyłącznie znak ucięty na końcu pola.

    DBF ma limit 254 bajtów na pole tekstowe; NID ucina dłuższe wartości bez względu na granice znaków
    wielobajtowych, więc ostatni znak UTF-8 bywa niekompletny. Zwraca (tekst, czy_ucięto).
    Każdy inny błąd dekodowania jest zgłaszany dalej (UnicodeDecodeError).
    """
    try:
        return raw.decode(encoding), False
    except UnicodeDecodeError as e:
        if e.reason == "unexpected end of data" and e.end == len(raw):
            return raw[:e.start].decode(encoding), True
        raise


def _read_layer_tolerant(zip_path: Path, inner: str, encoding: str) -> tuple[gpd.GeoDataFrame, int]:
    """Czyta warstwę bajt po bajcie (latin1) i dekoduje teksty w `encoding`, obcinając niepełny znak
    na końcu pola. Zwraca (dane, liczba_uciętych_wartości)."""
    gdf = _read_layer(zip_path, inner, "latin1")
    truncated = 0

    def fix(value):
        nonlocal truncated
        if not isinstance(value, str):
            return value
        text, cut = decode_truncated(value.encode("latin1"), encoding)
        truncated += cut
        return text

    for col in gdf.columns:
        if col != gdf.geometry.name and gdf[col].dtype == object:
            gdf[col] = gdf[col].map(fix)
    return gdf, truncated


def _read_shp(zip_path: Path, inner: str, cpg: str | None) -> gpd.GeoDataFrame:
    """Odczyt warstwy z doborem kodowania.

    Z plikiem .cpg - zgodnie z nim; bez .cpg - UTF-8, a gdy dane nie są poprawnym UTF-8 - CP1250.
    Wartości ucięte w środku znaku wielobajtowego są przycinane do ostatniego pełnego znaku.
    """
    target = cpg_encoding(cpg) if cpg is not None else "utf-8"
    try:
        return _read_layer(zip_path, inner, None if cpg is not None else "utf-8")
    except UnicodeDecodeError:
        pass
    try:
        gdf, truncated = _read_layer_tolerant(zip_path, inner, target)
    except UnicodeDecodeError:
        if cpg is not None:
            raise
        return _read_layer(zip_path, inner, "cp1250")
    log.info("%s!%s: przycięto %d wartości uciętych w środku znaku (limit 254 bajtów DBF)",
             zip_path.name, inner, truncated)
    return gdf


def read_zip(zip_path: Path | str, errors: list[ReadError] | None = None) -> list[tuple[str, gpd.GeoDataFrame]]:
    """Zwraca listę (typ_geometrii, GeoDataFrame) dla wszystkich niepustych warstw SHP w archiwum.

    Kodowanie: zgodnie z plikiem .cpg; bez .cpg - próba UTF-8, a w razie błędu CP1250.
    Do danych dodawana jest kolumna nid_jednostka (nazwa pliku ZIP, np. kod TERYT).
    Błędy odczytu są logowane i - jeśli podano listę `errors` - do niej dopisywane.
    """
    zip_path = Path(zip_path)
    results: list[tuple[str, gpd.GeoDataFrame]] = []

    def fail(layer: str, e: Exception) -> None:
        err = ReadError(zip_path, layer, f"{type(e).__name__}: {e}")
        log.error("Błąd odczytu %s", err)
        if errors is not None:
            errors.append(err)

    try:
        with zipfile.ZipFile(zip_path) as archive:
            names = archive.namelist()
            cpgs = {n[:-4].lower(): archive.read(n).decode("ascii", "replace")
                    for n in names if n.lower().endswith(".cpg")}
    except (zipfile.BadZipFile, OSError) as e:
        fail("", e)
        return results

    for inner in names:
        if not inner.lower().endswith(".shp"):
            continue
        try:
            gdf = _read_shp(zip_path, inner, cpgs.get(inner[:-4].lower()))
        except Exception as e:  # noqa: BLE001
            fail(inner, e)
            continue
        if gdf.empty:
            continue
        gdf = normalize_crs(gdf, f"{zip_path.name}!{inner}")
        gdf.insert(0, "nid_jednostka", zip_path.stem)
        results.append((geometry_key(inner, gdf), gdf))
    return results
