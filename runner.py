"""Where a SQL statement actually gets executed.

Right now this is a DEMO runner: it returns made-up rows so the whole UI works
end to end without a Fusion pod. To go live, replace `run_query` with a call to
your Fusion pod (e.g. BI Publisher) - nothing else in the app has to change.

Contract:  run_query(conn, sql, start, end) -> (columns, rows, elapsed_ms, trace)
           raise QueryError("message") to show an error in the UI.
"""
import re
import time


class QueryError(Exception):
    pass


TABLES = ["AP_INVOICES_ALL", "AP_INVOICE_LINES_ALL", "AP_SUPPLIERS", "FND_LOOKUP_VALUES", "GL_JE_HEADERS",
          "GL_JE_LINES", "GL_LEDGERS", "HZ_PARTIES", "PER_ALL_ASSIGNMENTS_M", "PER_ALL_PEOPLE_F"]
COLS = {"AP_INVOICES_ALL": [("INVOICE_ID", "NUMBER"), ("INVOICE_NUM", "VARCHAR2"), ("INVOICE_AMOUNT", "NUMBER"),
                            ("VENDOR_ID", "NUMBER"), ("INVOICE_DATE", "DATE")]}
DEFAULT = [("ID", "NUMBER"), ("NAME", "VARCHAR2"), ("AMOUNT", "NUMBER"), ("CREATION_DATE", "DATE")]


def run_query(conn, sql, start, end):
    t0 = time.time()
    t = re.sub(r";+\s*$", "", sql.strip())
    if not re.match(r"(?is)^\s*(select|with)\b", t):
        raise QueryError("Read-only: only SELECT / WITH statements are allowed.")
    if re.search(r"\berror\b", t, re.I):
        raise QueryError("ORA-00942: table or view does not exist (demo error)")
    if re.search(r"all_tables|all_views", t, re.I):
        like = (re.search(r"like upper\('%(.*?)%'\)", t, re.I) or [None, ""])[1].upper()
        names = [n for n in TABLES if like in n]
        return ["TABLE_NAME"], [[n] for n in names[start:end + 1]], _ms(t0), []
    if re.search(r"all_tab_columns", t, re.I):
        tn = (re.search(r"table_name\s*=\s*'(\w+)'", t, re.I) or [None, ""])[1]
        return ["COLUMN_NAME", "DATA_TYPE"], [list(c) for c in COLS.get(tn, DEFAULT)], _ms(t0), []
    if re.search(r"from\s+dual", t, re.I):
        return ["SYSDATE"], [[time.strftime("%Y-%m-%d %H:%M:%S")]], _ms(t0), ["run-sql|OK|12|"]
    tbl = ((re.search(r"from\s+(\w+)", t, re.I) or [None, "T"])[1]).upper()
    cols = [c[0] for c in COLS.get(tbl, DEFAULT)]
    rows = []
    for i in range(start, min(end + 1, 1800)):
        rows.append([300000000000000 + i * 17 if c.endswith("ID") else
                     f"2026-0{1 + i % 9}-{10 + i % 18}" if "DATE" in c else
                     f"{i * 1.3731:.2f}" if "AMOUNT" in c else f"{c[:4]}_{i}" for c in cols])
    return cols, rows, _ms(t0), ["run-sql|OK|%d|" % _ms(t0)]


def _ms(t0):
    return int((time.time() - t0) * 1000)
