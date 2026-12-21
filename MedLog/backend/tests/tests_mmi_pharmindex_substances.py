"""Active substances and their strength from the MMI Pharmindex (issue #421).

The MMI data is licensed, so every frame and release here is synthetic: the IDs are
invented, only public trade and substance names are used. Nothing here needs the
database: the pure module works on polars frames, the importer tests read a small
release written to `tmp_path`.
"""

import asyncio
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import polars as pl
import pytest

from medlogserver.model.__tables__ import all_tables  # noqa: F401  (registers metadata)
from medlogserver.db.drug_data.importers import mmi_pharmindex
from medlogserver.db.drug_data.importers.mmi_pharmindex import MMIPharmindex1_32
from medlogserver.db.drug_data.importers.mmi_pharmindex_substances import (
    WIRKSTAERKE_COL,
    WIRKSTOFF_IDS_COL,
    build_active_substances,
    clean_molecule_name,
    format_strength,
    unit_display_names,
)
from medlogserver.model.drug_data.drug_attr import DrugValMulti, DrugValMultiRef
from medlogserver.model.drug_data.drug_attr_field_definition import (
    DisplayPriorityClass,
)

UNITS = {"MG": "mg", "ML": "ml", "G": "g", "E": "E."}

ITEM_COLS = ["ID", "PRODUCTID", "SORTNAME", "BASECOUNT", "BASEMOLECULEUNITCODE"]
ITEM_COMPOSITION_COLS = ["ITEMID", "COMPOSITIONELEMENTID", "SORTNAME"]
COMPOSITION_COLS = [
    "ID",
    "MOLECULEID",
    "MOLECULETYPECODE",
    "MASSFROM",
    "MASSTO",
    "MOLECULEUNITCODE",
]
ARCHIVE_PRODUCT_MOLECULE_COLS = [
    "PRODUCTID",
    "MOLECULEID",
    "MOLECULETYPECODE",
    "SORTNAME",
    "MASSFROM",
    "MASSTO",
    "MOLECULEUNITCODE",
    "BASECOUNT",
    "BASEMOLECULEUNITCODE",
]
MOLECULE_COLS = ["ID", "NAME", "UPPERMOLECULEID"]
CATALOGENTRY_COLS = ["CATALOGID", "CODE", "NAME"]

# invented molecule IDs
DULAGLUTID = "9001"
METFORMIN_SALT = "9002"
METFORMIN = "9003"
SITAGLIPTIN_SALT = "9004"
SITAGLIPTIN = "9005"
LACTOSE = "9006"
INSULIN_GLARGIN = "9007"
ASS = "9010"
JOHANNISKRAUT = "9011"
RADIUM = "9012"
ALPHA_LIPON = "9013"
MAGNESIUM = "9014"
MAGNESIUM_UPPER = "9015"

MOLECULES = [
    (DULAGLUTID, "Dulaglutid", None),
    (METFORMIN_SALT, "Metformin hydrochlorid", METFORMIN),
    (METFORMIN, "Metformin", None),
    (SITAGLIPTIN_SALT, "Sitagliptin phosphat-1-Wasser", SITAGLIPTIN),
    (SITAGLIPTIN, "Sitagliptin", None),
    (LACTOSE, "Lactose-1-Wasser", None),
    (INSULIN_GLARGIN, "Insulin glargin", None),
    (ASS, "Acetylsalicylsäure", None),
    (JOHANNISKRAUT, "Johanniskraut-Trockenextrakt", None),
    (RADIUM, "<sup>223</sup>Ra  dichlorid", None),
    (ALPHA_LIPON, "alpha-Liponsäure", None),
    # the upper molecule has the same name in other case: no brackets
    (MAGNESIUM, "Magnesium", MAGNESIUM_UPPER),
    (MAGNESIUM_UPPER, "MAGNESIUM", None),
]

CATALOGENTRY = [
    ("107", "MG", "mg"),
    ("107", "ML", "ml"),
    ("107", "G", "g"),
    ("107", "E", "E."),
    ("107", "CM2", "cm¢2"),
    # another catalog with a clashing code must not leak into the units
    ("109", "MG", "Magensaftresistente Tablette"),
]


def _frame(columns: List[str], rows: List[tuple]) -> pl.DataFrame:
    # Like pl.read_csv(..., infer_schema_length=0): every column is a string.
    return pl.DataFrame(
        [list(row) for row in rows],
        schema={c: pl.String for c in columns},
        orient="row",
    )


def _frames(
    items: List[tuple] = (),
    item_compositions: List[tuple] = (),
    compositions: List[tuple] = (),
    archive_product_molecules: List[tuple] = (),
    molecules: List[tuple] = tuple(MOLECULES),
) -> Dict[str, pl.DataFrame]:
    return dict(
        item=_frame(ITEM_COLS, list(items)),
        item_composition=_frame(ITEM_COMPOSITION_COLS, list(item_compositions)),
        composition=_frame(COMPOSITION_COLS, list(compositions)),
        archive_product_molecule=_frame(
            ARCHIVE_PRODUCT_MOLECULE_COLS, list(archive_product_molecules)
        ),
        molecule=_frame(MOLECULE_COLS, list(molecules)),
        catalogentry=_frame(CATALOGENTRY_COLS, CATALOGENTRY),
    )


def _product(per_product: pl.DataFrame, product_id: str) -> Optional[Dict[str, Any]]:
    rows = per_product.filter(pl.col("PRODUCTID") == product_id)
    if rows.height == 0:
        return None
    assert rows.height == 1
    row = rows.row(0, named=True)
    return {"ids": row[WIRKSTOFF_IDS_COL], "strengths": row[WIRKSTAERKE_COL]}


#####
# Plain functions
#####


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("<sup>223</sup>Ra", "223Ra"),
        ("H&amp;S", "H&S"),
        ("&lt;5", "<5"),
        ("Insulin  glargin ", "Insulin glargin"),
        ("Metformin hydrochlorid", "Metformin hydrochlorid"),
        (None, ""),
        ("", ""),
    ],
)
def test_clean_molecule_name(raw, expected):
    assert clean_molecule_name(raw) == expected


def test_unit_display_names_only_unit_catalog_and_fixed_superscript():
    units = unit_display_names(_frame(CATALOGENTRY_COLS, CATALOGENTRY))
    assert units == {"MG": "mg", "ML": "ml", "G": "g", "E": "E.", "CM2": "cm²"}


@pytest.mark.parametrize(
    "args,expected",
    [
        (("Dulaglutid", "1,5", None, "MG", "0,5", "ML"), "Dulaglutid 1,5 mg / 0,5 ml"),
        (
            ("Insulin glargin", "1000", None, "E", "10", "ML"),
            "Insulin glargin 1000 E. / 10 ml",
        ),
        # a reference amount of 1 is left out
        (("Dexamethason", "1", None, "MG", "1", "ML"), "Dexamethason 1 mg / ml"),
        (("Dexamethason", "0,3", None, "MG", None, "G"), "Dexamethason 0,3 mg / g"),
        # BASECOUNT without a base unit (e.g. "1 Tablette") gives no reference
        (
            ("Metformin hydrochlorid", "850", None, "MG", "1", None),
            "Metformin hydrochlorid 850 mg",
        ),
        (("Estradiol", "7", "10", "MG", None, None), "Estradiol 7-10 mg"),
        # no mass: the name only
        (("Johanniskraut", None, None, None, "1", "ML"), "Johanniskraut"),
        (("Johanniskraut", "", "", "", "", ""), "Johanniskraut"),
        # unknown unit codes are shown as they are
        (("Heparin", "5000", None, "XYZ", "1", "QQ"), "Heparin 5000 XYZ / QQ"),
    ],
)
def test_format_strength(args, expected):
    assert format_strength(*args, units=UNITS) == expected


#####
# build_active_substances
#####


def test_only_active_substances():
    frames = _frames(
        items=[("1", "500", "00010", "1", None)],
        item_compositions=[
            ("1", "11", "00010"),
            ("1", "12", "00020"),
            ("1", "13", "00030"),
            ("1", "14", "00040"),
            ("1", "15", "00050"),
        ],
        compositions=[
            ("11", METFORMIN_SALT, "A", "500", None, "MG"),
            ("12", LACTOSE, "I", "20", None, "MG"),
            ("13", METFORMIN, "R", "390", None, "MG"),
            ("14", SITAGLIPTIN, "N", None, None, None),
            ("15", ALPHA_LIPON, "E", "1", None, "MG"),
        ],
    )
    result = build_active_substances(**frames)
    assert _product(result.per_product, "500") == {
        "ids": [METFORMIN_SALT],
        "strengths": ["Metformin hydrochlorid 500 mg"],
    }
    assert [value for value, _ in result.lov_items] == [METFORMIN_SALT]


def test_order_and_dedupe_across_items():
    # SORTNAMEs are not all padded to the same width: "9" comes before "00010".
    frames = _frames(
        items=[
            ("101", "500", "00010", "1", None),
            ("102", "500", "9", "1", None),
        ],
        item_compositions=[
            ("101", "21", "00010"),
            ("101", "22", "00020"),
            # listed twice in one item, kept once
            ("101", "23", "00030"),
            ("102", "24", "00010"),
            ("102", "25", "3"),
        ],
        compositions=[
            ("21", SITAGLIPTIN_SALT, "A", "64,24", None, "MG"),
            ("22", METFORMIN_SALT, "A", "850", None, "MG"),
            ("23", METFORMIN_SALT, "A", "850", None, "MG"),
            ("24", SITAGLIPTIN_SALT, "A", "32,12", None, "MG"),
            ("25", METFORMIN_SALT, "A", "1000", None, "MG"),
        ],
    )
    product = _product(build_active_substances(**frames).per_product, "500")
    assert product == {
        "ids": [METFORMIN_SALT, SITAGLIPTIN_SALT],
        "strengths": [
            "Metformin hydrochlorid 1000 mg",
            "Sitagliptin phosphat-1-Wasser 32,12 mg",
            "Sitagliptin phosphat-1-Wasser 64,24 mg",
            "Metformin hydrochlorid 850 mg",
        ],
    }


def test_equal_element_sortname_ordered_by_element_id():
    frames = _frames(
        items=[("1", "500", "00010", "1", None)],
        item_compositions=[("1", "100", "00010"), ("1", "99", "00010")],
        compositions=[
            ("100", METFORMIN_SALT, "A", "850", None, "MG"),
            ("99", SITAGLIPTIN_SALT, "A", "50", None, "MG"),
        ],
    )
    product = _product(build_active_substances(**frames).per_product, "500")
    assert product["ids"] == [SITAGLIPTIN_SALT, METFORMIN_SALT]


def _mixed_frames() -> Dict[str, pl.DataFrame]:
    return _frames(
        items=[
            ("1", "500", "00010", "0,5", "ML"),
            ("2", "501", "00010", "1", None),
            ("3", "501", "00020", "1", None),
            ("4", "502", "00010", "1", None),
            ("5", "503", "00010", "1", None),
        ],
        item_compositions=[
            ("1", "31", "00010"),
            ("2", "32", "00010"),
            ("2", "33", "00020"),
            ("3", "34", "00010"),
            ("3", "35", "00020"),
            ("4", "36", "00010"),
            ("5", "37", "00010"),
        ],
        compositions=[
            ("31", DULAGLUTID, "A", "1,5", None, "MG"),
            ("32", SITAGLIPTIN_SALT, "A", "64,24", None, "MG"),
            ("33", METFORMIN_SALT, "A", "850", None, "MG"),
            ("34", SITAGLIPTIN_SALT, "A", "64,24", None, "MG"),
            ("35", METFORMIN_SALT, "A", "1000", None, "MG"),
            ("36", JOHANNISKRAUT, "A", None, None, ""),
            ("37", RADIUM, "A", "1100", None, "MG"),
        ],
        archive_product_molecules=[
            # archive only: its type A rows count, the excipient not
            ("600", ASS, "A", "20", "500", None, "MG", None, ""),
            ("600", LACTOSE, "E", "30", "10", None, "MG", None, ""),
            # has items too: the item path wins
            ("501", METFORMIN, "A", "10", "850", None, "MG", None, ""),
            ("601", ALPHA_LIPON, "A", "10", "600", None, "MG", None, ""),
            ("602", MAGNESIUM, "A", "10", "100", None, "MG", None, ""),
        ],
    )


def test_shuffled_input_gives_the_same_result():
    frames = _mixed_frames()
    result = build_active_substances(**frames)
    for seed in range(5):
        shuffled = {
            name: frame.sample(fraction=1.0, shuffle=True, seed=seed)
            for name, frame in frames.items()
        }
        again = build_active_substances(**shuffled)
        assert again.per_product.equals(result.per_product)
        assert again.lov_items == result.lov_items


def test_archive_only_products_use_archive_product_molecule():
    per_product = build_active_substances(**_mixed_frames()).per_product
    assert _product(per_product, "600") == {
        "ids": [ASS],
        "strengths": ["Acetylsalicylsäure 500 mg"],
    }
    assert _product(per_product, "501") == {
        "ids": [SITAGLIPTIN_SALT, METFORMIN_SALT],
        "strengths": [
            "Sitagliptin phosphat-1-Wasser 64,24 mg",
            "Metformin hydrochlorid 850 mg",
            "Metformin hydrochlorid 1000 mg",
        ],
    }


def test_product_without_any_mass_has_no_strengths():
    per_product = build_active_substances(**_mixed_frames()).per_product
    assert _product(per_product, "502") == {"ids": [JOHANNISKRAUT], "strengths": []}
    assert _product(per_product, "500") == {
        "ids": [DULAGLUTID],
        "strengths": ["Dulaglutid 1,5 mg / 0,5 ml"],
    }


def test_lov_items():
    lov_items = build_active_substances(**_mixed_frames()).lov_items
    assert lov_items == [
        (RADIUM, "223Ra dichlorid"),
        (ASS, "Acetylsalicylsäure"),
        # sorted ignoring case
        (ALPHA_LIPON, "alpha-Liponsäure"),
        (DULAGLUTID, "Dulaglutid"),
        (JOHANNISKRAUT, "Johanniskraut-Trockenextrakt"),
        (MAGNESIUM, "Magnesium"),
        (METFORMIN_SALT, "Metformin hydrochlorid (Metformin)"),
        (SITAGLIPTIN_SALT, "Sitagliptin phosphat-1-Wasser (Sitagliptin)"),
    ]
    values = {value for value, _ in lov_items}
    # excipients and molecules only used as upper molecule are no options
    assert not values & {LACTOSE, METFORMIN, SITAGLIPTIN, MAGNESIUM_UPPER}


def test_orphan_molecules_are_dropped():
    frames = _frames(
        items=[("1", "500", "00010", "1", None)],
        item_compositions=[("1", "41", "00010"), ("1", "42", "00020")],
        compositions=[
            ("41", METFORMIN_SALT, "A", "500", None, "MG"),
            ("42", "99999", "A", "5", None, "MG"),
        ],
    )
    result = build_active_substances(**frames)
    assert result.stats["orphan_rows"] == 1
    assert result.stats["unknown_units"] == 0
    assert _product(result.per_product, "500")["ids"] == [METFORMIN_SALT]
    values = set(result.per_product[WIRKSTOFF_IDS_COL].explode().to_list())
    assert values <= {value for value, _ in result.lov_items}


#####
# The importer on a synthetic release
#####


def _write_csv(path: Path, columns: List[str], rows: List[tuple]):
    # Like MMI: ";" separated, strings quoted, numbers and empty numbers not.
    def cell(value):
        if value is None:
            return ""
        if isinstance(value, str):
            return '"' + value + '"'
        return str(value)

    lines = [";".join(f'"{c}"' for c in columns)]
    lines += [";".join(cell(v) for v in row) for row in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


FLAG_COLS = [
    "CONTRACEPTIVE_FLAG",
    "COSMETICS_FLAG",
    "DIETARYSUPPLEMENT_FLAG",
    "HERBAL_FLAG",
    "GENERIC_FLAG",
    "HOMOEOPATHIC_FLAG",
]


def _write_release(tmp_path: Path) -> Path:
    """Every column both joined frames and the substances read, nothing else."""
    release = Path(tmp_path, "mmiPharmindexR3_20990101MAIN")
    release.mkdir(parents=True)

    def write(name, columns, rows):
        _write_csv(Path(release, name), columns, rows)

    write(
        "PACKAGE.CSV",
        ["ID", "PRODUCTID", "PZN", "NAME", "SALESSTATUSCODE", "ONMARKETDATE"],
        [
            (8001, 7001, "90000001", "Trulicity 1,5 mg 4 Fertigpens", "N", "01.01.2015"),
            (8002, 7002, "90000002", "Placebo Tabletten", "N", "01.01.2020"),
            (8004, 7004, "90000004", "Janumet 50 mg/850 mg 56 Tbl.", "N", "01.01.2010"),
        ],
    )
    write(
        "PRODUCT.CSV",
        [
            "ID",
            "DISPENSINGTYPECODE",
            "PRODUCTFOODTYPECODE",
            "PRODUCTDIETETICSTYPECODE",
        ],
        [(7001, "2", "N", "N"), (7002, "0", "N", "N"), (7004, "2", "N", "N")],
    )
    write(
        "PRODUCT_FLAG.CSV",
        ["PRODUCTID", *FLAG_COLS],
        [(p, 0, 0, 0, 0, 0, 0) for p in (7001, 7002, 7003, 7004)],
    )
    write(
        "PRODUCT_COMPANY.CSV",
        ["PRODUCTID", "COMPANYID", "PRODUCTCOMPANYTYPECODE"],
        [(7001, 5001, "M"), (7002, 5001, "M"), (7004, 5001, "M")],
    )
    write(
        "ITEM.CSV",
        [
            "ID",
            "PRODUCTID",
            "SORTNAME",
            "BASECOUNT",
            "BASEMOLECULEUNITCODE",
            "ITEMROACODE",
        ],
        [
            (6001, 7001, "00010", "0,5", "ML", "19"),
            (6002, 7002, "00010", "1", "", "18"),
            (6004, 7004, "00010", "1", "", "18"),
        ],
    )
    write("ITEM_ATC.CSV", ["ITEMID", "ATCCODE"], [(6001, "A10BJ05")])
    write("PRODUCT_KEYWORD.CSV", ["PRODUCTID", "CODE"], [(7001, "8")])
    write("PRODUCT_ICD.CSV", ["PRODUCTID", "ICDCODE"], [(7001, "E11.9")])
    write(
        "ITEM_COMPOSITIONELEMENT.CSV",
        ["ITEMID", "COMPOSITIONELEMENTID", "SORTNAME"],
        [
            (6001, 51, "00010"),
            (6002, 52, "00010"),
            (6004, 53, "00010"),
            (6004, 54, "00020"),
            (6004, 55, "00030"),
        ],
    )
    write(
        "COMPOSITIONELEMENT.CSV",
        COMPOSITION_COLS,
        [
            (51, int(DULAGLUTID), "A", "1,5", None, "MG"),
            (52, int(LACTOSE), "I", "100", None, "MG"),
            (53, int(SITAGLIPTIN_SALT), "A", "64,24", None, "MG"),
            (54, int(METFORMIN_SALT), "A", "850", None, "MG"),
            (55, int(LACTOSE), "I", "20", None, "MG"),
        ],
    )
    write(
        "MOLECULE.CSV",
        MOLECULE_COLS,
        [(int(i), n, int(u) if u else None) for i, n, u in MOLECULES],
    )
    write("CATALOGENTRY.CSV", CATALOGENTRY_COLS, CATALOGENTRY)
    write(
        "ARCHIVE_PACKAGE.CSV",
        [
            "ID",
            "PRODUCTID",
            "PZN",
            "NAME",
            "SALESSTATUSCODE",
            "ONMARKETDATE",
            "OFFMARKETDATE",
        ],
        [
            (8003, 7003, "90000003", "Aspirin 500 mg 20 Tbl.", "D", "01.01.1990", "01.01.2000"),
        ],
    )
    write(
        "ARCHIVE_PRODUCT.CSV",
        ["ID", "DISPENSINGTYPECODE", "COMPANYID"],
        [(7003, "0", 5001)],
    )
    write(
        "ARCHIVE_PRODUCTMOLECULE.CSV",
        ARCHIVE_PRODUCT_MOLECULE_COLS,
        [
            (7003, int(ASS), "A", 20, "500", None, "MG", None, ""),
            (7003, int(LACTOSE), "E", 30, "10", None, "MG", None, ""),
        ],
    )
    return release


def _importer(tmp_path: Path) -> MMIPharmindex1_32:
    importer = MMIPharmindex1_32()
    importer.source_dir = _write_release(tmp_path)
    return importer


def _definition(kind: str, field_name: str):
    definitions = {
        "attrs": mmi_pharmindex.get_attr_definitions,
        "attrs_multi": mmi_pharmindex.get_attr_multi_definitions,
        "attrs_multi_ref": mmi_pharmindex.get_attr_multi_ref_definitions,
    }[kind]()
    return next(d for d in definitions if d.field.field_name == field_name)


def _package(frame: pl.DataFrame, package_id: str) -> Dict[str, Any]:
    rows = frame.filter(pl.col("ID") == package_id)
    assert rows.height == 1
    return rows.row(0, named=True)


def test_joined_dataframe_has_active_substances(tmp_path):
    joined = _importer(tmp_path)._build_joined_dataframe()
    trulicity = _package(joined, "8001")
    assert trulicity[WIRKSTOFF_IDS_COL] == [DULAGLUTID]
    assert trulicity[WIRKSTAERKE_COL] == ["Dulaglutid 1,5 mg / 0,5 ml"]
    janumet = _package(joined, "8004")
    assert janumet[WIRKSTOFF_IDS_COL] == [SITAGLIPTIN_SALT, METFORMIN_SALT]
    # excipients only: no active substances
    placebo = _package(joined, "8002")
    assert placebo[WIRKSTOFF_IDS_COL] is None
    assert placebo[WIRKSTAERKE_COL] is None


def test_archive_joined_dataframe_has_active_substances(tmp_path):
    archive = _importer(tmp_path)._build_archive_joined_dataframe()
    aspirin = _package(archive, "8003")
    assert aspirin[WIRKSTOFF_IDS_COL] == [ASS]
    assert aspirin[WIRKSTAERKE_COL] == ["Acetylsalicylsäure 500 mg"]


def _lov_items(importer: MMIPharmindex1_32, dataset_version_id: uuid.UUID):
    definition = _definition("attrs_multi_ref", "wirkstoffe")
    return asyncio.run(
        importer._generate_lov_items(
            definition.field,
            lov_definition=definition.lov,
            drug_dataset_version=SimpleNamespace(id=dataset_version_id),
        )
    )


def test_lov_items_of_the_release(tmp_path):
    dataset_version_id = uuid.uuid4()
    lov_items = _lov_items(_importer(tmp_path), dataset_version_id)
    assert [(i.value, i.display) for i in lov_items] == [
        (ASS, "Acetylsalicylsäure"),
        (DULAGLUTID, "Dulaglutid"),
        (METFORMIN_SALT, "Metformin hydrochlorid (Metformin)"),
        (SITAGLIPTIN_SALT, "Sitagliptin phosphat-1-Wasser (Sitagliptin)"),
    ]
    assert [i.sort_order for i in lov_items] == list(range(len(lov_items)))
    assert {i.field_name for i in lov_items} == {"wirkstoffe"}
    assert {i.importer_name for i in lov_items} == {mmi_pharmindex.importername}
    assert {i.drug_dataset_version_fk for i in lov_items} == {dataset_version_id}


def test_parsed_drugs_reference_the_lov_items(tmp_path):
    importer = _importer(tmp_path)
    dataset_version = SimpleNamespace(id=uuid.uuid4())
    lov_values = {i.value for i in _lov_items(importer, dataset_version.id)}
    # as in `_parse_drug_data`
    joined = pl.concat(
        [
            importer._build_joined_dataframe(),
            importer._build_archive_joined_dataframe(),
        ],
        how="diagonal_relaxed",
    )
    definitions = dict(
        code_defs=mmi_pharmindex.get_code_attr_definitions(),
        attr_defs=mmi_pharmindex.get_attr_definitions(),
        attr_ref_defs=mmi_pharmindex.get_attr_ref_definitions(),
        attr_multi_defs=mmi_pharmindex.get_attr_multi_definitions(),
        attr_multi_ref_defs=mmi_pharmindex.get_attr_multi_ref_definitions(),
    )
    substances = {}
    strengths = {}
    for row in joined.iter_rows(named=True):
        drug = importer._parse_drug_data_row(dataset_version, row, **definitions)
        substance_rows = [
            r for r in drug[DrugValMultiRef] if r["field_name"] == "wirkstoffe"
        ]
        strength_rows = [
            r for r in drug[DrugValMulti] if r["field_name"] == "wirkstaerke"
        ]
        assert [r["value_index"] for r in substance_rows] == list(
            range(len(substance_rows))
        )
        assert [r["value_index"] for r in strength_rows] == list(
            range(len(strength_rows))
        )
        assert {r["value"] for r in substance_rows} <= lov_values
        assert {r["drug_dataset_version_fk"] for r in substance_rows} <= {
            dataset_version.id
        }
        substances[row["ID"]] = [r["value"] for r in substance_rows]
        strengths[row["ID"]] = [r["value"] for r in strength_rows]

    assert substances == {
        "8001": [DULAGLUTID],
        "8002": [],
        "8004": [SITAGLIPTIN_SALT, METFORMIN_SALT],
        "8003": [ASS],
    }
    assert strengths["8004"] == [
        "Sitagliptin phosphat-1-Wasser 64,24 mg",
        "Metformin hydrochlorid 850 mg",
    ]
    assert strengths["8002"] == []


def test_active_substances_are_read_once_per_release(tmp_path):
    importer = _importer(tmp_path)
    first = importer._active_substances()
    assert importer._active_substances() is first
    importer.source_dir = _write_release(Path(tmp_path, "other"))
    assert importer._active_substances() is not first


#####
# Field definitions
#####


def test_field_definitions():
    wirkstoffe = _definition("attrs_multi_ref", "wirkstoffe").field
    assert wirkstoffe.field_name_display == "Wirkstoffe"
    assert wirkstoffe.is_reference_list_field
    assert wirkstoffe.is_multi_val_field
    assert wirkstoffe.is_large_reference_list
    assert wirkstoffe.searchable
    assert wirkstoffe.show_in_search_results
    assert wirkstoffe.used_for_custom_drug
    assert wirkstoffe.field_display_priority_class == DisplayPriorityClass.CLASS2
    assert wirkstoffe.field_display_sort_order == 0

    wirkstaerke = _definition("attrs_multi", "wirkstaerke").field
    assert wirkstaerke.field_name_display == "Wirkstärke"
    assert not wirkstaerke.is_reference_list_field
    assert wirkstaerke.is_multi_val_field
    assert not wirkstaerke.searchable
    assert wirkstaerke.show_in_search_results
    assert not wirkstaerke.used_for_custom_drug
    assert wirkstaerke.field_display_priority_class == DisplayPriorityClass.CLASS2
    assert wirkstaerke.field_display_sort_order == 1

    # the hit list reads Wirkstoffe, Wirkstärke, Menge
    amount = _definition("attrs", "amount").field
    assert amount.field_display_priority_class == DisplayPriorityClass.CLASS2
    assert amount.field_display_sort_order == 2

    assert MMIPharmindex1_32.active_substance_field_names == ("wirkstoffe",)


def test_required_source_files_include_the_substance_files():
    assert {
        "ITEM_COMPOSITIONELEMENT.CSV",
        "COMPOSITIONELEMENT.CSV",
        "MOLECULE.CSV",
        "ARCHIVE_PRODUCTMOLECULE.CSV",
        "CATALOGENTRY.CSV",
        "ITEM.CSV",
    } <= set(mmi_pharmindex.MMI_REQUIRED_SOURCE_FILES)
