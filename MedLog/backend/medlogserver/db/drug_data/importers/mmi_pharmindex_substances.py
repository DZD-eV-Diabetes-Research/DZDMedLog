"""Active substances and their strength per MMI Pharmindex product (issue #421).

Pure functions on polars frames: no file access, no database, no config. The MMI
importer reads the CSV files and passes the frames in, tests pass synthetic frames.

Sources of a product's active substances:

* Products with items: ITEM -> ITEM_COMPOSITIONELEMENT -> COMPOSITIONELEMENT (type
  "A" only, so no excipients) -> MOLECULE.
* Archived products without type "A" rows on that path: ARCHIVE_PRODUCTMOLECULE.
  Where both exist, the item path wins: it keeps one strength per item, the archive
  only one per molecule.

Every value in `ActiveSubstances.per_product` is an ID in `ActiveSubstances.lov_items`
because both come from the same rows. That keeps the reference list foreign key of
the imported values intact.
"""

import html
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import polars as pl

# Catalog 103 (molecule type): only "A" is an active substance. Excipients ("I") and
# the other types are left out.
ACTIVE_SUBSTANCE_TYPE = "A"
# Catalog of the units in MASSFROM/MASSTO and the reference amount (BASECOUNT).
UNIT_CATALOG_ID = "107"
# Synthetic column names of the joined drug frame, they cannot clash with CSV columns.
WIRKSTOFF_IDS_COL = "_WIRKSTOFF_MOLECULEIDS"
WIRKSTAERKE_COL = "_WIRKSTAERKE"

_STRENGTH_COLS = [
    "MASSFROM",
    "MASSTO",
    "MOLECULEUNITCODE",
    "BASECOUNT",
    "BASEMOLECULEUNITCODE",
]
_SORT_KEYS = ["K1", "K2", "K3", "K4"]
_TAG = re.compile(r"<[^>]*>")
_WHITESPACE = re.compile(r"\s+")


def clean_molecule_name(name: Optional[str]) -> str:
    """Molecule name as plain text, e.g. `<sup>223</sup>Ra` becomes `223Ra`.

    Tags are stripped before unescaping, so an escaped `&lt;5` stays the text `<5`.
    """
    if not name:
        return ""
    return _WHITESPACE.sub(" ", html.unescape(_TAG.sub("", name))).strip()


def unit_display_names(catalogentry: pl.DataFrame) -> Dict[str, str]:
    """Unit code to unit name, from catalog 107 of CATALOGENTRY.CSV."""
    units = catalogentry.filter(
        pl.col("CATALOGID").cast(pl.String) == UNIT_CATALOG_ID
    )
    return {
        code: (name or "").replace("¢2", "²")  # MMI writes "cm²" as "cm¢2"
        for code, name in zip(units["CODE"].to_list(), units["NAME"].to_list())
        if code
    }


def format_strength(
    name: str,
    mass_from: Optional[str],
    mass_to: Optional[str],
    unit_code: Optional[str],
    base_count: Optional[str],
    base_unit_code: Optional[str],
    units: Dict[str, str],
) -> str:
    """Strength text of one active substance, e.g. `Dulaglutid 1,5 mg / 0,5 ml`.

    Numbers keep the decimal comma of MMI. An unknown unit code is shown as it is
    instead of failing the import.
    """
    if not mass_from:
        return name
    text = f"{name} {mass_from}-{mass_to}" if mass_to else f"{name} {mass_from}"
    if unit_code:
        text += f" {units.get(unit_code, unit_code)}"
    if base_unit_code:
        base_unit = units.get(base_unit_code, base_unit_code)
        if base_count in (None, "", "1"):
            text += f" / {base_unit}"
        else:
            text += f" / {base_count} {base_unit}"
    return text


def _text(col: str) -> pl.Expr:
    # MMI writes empty strings as "" and empty numbers as nothing: treat both as null
    value = pl.col(col).cast(pl.String)
    return pl.when(value == "").then(None).otherwise(value).alias(col)


def _int(col: str) -> pl.Expr:
    # SORTNAMEs are not all zero padded to the same width: compare them as numbers
    return pl.col(col).cast(pl.Int64, strict=False)


def active_substance_rows(
    item: pl.DataFrame,
    item_composition: pl.DataFrame,
    composition: pl.DataFrame,
    archive_product_molecule: pl.DataFrame,
) -> pl.DataFrame:
    """One row per active substance element of a product, in display order.

    Columns: PRODUCTID, MOLECULEID, the strength columns and the sort keys K1 to K4.
    The rows are sorted by every column, so the result does not depend on the row
    order of the input files.
    """
    active_elements = composition.select(
        _text("ID"),
        _text("MOLECULEID"),
        _text("MOLECULETYPECODE"),
        _text("MASSFROM"),
        _text("MASSTO"),
        _text("MOLECULEUNITCODE"),
    ).filter(pl.col("MOLECULETYPECODE") == ACTIVE_SUBSTANCE_TYPE)
    via_items = (
        item.select(
            _text("ID").alias("ITEMID"),
            _text("PRODUCTID"),
            _text("SORTNAME").alias("ITEM_SORTNAME"),
            _text("BASECOUNT"),
            _text("BASEMOLECULEUNITCODE"),
        )
        .join(
            item_composition.select(
                _text("ITEMID"),
                _text("COMPOSITIONELEMENTID"),
                _text("SORTNAME").alias("ELEMENT_SORTNAME"),
            ),
            on="ITEMID",
        )
        .join(active_elements, left_on="COMPOSITIONELEMENTID", right_on="ID")
        .select(
            "PRODUCTID",
            "MOLECULEID",
            *_STRENGTH_COLS,
            _int("ITEM_SORTNAME").alias("K1"),
            _int("ITEMID").alias("K2"),
            _int("ELEMENT_SORTNAME").alias("K3"),
            _int("COMPOSITIONELEMENTID").alias("K4"),
        )
    )
    via_archive = (
        archive_product_molecule.select(
            _text("PRODUCTID"),
            _text("MOLECULEID"),
            _text("MOLECULETYPECODE"),
            _text("SORTNAME"),
            *[_text(c) for c in _STRENGTH_COLS],
        )
        .filter(pl.col("MOLECULETYPECODE") == ACTIVE_SUBSTANCE_TYPE)
        .join(via_items.select("PRODUCTID").unique(), on="PRODUCTID", how="anti")
        .select(
            "PRODUCTID",
            "MOLECULEID",
            *_STRENGTH_COLS,
            _int("SORTNAME").alias("K1"),
            _int("MOLECULEID").alias("K2"),
            pl.lit(0, dtype=pl.Int64).alias("K3"),
            pl.lit(0, dtype=pl.Int64).alias("K4"),
        )
    )
    return pl.concat([via_items, via_archive]).sort(
        ["PRODUCTID", *_SORT_KEYS, "MOLECULEID", *_STRENGTH_COLS], nulls_last=True
    )


@dataclass
class ActiveSubstances:
    # PRODUCTID, WIRKSTOFF_IDS_COL (list of MOLECULE.ID), WIRKSTAERKE_COL (list of text)
    per_product: pl.DataFrame
    # (MOLECULE.ID, display), sorted by display
    lov_items: List[Tuple[str, str]]
    stats: Dict[str, int] = field(default_factory=dict)


def build_active_substances(
    item: pl.DataFrame,
    item_composition: pl.DataFrame,
    composition: pl.DataFrame,
    archive_product_molecule: pl.DataFrame,
    molecule: pl.DataFrame,
    catalogentry: pl.DataFrame,
) -> ActiveSubstances:
    """Active substances and strengths per product, and the reference list of them.

    The reference list holds the molecules used as active substance, displayed as
    `Metformin hydrochlorid (Metformin)`: the upper molecule (the base of a salt)
    follows in brackets when it has another name.
    """
    rows = active_substance_rows(
        item, item_composition, composition, archive_product_molecule
    )
    molecule = molecule.select(_text("ID"), _text("NAME"), _text("UPPERMOLECULEID"))
    # Rows pointing to an unknown molecule would have no reference list item.
    # maintain_order: the display order of `rows` has to survive the joins, polars
    # does not guarantee any row order for joins by default.
    known = rows.join(
        molecule.select("ID"),
        left_on="MOLECULEID",
        right_on="ID",
        how="semi",
        maintain_order="left",
    )
    stats = {"rows": rows.height, "orphan_rows": rows.height - known.height}

    names = {
        mid: clean_molecule_name(name)
        for mid, name in zip(molecule["ID"].to_list(), molecule["NAME"].to_list())
    }
    uppers = dict(
        zip(molecule["ID"].to_list(), molecule["UPPERMOLECULEID"].to_list())
    )
    lov_items: List[Tuple[str, str]] = []
    for mid in known["MOLECULEID"].unique().to_list():
        name = names[mid]
        upper_name = names.get(uppers.get(mid)) if uppers.get(mid) else None
        if upper_name and upper_name.casefold() != name.casefold():
            lov_items.append((mid, f"{name} ({upper_name})"))
        else:
            lov_items.append((mid, name))
    lov_items.sort(key=lambda item: (item[1].casefold(), _id_sort_key(item[0])))

    # Format each distinct strength once (far fewer than rows) and join it back.
    units = unit_display_names(catalogentry)
    combos = known.select("MOLECULEID", *_STRENGTH_COLS).unique()
    combos = combos.with_columns(
        pl.Series(
            "STRENGTH",
            [
                format_strength(names[combo[0]], *combo[1:], units=units)
                for combo in combos.iter_rows()
            ],
            dtype=pl.String,
        )
    )
    used_units = combos["MOLECULEUNITCODE"].to_list()
    used_units += combos["BASEMOLECULEUNITCODE"].to_list()
    stats["unknown_units"] = len({u for u in used_units if u and u not in units})

    per_product = (
        known.join(
            combos,
            on=["MOLECULEID", *_STRENGTH_COLS],
            how="left",
            nulls_equal=True,
            maintain_order="left",
        )
        .group_by("PRODUCTID", maintain_order=True)
        .agg(
            pl.col("MOLECULEID").unique(maintain_order=True).alias(WIRKSTOFF_IDS_COL),
            pl.col("STRENGTH").unique(maintain_order=True).alias(WIRKSTAERKE_COL),
            pl.col("MASSFROM").is_not_null().any().alias("_HAS_MASS"),
        )
        # Without any mass the strengths would only repeat the substance names.
        .with_columns(
            pl.when(pl.col("_HAS_MASS"))
            .then(pl.col(WIRKSTAERKE_COL))
            .otherwise(pl.lit([], dtype=pl.List(pl.String)))
            .alias(WIRKSTAERKE_COL)
        )
        .drop("_HAS_MASS")
    )
    stats["products"] = per_product.height
    stats["lov_items"] = len(lov_items)
    return ActiveSubstances(per_product=per_product, lov_items=lov_items, stats=stats)


def _id_sort_key(molecule_id: str) -> Tuple[int, str]:
    # numeric IDs in numeric order, anything else after them
    return (int(molecule_id), "") if molecule_id.isdigit() else (2**63, molecule_id)
