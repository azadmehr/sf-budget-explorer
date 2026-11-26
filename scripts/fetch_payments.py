"""Download DataSF Vendor Payments (n9pm-xkyq), FY2019+, aggregated by year x dept x account x fund x vendor.
Writes raw/payments_agg.parquet. Run: .venv/bin/python fetch_payments.py"""
import io, sys, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor
import pandas as pd

BASE = "https://data.sfgov.org/resource/n9pm-xkyq.csv"
COLS = "fiscal_year,department_code,character,object,sub_object,fund_type,fund,fund_category,vendor,related_govt_units"
PAGE = 50000

def page(fy, off):
    q = {"$select": f"{COLS},sum(vouchers_paid) as paid", "$where": f"fiscal_year='{fy}'",
         "$group": COLS, "$order": COLS, "$limit": PAGE, "$offset": off}
    url = BASE + "?" + urllib.parse.urlencode(q)
    for attempt in range(4):
        try:
            with urllib.request.urlopen(url, timeout=300) as r:
                return pd.read_csv(io.BytesIO(r.read()), dtype=str)
        except Exception as e:
            err = e
    raise err

def year(fy):
    out, off = [], 0
    while True:
        df = page(fy, off); out.append(df)
        if len(df) < PAGE: break
        off += PAGE
    d = pd.concat(out); print(fy, len(d), flush=True); return d

with ThreadPoolExecutor(5) as ex:
    df = pd.concat(ex.map(year, range(2019, 2028)))
df["paid"] = df["paid"].astype(float); df["fiscal_year"] = df["fiscal_year"].astype(int)
df.to_parquet("raw/payments_agg.parquet", index=False)
print("rows", len(df), "total $B", round(df.paid.sum() / 1e9, 1))
