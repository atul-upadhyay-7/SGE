"""
Tests for the Grafana JSON datasource adapter.

The table branch used to declare every column as "string",
which made Grafana left-align MAE and RMSE as text with no
numeric formatting. cursor.description was the original source
of those types and reports a null type on this interpreter, so
the declared types now come from PRAGMA table_info. These tests
pin both halves: the mapping itself, and the fact that the
adapter really does emit "number" for a numeric column read
out of the shipped database.
"""

import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

sys.path.insert(
    0, str(ROOT / "dashboard")
)

grafana_api = pytest.importorskip("grafana_api")


DATABASE = ROOT / "data" / "battery_pdm.db"


@pytest.mark.parametrize(
    "declared,expected",
    [
        ("TEXT", "string"),
        ("VARCHAR(20)", "string"),
        ("REAL", "number"),
        ("INTEGER", "number"),
        ("DOUBLE", "number"),
        ("NUMERIC", "number"),
        ("BIGINT", "number"),
        # SQLite is loosely typed and may attach a width or a
        # constraint, so the mapping must tolerate suffixes.
        ("REAL(10,4)", "number"),
        ("DOUBLE PRECISION NOT NULL", "number"),
        # Undeclared or expression columns have no type to read.
        ("", "string"),
        (None, "string"),
    ],
)
def test_sqlite_type_maps_to_frame_type(declared, expected):

    assert (
        grafana_api.sqlite_type_to_frame_type(declared)
        == expected
    )


def test_pragmatic_row_provides_declared_types():
    """
    The reason PRAGMA is used instead of cursor.description:
    on this interpreter description reports a null type for
    every column, so relying on it silently produced an
    all-string table.
    """

    if not DATABASE.exists():

        pytest.skip("dashboard database not built yet")

    conn = sqlite3.connect(DATABASE)

    try:

        described = [
            row[1]
            for row in conn.execute(
                "SELECT * FROM [soh_results]"
            ).description
        ]

        pragma = [
            row[2]
            for row in conn.execute(
                "PRAGMA table_info([soh_results])"
            ).fetchall()
        ]

    finally:

        conn.close()

    assert set(described) <= {None}

    assert "REAL" in pragma


def test_discharges_left_is_database_backed_not_a_constant():
    """
    The stat tile used to hardcode 16.0 with a fabricated +-20%
    range. It must now read rul_prediction_bands and report the
    shipped indicative range (the min-to-max of the trajectory
    matcher, the early-fade extrapolation and the fleet-lifetime
    average) for each cell's latest discharge, so it is two real
    database values and neither equals the old constants.
    """

    if not DATABASE.exists():

        pytest.skip("dashboard database not built yet")

    frame = grafana_api.handle_table("table:stat_discharges_left")

    assert frame["rows"], "expected a data row"

    lo, hi = frame["rows"][0]

    assert isinstance(lo, (int, float))
    assert isinstance(hi, (int, float))

    assert lo <= hi

    assert (lo, hi) != (16.0, 12.8)


def test_rul_range_is_the_three_method_envelope():
    """
    The shipped RUL is a range, not a point: Indicative Range Low /
    High are the min and max of the trajectory matcher, the early-fade
    extrapolation and the fleet-lifetime average, all stored in
    rul_prediction_bands. Every method must sit inside the range, and
    no single method column is presented as the answer.
    """

    if not DATABASE.exists():

        pytest.skip("dashboard database not built yet")

    frame = grafana_api.handle_table("table:rul_range")

    names = [c["text"] for c in frame["columns"]]

    assert names[3:8] == [
        "Indicative Range Low",
        "Indicative Range High",
        "Trajectory Matcher",
        "Early-fade Extrapolation",
        "Lifetime Average",
    ]

    low = names.index("Indicative Range Low")
    high = names.index("Indicative Range High")

    assert frame["rows"]

    for row in frame["rows"]:

        for method in (
            names.index("Trajectory Matcher"),
            names.index("Early-fade Extrapolation"),
            names.index("Lifetime Average"),
        ):

            assert row[low] <= row[method] <= row[high]


def test_cell_variable_chains_to_group_in_search():
    """
    The cell variable query is "cells:$group". Grafana substitutes
    the group value, so the API sees "cells:G1" and must return only
    G1 cells; "cells:All" (group on All) must fall back to every
    audited cell rather than filtering on the literal "All".
    """

    if not DATABASE.exists():

        pytest.skip("dashboard database not built yet")

    client = grafana_api.app.test_client()

    all_cells = client.post(
        "/search", json={"target": "cells:All"}
    ).get_json()

    g1 = client.post(
        "/search", json={"target": "cells:G1"}
    ).get_json()

    assert all_cells
    assert set(g1) < set(all_cells)
    assert "B0005" in g1
    assert "B0006" in g1
    assert "B0007" in g1
    assert "B0018" in g1

    var_resp = client.post(
        "/variable", json={"payload": {"target": "cells:G1"}}
    )
    assert var_resp.status_code == 200
    assert {"__text": "B0005", "__value": "B0005"} in var_resp.get_json()


def test_cell_dropdown_filters_table_panels():
    """
    A per-cell table must obey the cell variable, not silently show
    every cell while the dropdown is on one.
    """

    if not DATABASE.exists():

        pytest.skip("dashboard database not built yet")

    frame = grafana_api.handle_table(
        "table:rul_range", {"cell": {"value": "B0006"}}
    )

    assert frame["rows"]

    for row in frame["rows"]:

        assert row[0] == "B0006"


def test_query_returns_numeric_columns_as_number():
    """
    End to end through the adapter: a table whose MAE column is
    declared REAL must reach Grafana as a "number" column, or
    the table panel renders it as unformatted text.
    """

    if not DATABASE.exists():

        pytest.skip("dashboard database not built yet")

    frame = grafana_api.handle_table("table:soh_results")

    columns = {
        column["text"]: column["type"]
        for column in frame["columns"]
    }

    assert columns["test_cell"] == "string"
    assert columns["MAE"] == "number"
    assert columns["R2"] == "number"

    # The values themselves must still be real numbers, not
    # pre-formatted strings.
    first = frame["rows"][0]

    assert isinstance(first[1], float)