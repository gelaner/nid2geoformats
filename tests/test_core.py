import zipfile
from pathlib import Path

import geopandas as gpd
import pandas as pd
import pytest
from shapely.geometry import Point, Polygon

from nid2geoformats.converter import convert_data, drop_duplicates
from nid2geoformats.processor import geometry_key, normalize_crs, read_zip
from nid2geoformats.wms import find_zip_links
from nid2geoformats.writers import PostgisParams

PUWG_PRJ = (
    'PROJCS["Transverse_Mercator",GEOGCS["GCS_ETRS_1989",DATUM["D_ETRS_1989",SPHEROID["GRS_1980",6378137.0,'
    '298.257222101]],PRIMEM["Greenwich",0.0],UNIT["Degree",0.0174532925199433]],PROJECTION["Transverse_Mercator"],'
    'PARAMETER["False_Easting",500000.0],PARAMETER["False_Northing",-5300000.0],PARAMETER["Central_Meridian",19.0],'
    'PARAMETER["Scale_Factor",0.9993],PARAMETER["Latitude_Of_Origin",0.0],UNIT["Meter",1.0]]'
)


def make_nid_zip(path: Path, stem: str, gdf: gpd.GeoDataFrame, prj: str | None = PUWG_PRJ) -> Path:
    """Tworzy archiwum ZIP w stylu NID (shp/shx/dbf/cpg + .prj bez kodu EPSG)."""
    tmp = path.parent / f"_{stem}"
    tmp.mkdir(parents=True, exist_ok=True)
    gdf.to_file(tmp / f"{stem}.shp", encoding="utf-8")
    if prj is not None:
        (tmp / f"{stem}.prj").write_text(prj)
    else:
        (tmp / f"{stem}.prj").unlink(missing_ok=True)
    with zipfile.ZipFile(path, "w") as z:
        for f in tmp.iterdir():
            z.write(f, f.name)
    return path


def sample(n=2, offset=0.0, ids=None):
    ids = ids or [f"PL.1.9.ZIPOZ.NID_N_02_BK.{i}" for i in range(n)]
    return gpd.GeoDataFrame(
        {"INSPIRE_ID": ids, "NAZWA": ["kościół", "dwór żółty"][: len(ids)]},
        geometry=[Point(500000 + i + offset, 400000) for i in range(len(ids))],
        crs=None,
    )


def test_find_zip_links_absolute_relative_and_dedup():
    text = (
        '<a href="https://mapy.zabytek.gov.pl/dane/ZEN/E84C86A0FE844BD39EB5C5FA4830BBBF.zip"/>'
        '<a href="/dane/zra/E84C86A0FE844BD39EB5C5FA4830BBBF.zip"/>'
        '<a href="https://mapy.zabytek.gov.pl/dane/ZEN/E84C86A0FE844BD39EB5C5FA4830BBBF.zip"/>'
    )
    assert find_zip_links(text) == [
        ("ZEN", "https://mapy.zabytek.gov.pl/dane/ZEN/E84C86A0FE844BD39EB5C5FA4830BBBF.zip"),
        ("ZRA", "https://mapy.zabytek.gov.pl/dane/zra/E84C86A0FE844BD39EB5C5FA4830BBBF.zip"),
    ]


@pytest.mark.parametrize("name,expected", [
    ("abc_ZEN_area_E84C86A0FE844BD39EB5C5FA4830BBBF.shp", "area"),
    ("abc_ZEN_line_E84C86A0FE844BD39EB5C5FA4830BBBF.shp", "line"),
    ("PomnikiHistorii_Areal.shp", "area"),
    ("UNESCO_Linear.shp", "line"),
    ("UNESCO_Point.shp", "point"),
])
def test_geometry_key(name, expected):
    assert geometry_key(name) == expected


def test_geometry_key_fallback_to_geometry_type():
    assert geometry_key("dane.shp", sample()) == "point"


def test_normalize_crs_marks_puwg1992_without_reprojection():
    gdf = sample().set_crs(PUWG_PRJ)
    out = normalize_crs(gdf)
    assert out.crs.to_epsg() == 2180
    assert out.geometry.iloc[0].x == 500000


def test_normalize_crs_reprojects_other_crs():
    gdf = gpd.GeoDataFrame(geometry=[Point(19.0, 52.0)], crs="EPSG:4326")
    out = normalize_crs(gdf)
    assert out.crs.to_epsg() == 2180
    assert 400000 < out.geometry.iloc[0].x < 600000


def test_read_zip_keeps_polish_characters_and_sets_crs(tmp_path):
    z = make_nid_zip(tmp_path / "0201011.zip", "x_ZEN_point_E84C86A0FE844BD39EB5C5FA4830BBBF", sample())
    [(key, gdf)] = read_zip(z)
    assert key == "point"
    assert gdf.crs.to_epsg() == 2180
    assert list(gdf["NAZWA"]) == ["kościół", "dwór żółty"]
    assert set(gdf["nid_jednostka"]) == {"0201011"}


def test_drop_duplicates_only_identical_id_and_geometry():
    a = sample()
    b = sample()  # identyczne
    c = sample(offset=5)  # ten sam ID, inna geometria - zostaje
    merged = gpd.GeoDataFrame(pd.concat([a, b, c], ignore_index=True))
    assert len(drop_duplicates(merged, "t")) == 4


def test_convert_parquet_and_gpkg_rerun_without_duplicates(tmp_path):
    raw = tmp_path / "raw" / "wojewodztwa" / "ZEN"
    raw.mkdir(parents=True)
    stem = "x_ZEN_point_E84C86A0FE844BD39EB5C5FA4830BBBF"
    make_nid_zip(raw / "02.zip", stem, sample())
    make_nid_zip(raw / "04.zip", stem, sample())  # duplikaty między paczkami
    convert_data(tmp_path / "raw", tmp_path / "pq", "parquet")
    out = gpd.read_parquet(tmp_path / "pq" / "wojewodztwa" / "ZEN_point.parquet")
    assert len(out) == 2
    for _ in range(2):
        convert_data(tmp_path / "raw", tmp_path / "gp", "gpkg")
    gp = gpd.read_file(tmp_path / "gp" / "wojewodztwa" / "ZEN.gpkg", layer="ZEN_point")
    assert len(gp) == 2


def test_postgis_params_env_and_overrides(monkeypatch):
    monkeypatch.setenv("PGHOST", "db")
    monkeypatch.setenv("PGPORT", "5433")
    monkeypatch.setenv("PGPASSWORD", "p@ss/w#rd")
    p = PostgisParams.from_env(host="override")
    assert (p.host, p.port, p.password) == ("override", 5433, "p@ss/w#rd")


def test_postgis_url_escapes_password():
    sa = pytest.importorskip("sqlalchemy")
    url = sa.engine.URL.create("postgresql+psycopg", username="u", password="p@ss/w#rd", host="h", database="d")
    rendered = url.render_as_string(hide_password=False)
    assert sa.engine.make_url(rendered).password == "p@ss/w#rd"


def test_find_zip_links_voivodeship_path_and_update_date():
    from nid2geoformats.wms import find_update_date
    text = ('<Attribute Name="Rejestr">&lt;a href="/dane/ZRN/WOJ/ZRN_16.zip"&gt;</Attribute>'
            '<Attribute Name="Data-aktualizacji">2026-09-30</Attribute>')
    assert find_zip_links(text) == [("ZRN", "https://mapy.zabytek.gov.pl/dane/ZRN/WOJ/ZRN_16.zip")]
    assert find_update_date(text) == "2026-09-30"


@pytest.mark.parametrize("code,expected", [
    ("020101_1", "0201011"),
    ("160202_4", "1602024"),
    ("146502_8", "1465011"),  # dzielnica Warszawy -> całe miasto
    ("106102_9", "1061011"),  # delegatura Łodzi -> całe miasto
])
def test_teryt7(code, expected):
    from nid2geoformats.initializer import teryt7
    assert teryt7(code) == expected


def test_build_link():
    from nid2geoformats.initializer import build_link
    assert build_link("wojewodztwa", "16", "ZEA") == "https://mapy.zabytek.gov.pl/dane/ZEA/WOJ/ZEA_16.zip"
    assert build_link("gminy", "020101_1", "ZEN") == "https://mapy.zabytek.gov.pl/dane/ZEN/0201011.zip"


def test_merge_frames_promotes_to_multi_and_validity(caplog):
    from shapely.geometry import MultiPolygon

    from nid2geoformats.converter import check_validity, merge_frames
    sq = Polygon([(0, 0), (1, 0), (1, 1), (0, 1)])
    bow = Polygon([(0, 0), (1, 1), (1, 0), (0, 1)])  # samoprzecięcie
    a = gpd.GeoDataFrame({"INSPIRE_ID": ["a"]}, geometry=[sq], crs="EPSG:2180")
    b = gpd.GeoDataFrame({"INSPIRE_ID": ["b"]}, geometry=[MultiPolygon([sq]), ], crs="EPSG:2180")
    c = gpd.GeoDataFrame({"INSPIRE_ID": ["c"]}, geometry=[bow], crs="EPSG:2180")
    m = merge_frames([a, b, c])
    assert set(m.geom_type) == {"MultiPolygon"}
    out = check_validity(m, "t")
    assert "1 niepoprawnych" in caplog.text and not out.is_valid.all()
    assert check_validity(m, "t", make_valid=True).is_valid.all()


def _patch_dbf(zip_path: Path, old: bytes, new: bytes, drop_cpg: bool = False) -> None:
    """Podmienia bajty w pliku .dbf wewnątrz archiwum (symulacja danych NID)."""
    with zipfile.ZipFile(zip_path) as z:
        items = {n: z.read(n) for n in z.namelist()}
    with zipfile.ZipFile(zip_path, "w") as z:
        for name, data in items.items():
            if drop_cpg and name.lower().endswith(".cpg"):
                continue
            if name.lower().endswith(".dbf"):
                assert old in data and len(old) == len(new)
                data = data.replace(old, new)
            z.writestr(name, data)


def test_decode_truncated():
    from nid2geoformats.processor import decode_truncated
    assert decode_truncated("żółw".encode(), "utf-8") == ("żółw", False)
    assert decode_truncated(b"ab" + "ż".encode()[:1], "utf-8") == ("ab", True)
    with pytest.raises(UnicodeDecodeError):
        decode_truncated(b"a\xc5zb", "utf-8")  # błąd w środku tekstu - nie ucięcie


def test_read_zip_tolerates_utf8_truncated_at_field_end(tmp_path):
    # NID ucina pola na 254 bajtach w środku znaku UTF-8 (np. ZRN_12_Areal, pole WYKAZ_DOKU)
    gdf = sample(ids=["a", "b"])
    gdf["OPIS"] = ["zwykły", "xyżz"]
    z = make_nid_zip(tmp_path / "ZRN_12.zip", "ZRN_12_Areal", gdf)
    _patch_dbf(z, "xyżz".encode(), b"xy\xc5  ")
    errors = []
    [(_, out)] = read_zip(z, errors)
    assert errors == []
    assert list(out["OPIS"]) == ["zwykły", "xy"]
    assert list(out["NAZWA"]) == ["kościół", "dwór żółty"]


def test_read_zip_without_cpg_falls_back_to_cp1250(tmp_path):
    gdf = sample(ids=["a"])
    gdf["NAZWA"] = ["żółw"]
    z = make_nid_zip(tmp_path / "0201011.zip", "x_ZEN_point_A", gdf)
    _patch_dbf(z, "żółw".encode(), "żółw".encode("cp1250") + b"   ", drop_cpg=True)
    [(_, out)] = read_zip(z)
    assert list(out["NAZWA"]) == ["żółw"]


def test_read_zip_reports_bad_archive(tmp_path):
    bad = tmp_path / "0201011.zip"
    bad.write_bytes(b"to nie jest zip")
    errors = []
    assert read_zip(bad, errors) == []
    assert len(errors) == 1 and errors[0].layer == ""


def test_convert_skips_dataset_with_read_errors(tmp_path):
    raw = tmp_path / "raw" / "wojewodztwa" / "ZEN"
    raw.mkdir(parents=True)
    make_nid_zip(raw / "02.zip", "x_ZEN_point_A", sample())
    (raw / "04.zip").write_bytes(b"uszkodzony")
    errors = convert_data(tmp_path / "raw", tmp_path / "pq", "parquet")
    assert len(errors) == 1
    assert not (tmp_path / "pq" / "wojewodztwa" / "ZEN_point.parquet").exists()
    assert len(convert_data(tmp_path / "raw", tmp_path / "pq", "parquet", allow_errors=True)) == 1
    assert len(gpd.read_parquet(tmp_path / "pq" / "wojewodztwa" / "ZEN_point.parquet")) == 2


# --- check -------------------------------------------------------------------------------------------------

def test_check_statuses(tmp_path):
    from nid2geoformats.checker import BAD_ZIP, EMPTY, MISSING, NO_SHP, OK, check_packages
    d = tmp_path / "raw" / "gminy" / "ZRA"
    d.mkdir(parents=True)
    make_nid_zip(d / "0201011.zip", "rej_archeo_point_0201011", sample())
    make_nid_zip(d / "0201022.zip", "rej_archeo_point_0201022", sample().iloc[:0])
    (d / "0201033.zip").write_bytes(b"uszkodzony")
    with zipfile.ZipFile(d / "0201044.zip", "w") as z:
        z.writestr("opis.txt", "brak warstw")
    lst = tmp_path / "archiwa.tsv"
    lst.write_text("poziom\tJPT_KOD_JE\ttyp_rejestru\tlink_do_pobrania\n"
                   "gminy\t020101_1\tZRA\thttps://x/dane/ZRA/0201011.zip\n"
                   "gminy\t020105_5\tZRA\thttps://x/dane/ZRA/0201055.zip\n", encoding="utf-8")
    res = {r.paczka: r for r in check_packages(tmp_path / "raw", [lst])}
    assert res["0201011"].status == OK and res["0201011"].obiekty == 2 and res["0201011"].warstwy == {"point": 2}
    assert res["0201022"].status == EMPTY
    assert res["0201033"].status == BAD_ZIP
    assert res["0201044"].status == NO_SHP
    assert res["0201055"].status == MISSING
    assert (res["0201011"].poziom, res["0201011"].rejestr) == ("gminy", "ZRA")


def test_check_deep_detects_read_errors(tmp_path):
    from nid2geoformats.checker import OK, READ_ERROR, inspect_zip
    z = make_nid_zip(tmp_path / "ZRN_12.zip", "ZRN_12_Areal", sample())
    _patch_dbf(z, "kościół".encode(), b"ko\xc5zci\xc3\xb3\xc5\x82")  # niepoprawny UTF-8 w środku tekstu
    assert inspect_zip(z).status == OK  # nagłówki są poprawne
    assert inspect_zip(z, deep=True).status == READ_ERROR


# --- compare -----------------------------------------------------------------------------------------------

def _layer(ids, xs, names=None):
    return gpd.GeoDataFrame({"INSPIRE_ID": ids, "NAZWA": names or ["a"] * len(ids)},
                            geometry=[Point(x, 400000) for x in xs], crs=None)


def test_voivodeship_of():
    from nid2geoformats.compare import voivodeship_of
    assert voivodeship_of("ZRN_16") == "16"
    assert voivodeship_of("1601011") == "16"
    assert voivodeship_of("PomnikiHistorii") == ""


def test_compare_frames_classes():
    from nid2geoformats.compare import compare_frames
    w = _layer(["same", "geom", "attr", "onlyw"], [1, 2, 3, 4]).set_crs(2180)
    g = _layer(["same", "geom", "attr", "onlyg"], [1, 2.5, 3, 5], ["a", "a", "b", "a"]).set_crs(2180)
    g["TERYT_GM"] = "1601011"  # kolumna tylko w paczkach gminnych - ignorowana
    w["nid_jednostka"], g["nid_jednostka"] = "ZRN_16", "1601011"
    classes, diffs = compare_frames(w, g)
    assert classes.to_dict() == {"same": "wspolny", "geom": "rozna_geometria", "attr": "rozne_atrybuty",
                                 "onlyw": "tylko_wojewodztwa", "onlyg": "tylko_gminy"}
    attr = diffs[diffs["klucz"] == "attr"]
    assert set(attr["zrodlo"]) == {"wojewodztwa", "gminy"} and set(attr["rozne_kolumny"]) == {"NAZWA"}
    assert "same" not in set(diffs["klucz"])


def test_compare_levels_with_prg_and_missing_packages(tmp_path):
    from shapely.geometry import box

    from nid2geoformats.compare import compare_levels
    raw = tmp_path / "raw"
    (raw / "wojewodztwa" / "ZRN").mkdir(parents=True)
    (raw / "gminy" / "ZRN").mkdir(parents=True)
    # województwo 16: obiekt wspólny, obiekt na morzu (poza gminami) i obiekt z gminy, której nie pobrano
    make_nid_zip(raw / "wojewodztwa" / "ZRN" / "ZRN_16.zip", "ZRN_16_Point",
                 _layer(["wsp", "morze", "brak"], [500010, 500500, 500150]))
    make_nid_zip(raw / "gminy" / "ZRN" / "1601011.zip", "rej_nieruchome_point_1601011", _layer(["wsp"], [500010]))
    prg = tmp_path / "prg.gpkg"
    gpd.GeoDataFrame({"JPT_KOD_JE": ["160101_1", "160102_2"]},
                     geometry=[box(500000, 399000, 500100, 401000), box(500100, 399000, 500200, 401000)],
                     crs="EPSG:2180").to_file(prg)
    lst = tmp_path / "archiwa_gminy.tsv"
    lst.write_text("poziom\tJPT_KOD_JE\ttyp_rejestru\tlink_do_pobrania\n"
                   "gminy\t160101_1\tZRN\thttps://x/dane/ZRN/1601011.zip\n"
                   "gminy\t160102_2\tZRN\thttps://x/dane/ZRN/1601022.zip\n", encoding="utf-8")
    summary = compare_levels(raw / "wojewodztwa", raw / "gminy", tmp_path / "out", prg_path=prg, gminy_list=lst)
    row = summary.iloc[0].to_dict()
    assert row["wspolny"] == 1 and row["tylko_wojewodztwa"] == 2
    assert row["tylko_wojewodztwa_poza_gminami"] == 1 and row["brak_paczek_gminnych"] == 1
    diffs = gpd.read_file(tmp_path / "out" / "roznice.gpkg", layer="ZRN_point").set_index("klucz")
    assert bool(diffs.loc["morze", "poza_gminami"]) and diffs.loc["brak", "jednostka_prg"] == "1601022"
    assert (tmp_path / "out" / "podsumowanie.tsv").exists()
