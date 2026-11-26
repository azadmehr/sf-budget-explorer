"""Map vendor payments (../raw/payments_agg.parquet) onto the app's dimensions -> data/payments.parquet.
Keeps spending accounts only (drops payroll withholdings, balance-sheet and revenue-refund accounts)."""
import duckdb
c = duckdb.connect()
c.execute("CREATE VIEW v AS SELECT * FROM 'data/v_app.parquet' WHERE revenue_or_spending = 'Spending'")
c.execute("""COPY (
  WITH dept AS (SELECT dept_code, arg_max(org_group, fiscal_year) org_group, arg_max(dept, fiscal_year) dept FROM v GROUP BY 1),
       chr  AS (SELECT DISTINCT character, bucket FROM v WHERE fiscal_year >= 2019),
       ft   AS (SELECT DISTINCT fund_type_raw, fund_type FROM v)
  SELECT p.fiscal_year, d.org_group, d.dept, c.bucket, p.character, p.object, p.sub_object,
         COALESCE(ft.fund_type, p.fund_type) AS fund_type, p.fund, p.fund_category,
         trim(p.vendor) AS vendor, p.related_govt_units = 'YES' AS govt_unit, SUM(p.paid) AS paid
  FROM '../raw/payments_agg.parquet' p
  JOIN chr c USING (character)
  JOIN dept d ON d.dept_code = p.department_code
  LEFT JOIN ft ON ft.fund_type_raw = p.fund_type
  GROUP BY ALL HAVING SUM(p.paid) <> 0
) TO 'data/payments.parquet' (FORMAT parquet, COMPRESSION zstd)""")
print(c.sql("SELECT count(*) rows, round(sum(paid)/1e9,1) paid_b, count(DISTINCT vendor) vendors FROM 'data/payments.parquet'"))
