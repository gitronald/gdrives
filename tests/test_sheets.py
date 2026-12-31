"""Tests for gdrives.sheets — value ops, source resolution, CSV, and entry points.

The core helpers run against ``FakeSheetsService`` (gdrives.testing), which
records each ``(method, kwargs)`` call and returns a preset response, so tests
assert both the exact request shape and the parsed result. The ``run_*`` entry
points patch ``build_sheets_service`` at its source (``gdrives.auth``) since they
import it lazily.
"""

from types import MappingProxyType

import pytest

from gdrives.sheets import (
    FORMATTED_STRING,
    FORMATTED_VALUE,
    FORMULA,
    SERIAL_NUMBER,
    UNFORMATTED_VALUE,
    GridTooLargeError,
    TabGrid,
    TabListing,
    a1_quote,
    append_values,
    batch_update_values,
    clear_values,
    column_letter,
    find_rows,
    format_values,
    list_tabs,
    parse_pairs,
    pull_grid,
    pull_many,
    pull_values,
    read_values_csv,
    run_append,
    run_clear,
    run_get,
    run_set,
    run_update,
    set_by_match,
    update_values,
    write_values_csv,
)
from gdrives.testing import FakeSheetsService, patch_sheets_service

# -- pull_values --


class TestPullValues:
    def test_returns_values(self):
        svc = FakeSheetsService(get={"values": [["a", "b"], ["1", "2"]]})
        assert pull_values(svc, "sid", "Sheet1!A1:B2") == [["a", "b"], ["1", "2"]]
        assert svc.calls == [
            ("values.get", {"spreadsheetId": "sid", "range": "Sheet1!A1:B2"})
        ]

    def test_empty_range_returns_empty_list(self):
        # Sheets omits "values" entirely for an empty range.
        svc = FakeSheetsService(get={})
        assert pull_values(svc, "sid", "Sheet1!Z1:Z9") == []

    def test_render_options_are_sent_when_given(self):
        svc = FakeSheetsService(get={"values": [[3, True]]})
        grid = pull_values(
            svc,
            "sid",
            "A1:B1",
            render=UNFORMATTED_VALUE,
            date_time_render=FORMATTED_STRING,
        )
        assert grid == [[3, True]]
        assert svc.calls == [
            (
                "values.get",
                {
                    "spreadsheetId": "sid",
                    "range": "A1:B1",
                    "valueRenderOption": "UNFORMATTED_VALUE",
                    "dateTimeRenderOption": "FORMATTED_STRING",
                },
            )
        ]

    def test_render_alone_leaves_date_rendering_to_the_api(self):
        svc = FakeSheetsService()
        pull_values(svc, "sid", "A1", render=FORMULA)
        assert svc.calls[0][1] == {
            "spreadsheetId": "sid",
            "range": "A1",
            "valueRenderOption": "FORMULA",
        }

    def test_date_time_render_alone(self):
        svc = FakeSheetsService()
        pull_values(svc, "sid", "A1", date_time_render=SERIAL_NUMBER)
        assert svc.calls[0][1] == {
            "spreadsheetId": "sid",
            "range": "A1",
            "dateTimeRenderOption": "SERIAL_NUMBER",
        }

    def test_render_constants_are_the_api_names(self):
        assert FORMATTED_VALUE == "FORMATTED_VALUE"
        assert UNFORMATTED_VALUE == "UNFORMATTED_VALUE"
        assert FORMULA == "FORMULA"
        assert SERIAL_NUMBER == "SERIAL_NUMBER"
        assert FORMATTED_STRING == "FORMATTED_STRING"


# -- pull_many --


class TestPullMany:
    def test_one_request_one_grid_per_range_in_order(self):
        svc = FakeSheetsService(
            batchGet={
                "spreadsheetId": "sid",
                "valueRanges": [
                    {"range": "'Tab A'!A1:B2", "values": [["a"], ["1"]]},
                    {"range": "'Tab B'!A1:Z1000"},  # empty: no "values"
                    {"range": "C!A1:A1", "values": [["c"]]},
                ],
            }
        )
        grids = pull_many(svc, "sid", ["'Tab A'", "'Tab B'", "C"])
        assert grids == [[["a"], ["1"]], [], [["c"]]]
        assert svc.calls == [
            (
                "values.batchGet",
                {"spreadsheetId": "sid", "ranges": ["'Tab A'", "'Tab B'", "C"]},
            )
        ]

    def test_render_options(self):
        svc = FakeSheetsService(batchGet={"valueRanges": [{"values": [[1.5]]}]})
        grids = pull_many(
            svc, "sid", ["A"], render=UNFORMATTED_VALUE, date_time_render=SERIAL_NUMBER
        )
        assert grids == [[[1.5]]]
        assert svc.calls[0][1] == {
            "spreadsheetId": "sid",
            "ranges": ["A"],
            "valueRenderOption": "UNFORMATTED_VALUE",
            "dateTimeRenderOption": "SERIAL_NUMBER",
        }

    def test_no_ranges_makes_no_request(self):
        svc = FakeSheetsService()
        assert pull_many(svc, "sid", []) == []
        assert svc.calls == []

    def test_response_without_value_ranges(self):
        svc = FakeSheetsService(batchGet={"spreadsheetId": "sid"})
        assert pull_many(svc, "sid", ["A"]) == []


# -- update_values --


class TestTabListing:
    SHEETS = {
        "sheets": [
            # The API omits zero-valued fields: sheetId 0, and a size of none.
            {"properties": {"title": "First", "gridProperties": {"rowCount": 5}}},
            {
                "properties": {
                    "title": "Second",
                    "sheetId": 77,
                    "gridProperties": {"rowCount": 1000, "columnCount": 26},
                }
            },
        ]
    }

    def test_one_read_of_every_tab(self):
        from gdrives.sheets import tab_listing

        svc = FakeSheetsService(meta=self.SHEETS)
        listing = tab_listing(svc, "sid")
        assert listing == TabListing(
            {"First": TabGrid(0, 5, 0), "Second": TabGrid(77, 1000, 26)}
        )
        assert listing.titles == ["First", "Second"]
        assert listing.title_of(77) == "Second" and listing.title_of(0) == "First"
        assert listing.title_of(5) is None
        assert svc.calls == [
            (
                "spreadsheets.get",
                {
                    "spreadsheetId": "sid",
                    "fields": "sheets.properties(sheetId,title,gridProperties)",
                },
            )
        ]

    def test_a_spreadsheet_with_no_tabs(self):
        from gdrives.sheets import tab_listing

        assert tab_listing(FakeSheetsService(meta={}), "sid") == TabListing({})


class TestPullGrid:
    MASK = "sheets(data(rowData(values(hyperlink))))"
    DATA = {"rowData": [{"values": [{"hyperlink": "https://example.com"}]}]}

    def test_one_masked_read_of_one_range(self):
        svc = FakeSheetsService(meta={"sheets": [{"data": [self.DATA]}]})
        assert pull_grid(svc, "sid", "'My Tab'!A:C", self.MASK) == self.DATA
        assert svc.calls == [
            (
                "spreadsheets.get",
                {
                    "spreadsheetId": "sid",
                    "ranges": ["'My Tab'!A:C"],
                    "includeGridData": True,
                    "fields": self.MASK,
                },
            )
        ]

    @pytest.mark.parametrize(
        "response", [{}, {"sheets": []}, {"sheets": [{}]}, {"sheets": [{"data": []}]}]
    )
    def test_a_range_that_holds_nothing_of_the_mask_is_empty(self, response):
        assert pull_grid(FakeSheetsService(meta=response), "sid", "T", self.MASK) == {}

    @pytest.mark.parametrize("fields", ["", "  "])
    def test_a_mask_is_required(self, fields):
        svc = FakeSheetsService()
        with pytest.raises(ValueError, match="pull_grid: a fields mask is required"):
            pull_grid(svc, "sid", "T", fields)
        assert svc.calls == []

    @pytest.mark.parametrize("name", ["DecodeRatioError", "DecodeLimitError"])
    def test_a_response_too_large_to_decode_is_a_value_error(self, name):
        import httplib2.decode

        error = getattr(httplib2.decode, name)("too much")
        svc = FakeSheetsService(meta=error)
        with pytest.raises(GridTooLargeError) as raised:
            pull_grid(svc, "sid", "'T'!A:C", self.MASK)
        assert isinstance(raised.value, ValueError)
        assert str(raised.value) == (
            "the grid read of \"'T'!A:C\" came back too large to decode (too "
            "much); narrow the range or the fields mask"
        )

    def test_another_error_is_not_caught(self):
        svc = FakeSheetsService(meta=RuntimeError("boom"))
        with pytest.raises(RuntimeError, match="boom"):
            pull_grid(svc, "sid", "T", self.MASK)

    def test_an_http_error_is_retried_as_a_read_is(self, monkeypatch):
        from gdrives.testing import http_error

        monkeypatch.setattr("gdrives.retry.time.sleep", lambda seconds: None)
        svc = FakeSheetsService(
            meta=[http_error(503, "unavailable"), {"sheets": [{"data": [self.DATA]}]}]
        )
        assert pull_grid(svc, "sid", "T", self.MASK) == self.DATA
        assert [method for method, _ in svc.calls] == ["spreadsheets.get"] * 2

    def test_the_errors_are_looked_up_where_the_client_has_them(self):
        import httplib2.decode

        from gdrives.sheets.values import decode_errors

        assert decode_errors() == (
            httplib2.decode.DecodeRatioError,
            httplib2.decode.DecodeLimitError,
        )
        # An older release has no such module, or a module without them.
        assert decode_errors("httplib2.no_such_module") == ()
        assert decode_errors("httplib2.error") == ()


class TestUpdateValues:
    def test_default_input_option_is_user_entered(self):
        svc = FakeSheetsService(update={"updatedCells": 4})
        result = update_values(svc, "sid", "A1:B2", [["a", "b"], ["1", "2"]])
        assert result == {"updatedCells": 4}
        assert svc.calls == [
            (
                "values.update",
                {
                    "spreadsheetId": "sid",
                    "range": "A1:B2",
                    "valueInputOption": "USER_ENTERED",
                    "body": {"values": [["a", "b"], ["1", "2"]]},
                },
            )
        ]

    def test_raw_input_option(self):
        svc = FakeSheetsService()
        update_values(svc, "sid", "A1", [["=SUM(1,2)"]], input_option="RAW")
        assert svc.calls[0][1]["valueInputOption"] == "RAW"


# -- append_values --


class TestAppendValues:
    def test_appends_with_body_and_option(self):
        svc = FakeSheetsService(append={"updates": {"updatedRows": 1}})
        result = append_values(svc, "sid", "Sheet1!A1", [["x", "y"]])
        assert result == {"updates": {"updatedRows": 1}}
        assert svc.calls == [
            (
                "values.append",
                {
                    "spreadsheetId": "sid",
                    "range": "Sheet1!A1",
                    "valueInputOption": "USER_ENTERED",
                    "insertDataOption": "INSERT_ROWS",
                    "body": {"values": [["x", "y"]]},
                },
            )
        ]


# -- clear_values --


class TestClearValues:
    def test_clears_with_empty_body(self):
        svc = FakeSheetsService(clear={"clearedRange": "Sheet1!A1:C10"})
        result = clear_values(svc, "sid", "Sheet1!A1:C10")
        assert result == {"clearedRange": "Sheet1!A1:C10"}
        assert svc.calls == [
            (
                "values.clear",
                {"spreadsheetId": "sid", "range": "Sheet1!A1:C10", "body": {}},
            )
        ]


# -- list_tabs --


class TestListTabs:
    def test_returns_titles_in_order(self):
        svc = FakeSheetsService(
            meta={
                "sheets": [
                    {"properties": {"title": "Summary"}},
                    {"properties": {"title": "Data"}},
                ]
            }
        )
        assert list_tabs(svc, "sid") == ["Summary", "Data"]
        assert svc.calls == [
            (
                "spreadsheets.get",
                {"spreadsheetId": "sid", "fields": "sheets.properties.title"},
            )
        ]

    def test_no_sheets_returns_empty(self):
        svc = FakeSheetsService(meta={})
        assert list_tabs(svc, "sid") == []


# -- CSV interchange --


class TestCsvInterchange:
    def test_round_trip(self, tmp_path):
        rows = [["name", "score"], ["alice", "10"], ["bob", "20"]]
        path = tmp_path / "data.csv"
        write_values_csv(str(path), rows)
        assert read_values_csv(str(path)) == rows

    def test_tsv_delimiter(self, tmp_path):
        rows = [["a", "b"], ["1", "2"]]
        path = tmp_path / "data.tsv"
        write_values_csv(str(path), rows, delimiter="\t")
        assert "a\tb" in path.read_text()
        assert read_values_csv(str(path), delimiter="\t") == rows

    def test_creates_missing_parent_dir(self, tmp_path):
        path = tmp_path / "new" / "sub" / "out.csv"
        write_values_csv(str(path), [["x"]])
        assert read_values_csv(str(path)) == [["x"]]

    def test_utf8_bom_is_not_part_of_the_first_cell(self, tmp_path):
        # Excel's "CSV UTF-8" starts the file with a BOM; kept, it would turn
        # the header "id" into "\ufeffid" and break a later --match id=...
        path = tmp_path / "excel.csv"
        path.write_bytes(b"\xef\xbb\xbfid,status\r\nC300,paid\r\n")
        assert read_values_csv(str(path)) == [["id", "status"], ["C300", "paid"]]

    def test_csv_error_names_the_file_and_line(self, tmp_path):
        path = tmp_path / "big.csv"
        path.write_text("id\n" + "x" * 200_000 + "\n")
        with pytest.raises(ValueError, match=r"big\.csv, line 2: field larger"):
            read_values_csv(str(path))

    def test_failed_write_keeps_the_previous_file(self, tmp_path, monkeypatch):
        path = tmp_path / "out.csv"
        path.write_text("old\n")

        def fail(self, destination):
            raise OSError("disk full")

        monkeypatch.setattr("pathlib.Path.replace", fail)
        with pytest.raises(OSError, match="disk full"):
            write_values_csv(str(path), [["new"]])
        assert path.read_text() == "old\n"
        assert [p.name for p in tmp_path.iterdir()] == ["out.csv"]


# -- format_values --


class TestFormatValues:
    def test_empty_is_blank(self):
        assert format_values([]) == ""

    def test_aligns_columns(self):
        # Interior columns pad to width; trailing whitespace is stripped per row.
        out = format_values([["name", "n"], ["alice", "10"]])
        assert out == "name   n\nalice  10"

    def test_pads_ragged_rows(self):
        # Sheets truncates rows at the last non-empty cell; short rows still align.
        out = format_values([["a", "b", "c"], ["1"]])
        assert out.splitlines() == ["a  b  c", "1"]


# -- run_get --


class TestRunGet:
    def test_default_range_uses_first_tab(self, monkeypatch, capsys):
        svc = FakeSheetsService(
            meta={"sheets": [{"properties": {"title": "Sheet1"}}]},
            get={"values": [["a", "b"]]},
        )
        rec = {}
        monkeypatch.setattr(
            "gdrives.auth.build_sheets_service",
            lambda scopes=None: rec.update(scopes=scopes) or svc,
        )
        run_get("SHEET_ID")
        # Read-only: default scope (None -> read-only inside build_sheets_service).
        assert rec["scopes"] is None
        # list_tabs (meta) then values.get on the first tab, A1-quoted.
        assert svc.calls[0][0] == "spreadsheets.get"
        assert svc.calls[1] == (
            "values.get",
            {"spreadsheetId": "SHEET_ID", "range": "'Sheet1'"},
        )
        assert "a  b" in capsys.readouterr().out

    def test_default_range_quotes_tab_with_spaces(self, monkeypatch, capsys):
        # A first tab whose name needs quoting must be wrapped so values.get
        # gets a valid A1 range instead of "Q3 Budget" (Sheets 400s on that).
        svc = FakeSheetsService(
            meta={"sheets": [{"properties": {"title": "Q3 Budget"}}]},
            get={"values": [["a"]]},
        )
        monkeypatch.setattr(
            "gdrives.auth.build_sheets_service", lambda scopes=None: svc
        )
        run_get("SHEET_ID")
        assert svc.calls[1] == (
            "values.get",
            {"spreadsheetId": "SHEET_ID", "range": "'Q3 Budget'"},
        )

    def test_explicit_range_skips_tab_lookup(self, monkeypatch, capsys):
        svc = FakeSheetsService(get={"values": [["x"]]})
        monkeypatch.setattr(
            "gdrives.auth.build_sheets_service", lambda scopes=None: svc
        )
        run_get("SHEET_ID", "Data!A1:A1")
        assert [c[0] for c in svc.calls] == ["values.get"]

    def test_output_writes_csv(self, monkeypatch, tmp_path, capsys):
        svc = FakeSheetsService(get={"values": [["a", "b"], ["1", "2"]]})
        monkeypatch.setattr(
            "gdrives.auth.build_sheets_service", lambda scopes=None: svc
        )
        out = tmp_path / "out.csv"
        run_get("SHEET_ID", "A1:B2", output=str(out))
        assert read_values_csv(str(out)) == [["a", "b"], ["1", "2"]]
        assert out.read_bytes() == b"a,b\r\n1,2\r\n"
        assert "Wrote 2 row(s)" in capsys.readouterr().err

    def test_delimited_stdout_when_not_aligned(self, monkeypatch, capsys):
        svc = FakeSheetsService(get={"values": [["a", "b"]]})
        monkeypatch.setattr(
            "gdrives.auth.build_sheets_service", lambda scopes=None: svc
        )
        run_get("SHEET_ID", "A1:B1", aligned=False)
        assert "a,b" in capsys.readouterr().out

    @pytest.mark.parametrize("aligned", [True, False])
    def test_escape_formulas_prefixes_formula_cells(self, monkeypatch, capsys, aligned):
        svc = FakeSheetsService(get={"values": [['=HYPERLINK("x")', "-5", "ok"]]})
        monkeypatch.setattr(
            "gdrives.auth.build_sheets_service", lambda scopes=None: svc
        )
        run_get("SHEET_ID", "A1:C1", aligned=aligned, escape_formulas=True)
        out = capsys.readouterr().out
        assert "'=HYPERLINK" in out and "'-5" in out and "'ok" not in out

    def test_escape_formulas_applies_to_output_file(self, monkeypatch, tmp_path):
        svc = FakeSheetsService(get={"values": [["@SUM(A1)", "x"]]})
        monkeypatch.setattr(
            "gdrives.auth.build_sheets_service", lambda scopes=None: svc
        )
        out = tmp_path / "out.csv"
        run_get("SHEET_ID", "A1:B1", output=str(out), escape_formulas=True)
        assert read_values_csv(str(out)) == [["'@SUM(A1)", "x"]]

    def test_values_are_exact_by_default(self, monkeypatch, tmp_path):
        svc = FakeSheetsService(get={"values": [["=1+2", "-5"]]})
        monkeypatch.setattr(
            "gdrives.auth.build_sheets_service", lambda scopes=None: svc
        )
        out = tmp_path / "out.csv"
        run_get("SHEET_ID", "A1:B1", output=str(out))
        assert read_values_csv(str(out)) == [["=1+2", "-5"]]

    def test_delimited_stdout_uses_plain_newlines(self, monkeypatch, capsys):
        # csv.writer's default "\r\n" terminator against a text stdout leaves a
        # stray CR (and "\r\r\n" on Windows); the stdout path forces "\n".
        svc = FakeSheetsService(get={"values": [["a", "b"], ["c", "d"]]})
        monkeypatch.setattr(
            "gdrives.auth.build_sheets_service", lambda scopes=None: svc
        )
        run_get("SHEET_ID", "A1:B2", aligned=False)
        out = capsys.readouterr().out
        assert "\r" not in out
        assert out == "a,b\nc,d\n"

    def test_empty_range_message(self, monkeypatch, capsys):
        svc = FakeSheetsService(get={})
        monkeypatch.setattr(
            "gdrives.auth.build_sheets_service", lambda scopes=None: svc
        )
        run_get("SHEET_ID", "Z1:Z9")
        assert "(empty range)" in capsys.readouterr().err

    def test_no_tabs_raises(self, monkeypatch):
        svc = FakeSheetsService(meta={})
        monkeypatch.setattr(
            "gdrives.auth.build_sheets_service", lambda scopes=None: svc
        )
        with pytest.raises(ValueError, match="no tabs"):
            run_get("SHEET_ID")


# -- run_update / run_append (write scope + CSV input) --


class TestRunWrite:
    def test_update_reads_csv_and_requests_write_scope(
        self, monkeypatch, tmp_path, capsys
    ):
        from gdrives.auth import SHEETS_WRITE_SCOPES

        svc = FakeSheetsService(
            update={"updatedCells": 4, "updatedRange": "Sheet1!A1:B2"}
        )
        rec = patch_sheets_service(monkeypatch, svc)
        csv_path = tmp_path / "data.csv"
        write_values_csv(str(csv_path), [["a", "b"], ["1", "2"]])
        run_update("SHEET_ID", "Sheet1!A1:B2", str(csv_path))
        assert rec["scopes"] == SHEETS_WRITE_SCOPES
        assert svc.calls[0] == (
            "values.update",
            {
                "spreadsheetId": "SHEET_ID",
                "range": "Sheet1!A1:B2",
                "valueInputOption": "USER_ENTERED",
                "body": {"values": [["a", "b"], ["1", "2"]]},
            },
        )
        assert "Updated 4 cell(s) in Sheet1!A1:B2" in capsys.readouterr().out

    def test_update_raw_flag_selects_raw(self, monkeypatch, tmp_path):
        svc = FakeSheetsService()
        patch_sheets_service(monkeypatch, svc)
        csv_path = tmp_path / "data.csv"
        write_values_csv(str(csv_path), [["=SUM(1,2)"]])
        run_update("SHEET_ID", "A1", str(csv_path), raw=True)
        assert svc.calls[0][1]["valueInputOption"] == "RAW"

    def test_append_reports_rows(self, monkeypatch, tmp_path, capsys):
        svc = FakeSheetsService(
            append={"updates": {"updatedRows": 2, "updatedRange": "Sheet1!A3:B4"}}
        )
        patch_sheets_service(monkeypatch, svc)
        csv_path = tmp_path / "data.csv"
        write_values_csv(str(csv_path), [["a", "b"], ["c", "d"]])
        run_append("SHEET_ID", "Sheet1!A1", str(csv_path))
        assert svc.calls[0][0] == "values.append"
        assert "Appended 2 row(s) to Sheet1!A3:B4" in capsys.readouterr().out


# -- run_clear (confirmation) --


class TestRunClear:
    def test_yes_skips_confirm_and_clears(self, monkeypatch, capsys):
        svc = FakeSheetsService(clear={"clearedRange": "Sheet1!A1:C10"})
        monkeypatch.setattr(
            "gdrives.auth.build_sheets_service", lambda scopes=None: svc
        )
        monkeypatch.setattr(
            "typer.confirm",
            lambda *a, **k: pytest.fail("must not prompt with yes=True"),
        )
        run_clear("SHEET_ID", "Sheet1!A1:C10", yes=True)
        assert svc.calls[0][0] == "values.clear"
        assert "Cleared Sheet1!A1:C10" in capsys.readouterr().out

    def test_declined_confirm_aborts_without_clearing(self, monkeypatch, capsys):
        svc = FakeSheetsService()
        monkeypatch.setattr(
            "gdrives.auth.build_sheets_service", lambda scopes=None: svc
        )
        monkeypatch.setattr("typer.confirm", lambda *a, **k: False)
        run_clear("SHEET_ID", "Sheet1!A1:C10")
        assert svc.calls == []
        assert "Aborted." in capsys.readouterr().err

    def test_accepted_confirm_clears(self, monkeypatch):
        svc = FakeSheetsService(clear={"clearedRange": "A1:B2"})
        monkeypatch.setattr(
            "gdrives.auth.build_sheets_service", lambda scopes=None: svc
        )
        monkeypatch.setattr("typer.confirm", lambda *a, **k: True)
        run_clear("SHEET_ID", "A1:B2")
        assert svc.calls[0][0] == "values.clear"


# -- column_letter / a1_quote --


class TestColumnLetter:
    @pytest.mark.parametrize(
        "index, letter",
        [(0, "A"), (25, "Z"), (26, "AA"), (51, "AZ"), (701, "ZZ"), (702, "AAA")],
    )
    def test_index_to_letter(self, index, letter):
        assert column_letter(index) == letter

    def test_negative_index_raises(self):
        with pytest.raises(ValueError, match="non-negative"):
            column_letter(-1)


class TestA1Quote:
    def test_plain_name(self):
        assert a1_quote("Sheet1") == "'Sheet1'"

    def test_name_with_space(self):
        assert a1_quote("Q3 Budget") == "'Q3 Budget'"

    def test_embedded_quote_is_doubled(self):
        assert a1_quote("O'Brien") == "'O''Brien'"


# -- find_rows --

GRID = [
    ["id", "name", "status", "amount"],
    ["A100", "Ada", "pending", "0"],
    ["B200", "Grace", "pending", "0"],
    ["C300", "Alan", "pending", "0"],
]


class TestFindRows:
    def test_single_column_match(self):
        assert find_rows(GRID, {"id": "C300"}) == [4]  # header is row 1

    def test_matches_all_pending(self):
        assert find_rows(GRID, {"status": "pending"}) == [2, 3, 4]

    def test_composite_and_key(self):
        grid = [["year", "id"], ["2025", "C300"], ["2026", "C300"]]
        assert find_rows(grid, {"year": "2026", "id": "C300"}) == [3]

    def test_no_match_returns_empty(self):
        assert find_rows(GRID, {"id": "ZZZ"}) == []

    def test_empty_match_matches_all_data_rows(self):
        assert find_rows(GRID, {}) == [2, 3, 4]

    def test_empty_grid(self):
        assert find_rows([], {"id": "x"}) == []

    def test_ragged_missing_cell_is_empty_string(self):
        grid = [["a", "b", "c"], ["1"]]  # row 2 truncated at last non-empty cell
        assert find_rows(grid, {"b": ""}) == [2]
        assert find_rows(grid, {"c": "z"}) == []

    def test_unknown_column_raises(self):
        with pytest.raises(ValueError, match="not in header"):
            find_rows(GRID, {"missing": "x"})


# -- batch_update_values --


class TestBatchUpdateValues:
    def test_builds_data_body(self):
        svc = FakeSheetsService(batchUpdate={"totalUpdatedCells": 2})
        data = [("S!A1", [["x"]]), ("S!B2", [["y"]])]
        result = batch_update_values(svc, "sid", data)
        assert result == {"totalUpdatedCells": 2}
        method, kwargs = svc.calls[0]
        assert method == "values.batchUpdate"
        assert kwargs["spreadsheetId"] == "sid"
        assert kwargs["body"] == {
            "valueInputOption": "USER_ENTERED",
            "data": [
                {"range": "S!A1", "values": [["x"]]},
                {"range": "S!B2", "values": [["y"]]},
            ],
        }

    def test_raw_option(self):
        svc = FakeSheetsService()
        batch_update_values(svc, "sid", [("S!A1", [["=1"]])], input_option="RAW")
        assert svc.calls[0][1]["body"]["valueInputOption"] == "RAW"


# -- set_by_match --


class TestSetByMatch:
    def test_single_row_multiple_columns(self):
        svc = FakeSheetsService(
            get={"values": GRID}, batchUpdate={"totalUpdatedCells": 2}
        )
        result = set_by_match(
            svc, "sid", "Sheet1", {"id": "C300"}, {"status": "paid", "amount": "250"}
        )
        assert result == {"rows": [4], "updated_cells": 2}
        # read, re-read just before writing, then one batch write
        assert [c[0] for c in svc.calls] == [
            "values.get",
            "values.get",
            "values.batchUpdate",
        ]
        assert svc.calls[0][1]["range"] == "'Sheet1'"  # reads via quoted tab name
        assert svc.calls[1][1]["range"] == "'Sheet1'"
        body = svc.calls[2][1]["body"]
        assert body["data"] == [
            {"range": "'Sheet1'!C4", "values": [["paid"]]},
            {"range": "'Sheet1'!D4", "values": [["250"]]},
        ]

    def test_composite_key(self):
        grid = [
            ["year", "id", "status"],
            ["2025", "C300", "old"],
            ["2026", "C300", "x"],
        ]
        svc = FakeSheetsService(
            get={"values": grid}, batchUpdate={"totalUpdatedCells": 1}
        )
        result = set_by_match(
            svc, "sid", "S", {"year": "2026", "id": "C300"}, {"status": "paid"}
        )
        assert result["rows"] == [3]
        assert svc.calls[-1][1]["body"]["data"] == [
            {"range": "'S'!C3", "values": [["paid"]]}
        ]

    def test_no_match_refuses(self):
        svc = FakeSheetsService(get={"values": GRID})
        with pytest.raises(ValueError, match="no row matching"):
            set_by_match(svc, "sid", "S", {"id": "ZZZ"}, {"status": "x"})
        assert [c[0] for c in svc.calls] == ["values.get"]  # never wrote

    def test_multiple_matches_refuses_without_all(self):
        grid = [["id", "v"], ["X", "1"], ["X", "2"]]
        svc = FakeSheetsService(get={"values": grid})
        with pytest.raises(ValueError, match="matches rows"):
            set_by_match(svc, "sid", "S", {"id": "X"}, {"v": "9"})
        assert [c[0] for c in svc.calls] == ["values.get"]

    def test_multiple_matches_with_allow_multiple(self):
        grid = [["id", "v"], ["X", "1"], ["X", "2"]]
        svc = FakeSheetsService(
            get={"values": grid}, batchUpdate={"totalUpdatedCells": 2}
        )
        result = set_by_match(
            svc, "sid", "S", {"id": "X"}, {"v": "9"}, allow_multiple=True
        )
        assert result["rows"] == [2, 3]
        assert svc.calls[-1][1]["body"]["data"] == [
            {"range": "'S'!B2", "values": [["9"]]},
            {"range": "'S'!B3", "values": [["9"]]},
        ]

    def test_unknown_target_column_refuses(self):
        svc = FakeSheetsService(get={"values": GRID})
        with pytest.raises(ValueError, match="target column"):
            set_by_match(svc, "sid", "S", {"id": "C300"}, {"nope": "x"})

    def test_empty_tab_refuses(self):
        svc = FakeSheetsService(get={})
        with pytest.raises(ValueError, match="empty"):
            set_by_match(svc, "sid", "S", {"id": "C300"}, {"status": "x"})

    def test_no_columns_to_set_refuses(self):
        svc = FakeSheetsService(get={"values": GRID})
        with pytest.raises(ValueError, match="no columns to set"):
            set_by_match(svc, "sid", "S", {"id": "C300"}, {})

    def test_raw_input_option(self):
        svc = FakeSheetsService(get={"values": GRID}, batchUpdate={})
        set_by_match(
            svc, "sid", "S", {"id": "C300"}, {"status": "=A1"}, input_option="RAW"
        )
        assert svc.calls[-1][1]["body"]["valueInputOption"] == "RAW"

    @pytest.mark.parametrize(
        "after",
        [
            # a row inserted above the match moves it from row 4 to row 5
            GRID[:1] + [["Z999", "new", "0"]] + GRID[1:],
            # a column inserted before the target shifts its letter
            [["id", "note", "name", "status", "amount"]]
            + [[r[0], ""] + r[1:] for r in GRID[1:]],
            # the matched record was edited away
            [r if r[0] != "C300" else ["C301"] + r[1:] for r in GRID],
            # the tab was emptied
            [],
        ],
        ids=["row-inserted-above", "column-inserted", "key-edited", "emptied"],
    )
    def test_changed_between_reads_refuses_without_writing(self, after):
        svc = FakeSheetsService(get=[{"values": GRID}, {"values": after}])
        with pytest.raises(ValueError, match="changed while it was being read"):
            set_by_match(svc, "sid", "S", {"id": "C300"}, {"status": "paid"})
        assert [c[0] for c in svc.calls] == ["values.get", "values.get"]

    def test_row_added_below_the_match_still_writes(self):
        after = GRID + [["Z999", "new", "0"]]
        svc = FakeSheetsService(
            get=[{"values": GRID}, {"values": after}],
            batchUpdate={"totalUpdatedCells": 1},
        )
        result = set_by_match(svc, "sid", "S", {"id": "C300"}, {"status": "paid"})
        assert result["rows"] == [4]
        assert svc.calls[-1][1]["body"]["data"] == [
            {"range": "'S'!C4", "values": [["paid"]]}
        ]


# -- parse_pairs --


class TestParsePairs:
    def test_parses_pairs(self):
        assert parse_pairs(["a=1", "b=2"], "--set") == {"a": "1", "b": "2"}

    def test_splits_on_first_equals(self):
        assert parse_pairs(["k=x=y"], "--set") == {"k": "x=y"}

    def test_strips_column_keeps_value(self):
        assert parse_pairs(["  id =C300"], "--match") == {"id": "C300"}

    def test_last_wins_on_repeat(self):
        assert parse_pairs(["a=1", "a=2"], "--set") == {"a": "2"}

    def test_missing_equals_raises(self):
        with pytest.raises(ValueError, match="COLUMN=VALUE"):
            parse_pairs(["noequals"], "--set")

    def test_empty_column_raises(self):
        with pytest.raises(ValueError, match="empty column"):
            parse_pairs(["=v"], "--set")


# -- run_set --


class TestRunSet:
    def test_default_tab_and_write_scope(self, monkeypatch, capsys):
        from gdrives.auth import SHEETS_WRITE_SCOPES

        svc = FakeSheetsService(
            meta={"sheets": [{"properties": {"title": "Sheet1"}}]},
            get={"values": GRID},
            batchUpdate={"totalUpdatedCells": 1},
        )
        rec = {}
        monkeypatch.setattr(
            "gdrives.auth.build_sheets_service",
            lambda scopes=None: rec.update(scopes=scopes) or svc,
        )
        run_set("SHEET_ID", {"id": "C300"}, {"status": "paid"})
        assert rec["scopes"] == SHEETS_WRITE_SCOPES
        # list_tabs (default tab) -> read grid -> re-read -> batch write
        assert [c[0] for c in svc.calls] == [
            "spreadsheets.get",
            "values.get",
            "values.get",
            "values.batchUpdate",
        ]
        assert (
            "Set 1 cell(s) across 1 row(s) (row 4) in Sheet1" in capsys.readouterr().out
        )

    def test_explicit_tab_skips_tab_lookup(self, monkeypatch):
        svc = FakeSheetsService(
            get={"values": GRID}, batchUpdate={"totalUpdatedCells": 1}
        )
        monkeypatch.setattr(
            "gdrives.auth.build_sheets_service", lambda scopes=None: svc
        )
        run_set("SHEET_ID", {"id": "C300"}, {"status": "paid"}, tab="Data")
        assert [c[0] for c in svc.calls] == [
            "values.get",
            "values.get",
            "values.batchUpdate",
        ]
        assert svc.calls[0][1]["range"] == "'Data'"

    def test_no_tabs_raises(self, monkeypatch):
        svc = FakeSheetsService(meta={})  # default tab lookup finds nothing
        monkeypatch.setattr(
            "gdrives.auth.build_sheets_service", lambda scopes=None: svc
        )
        with pytest.raises(ValueError, match="no tabs"):
            run_set("SHEET_ID", {"id": "C300"}, {"status": "paid"})


@pytest.mark.parametrize(
    "header, match, updates, role",
    [
        (["id", "id", "v"], {"id": "X"}, {"v": "new"}, "match"),
        (["id", "v", "v"], {"id": "X"}, {"v": "new"}, "target"),
    ],
)
def test_keyed_update_rejects_ambiguous_columns(header, match, updates, role):
    svc = FakeSheetsService(get={"values": [header, ["X", "X", "old"]]})
    with pytest.raises(ValueError, match=f"ambiguous {role} column"):
        set_by_match(svc, "sid", "S", match, updates)
    assert [call[0] for call in svc.calls] == ["values.get"]


def test_unreferenced_duplicate_headers_do_not_block_update():
    svc = FakeSheetsService(get={"values": [["id", "unused", "unused"], ["X"]]})
    set_by_match(svc, "sid", "S", {"id": "X"}, {"id": "Y"})
    assert svc.calls[-1][1]["body"]["data"] == [{"range": "'S'!A2", "values": [["Y"]]}]


# -- package surface --


SUBMODULES = (
    "a1",
    "apply",
    "cells",
    "commands",
    "config",
    "create",
    "files",
    "hooks",
    "links",
    "match",
    "merge",
    "order",
    "retry",
    "retype",
    "rules",
    "schema",
    "stores",
    "structure",
    "sync",
    "table",
    "transforms",
    "typed",
    "values",
)


def _is_constant(obj):
    """A string, a frozenset, a read-only mapping, or a tuple of strings."""
    if isinstance(obj, tuple):
        return all(isinstance(item, str) for item in obj)
    return isinstance(obj, (str, frozenset, MappingProxyType))


def _defined_public(module):
    """Public functions and constants a submodule defines (not ones it imports).

    A constant is a string, a frozenset, a read-only mapping, or a tuple of
    strings (a tuple of anything else, such as ``TAB_ERRORS``, is not one).
    """
    return {
        name: obj
        for name, obj in vars(module).items()
        if not name.startswith("_")
        and (
            getattr(obj, "__module__", None) == module.__name__
            or (name.isupper() and _is_constant(obj))
        )
    }


class TestPackageSurface:
    """``gdrives.sheets`` re-exports every public name its submodules define."""

    def test_all_matches_submodule_definitions(self):
        import importlib

        import gdrives.sheets as pkg

        defined = {}
        for sub in SUBMODULES:
            module = importlib.import_module(f"gdrives.sheets.{sub}")
            defined.update(_defined_public(module))
        # The retry helper serves the whole package from gdrives.retry;
        # gdrives.sheets keeps exporting the names it always did
        defined.update(_defined_public(importlib.import_module("gdrives.retry")))
        assert sorted(pkg.__all__) == sorted(defined)
        for name, obj in defined.items():
            assert getattr(pkg, name) is obj

    def test_all_has_no_duplicates(self):
        import gdrives.sheets as pkg

        assert len(pkg.__all__) == len(set(pkg.__all__))
