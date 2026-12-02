"""SF Budget Explorer — Databricks App (Streamlit), live queries, column-browser drill-down.

Layout (one screen, minimal vertical scroll):
  [icon rail: pages] | [level column] → [level column] → [level column] | [detail panel]
Click a member in any column → the column to its right shows its breakdown; the window slides
right as you go deeper (full path in the breadcrumb, click any step to go back).
Each page is a different hierarchy over the same data. Every render runs its queries in
parallel against the SQL warehouse (no bulk load); identical queries are reused for CACHE_TTL.
"""
import os
import queue
import time
from concurrent.futures import ThreadPoolExecutor

import pandas as pd
import plotly.graph_objects as go
import streamlit as st
import re

st.set_page_config(page_title="SF Budget Explorer", page_icon="📊", layout="wide",
                   initial_sidebar_state="collapsed")

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
SNAPSHOT = os.path.exists(os.path.join(DATA_DIR, "v_app.parquet"))   # public copy: local Parquet + DuckDB
VIEW = "v_app" if SNAPSHOT else "workspace.sf_budget.v_app"
ADJ_TABLE = "dim_year_adj" if SNAPSHOT else "workspace.sf_budget.dim_year_adj"
HAS_PAY = SNAPSHOT and os.path.exists(os.path.join(DATA_DIR, "payments.parquet"))   # DataSF vendor payments
PAY_COLS = {"org_group", "dept", "bucket", "character", "object", "sub_object", "fund_type", "fund"}
PAY_START = 2019
FLAG_FILE = os.path.join(DATA_DIR, "payee_flags.parquet")   # official Controller oversight designations by payee
_FL = pd.read_parquet(FLAG_FILE) if HAS_PAY and os.path.exists(FLAG_FILE) else pd.DataFrame(columns=["vendor", "level", "note"])
FLAGS = _FL.set_index("vendor")["note"].to_dict()
FLAG_LEVEL = _FL.set_index("vendor")["level"].astype(int).to_dict()   # 3 = Tier 3, 2 = Tier 2, 1 = unresolved FY25 findings
# Status palette (reserved for state; always paired with an icon + word, never color alone)
# Clarity semantic colors (separate from the accent); each always paired with an icon + word
S_GOOD, S_WARN, S_FIND, S_CRIT, S_NEUTRAL = "#3D6648", "#8F5A12", "#C69A57", "#A13D2A", "#8A8A8A"
TINT = {"good": "#E2ECE4", "warn": "#F8F0E3", "serious": "#F1E4D2", "crit": "#F5E0DB", "neutral": "#F0F0F0"}
OVERSIGHT = {3: ("⛔ Tier 3", S_CRIT, "crit"), 2: ("▲ Tier 2", S_WARN, "serious"), 1: ("● Findings", S_FIND, "warn")}


def callout(md):
    """The one 'problem' message per view: accent rule + soft accent ground (Clarity signal)."""
    with st.container(key=f"callout-{abs(hash(md)) % 10**6}"):
        st.markdown(md)


def oversight_badge(v):
    lv = FLAG_LEVEL.get(v)
    return f"{OVERSIGHT[lv][0]} · {FLAGS[v]}" if lv else ""


def bar_colors(vendors, govt):
    """Payee bars: status color for Controller-flagged payees, else blue (lighter for government units)."""
    return [OVERSIGHT[FLAG_LEVEL[v]][1] if v in FLAG_LEVEL else ("#B5B5B5" if g else BAR) for v, g in zip(vendors, govt)]


def _tint_oversight(col):
    return [f"background-color: {TINT[OVERSIGHT[3][2]]}" if str(x).startswith("⛔") else
            f"background-color: {TINT['serious']}" if str(x).startswith("▲") else
            f"background-color: {TINT['warn']}" if str(x).startswith("●") else "" for x in col]


RESULT_STYLE = {"Met": ("✓ Met", "good"), "Missed": ("✗ Missed", "crit"), "Missed (finding)": ("✗ Missed (finding)", "crit"),
                "Finding": ("! Finding", "serious"), "Not reported in memo": ("– Not reported", "neutral")}


def _tint_result(col):
    out = []
    for x in col:
        k = next((v[1] for v in RESULT_STYLE.values() if v[0] == x), None)
        out.append(f"background-color: {TINT[k]}" if k else "")
    return out


def _tint_reported(col):
    out = []
    for x in col:
        m = re.match(r"(\d+) of (\d+)", str(x))
        out.append("" if not m else f"background-color: {TINT['neutral']}; color: #6b6a66" if m.group(1) == "0"
                   else f"background-color: {TINT['good']}" if int(m.group(1)) / int(m.group(2)) >= 0.5 else "")
    return out


OVERSIGHT_LEGEND = ("Key · Controller oversight: ⛔ Tier 3 (most severe, rust) · ▲ Tier 2 (brown) · "
                    "● unresolved FY25 monitoring findings (tan) · gray = none on record.")
FLAG_SRC = "https://media.api.sf.gov/documents/FY25_Nonprofit_Monitoring_Program_Annual_Report_-_Final.pdf"
FLAG_MARK = " ⚑"
def _pq(name):
    f = os.path.join(DATA_DIR, name + ".parquet")
    return pd.read_parquet(f) if HAS_PAY and os.path.exists(f) else None
PCON, PMEMO, PKPI = _pq("payee_contracts"), _pq("payee_memos"), _pq("memo_kpis")
PKPU = PKPI[~PKPI.is_repeat] if PKPI is not None and "is_repeat" in PKPI else PKPI   # unique targets (amendment repeats counted once)
HOM = "Homelessness Services (HOM)"
HOM_CONTEXT = (
    "**Context for homelessness spending.** The Controller's [Assessment of Rapid Rehousing]"
    "(https://media.api.sf.gov/documents/RRH_Assessment_Final_Report.pdf) (Nov 17, 2026) found 49% of households "
    "returned to homelessness within three years of moving in. The 2025–26 Civil Grand Jury's [\"At Scale, At Risk\"]"
    "(https://media.api.sf.gov/documents/2026_CGJ_Rpt_At_Scale_At_Risk_-_Upgrading_Data_and_Oversight_to_Improve_Homele_woZ0ksh.pdf) "
    "found contract reviews focus on fiscal compliance and occupancy, with no safety measures."
    + (f" In {PKPU.memo_id.nunique()} HSH contract-approval memos reviewed here, "
       f"{(PKPU.status == 'Not reported in memo').mean():.0%} of the {len(PKPU)} contract objectives have no reported result."
       if PKPI is not None else ""))


def payee_label(m, n=28):
    return short(nice(m), n) + (FLAG_MARK if m in FLAGS else "")


def render_home(R, year, pay_year):
    st.markdown("### San Francisco pays about $450M a year to homelessness nonprofits. Is anyone checking the results?")
    st.markdown("This site is built from the City's own payments, contracts and oversight records. "
                "It shows, for each homelessness grantee, **what it's paid, whether it's meeting its contract targets, "
                "and whether anyone's checking.** The full city budget is below.")
    if HAS_PAY and PCON is not None and PKPI is not None:
        act = PCON[PCON.end >= pd.Timestamp.today().normalize()]
        nb = act[act.no_bid].agreed.sum() / max(act.agreed.sum(), 1)
        rep = (PKPU.status != "Not reported in memo").mean()
        h0 = R["h_hom"]
        ov = h0[h0.vendor.isin(FLAGS)]
        stats = [
            (f"{rep:.0%}", "of contract targets have a reported result",
             f"{len(PKPU)} service and outcome targets in {PKPU.memo_id.nunique()} oversight-commission approval memos; "
             f"{int((PKPU.status != 'Not reported in memo').sum())} have a result stated."
             + (lambda t: f" 20 largest grantees (FY26): {int((t.status != 'Not reported in memo').sum())} of {len(t)} "
                          f"({(t.status != 'Not reported in memo').mean():.1%})." if len(t) else "")(
                 PKPU[PKPU.top20_fy26] if "top20_fy26" in PKPU else PKPU.iloc[0:0]), None),
            (f"{nb:.0%}", "of active contract dollars are no-bid",
             f"{money(act[act.no_bid].agreed.sum())} of {money(act.agreed.sum())} awarded under emergency or "
             "Admin Code Ch. 21B no-bid authority (DataSF Supplier Contracts).", None),
            ("49%", "of rapid rehousing households returned to homelessness",
             "Within three years of move-in, FY22–FY23 placements. Contract targets don't measure this.",
             "https://media.api.sf.gov/documents/RRH_Assessment_Final_Report.pdf"),
            (f"{len(ov)}", "grantees have open City findings",
             f"Controller corrective-action tier or unresolved FY25 monitoring findings; paid {money(ov.total.sum())} in FY{pay_year}.", None),
        ]
        cols = st.columns(4)
        for c, (num, lab, det, link) in zip(cols, stats):
            with c.container(border=True, height=210):
                st.markdown(f"<div class='pnum' style='font-size:2rem'>{num}</div><div class='pname'>{lab}</div>",
                            unsafe_allow_html=True)
                st.caption(det + (f" [Controller report ›]({link})" if link else ""))

        st.markdown("#### What would fix it")
        with st.container(key="callout-asks"):
            st.markdown(
                "1. **An actual-vs-target table in every approval memo.** Target, result, met or missed. The targets are "
                "already in each agreement's Appendix A.\n"
                "2. **Score the 2028 re-solicitation on outcomes.** Returns to homelessness 12 and 36 months after exit, "
                "cost per lasting exit, safety incidents, and an annual public provider scorecard.\n"
                "3. **No Ch. 21B no-bid renewals without published results** for the prior term.\n\n"
                "**Who decides:** the [Homelessness Oversight Commission]"
                "(https://www.sf.gov/departments/homelessness-oversight-commission) (first Thursday of the month, "
                "9am, City Hall Room 416; written comment by 5pm the day before) and the Board's Budget & Finance "
                "Committee, which approves grants over $10M.")

    if not HAS_PAY:
        return
    st.markdown("#### Look up a grantee")
    vend = R["h_vendors"]
    nonce = ss.get("home_nonce", 0)
    st.selectbox("Find an organization", vend["vendor"].tolist(), index=None, key=f"home_find_{nonce}",
                 placeholder=f"Type a name: any of {len(vend):,} payees paid in FY{pay_year}, e.g. Episcopal, Larkin, Five Keys",
                 format_func=lambda v: nice(v) + (FLAG_MARK if v in FLAGS else ""),
                 on_change=lambda: open_payee(ss.get(f"home_find_{nonce}")), label_visibility="collapsed")

    st.markdown(f"#### Homelessness grantees · FY{pay_year}")
    h = R["h_hom"].copy()
    tot = h["total"].sum()
    k = PKPU.groupby("vendor").agg(n=("status", "size"), rep=("status", lambda x: (x != "Not reported in memo").sum())) \
        if PKPI is not None else pd.DataFrame(columns=["n", "rep"])
    m = PMEMO.groupby("vendor").size() if PMEMO is not None else pd.Series(dtype=int)
    con = PCON[PCON.end >= pd.Timestamp.today().normalize()].groupby("vendor").agg(
        active=("contract_no", "size"), nobid=("no_bid", "mean")) if PCON is not None else pd.DataFrame(columns=["active", "nobid"])
    h["Organization"] = [nice(v) for v in h.vendor]
    h["Paid"] = h["total"]
    h["Share"] = (h["total"] / tot * 100).round(1)
    h["Controller oversight (FY25)"] = [oversight_badge(v) for v in h.vendor]
    h["Active HSH contracts"] = h.vendor.map(con["active"]).astype("Int64")
    h["No-bid share"] = (h.vendor.map(con["nobid"]) * 100).round(0)
    h["Memos"] = [str(int(m[v])) if v in m.index else "" for v in h.vendor]
    h["Targets with a reported result"] = [f"{int(k.loc[v, 'rep'])} of {int(k.loc[v, 'n'])}" if v in k.index else "" for v in h.vendor]
    show = h[["Organization", "Paid", "Share", "Controller oversight (FY25)", "Active HSH contracts", "No-bid share", "Memos",
              "Targets with a reported result"]]
    st.caption(f"{len(h)} organizations paid {money(tot)} by Homelessness Services in FY{pay_year}. "
               "**Click a row** to open the organization's page: payments, contracts, commission memos and each target.")
    st.caption(OVERSIGHT_LEGEND + " Targets: green = at least half have a reported result · gray = none reported.")
    sty = show.style.apply(_tint_oversight, subset=["Controller oversight (FY25)"]).apply(
        _tint_reported, subset=["Targets with a reported result"]).format(
        {"Paid": "${:,.0f}", "Share": "{:.1f}%", "No-bid share": "{:.0f}%"}, na_rep="")
    ev = st.dataframe(sty, hide_index=True, width="stretch", height=420, on_select="rerun", selection_mode="single-row",
                      key=f"home-hom-{nonce}", column_config={
                          "Paid": st.column_config.NumberColumn(format="$%,.0f"),
                          "Share": st.column_config.NumberColumn(format="%.1f%%"),
                          "No-bid share": st.column_config.NumberColumn(format="%.0f%%"),
                          "Controller oversight (FY25)": st.column_config.TextColumn(width="large")})
    rows = getattr(getattr(ev, "selection", None), "rows", None) or []
    if rows:
        open_payee(h.vendor.iloc[rows[0]])
        st.rerun()
    st.button(f"{PAGES['spend_org']['icon']} Explore Homelessness Services spending ›", key="home-hom-drill",
              on_click=lambda: (ss.__setitem__("pending", ("spend_org", ["Human Welfare & Neighborhood Development", HOM])),
                                goto_page("spend_org")), type="tertiary")

    st.markdown("#### The rest of the city budget")
    tiles = [("insights", "What's surprising", "Fastest-growing departments, lines over budget, stalled taxes."),
             ("spend_org", "Spending by organization", "Drill from service area to department to the line item."),
             ("rev_src", "Revenue by source", "Taxes, fees, state and federal money, and how each has changed."),
             ("payees", "Who was paid", "Every vendor, nonprofit and agency the City paid, FY2019 on.")]
    cols = st.columns(4)
    for c, (pg, title, desc) in zip(cols, tiles):
        with c.container(border=True, height=150):
            st.button(f"{PAGES[pg]['icon']} {title}", key=f"home-{pg}", on_click=goto_page, args=(pg,), type="tertiary")
            st.caption(desc)


def nice(v):
    """ALL-CAPS vendor names to readable case without 'Children'S'-style errors; mixed-case names unchanged."""
    v = str(v)
    if not v.isupper():
        return v
    return re.sub(r"[A-Za-z]+('[A-Za-z]+)?", lambda m: m.group(0).capitalize(), v.lower())


def spark_svg(values, w=150, h=34):
    """Tiny trend line: gray line, dark dot on the latest year (Clarity: gray by default, mark the one that matters)."""
    v = [float(x) for x in values]
    lo, hi = min(v + [0.0]), max(v) or 1.0
    xs = [i * (w - 8) / max(len(v) - 1, 1) + 4 for i in range(len(v))]
    ys = [h - 4 - (y - lo) / ((hi - lo) or 1) * (h - 8) for y in v]
    pts = " ".join(f"{x:.1f},{y:.1f}" for x, y in zip(xs, ys))
    return (f"<svg width='{w}' height='{h}' viewBox='0 0 {w} {h}' role='img' aria-label='trend'>"
            f"<line x1='4' y1='{h-4}' x2='{w-4}' y2='{h-4}' stroke='{GRID}' stroke-width='1'/>"
            f"<polyline points='{pts}' fill='none' stroke='#9A9A9A' stroke-width='2' stroke-linejoin='round'/>"
            f"<circle cx='{xs[-1]:.1f}' cy='{ys[-1]:.1f}' r='3.5' fill='{INK}'/></svg>")


def _open_card(v):
    ss._pending_payee = v
    ss._scroll_top = True


GRID_SORTS = {"Largest": "Largest this year", "Fastest growth": "Fastest growth since FY2019",
              "Biggest increase": "Biggest dollar increase", "Flagged first": "Controller flags first"}


def render_payee_grid(vals, gov, yrs, ylast, sel_txt):
    """Card grid to find what to dig into: size, change, trend, flags; Open › goes to the payee page."""
    import html as _h
    c1, c2, c3 = st.columns([3.2, 2.2, 1.6])
    sort = c1.segmented_control("Sort", list(GRID_SORTS), default="Largest", key="grid_sort",
                                label_visibility="collapsed", help="How to order the cards") or "Largest"
    hide = c2.toggle("Hide pass-through payees", value=True, key="grid_hide",
                     help="Hides payees the City marks as related government units: mostly bond trustees and banks, "
                          "health plans for employee benefits, and other public agencies. They dominate the totals "
                          "but aren't programs you can evaluate.")
    flagged_only = c3.toggle("Only flagged", value=False, key="grid_flagged", help="Only payees with a Controller oversight flag")
    d = pd.DataFrame({"now": vals[ylast], "first": vals[yrs[0]], "total": vals.sum(axis=1)})
    d["gov"] = gov.reindex(d.index).fillna(False)
    d["lvl"] = [FLAG_LEVEL.get(v, 0) for v in d.index]
    if hide:
        d = d[~d.gov]
    if flagged_only:
        d = d[d.lvl > 0]
    d = d[d.now > 0]
    d["delta"] = d.now - d["first"]
    d["mult"] = [n / f if f > 0 else None for n, f in zip(d.now, d["first"])]
    if sort == "Largest":
        d = d.sort_values("now", ascending=False)
    elif sort == "Fastest growth":   # meaningful only for payees of some size
        d = d[(d["first"] >= 250_000) & (d.now >= 1_000_000)].sort_values("mult", ascending=False)
    elif sort == "Biggest increase":
        d = d.sort_values("delta", ascending=False)
    else:
        d = d.sort_values(["lvl", "now"], ascending=[False, False])
    ss.setdefault("grid_n", 24)
    shown = d.head(ss.grid_n)
    tot = d.now.sum()
    st.caption(f"{len(d):,} payees · {money(tot)} paid in FY{ylast} for {sel_txt}. "
               f"Sorted by {GRID_SORTS[sort].lower()}. **Click a card** to see a payee's contracts, memos and targets "
               "(homelessness grantees) and its payments by year.")
    memo_n = PMEMO.groupby("vendor").size() if PMEMO is not None else pd.Series(dtype=int)
    NCOL = 4
    for i in range(0, len(shown), NCOL):
        cols = st.columns(NCOL)
        for c, (v, r) in zip(cols, shown.iloc[i:i + NCOL].iterrows()):
            name = nice(v)
            if r["first"] > 0:
                chg = f"{'+' if r.delta >= 0 else '−'}{money(abs(r.delta))} vs FY{yrs[0]}" + (
                    f" · {r.mult:.1f}×" if r.mult and r.mult >= 1.5 else "")
            else:
                first_yr = next((y for y in yrs if vals.loc[v, y] > 0), ylast)
                chg = f"New since FY{first_yr}"
            badges = []
            if r.lvl:
                lab, col, tint = OVERSIGHT[int(r.lvl)]
                badges.append(f"<span class='pbadge' style='background:{TINT[tint]};color:{col}'>{lab}</span>")
            if v in memo_n.index:
                badges.append(f"<span class='pbadge'>HSH memos · {int(memo_n[v])}</span>")
            share = r.now / tot if tot else 0
            with c.container(border=True, key=f"pcard-{i}-{abs(hash(v)) % 10**8}"):
                st.markdown(
                    f"<div class='pname' title='{_h.escape(name)}'>{_h.escape(short(name, 38))}</div>"
                    f"<div class='pnum'>{money(r.now)}</div>"
                    f"<div class='pmeta'>FY{ylast} · {share:.1%} of shown</div>"
                    f"<div class='pmeta'>{chg}</div>"
                    f"<div class='pspark'>{spark_svg(vals.loc[v, yrs].values)}</div>"
                    f"<div class='pbadges'>{''.join(badges) or '&nbsp;'}</div>", unsafe_allow_html=True)
                st.button(f"Open {name}", key=f"open-{i}-{abs(hash(v)) % 10**8}", on_click=_open_card, args=(v,),
                          type="tertiary")   # stretched invisibly over the whole card (CSS): click anywhere on the tile
    if len(d) > ss.grid_n:
        st.button(f"Show {min(24, len(d) - ss.grid_n)} more", key="grid-more",
                  on_click=lambda: ss.__setitem__("grid_n", ss.grid_n + 24))


def render_payment_overview(v):
    """Every payee: what the City paid it by year, which departments paid, and what for (actual vendor payments)."""
    q = {"v": v}
    yr = _exec("SELECT fiscal_year, SUM(paid) AS paid FROM payments WHERE vendor = :v GROUP BY 1 ORDER BY 1", q)[0]
    yr = yr[yr.fiscal_year <= LAST_ACTUAL]
    if yr.empty:
        st.caption("No vendor payments found for this payee.")
        return
    ly = int(yr.fiscal_year.max())
    dep = _exec("""SELECT dept, SUM(paid) AS paid FROM payments WHERE vendor = :v AND fiscal_year = :y
                   GROUP BY 1 HAVING SUM(paid) > 0 ORDER BY 2 DESC""", {**q, "y": ly})[0]
    what = _exec("""SELECT sub_object AS what, SUM(paid) AS paid FROM payments WHERE vendor = :v AND fiscal_year = :y
                    GROUP BY 1 HAVING SUM(paid) > 0 ORDER BY 2 DESC""", {**q, "y": ly})[0]
    for d_ in (yr, dep, what):
        d_["paid"] = d_["paid"].astype(float)
    now = float(yr.loc[yr.fiscal_year == ly, "paid"].sum())
    first = yr[yr.paid > 0].iloc[0]
    k1, k2, k3, k4 = st.columns(4)
    k1.metric(f"Paid in FY{ly}", money(now))
    if int(first.fiscal_year) == ly:
        k2.metric("First paid", f"FY{ly}", "new this year", delta_color="off")
    else:
        k2.metric(f"Change since FY{int(first.fiscal_year)}", f"{'+' if now >= first.paid else '−'}{money(abs(now - first.paid))}",
                  f"{now / first.paid:.1f}× FY{int(first.fiscal_year)}" if first.paid > 0 else None, delta_color="off")
    k3.metric(f"Paid FY{int(yr.fiscal_year.min())}–FY{ly}", money(float(yr.paid.sum())))
    k4.metric(f"Departments paying it, FY{ly}", f"{len(dep)}")
    c1, c2, c3 = st.columns([1.15, 1, 1], gap="medium")
    with c1:
        st.markdown(f"<div class='colhead'>Paid by year, FY{int(yr.fiscal_year.min())}–FY{ly}</div>", unsafe_allow_html=True)
        unit, sfx = unit_of(yr.paid)
        fig = go.Figure(go.Bar(x=yr.fiscal_year, y=yr.paid / unit,
                               marker=dict(color=[BLUE if y == ly else BLUE_LIGHT for y in yr.fiscal_year], cornerradius=3),
                               text=[money(x) if y in (ly, int(first.fiscal_year)) else "" for x, y in zip(yr.paid, yr.fiscal_year)],
                               textposition="outside", cliponaxis=False, textfont=dict(color=INK2, size=10),
                               hovertemplate="FY%{x}: $%{y:,.1f}" + sfx + "<extra></extra>"))
        style(fig, 200)
        fig.update_xaxes(showticklabels=True, tickfont=dict(color=INK2, size=10), dtick=1)
        fig.update_yaxes(showticklabels=False, range=[0, yr.paid.max() / unit * 1.25])
        st.plotly_chart(fig, config=PLOTLY_CONFIG, width="stretch", key=f"pv-yr-{v}")
    for col, df, title, kcol in ((c2, dep, f"Which departments paid it, FY{ly}", "dept"),
                                 (c3, what, f"What it was paid for, FY{ly}", "what")):
        with col:
            st.markdown(f"<div class='colhead'>{title}</div>", unsafe_allow_html=True)
            top = df.head(7).iloc[::-1]
            if len(df) > 7:
                top = pd.concat([pd.DataFrame({kcol: [f"{len(df) - 7} others"], "paid": [df.paid.iloc[7:].sum()]}), top])
            unit, _ = unit_of(top.paid)
            fig = go.Figure(go.Bar(x=top.paid / unit, y=[short(x, 30) for x in top[kcol]], orientation="h",
                                   marker=dict(color=[BLUE if i == len(top) - 1 else BLUE_LIGHT for i in range(len(top))], cornerradius=3),
                                   text=[f"{money(x)} · {x / now:.0%}" for x in top.paid], textposition="outside", cliponaxis=False,
                                   textfont=dict(color=INK2, size=10), hoverinfo="none"))
            style(fig, 40 + 26 * len(top))
            fig.update_xaxes(range=[0, top.paid.max() / unit * 1.6])
            st.plotly_chart(fig, config=PLOTLY_CONFIG, width="stretch", key=f"pv-{kcol}-{v}")
    st.caption("Actual vendor payments (nominal dollars), all City departments. 'What it was paid for' = the account "
               "(sub-object) each payment was charged to.")


def render_payee_profile(v):
    """Payee profile from public City records: HSH contracts, commission memos, contract objectives."""
    name = nice(v)
    st.markdown(f"#### {name}{FLAG_MARK if v in FLAGS else ''}")
    if v in FLAGS:
        lv = FLAG_LEVEL.get(v, 1)
        color = {3: "red", 2: "orange", 1: "yellow"}[lv]
        st.markdown(f":{color}-badge[{OVERSIGHT[lv][0]}] {FLAGS[v]} · [Controller FY25 report]({FLAG_SRC})")
    else:
        st.markdown(":gray-badge[No Controller oversight flag on record]")
    if ss.pop("_scroll_top", False):   # bring the opened page into view
        st.iframe("<script>const d=window.parent.document;"
                  "(d.querySelector('[data-testid=stMain]')||d.querySelector('.stMain')||d.scrollingElement).scrollTo({top:0});"
                  "window.parent.scrollTo(0,0);</script>", height=1)   # fixed script, no user content
    render_payment_overview(v)
    con = PCON[PCON.vendor == v] if PCON is not None else pd.DataFrame()
    mem = PMEMO[PMEMO.vendor == v].sort_values("date_dt", ascending=False) if PMEMO is not None else pd.DataFrame()
    kpi = PKPI[PKPI.vendor == v] if PKPI is not None else pd.DataFrame()
    if con.empty and mem.empty:
        st.caption("Contracts, commission memos and contract targets are on file only for Homelessness Services grantees.")
        return
    st.markdown("#### Homelessness Services contracts & oversight")
    today = pd.Timestamp.today().normalize()
    act = con[con.end >= today] if len(con) else con
    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Active HSH contracts", f"{len(act)}", f"{money(act.agreed.sum())} agreed" if len(act) else None, delta_color="off")
    k2.metric("Of which no-bid", f"{act.no_bid.mean():.0%}" if len(act) else "—",
              help="Emergency no-bid procurement or the Admin Code Ch. 21B waiver for homelessness programs, per the "
                   "contract's purchasing authority (DataSF Supplier Contracts).")
    k3.metric("Commission memos", f"{len(mem)}", help="HSH Homelessness Oversight Commission approval packets found for this payee.")
    if len(kpi):
        ku = kpi[~kpi.is_repeat] if "is_repeat" in kpi else kpi
        rep_ = (ku.status != "Not reported in memo").sum()
        k4.metric("Contract targets with a reported result", f"{rep_} of {len(ku)}",
                  f"{(kpi.status.str.startswith(('Missed', 'Finding', 'Not met'))).sum()} missed or with findings", delta_color="off")
    t1, t2, t3 = st.tabs(["Commission memos", "Contract targets", "HSH contracts"])
    with t1:
        if mem.empty:
            st.caption("No commission memos found for this payee.")
        for _, r in mem.iterrows():
            bits = [x for x in [r.action, f"NTE {money(r.total_nte)}" if pd.notna(r.total_nte) else "", r.selection] if isinstance(x, str) and x]
            with st.expander(f"{r.date} · {r.program or 'Program'} · " + " · ".join(bits)):
                if isinstance(r.served, str) and r.served:
                    st.markdown(f"**Service level:** {r.served}")
                if isinstance(r.performance_history, str) and r.performance_history:
                    st.markdown("**Performance history (quoted from the memo):**")
                    st.markdown("> " + r.performance_history.replace("•", "\n> •").replace("$", "\\$"))
                else:
                    st.caption("This memo has no performance-history section (often a new agreement).")
                if isinstance(r.url, str) and r.url:
                    st.markdown(f"[Open the memo (PDF)]({r.url})")
    with t2:
        if kpi.empty:
            st.caption("No contract objectives parsed for this payee.")
        else:
            st.caption("Service and outcome objectives from each contract's Appendix A. 'Result' shows only what the "
                       "approval memo itself reports; most memos report monitoring findings, not results against targets.")
            show = kpi.assign(_d=pd.to_datetime(kpi.date, errors="coerce")).sort_values(["_d", "program"], ascending=[False, True])[["program", "date", "kind", "objective", "status", "evidence", "url"]]
            show = show.assign(status=show.status.map(lambda x: RESULT_STYLE.get(x, (x, None))[0]))
            st.caption("Key: ✓ met (green) · ✗ missed (rust) · ! monitoring finding (brown) · – no result reported (gray).")
            st.dataframe(show.rename(columns={"program": "Program", "date": "Memo date", "kind": "Type", "objective": "Objective",
                                              "status": "Result in memo", "evidence": "Basis", "url": "Memo"}).style.apply(
                             _tint_result, subset=["Result in memo"]),
                         hide_index=True, width="stretch", height=300,
                         column_config={"Memo": st.column_config.LinkColumn(display_text="PDF"),
                                        "Objective": st.column_config.TextColumn(width="large")})
    with t3:
        if con.empty:
            st.caption("No HSH contracts found for this payee.")
        else:
            cc = con.sort_values("end", ascending=False).assign(active=lambda d: d.end >= today)
            cc = cc[["contract_no", "title", "start", "end", "active", "agreed", "paid", "no_bid", "authority"]]
            mf = st.column_config.NumberColumn(format="$%,.0f")
            st.dataframe(cc.rename(columns={"contract_no": "Contract", "title": "Title", "start": "Start", "end": "End",
                                            "active": "Active", "agreed": "Agreed", "paid": "Paid to date", "no_bid": "No-bid",
                                            "authority": "Purchasing authority"}),
                         hide_index=True, width="stretch", height=300,
                         column_config={"Agreed": mf, "Paid to date": mf,
                                        "Start": st.column_config.DateColumn(), "End": st.column_config.DateColumn()})
            st.caption("HSH (department HOM) contracts from DataSF Supplier Contracts (cqi5-hm2d). Agreed amounts are "
                       "multi-year not-to-exceed totals.")
    st.caption("From public City records: Controller monitoring, HSH commission memos, DataSF contracts. Quoted, not rated.")


def flag_caption(names):
    hit = [m for m in names if m in FLAGS]
    if not hit:
        return
    lines = [f"⚑ **{payee_label(m, 40).replace(FLAG_MARK, '')}**: {FLAGS[m]}" for m in hit[:6]]
    more = f"  \n…and {len(hit) - 6} more on the payees page." if len(hit) > 6 else ""
    lines = [f"{OVERSIGHT[FLAG_LEVEL[m]][0].split()[0]} **{payee_label(m, 40).replace(FLAG_MARK, '')}**: {FLAGS[m]}" for m in hit[:6]]
    st.caption(OVERSIGHT_LEGEND + "  \n" + "  \n".join(lines) + more
               + f"  \n[Source: Controller FY25 Nonprofit Monitoring report]({FLAG_SRC})")
FEEDBACK_URL = os.environ.get("FEEDBACK_URL", "https://github.com/azadmehr/sf-budget-explorer/issues/new/choose")
WAREHOUSE_ID = os.environ.get("DATABRICKS_WAREHOUSE_ID", "3fadcb038eb8597b")
CACHE_TTL = 300
BUCKET_EX = {"Spending": "bucket <> 'Transfers (net)'", "Revenue": "bucket <> 'Transfers & Recoveries (net)'"}
EXCLUDE = {k: f"scenario = 'Budget' AND {v}" for k, v in BUCKET_EX.items()}   # budget views
NUMERIC = {"budget", "base", "now", "total", "gf", "labor", "now_d", "base_d", "now_net", "base_net",
           "bud_op", "act_op", "act_all", "bud", "act"}
OPS = "is_annual_operating"   # scope where a year's adopted budget and that year's actuals are comparable
N_COLS = 3          # level columns visible at once
COL_H = 600         # px; each column scrolls internally beyond this

# Clarity "signal" palette (civic): monochrome data, red accent only for the problem / what's clickable.
# Names kept from the original blue scheme: BLUE = focus mark, BLUE_MID = comparison, BLUE_LIGHT = context.
BLUE, BLUE_LIGHT, BLUE_MID = "#2B2B2B", "#C4C4C4", "#7A7A7A"
UP, DOWN, DECREASE = "#5A5A5A", "#C8333A", "#ABABAB"
BAR = "#8C8C8C"   # default bar before anything is selected
INK, INK2, GRID = "#111111", "#5E5E5E", "#D9D9D9"
GROUND, SURFACE, ACCENT, ACCENT_SOFT = "#FAFAFA", "#FFFFFF", "#C8333A", "#FBE9EA"
PLOTLY_CONFIG = {"displayModeBar": False}

ORG = [("org_group", "Service area"), ("dept", "Department")]
PAGES = {
    "spend_org": dict(icon=":material/apartment:", title="Spending by organization", side="Spending",
                      levels=ORG + [("bucket", "Category"), ("character", "Type"), ("object", "Object"),
                                    ("sub_object", "Sub-object")]),
    "spend_type": dict(icon=":material/shopping_cart:", title="Spending by type", side="Spending",
                       levels=[("bucket", "Category"), ("character", "Type"), ("object", "Object"),
                               ("sub_object", "Sub-object"), ("dept", "Department")]),
    "rev_src": dict(icon=":material/account_balance:", title="Revenue by source", side="Revenue",
                    levels=[("bucket", "Category"), ("character", "Source"), ("object", "Object"),
                            ("sub_object", "Sub-object"), ("dept", "Department")]),
    "rev_org": dict(icon=":material/domain:", title="Revenue by organization", side="Revenue",
                    levels=ORG + [("bucket", "Category"), ("character", "Source"), ("object", "Object"),
                                  ("sub_object", "Sub-object")]),
    "funds": dict(icon=":material/savings:", title="Funds", side="Spending",
                  levels=[("fund_type", "Fund type"), ("fund", "Fund"), ("dept", "Department"),
                          ("bucket", "Category"), ("character", "Type")]),
    "items": dict(icon=":material/table_rows:", title="Line items for the current selection"),
    **({"payees": dict(icon=":material/groups:", title="Who was paid: vendors & grantees")} if HAS_PAY else {}),
    "about": dict(icon=":material/info:", title="About the data & queries"),
}
PAGES = {"home": dict(icon=":material/home:", title="SF Budget Explorer"),
         "insights": dict(icon=":material/lightbulb:", title="What's surprising"), **PAGES}
EXPLORERS = [p for p in PAGES if "levels" in PAGES[p]]
INSIGHT_BASE = 2019   # first year of the current chart of accounts → object names comparable from here
STABLE_COLS = {"org_group", "dept", "bucket", "fund_type"}  # names comparable across the FY2019 migration


# ---------------------------------------------------------------- live query layer
@st.cache_resource
def _cfg():
    from databricks.sdk.core import Config
    return Config()


@st.cache_resource
def _duck():
    import duckdb
    con = duckdb.connect()
    for t in ("v_app", "dim_year_adj") + (("payments",) if HAS_PAY else ()):
        con.execute(f"CREATE TABLE {t} AS SELECT * FROM read_parquet('{os.path.join(DATA_DIR, t + '.parquet')}')")
    return con


@st.cache_resource
def _pool():
    return queue.LifoQueue()


@st.cache_resource
def _cache():
    return {}


def _connect():
    from databricks import sql
    cfg = _cfg()
    return sql.connect(server_hostname=cfg.host, http_path=f"/sql/1.0/warehouses/{WAREHOUSE_ID}",
                       credentials_provider=lambda: cfg.authenticate)


def _exec(stmt, params):
    """Thread-safe (no Streamlit calls). Returns (df, seconds, from_cache)."""
    key = (stmt, tuple(sorted(params.items())))
    cache = _cache()
    hit = cache.get(key)
    if hit and time.time() - hit[0] < CACHE_TTL:
        return hit[1], hit[2], True
    if SNAPSHOT:   # DuckDB uses $name params; cursor() gives each thread its own connection
        t0 = time.perf_counter()
        cur = _duck().cursor()
        try:
            df = cur.execute(re.sub(r"(?<![:\w]):(\w+)", r"$\1", stmt),
                             {k: v for k, v in params.items() if ":" + k in stmt}).df()
        finally:
            cur.close()
        secs = time.perf_counter() - t0
    for attempt in range(0 if SNAPSHOT else 2):
        try:
            conn = _pool().get_nowait()
        except queue.Empty:
            conn = _connect()
        try:
            t0 = time.perf_counter()
            with conn.cursor() as cur:
                cur.execute(stmt, parameters=params)
                df = cur.fetchall_arrow().to_pandas()
            secs = time.perf_counter() - t0
            _pool().put(conn)
            break
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            if attempt:
                raise
    for c in df.columns:
        if c in NUMERIC:
            df[c] = df[c].astype(float)
    if len(cache) > 400:
        for k in sorted(cache, key=lambda k: cache[k][0])[:200]:
            cache.pop(k, None)
    cache[key] = (time.time(), df, secs)
    return df, secs, False


def run_all(specs):
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {n: ex.submit(_exec, s, p) for n, (s, p) in specs.items()}
        out = {}
        for n, f in futs.items():
            df, secs, cached = f.result()
            out[n] = df.copy()
            ss.query_log.append((n, specs[n][0].strip(), specs[n][1], secs, cached))
    return out


# ---------------------------------------------------------------- state
ss = st.session_state
ss.setdefault("page", "home")
ss.setdefault("last_explorer", "spend_org")
ss.setdefault("paths", {p: [] for p in EXPLORERS})
if "pending" in ss:
    pg, new_path = ss.pop("pending")
    ss.paths = {**ss.paths, pg: new_path}
if ss.page in EXPLORERS or ss.page == "payees":
    ss.query_log = []  # the About page shows the queries of the last explorer render
ss.setdefault("query_log", [])


def open_payee(v):
    """Jump straight to a payee's profile on the payees page (citywide selection so every payee is listed)."""
    if not v:
        return
    ss.home_nonce = ss.get("home_nonce", 0) + 1   # fresh widget keys on Home, so old selections don't re-fire
    ss.last_explorer = "spend_org"
    ss.pending = ("spend_org", [])
    ss._pending_payee = v
    ss._scroll_top = True
    ss.page = "payees"


def set_path(page, path):
    ss.pending = (page, list(path))


def goto_page(p):
    ss.page = p
    if p in EXPLORERS:
        ss.last_explorer = p


# ---------------------------------------------------------------- styles (compact, one screen)
st.markdown(f"""<style>
@import url('https://fonts.googleapis.com/css2?family=Newsreader:opsz,wght@6..72,500;6..72,600&family=Public+Sans:wght@400;500;700&display=swap');
html, body, .stApp, .stMarkdown, button, input, textarea, [data-testid="stMetric"] {{font-family: 'Public Sans', system-ui, sans-serif;}}
h1, h2, h3, h4 {{font-family: 'Newsreader', Georgia, serif !important; font-weight: 600 !important; letter-spacing: -0.01em; color:{INK};}}
h3 {{font-size: 1.5625rem !important; line-height: 1.2 !important;}}
h4 {{font-size: 1.25rem !important; line-height: 1.3 !important; padding-top: .5rem !important;}}
.stApp {{background: {GROUND};}}
[class*="st-key-callout-"] {{background: {ACCENT_SOFT}; border-left: 4px solid {ACCENT}; border-radius: 6px; padding: 12px 16px;}}
[class*="st-key-callout-"] p {{color: {INK}; margin: 0;}}
[class*="st-key-pcard-"] {{background:{SURFACE}; border-radius:6px; padding:12px 16px 12px 16px !important; gap:4px !important;
  position:relative; cursor:pointer; transition: border-color .12s, box-shadow .12s;}}
[class*="st-key-pcard-"]:hover {{border-color:{ACCENT} !important; box-shadow:0 2px 8px rgba(17,17,17,.08);}}
[class*="st-key-pcard-"]:has(button:focus-visible) {{outline:2px solid {ACCENT}; outline-offset:2px;}}
[class*="st-key-open-"] {{position:absolute !important; inset:0; z-index:2; margin:0 !important;}}
[class*="st-key-open-"] > div, [class*="st-key-open-"] button {{width:100% !important; height:100% !important;}}
[class*="st-key-open-"] button {{opacity:0; cursor:pointer;}}
.pname {{font-weight:600; font-size:.95rem; color:{INK}; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;}}
.pnum {{font-family:'Newsreader', Georgia, serif; font-size:1.5625rem; font-weight:600; color:{INK}; line-height:1.15; margin-top:4px;}}
.pmeta {{font-size:.8rem; color:{INK2}; font-variant-numeric: tabular-nums;}}
.pspark {{margin:4px 0 2px 0;}}
.pbadges {{min-height:22px;}}
.pbadge {{display:inline-block; font-size:.72rem; padding:2px 8px; margin:0 4px 2px 0; border-radius:4px; background:#F0F0F0; color:{INK2};}}
.block-container {{padding: 0.8rem 3rem 0.4rem 0.6rem; max-width: 100%;}}
header[data-testid="stHeader"] {{height: 0; background: transparent;}}
h1, h2, h3 {{margin: 0 !important; padding: 0 !important;}}
div[data-testid="stVerticalBlock"] {{gap: 0.45rem;}}
div[data-testid="stMetric"] {{background:{SURFACE}; border:1px solid {GRID}; border-radius:6px; padding:8px 12px;}}
div[data-testid="stMetricValue"] {{font-size: 1.25rem;}}
div[data-testid="stMetricLabel"] p {{font-size: .78rem;}}
.st-key-rail button {{width: 44px; height: 44px; padding: 0; border-radius: 6px;}}
.st-key-rail {{gap: .35rem; padding-top: .2rem;}}
[data-baseweb="tooltip"], [data-testid="stTooltipContent"], [role="tooltip"] {{pointer-events: none !important;}}
header[data-testid="stHeader"], .stAppToolbar {{pointer-events: none; background: transparent;}}
header[data-testid="stHeader"] button, header[data-testid="stHeader"] a, .stAppToolbar button, .stAppToolbar a {{pointer-events: auto;}}
.colhead {{font-size:.72rem; letter-spacing:.05em; text-transform:uppercase; color:{INK2}; margin-bottom:-.3rem;}}
.colsub {{font-size:.82rem; color:{INK}; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;}}
.st-key-crumbs button {{padding: .05rem .55rem; min-height: 0; border-radius: 999px; font-size:.82rem;}}
.arrow {{color:{INK2}; font-size:1.4rem; text-align:center; padding-top:16rem;}}
</style>""", unsafe_allow_html=True)


# ---------------------------------------------------------------- formatting
def unit_of(vals):
    m = max([abs(float(v)) for v in vals] + [0])
    return (1e9, "B") if m >= 1e9 else (1e6, "M") if m >= 1e6 else (1e3, "K") if m >= 1e3 else (1, "")


def money(x):
    if abs(x) < 1e3:
        return f"{'-' if x < 0 else ''}${abs(x):,.0f}"
    unit = 1e9 if abs(x) >= 1e9 else 1e6 if abs(x) >= 1e6 else 1e3
    sfx = {1e9: "B", 1e6: "M", 1e3: "K"}[unit]
    dec = 2 if unit == 1e9 else (1 if abs(x) < 100 * unit else 0)
    return f"{'-' if x < 0 else ''}${abs(x) / unit:,.{dec}f}{sfx}"


def short(s, n=30):
    s = str(s)
    return s if len(s) <= n else s[: n - 1] + "…"


def style(fig, height):
    fig.update_layout(height=height, margin=dict(l=4, r=4, t=4, b=4), showlegend=False,
                      plot_bgcolor="rgba(0,0,0,0)", paper_bgcolor="rgba(0,0,0,0)",
                      font=dict(color=INK, size=11), hoverlabel=dict(bgcolor="white", font_color=INK),
                      bargap=0.28)
    fig.update_xaxes(showgrid=False, zeroline=False, showticklabels=False, title=None)
    fig.update_yaxes(showgrid=False, tickfont=dict(color=INK), title=None, automargin=True)
    return fig


def clicked(event):
    try:
        pts = event.selection.points
    except AttributeError:
        pts = (event or {}).get("selection", {}).get("points", [])
    if not pts:
        return None
    cd = pts[0].get("customdata")
    if cd is not None and len(cd):
        return cd[0] if isinstance(cd, (list, tuple)) else cd
    return None


# ---------------------------------------------------------------- outliers & insights
def outlier_flags(v, col, base):
    """(' ▲'|' ▼'|'', hover note) per member: growth far above/below its siblings' combined growth.
    Only where names are comparable across years (stable columns, or base ≥ FY2019)."""
    out = [("", "")] * len(v)
    if col not in STABLE_COLS and base < INSIGHT_BASE:
        return out
    tb, tn = v["base"].sum(), v["now"].sum()
    if tb <= 0:
        return out
    pg = tn / tb - 1
    floor = max(1e6, 0.02 * tb)
    res = []
    for n, b in zip(v["now"], v["base"]):
        if b < floor:
            res.append(("", ""))
            continue
        g = n / b - 1
        if g - pg >= max(0.5, abs(pg)):
            res.append((" ▲", f"<br><b>▲ Outpacing</b>: {g:+.0%} vs {pg:+.0%} for this level overall"))
        elif g - pg <= -0.35:
            res.append((" ▼", f"<br><b>▼ Lagging</b>: {g:+.0%} vs {pg:+.0%} for this level overall"))
        else:
            res.append(("", ""))
    return res


def open_target(page, path):
    ss.page = page
    ss.last_explorer = page
    ss.pending = (page, list(path))


def _wide(df, keys):
    return df.pivot_table(index=keys, columns="fiscal_year", values="budget", aggfunc="sum", fill_value=0.0)


def find_insights(R, Y, F, B=INSIGHT_BASE):
    """Rule-based surprise detectors over live query results. Each returns at most one card."""
    cards, used = [], set()

    def add(kind, icon, title, big, detail, series, target, marks=(), overlay=None):
        key = (target[0], tuple(target[1]))
        if key in used:
            return
        used.add(key)
        cards.append(dict(kind=kind, icon=icon, title=title, big=big, detail=detail, series=series,
                          target=target, marks=marks, overlay=overlay))

    fs = pd.Series(F)
    T = lambda x: x * F[LAST_ACTUAL]   # thresholds in the selected dollar basis

    def W(name, keys):   # wide by year, in the selected dollar basis
        w = _wide(R[name], keys)
        return w.mul(fs.reindex(w.columns).fillna(1.0), axis=1)

    Wd = W("i_dept", ["org_group", "dept"])
    Wr = W("i_rev", ["bucket", "character", "object"])
    Wc = W("i_deptcat", ["org_group", "dept", "bucket"])
    Wo = W("i_deptobj", ["org_group", "dept", "bucket", "character", "object"])
    Ws = W("i_spobj", ["bucket", "character", "object"])

    # ---- budget vs actual (last three closed fiscal years)
    LA = LAST_ACTUAL
    yrs3 = [LA - 2, LA - 1, LA]

    def bva(name, keys):
        df = R[name].fillna(0.0)
        df = df.assign(bud=df["bud"] * df["fiscal_year"].map(F), act=df["act"] * df["fiscal_year"].map(F))
        b = df.pivot_table(index=keys, columns="fiscal_year", values="bud", aggfunc="sum", fill_value=0.0).reindex(columns=yrs3, fill_value=0.0)
        a = df.pivot_table(index=keys, columns="fiscal_year", values="act", aggfunc="sum", fill_value=0.0).reindex(columns=yrs3, fill_value=0.0)
        return b, a.reindex(b.index, fill_value=0.0)

    # chronically over budget: actual ≥ 30% and ≥ $5M (nominal-equivalent) over the adopted budget, 3 years running
    bo, ao = bva("i_bva", ["org_group", "dept", "bucket", "character", "object"])
    over = ao - bo
    floor = 5e6 * F[LA]
    mask = ((ao >= 1.3 * bo) & (over >= floor) & (bo > 0)).all(axis=1)
    seen_depts = set()
    for k in over[mask].sum(axis=1).sort_values(ascending=False).index if mask.any() else []:
        if k[1] in seen_depts:
            continue
        seen_depts.add(k[1])
        add("Chronically over budget", "🔥", f"{k[1]}: {k[4]} over budget {len(yrs3)} years running",
            f"+{money(over.loc[k].sum())}",
            f"FY{LA}: budgeted {money(bo.loc[k, LA])}, spent {money(ao.loc[k, LA])} "
            f"({ao.loc[k, LA] / bo.loc[k, LA]:.1f}x)", ao.loc[k], ("spend_org", list(k)), overlay=bo.loc[k])
        if len(seen_depts) == 2:
            break
    # budgeted but not spent: department actual ≤ 85% of budget, 3 years running, budget ≥ $100M
    bu, au = bva("i_under", ["org_group", "dept"])
    mask = ((au <= 0.85 * bu) & (bu >= 100e6 * F[LA])).all(axis=1)
    if mask.any():
        k = (bu - au)[mask].sum(axis=1).idxmax()
        add("Budgeted but not spent", "🧊", f"{k[1]} spent {au.loc[k].sum() / bu.loc[k].sum():.0%} of budget",
            f"-{money((bu - au).loc[k].sum())}",
            f"unspent over FY{LA - 2}–FY{LA}; FY{LA}: {money(au.loc[k, LA])} of {money(bu.loc[k, LA])} "
            "(multi-year funds can carry over)", au.loc[k], ("spend_org", list(k)), overlay=bu.loc[k])
    yrs = list(Wd.columns)
    nxt = Y + 1 if Y + 1 in yrs else None
    city = Wd.sum()
    gc = city[Y] / city[B] - 1

    # 1 / 2 — departments outpacing / lagging the city
    big = Wd[Wd[B] >= T(50e6)]
    g = big[Y] / big[B] - 1
    if len(g):
        k = g.idxmax()
        if g[k] > 2 * gc:
            add("Outpacing the city", "🚀", f"{k[1]} grew {g[k]:+.0%}", f"{g[k]:+.0%}",
                f"vs {gc:+.0%} citywide · {money(big.loc[k, B])} → {money(big.loc[k, Y])}",
                Wd.loc[k], ("spend_org", list(k)))
        k = g.idxmin()
        if g[k] < gc / 2:
            add("Falling behind", "🐢", f"{k[1]}: {g[k]:+.0%}", f"{g[k]:+.0%}",
                f"vs {gc:+.0%} citywide · {money(big.loc[k, B])} → {money(big.loc[k, Y])}",
                Wd.loc[k], ("spend_org", list(k)))

    econ = Wr[~Wr.index.get_level_values(0).isin(["Fund Balance", "Other"])]
    # 3 — revenue surge
    s3 = econ[(econ[Y] >= T(200e6)) & (econ[B] > 0)]
    if len(s3):
        r = s3[Y] / s3[B]
        k = r.idxmax()
        if r[k] >= 1.75:
            add("Revenue surge", "📈", f"{k[2]} is up {r[k]:.1f}x", f"{r[k]:.1f}x",
                f"{money(s3.loc[k, B])} in FY{B} → {money(s3.loc[k, Y])} in FY{Y}", Wr.loc[k],
                ("rev_src", list(k)))
    # 4 — stalled after growing
    if Y - 4 > B:
        s4 = econ[(econ[Y] >= T(500e6)) & econ.index.get_level_values(0).isin(["Local Taxes", "Intergovernmental"])]
        last4 = s4[Y] / s4[Y - 4] - 1
        early = s4[Y - 4] / s4[B] - 1
        c4 = s4[(last4.abs() <= 0.05) & (early >= 0.15)]
        if len(c4):
            k = c4[Y].idxmax()
            add("Tax revenue stalled", "⏸", f"{k[2]} has stopped growing", f"{last4[k]:+.0%}",
                f"since FY{Y - 4} (it grew {early[k]:+.0%} FY{B}–FY{Y - 4}) · {money(s4.loc[k, Y])}",
                Wr.loc[k], ("rev_src", list(k)), marks=(Y - 4,))
    # 5 — not recovered to pre-pandemic level
    s5 = econ[(econ[B] >= T(100e6)) & (econ[Y] < econ[B] * 0.97) & (econ[Y] >= econ[B] * 0.5)]  # skip phased-out lines
    if len(s5):
        k = (s5[B] - s5[Y]).idxmax()
        add("Not recovered", "↩", f"{k[2]} is still below FY{B}", f"{s5.loc[k, Y] / s5.loc[k, B] - 1:+.0%}",
            f"{money(s5.loc[k, B])} in FY{B} → {money(s5.loc[k, Y])} in FY{Y}", Wr.loc[k], ("rev_src", list(k)))
    # 6 — reversal: budgeted to fall next year after growing
    for W6, pg6, kind6 in ((econ, "rev_src", "Revenue turning down"), (Ws, "spend_type", "Spending cut ahead")):
        if not nxt or Y - 3 not in W6.columns:
            continue
        s6 = W6[(W6[Y] >= T(300e6)) & (W6[Y] > W6[Y - 3])]
        s6 = s6[(s6[nxt] - s6[Y]) / s6[Y] <= -0.04]
        if len(s6):
            k = (s6[nxt] - s6[Y]).idxmin()
            row = s6.loc[k]
            add(kind6, "📉", f"{k[2]} is budgeted to fall in FY{nxt}", money(row[nxt] - row[Y]),
                f"{money(row[Y])} → {money(row[nxt])} after rising {row[Y] / row[Y - 3] - 1:+.0%} over 3 years",
                row, (pg6, list(k)), marks=(nxt,))
    # debt service vs capital (citywide)
    cat = Ws.groupby(level=0).sum()
    if {"Debt Service", "Capital"} <= set(cat.index):
        last = nxt or Y
        dg = cat.loc["Debt Service", last] / cat.loc["Debt Service", B] - 1
        cg = cat.loc["Capital", last] / cat.loc["Capital", B] - 1
        if dg - cg >= 0.4:
            add("Debt crowding capital", "🧱", f"Debt service {dg:+.0%}, capital {cg:+.0%}", money(cat.loc["Debt Service", last]),
                f"debt service FY{last} vs capital {money(cat.loc['Capital', last])} (FY{B}: {money(cat.loc['Debt Service', B])} vs "
                f"{money(cat.loc['Capital', B])})", cat.loc["Debt Service"], ("spend_type", ["Debt Service"]), marks=(last,))
    # 7 — leaning on reserves (prior-year fund balance used to balance the budget)
    fb = Wr[Wr.index.get_level_values(0) == "Fund Balance"].sum()
    last = nxt or Y
    if fb.get(B, 0) > 0 and fb[last] >= 1.5 * fb[B]:
        add("Leaning on reserves", "🏦", f"Use of savings: {fb[last] / fb[B]:.1f}x FY{B}", money(fb[last]),
            f"prior-year fund balance used to balance FY{last} (vs {money(fb[B])} in FY{B})", fb,
            ("rev_src", ["Fund Balance"]), marks=(last,))
    # 8 — fastest-growing cost line within a department (category level)
    first_dept = cards[0]["target"][1][1] if cards and cards[0]["target"][0] == "spend_org" else None
    s8 = Wc[(Wc[Y] >= T(150e6)) & (Wc[B] > 0)]
    if first_dept:
        s8 = s8[s8.index.get_level_values(1) != first_dept]
    if len(s8):
        r = s8[Y] / s8[B]
        k = r.idxmax()
        add("Fastest-growing cost", "🏗",
            f"{k[1]}: {k[2]} {r[k]:.1f}x", f"{r[k]:.1f}x",
            f"{money(s8.loc[k, B])} → {money(s8.loc[k, Y])}" + (f" · FY{nxt}: {money(s8.loc[k, nxt])}" if nxt else ""),
            Wc.loc[k], ("spend_org", list(k)))
    # 9 — line item growing fastest (department × object)
    s9 = Wo[(Wo[Y] >= T(40e6)) & (Wo[B] >= T(10e6))]
    if first_dept:
        s9 = s9[s9.index.get_level_values(1) != first_dept]
    if len(s9):
        r = s9[Y] / s9[B]
        k = r.idxmax()
        add("Line item to watch", "🔎", f"{k[1]}: {k[4]} {r[k]:.1f}x", f"{r[k]:.1f}x",
            f"{money(s9.loc[k, B])} → {money(s9.loc[k, Y])} budgeted", Wo.loc[k], ("spend_org", list(k)))
    order = ["Outpacing the city", "Chronically over budget", "Budgeted but not spent", "Revenue surge", "Revenue turning down", "Tax revenue stalled", "Not recovered",
             "Debt crowding capital", "Line item to watch", "Leaning on reserves", "Falling behind",
             "Fastest-growing cost", "Spending cut ahead"]
    cards.sort(key=lambda c: order.index(c["kind"]) if c["kind"] in order else 99)
    return cards[:10]


def render_insights(R, Y, F):
    cards = find_insights(R, Y, F)
    if not cards:
        st.info("No standout patterns for this year.")
        return
    for row in range(0, len(cards), 5):
        cols = st.columns(5, gap="small")
        for c, card in zip(cols, cards[row:row + 5]):
            with c, st.container(border=True, height=318):
                st.markdown(f"<div class='colhead'>{card['icon']} {card['kind']}</div>"
                            f"<div style='font-weight:600;font-size:.95rem;line-height:1.2;height:2.4em;"
                            f"overflow:hidden'>{card['title']}</div>"
                            f"<div style='font-size:1.6rem;font-weight:600;margin-top:.1rem'>{card['big']}</div>"
                            f"<div style='font-size:.78rem;color:{INK2};height:2.3em;overflow:hidden'>{card['detail']}</div>",
                            unsafe_allow_html=True)
                sr = card["series"].astype(float)
                sr = sr[sr.index >= (INSIGHT_BASE if card["target"][0] in ("rev_src", "spend_type")
                                     or len(card["target"][1]) > 3 else YEARS[0])]
                hl = {INSIGHT_BASE, Y, *card["marks"]}
                ov = card.get("overlay")
                unit, sfx = unit_of(list(sr.values) + ([] if ov is None else list(ov.values)))
                is_bva = ov is not None
                fig = go.Figure(go.Bar(
                    x=sr.index, y=sr.values / unit, name="Actual" if is_bva else "Budget",
                    marker=dict(color=[BLUE if is_bva else DOWN if (x in card["marks"] and x > Y) else BLUE if x in hl
                                       else BLUE_LIGHT for x in sr.index], cornerradius=2),
                    hovertemplate="FY%{x} " + ("actual" if is_bva else "budget") + ": $%{y:,.2f}" + sfx + "<extra></extra>"))
                if is_bva:
                    fig.add_trace(go.Scatter(x=ov.index, y=ov.values / unit, mode="markers", name="Adopted",
                                             marker=dict(color=INK, size=9, symbol="line-ew-open", line=dict(width=3)),
                                             hovertemplate="FY%{x} adopted: $%{y:,.2f}" + sfx + "<extra></extra>"))
                style(fig, 92)
                fig.update_xaxes(showticklabels=True, tickfont=dict(color=INK2, size=9),
                                 dtick=1 if len(sr) <= 4 else 2 if len(sr) < 12 else 4)
                st.plotly_chart(fig, config=PLOTLY_CONFIG, width="stretch",
                                key=f"ins-{row}-{card['kind']}-{card['title'][:40]}-{Y}")
                st.button("Explore ›", key=f"go-{row}-{card['kind']}-{card['title'][:40]}", width="stretch",
                          on_click=open_target, args=card["target"])


# ---------------------------------------------------------------- layout: rail + main
rail, main = st.columns([0.045, 0.955], gap="small")
with rail, st.container(key="rail"):
    for p, spec in PAGES.items():
        st.button(spec["icon"], key=f"nav-{p}", help=spec["title"], on_click=goto_page, args=(p,),
                  type="primary" if ss.page == p else "secondary")

YEARS = _exec(f"SELECT DISTINCT fiscal_year FROM {VIEW} WHERE scenario = 'Budget' ORDER BY 1", {})[0]["fiscal_year"].astype(int).tolist()
ADJ = _exec(f"SELECT * FROM {ADJ_TABLE} ORDER BY 1", {})[0].set_index("fiscal_year")
LAST_ACTUAL = int(_exec(f"""
    SELECT max(fiscal_year) AS y FROM (
      SELECT fiscal_year, SUM(budget) FILTER (WHERE scenario = 'Actual') AS a, SUM(budget) FILTER (WHERE scenario = 'Budget') AS b
      FROM {VIEW} WHERE revenue_or_spending = 'Spending' AND {OPS} GROUP BY 1) WHERE a >= 0.9 * b""", {})[0]["y"].iloc[0])
FUND_TYPES = _exec(f"""SELECT fund_type FROM {VIEW} WHERE revenue_or_spending='Spending' AND {EXCLUDE['Spending']}
                       GROUP BY 1 HAVING SUM(budget) > 1e6 ORDER BY SUM(budget) DESC""", {})[0]["fund_type"].tolist()

with main:
    # ---- top bar: page title + report controls in one row
    page = ss.page
    exp_page = page if page in EXPLORERS else ss.last_explorer
    spec = PAGES[exp_page]
    t1, t2, t3, t4, t5 = st.columns([2.7, 2.8, 1.0, 1.7, 2.5])
    t1.markdown(f"### {PAGES[page]['title']}")
    ss.setdefault("dollars", "Nominal $")
    t5.segmented_control("Dollars", ["Nominal $", f"FY{LAST_ACTUAL} $", "$ / resident"], key="dollars",
                         label_visibility="collapsed",
                         help=f"Nominal, inflation-adjusted to FY{LAST_ACTUAL} dollars (Bay Area CPI), or inflation-adjusted "
                              "per resident (SF population). FY2027–28 use assumed 3% inflation and flat population.")
    dollars = ss.dollars or "Nominal $"
    RB = LAST_ACTUAL
    F = {int(y): (1.0 if dollars == "Nominal $" else ADJ.loc[RB, "cpi_fy"] / r.cpi_fy
                  / (1.0 if dollars != "$ / resident" else r.population)) for y, r in ADJ.iterrows()}
    t1.caption("SF adopted budget & actuals · " + ("DataSF snapshot" if SNAPSHOT else "live from Databricks SQL")
               + (f" · [Questions or ideas?]({FEEDBACK_URL})" if FEEDBACK_URL else "")
               + ("" if dollars == "Nominal $" else f" · {dollars} (inflation-adjusted)"))
    year = t2.select_slider("Fiscal year", YEARS, value=2027 if 2027 in YEARS else YEARS[-1],
                            label_visibility="collapsed")
    base_opts = [y for y in YEARS if y < year] or [year]
    base = t3.selectbox("vs", base_opts, index=0, label_visibility="collapsed",
                        format_func=lambda y: f"vs FY{y}", disabled=page == "insights",
                        help="Insights always compare against FY2019" if page == "insights" else None)
    fund_options = ["All funds"] + FUND_TYPES
    fund = t4.selectbox("Fund type", fund_options, key="fund", label_visibility="collapsed",
                        disabled=exp_page == "funds" or page == "insights", help="Report filter: limit every view to one fund type")
    if exp_page == "funds":
        fund = "All funds"

    side, LV = spec["side"], spec["levels"]
    path = ss.paths[exp_page]

    def where_for(prefix_len, budget_only=True):
        cl = ["revenue_or_spending = :side", EXCLUDE[side] if budget_only else BUCKET_EX[side]]
        pr = {"side": side}
        for i in range(prefix_len):
            cl.append(f"{LV[i][0]} = :p{i}")
            pr[f"p{i}"] = path[i]
        if fund != "All funds":
            cl.append("fund_type = :fund")
            pr["fund"] = fund
        return " AND ".join(cl), pr

    # Visible level window: the deepest N_COLS levels ending at the children of the selection.
    d = len(path)
    last = min(d, len(LV) - 1)
    first = max(0, last - (N_COLS - 1))
    visible = list(range(first, last + 1))
    pay_on = HAS_PAY and side == "Spending" and all(c in PAY_COLS for c, _ in LV[:d])
    pay_year = max(PAY_START, min(year, LAST_ACTUAL))
    pay_base = max(PAY_START, min(base, pay_year - 1))
    pay_col = pay_on and d == len(LV) and page in EXPLORERS   # deepest level selected → "Paid to" column
    if pay_col:
        visible = visible[-(N_COLS - 1):]

    specs = {}
    for i in visible:
        w, p = where_for(i)
        specs[f"col{i}"] = (f"""
            SELECT {LV[i][0]} AS member,
                   COALESCE(SUM(budget) FILTER (WHERE fiscal_year = :yr), 0)   AS now,
                   COALESCE(SUM(budget) FILTER (WHERE fiscal_year = :base), 0) AS base
            FROM {VIEW} WHERE {w} AND fiscal_year IN (:yr, :base)
            GROUP BY 1 HAVING now <> 0 OR base <> 0""", {**p, "yr": year, "base": base})
    w_node, p_node = where_for(d)
    specs["node"] = (f"""
        SELECT fiscal_year, SUM(budget) AS total,
               SUM(budget) FILTER (WHERE fund_type = 'General Fund') AS gf,
               SUM(budget) FILTER (WHERE bucket LIKE 'Labor%')       AS labor
        FROM {VIEW} WHERE {w_node} GROUP BY 1""", p_node)
    w_na, p_na = where_for(d, budget_only=False)
    specs["node_act"] = (f"""
        SELECT fiscal_year,
               SUM(budget) FILTER (WHERE scenario = 'Budget' AND {OPS})                     AS bud_op,
               SUM(budget) FILTER (WHERE scenario = 'Actual' AND {OPS})                     AS act_op,
               SUM(budget) FILTER (WHERE scenario = 'Actual' AND fund_category <> 'Unspecified') AS act_all
        FROM {VIEW} WHERE {w_na} AND fiscal_year <= :la GROUP BY 1""", {**p_na, "la": LAST_ACTUAL})
    w_city, p_city = where_for(0)
    specs["city"] = (f"""
        SELECT SUM(budget) FILTER (WHERE fiscal_year = :yr AND {EXCLUDE[side]})   AS now_d,
               SUM(budget) FILTER (WHERE fiscal_year = :yr)                       AS now_net,
               SUM(budget) FILTER (WHERE fiscal_year = :base)                     AS base_net
        FROM {VIEW} WHERE scenario = 'Budget' AND revenue_or_spending = :side AND fiscal_year IN (:yr, :base)""",
                     {"side": side, "yr": year, "base": base})
    # vendor payments for the selection (spending pages; actual payments, not budget)
    if pay_on and page in EXPLORERS + ["payees"]:
        pw = [f"{LV[i][0]} = :p{i}" for i in range(d)] + (["fund_type = :fund"] if fund != "All funds" else [])
        pp = {f"p{i}": path[i] for i in range(d)} | ({"fund": fund} if fund != "All funds" else {})
        pw_sql = " AND ".join(pw) or "TRUE"
        if page == "payees":
            specs["payees"] = (f"""
                SELECT vendor, bool_or(govt_unit) AS govt_unit, fiscal_year, SUM(paid) AS paid
                FROM payments WHERE {pw_sql} GROUP BY vendor, fiscal_year""", pp)
        else:
            specs["payees"] = (f"""
                SELECT vendor, bool_or(govt_unit) AS govt_unit,
                       COALESCE(SUM(paid) FILTER (WHERE fiscal_year = :py), 0) AS now,
                       COALESCE(SUM(paid) FILTER (WHERE fiscal_year = :pb), 0) AS base,
                       COUNT(*) OVER () AS n_payees, SUM(SUM(paid) FILTER (WHERE fiscal_year = :py)) OVER () AS total
                FROM payments WHERE {pw_sql} AND fiscal_year IN (:py, :pb)
                GROUP BY 1 HAVING now <> 0 ORDER BY now DESC LIMIT 12""", {**pp, "py": pay_year, "pb": pay_base})
            if pay_col:
                specs["paycol"] = (f"""
                    SELECT vendor AS member, bool_or(govt_unit) AS govt_unit,
                           COALESCE(SUM(paid) FILTER (WHERE fiscal_year = :py), 0) AS now,
                           COALESCE(SUM(paid) FILTER (WHERE fiscal_year = :pb), 0) AS base
                    FROM payments WHERE {pw_sql} AND fiscal_year IN (:py, :pb)
                    GROUP BY 1 HAVING now <> 0 ORDER BY now DESC LIMIT 300""", {**pp, "py": pay_year, "pb": pay_base})
    if page == "items":
        specs["items"] = (f"""
            SELECT org_group, dept, program, bucket, character, object, sub_object, fund_type, fund,
                   COALESCE(SUM(budget) FILTER (WHERE fiscal_year = :base), 0) AS base,
                   COALESCE(SUM(budget) FILTER (WHERE fiscal_year = :yr), 0)   AS now
            FROM {VIEW} WHERE {w_node} AND fiscal_year IN (:yr, :base)
            GROUP BY ALL HAVING base <> 0 OR now <> 0 ORDER BY abs(now) DESC LIMIT 5000""",
                          {**p_node, "yr": year, "base": base})
    if page == "insights":
        SP = f"revenue_or_spending = 'Spending' AND {EXCLUDE['Spending']} AND bucket <> 'Reserves & Other'"
        RV = f"revenue_or_spending = 'Revenue' AND {EXCLUDE['Revenue']}"
        specs = {
            "i_dept": (f"SELECT org_group, dept, fiscal_year, SUM(budget) AS budget FROM {VIEW} WHERE {SP} GROUP BY ALL", {}),
            "i_deptcat": (f"SELECT org_group, dept, bucket, fiscal_year, SUM(budget) AS budget FROM {VIEW} "
                          f"WHERE {SP} GROUP BY ALL", {}),
            "i_rev": (f"SELECT bucket, character, object, fiscal_year, SUM(budget) AS budget FROM {VIEW} "
                      f"WHERE {RV} GROUP BY ALL", {}),
            "i_spobj": (f"SELECT bucket, character, object, fiscal_year, SUM(budget) AS budget FROM {VIEW} "
                        f"WHERE {SP} GROUP BY ALL", {}),
            "i_deptobj": (f"SELECT org_group, dept, bucket, character, object, fiscal_year, SUM(budget) AS budget "
                          f"FROM {VIEW} WHERE {SP} AND fiscal_year >= :b0 GROUP BY ALL", {"b0": INSIGHT_BASE}),
            # budget vs actual, annual operating scope, last 3 closed years (dept × object)
            "i_bva": (f"""SELECT org_group, dept, bucket, character, object, fiscal_year,
                              SUM(budget) FILTER (WHERE scenario = 'Budget') AS bud,
                              SUM(budget) FILTER (WHERE scenario = 'Actual') AS act
                       FROM {VIEW} WHERE revenue_or_spending = 'Spending' AND {BUCKET_EX['Spending']} AND {OPS}
                         AND bucket <> 'Reserves & Other' AND fiscal_year BETWEEN :la - 2 AND :la GROUP BY ALL""",
                      {"la": LAST_ACTUAL}),
            # budget vs actual, all appropriated funds, by department
            "i_under": (f"""SELECT org_group, dept, fiscal_year,
                                SUM(budget) FILTER (WHERE scenario = 'Budget') AS bud,
                                SUM(budget) FILTER (WHERE scenario = 'Actual') AS act
                         FROM {VIEW} WHERE revenue_or_spending = 'Spending' AND {BUCKET_EX['Spending']}
                           AND fund_category <> 'Unspecified' AND bucket <> 'Reserves & Other'
                           AND fiscal_year BETWEEN :la - 2 AND :la GROUP BY ALL""", {"la": LAST_ACTUAL}),
        }
    if page == "payees":
        specs = {k: v for k, v in specs.items() if k == "payees"}
    if page == "home":
        specs = {}
        if HAS_PAY:
            specs["h_vendors"] = ("""SELECT vendor, SUM(paid) AS total FROM payments WHERE fiscal_year = :py
                                     GROUP BY 1 HAVING SUM(paid) > 0 ORDER BY 2 DESC""", {"py": pay_year})
            specs["h_hom"] = ("""SELECT vendor, SUM(paid) AS total FROM payments WHERE dept = :d AND fiscal_year = :py
                                 GROUP BY 1 HAVING SUM(paid) > 0 ORDER BY 2 DESC""", {"d": HOM, "py": pay_year})
    R = run_all(specs) if page != "about" and specs else {}

    # ---- breadcrumb (full path; window may hide early levels)
    with st.container(horizontal=True, gap="small", vertical_alignment="center", wrap=True, key="crumbs"):
      if page == "home":
        pass
      elif page != "insights":
        st.button(f"{spec['icon']} {spec['title']}", key="crumb-root", on_click=set_path, args=(exp_page, []),
                  disabled=not path, help="Back to the top of this view")
        for i, name in enumerate(path):
            st.button(f"› {short(name, 38)}", key=f"crumb-{i}", on_click=set_path, args=(exp_page, path[: i + 1]),
                      disabled=i == len(path) - 1, help=f"{LV[i][1]}: {name}")
      else:
        st.caption(f"Patterns found automatically in the {'data' if SNAPSHOT else 'live data'}: budget trends FY{INSIGHT_BASE} → FY{year}; "
                   f"budget vs actual FY{LAST_ACTUAL - 2}–FY{LAST_ACTUAL} (bars = actual, — = adopted). "
                   "Explore › opens the drill path.")

    # ================================================================ home
    if page == "home":
        render_home(R, year, pay_year)

    # ================================================================ insights
    elif page == "insights":
        render_insights(R, year, F)

    # ================================================================ explorer pages
    elif page in EXPLORERS:
        widths = []
        for _ in visible + (["pay"] if pay_col else []):
            widths += [3.1, 0.18]
        cols = st.columns(widths[:-1] + [3.6], gap="small")

        if pay_col:   # "Paid to" column: who received the money for the deepest selection
            jp = len(visible)
            cols[2 * jp - 1].markdown("<div class='arrow'>›</div>", unsafe_allow_html=True)
            with cols[2 * jp]:
                pdf = R.get("paycol", pd.DataFrame(columns=["member", "govt_unit", "now", "base"]))
                pdf = pdf.assign(now=pdf["now"] * F[pay_year], base=pdf["base"] * F[pay_base])
                st.markdown(f"<div class='colhead'>Paid to · {len(pdf)}{'+' if len(pdf) == 300 else ''} · FY{pay_year}</div>"
                            f"<div class='colsub' title='{path[-1]}'>in {short(path[-1], 40)}</div>",
                            unsafe_allow_html=True)
                if pdf.empty:
                    st.caption("No vendor payments recorded for this line. It may be paid through other City "
                               "departments (work orders) or payroll, which aren't vendor payments.")
                else:
                    with st.container(height=COL_H, border=False):
                        v = pdf.iloc[::-1]
                        unit, _ = unit_of(v["now"])
                        fig = go.Figure(go.Bar(
                            x=v["now"] / unit, y=[payee_label(m) for m in v["member"]],
                            orientation="h", customdata=[[m] for m in v["member"]],
                            marker=dict(color=bar_colors(v["member"], v["govt_unit"]), cornerradius=3),
                            text=[money(n) for n in v["now"]], textposition="outside", cliponaxis=False,
                            textfont=dict(color=INK2, size=10),
                            hovertext=[f"<b>{m}</b><br>Paid FY{pay_year}: {money(n)}<br>FY{pay_base}: {money(b)}"
                                       + ("<br>Government unit" if g else "") + "<br><i>Click for payment history</i>"
                                       for m, n, b, g in zip(v["member"], v["now"], v["base"], v["govt_unit"])],
                            hoverinfo="none"))
                        style(fig, max(min(COL_H - 12, 46 * len(v) + 20), 26 * len(v) + 20))
                        fig.update_xaxes(range=[0, v["now"].max() / unit * 1.45])
                        ev = st.plotly_chart(fig, config=PLOTLY_CONFIG, width="stretch",
                                             key=f"pc-{exp_page}-{'|'.join(path)}-{pay_year}-{fund}",
                                             on_select="rerun", selection_mode="points")
                        m = clicked(ev)
                        if m is not None:
                            ss.payee_search = m
                            goto_page("payees")
                            st.rerun()
                    flag_caption(list(pdf["member"]))
                    if pay_year != year:
                        st.caption(f"Actual payments in FY{pay_year}, the latest complete year.")

        for j, i in enumerate(visible):
            c = cols[2 * j]
            df = R[f"col{i}"]
            df = df.assign(now=df["now"] * F[year], base=df["base"] * F[base]).sort_values("now", ascending=False)
            sel = path[i] if i < d else None
            parent = path[i - 1] if i > 0 else ("All funds" if exp_page == "funds" else "San Francisco")
            with c:
                st.markdown(f"<div class='colhead'>{LV[i][1]} · {len(df)}</div>"
                            f"<div class='colsub' title='{parent}'>in {short(parent, 40)}</div>",
                            unsafe_allow_html=True)
                if df.empty:
                    st.caption("No amounts for this selection.")
                    continue
                with st.container(height=COL_H, border=False):
                    v = df.iloc[::-1]
                    unit, _ = unit_of(v["now"])
                    colors = [BAR if sel is None else BLUE if m == sel else BLUE_LIGHT for m in v["member"]]
                    chg = [(n / b - 1) if b > 0 else None for n, b in zip(v["now"], v["base"])]
                    flags = outlier_flags(v, LV[i][0], base)
                    fig = go.Figure(go.Bar(
                        x=v["now"] / unit, y=[short(m, 28) + f[0] for m, f in zip(v["member"], flags)], orientation="h",
                        marker=dict(color=colors, cornerradius=3), customdata=[[m] for m in v["member"]],
                        text=[money(n) + ("" if x is None else f"  {x:+.0%}" if abs(x) < 10 else f"  {n / b:.0f}x")
                              for n, b, x in zip(v["now"], v["base"], chg)], textposition="outside", cliponaxis=False,
                        textfont=dict(color=INK2, size=10),
                        hovertext=[f"<b>{m}</b><br>FY{year}: {money(n)}<br>FY{base}: {money(b)}"
                                   + (f"<br>Change: {x:+.0%}" if x is not None else "") + f[1]
                                   + ("<br><i>Click to see who was paid</i>" if i == len(LV) - 1 and pay_on
                                      and side == "Spending" else "" if i == len(LV) - 1 else "<br><i>Click to drill down</i>")
                                   for m, n, b, x, f in zip(v["member"], v["now"], v["base"], chg, flags)],
                        hoverinfo="none"))
                    style(fig, max(min(COL_H - 12, 46 * len(v) + 20), 26 * len(v) + 20))
                    lo, hi = min(v["now"].min() / unit, 0), max(v["now"].max() / unit, 0)
                    span = (hi - lo) or 1
                    # room for outside labels on both sides (negative bars label to the left of zero)
                    fig.update_xaxes(range=[lo - (0.9 * span if lo < 0 else 0), hi + 0.9 * span])
                    if sel is not None:
                        fig.update_yaxes(tickfont=dict(color=INK2))
                    ev = st.plotly_chart(fig, config=PLOTLY_CONFIG, width="stretch",
                                         key=f"c-{exp_page}-{i}-{'|'.join(path[:i])}-{year}-{base}-{fund}",
                                         on_select="rerun", selection_mode="points")
                    m = clicked(ev)
                    if m is not None and m != sel:
                        set_path(exp_page, path[:i] + [m])
                        st.rerun()
            if j < len(visible) - 1:
                cols[2 * j + 1].markdown("<div class='arrow'>›</div>", unsafe_allow_html=True)

        # ---- detail panel for the current selection
        with cols[-1]:
            node_name = path[-1] if path else ("All funds" if exp_page == "funds" else "San Francisco")
            node_level = LV[d - 1][1] if d else "Citywide"
            st.markdown(f"<div class='colhead'>{node_level}</div>"
                        f"<div style='font-weight:600;font-size:1.05rem;margin-bottom:.35rem'>{node_name}</div>", unsafe_allow_html=True)
            fs = pd.Series(F)
            nd = R["node"].set_index("fiscal_year").sort_index().fillna(0.0)
            nd = nd.mul(fs.reindex(nd.index).fillna(1.0), axis=0)
            na = R["node_act"].set_index("fiscal_year").sort_index().fillna(0.0)
            na = na.mul(fs.reindex(na.index).fillna(1.0), axis=0)
            now_v = nd["total"].get(year, 0.0)
            base_v = nd["total"].get(base, 0.0)
            cityk = R["city"].iloc[0].fillna(0).copy()
            cityk["now_d"] *= F[year]; cityk["now_net"] *= F[year]; cityk["base_net"] *= F[base]
            official = side == "Spending" and not path and fund == "All funds"
            head_now, head_base = (cityk.now_net, cityk.base_net) if official else (now_v, base_v)
            n_yrs = year - base
            cagr = (head_now / head_base) ** (1 / n_yrs) - 1 if head_base > 0 and head_now > 0 and n_yrs > 0 else None
            m1, m2 = st.columns(2)
            m1.metric(f"FY{year}", money(head_now),
                      f"{money(head_now - head_base)} vs FY{base}" if head_base else None,
                      help=("Official citywide total, net of interdepartmental transfers. Columns show direct "
                            f"spending ({money(now_v)}), which excludes transfers between funds."
                            if official else "Excludes transfers between funds."))
            m2.metric(f"Growth / yr since FY{base}", f"{cagr:.1%}" if cagr is not None else "—",
                      f"{head_now / head_base:.1f}x" if head_base > 0 else None, delta_color="off")
            m3, m4 = st.columns(2)
            m3.metric(f"Share of city {side.lower()}", f"{now_v / cityk.now_d:.1%}" if cityk.now_d else "—")
            if side == "Spending":
                lab = nd["labor"].get(year, 0.0)
                m4.metric("Labor share", f"{lab / now_v:.0%}" if now_v else "—", help="Salaries + benefits")
            else:
                gfv = nd["gf"].get(year, 0.0)
                m4.metric("General Fund share", f"{gfv / now_v:.0%}" if now_v else "—")
            # budget vs actual for the last closed year, annual operating funds (comparable scope)
            bo, ao = na["bud_op"].get(LAST_ACTUAL, 0.0), na["act_op"].get(LAST_ACTUAL, 0.0)
            m5, m6 = st.columns(2)
            m5.metric(f"FY{LAST_ACTUAL} actual vs adopted", f"{ao / bo - 1:+.0%}" if bo else "—",
                      f"{money(ao - bo)}" if bo else None, delta_color="inverse" if side == "Spending" else "normal",
                      help="Annual operating funds only, where a year's adopted budget and actuals are comparable. "
                           "Adopted = original budget; mid-year supplementals aren't in this data.")
            m6.metric(f"FY{LAST_ACTUAL} {'spent' if side == 'Spending' else 'collected'}", money(ao) if bo or ao else "—",
                      f"budget {money(bo)}" if bo else None, delta_color="off")

            # trend mini-chart: selected year dark, comparison year mid, others light
            tr = nd["total"].reindex(YEARS, fill_value=0)
            act = na["act_all"].reindex([y for y in YEARS if y <= LAST_ACTUAL]).dropna()
            act = act[act != 0]
            unit, sfx = unit_of(list(tr.values) + list(act.values))
            fig = go.Figure(go.Bar(
                x=tr.index, y=tr.values / unit, name="Adopted budget",
                marker=dict(color=[BLUE if y == year else BLUE_MID if y == base else BLUE_LIGHT for y in tr.index],
                            cornerradius=2),
                hovertemplate="FY%{x} budget: $%{y:,.2f}" + sfx + "<extra></extra>"))
            if len(act):
                fig.add_trace(go.Scatter(x=act.index, y=act.values / unit, mode="markers", name="Actual",
                                         marker=dict(color=INK, size=6, symbol="diamond"),
                                         hovertemplate="FY%{x} actual: $%{y:,.2f}" + sfx + "<extra></extra>"))
            style(fig, 170)
            fig.update_xaxes(showticklabels=True, tickfont=dict(color=INK2, size=10), dtick=4)
            fig.update_yaxes(showticklabels=True, tickfont=dict(color=INK2, size=10), gridcolor=GRID,
                             showgrid=True, tickprefix="$", ticksuffix=sfx)
            st.markdown(f"<div class='colhead'>Trend FY{YEARS[0]}–FY{YEARS[-1]} · bars = adopted, ◆ = actual</div>",
                        unsafe_allow_html=True)
            st.plotly_chart(fig, config=PLOTLY_CONFIG, width="stretch", key=f"trend-{exp_page}-{'|'.join(path)}")

            # movers among the children of the selection (click to drill)
            if d < len(LV):
                kids = R[f"col{d}"].assign(now=lambda x: x["now"] * F[year], base=lambda x: x["base"] * F[base])
                kids = kids.assign(change=lambda x: x["now"] - x["base"])
                kids = kids[kids["change"] != 0]
                if len(kids):
                    mv = pd.concat([kids.nlargest(4, "change"), kids.nsmallest(3, "change")])
                    mv = mv.drop_duplicates("member").sort_values("change")
                    unit, _ = unit_of(mv["change"])
                    st.markdown(f"<div class='colhead'>Biggest movers by {LV[d][1].lower()}, FY{base}→FY{year}</div>",
                                unsafe_allow_html=True)
                    fig = go.Figure(go.Bar(
                        x=mv["change"] / unit, y=[short(m, 26) for m in mv["member"]], orientation="h",
                        marker=dict(color=[UP if c >= 0 else DECREASE for c in mv["change"]], cornerradius=3),
                        customdata=[[m] for m in mv["member"]],
                        text=[("+" if c >= 0 else "") + money(c) for c in mv["change"]], textposition="outside",
                        cliponaxis=False, textfont=dict(color=INK2, size=10),
                        hovertext=[f"<b>{m}</b><br>Change: {money(c)}<br><i>Click to drill down</i>"
                                   for m, c in zip(mv["member"], mv["change"])], hoverinfo="none"))
                    style(fig, 40 + 26 * len(mv))
                    lo, hi = min(mv["change"].min() / unit, 0), max(mv["change"].max() / unit, 0)
                    pad = (hi - lo) * 0.35 or 1
                    fig.update_xaxes(range=[lo - (pad if lo < 0 else 0), hi + pad], zeroline=True,
                                     zerolinecolor=INK2)
                    ev = st.plotly_chart(fig, config=PLOTLY_CONFIG, width="stretch",
                                         key=f"mv-{exp_page}-{'|'.join(path)}-{year}-{base}-{fund}",
                                         on_select="rerun", selection_mode="points")
                    m = clicked(ev)
                    if m is not None:
                        set_path(exp_page, path + [m])
                        st.rerun()
            # who was paid: top payees from the City's vendor payments
            if "payees" in R and len(R["payees"]):
                pv = R["payees"].assign(now=lambda x: x["now"] * F[pay_year], base=lambda x: x["base"] * F[pay_base])
                tot, n_p = pv["total"].iloc[0] * F[pay_year], int(pv["n_payees"].iloc[0])
                pv = pv.iloc[::-1]
                unit, _ = unit_of(pv["now"])
                st.markdown(f"<div class='colhead'>Who was paid, FY{pay_year} · top {len(pv)} of {n_p:,} payees · "
                            f"{money(tot)} paid</div>", unsafe_allow_html=True)
                fig = go.Figure(go.Bar(
                    x=pv["now"] / unit, y=[payee_label(v, 30) for v in pv["vendor"]],
                    orientation="h", marker=dict(color=bar_colors(pv["vendor"], pv["govt_unit"]), cornerradius=3),
                    text=[money(v) for v in pv["now"]], textposition="outside", cliponaxis=False,
                    textfont=dict(color=INK2, size=10),
                    hovertext=[f"<b>{v}</b><br>FY{pay_year}: {money(n)} ({n / tot:.1%} of payments)<br>"
                               f"FY{pay_base}: {money(b)}" + ("<br>Government unit" if g else "")
                               for v, n, b, g in zip(pv["vendor"], pv["now"], pv["base"], pv["govt_unit"])],
                    hoverinfo="none"))
                style(fig, 40 + 24 * len(pv))
                fig.update_xaxes(range=[0, pv["now"].max() / unit * 1.35])
                st.plotly_chart(fig, config=PLOTLY_CONFIG, width="stretch",
                                key=f"pay-{exp_page}-{'|'.join(path)}-{pay_year}-{fund}")
                flag_caption(list(pv["vendor"])[::-1])
                st.button("All payees ›", key="to-payees", on_click=goto_page, args=("payees",), type="tertiary")
                if pay_year != year:
                    st.caption(f"Payments shown for FY{pay_year}, the latest complete year "
                               f"(payee detail starts FY{PAY_START}).")
            elif HAS_PAY and side == "Spending" and not pay_on:
                st.caption("Payee detail isn't available at this level.")
            if HOM in path and HAS_PAY:
                callout(HOM_CONTEXT)
            notes = []
            if any(c in ("bucket", "character", "object", "sub_object") for c, _ in LV[: d + 1]) and base < 2019 <= year:
                notes.append("Some names changed in FY2019; most are matched, a few older lines show separately.")
            if side == "Revenue" and "dept" in [c for c, _ in LV[:d]]:
                notes.append("Department revenue = revenue booked to it; General Fund tax support isn't allocated.")
            for n in notes:
                st.caption(n)

    # ================================================================ line items
    elif page == "items":
        sc1, sc2 = st.columns([4, 1])
        search = sc1.text_input("Filter", placeholder="Filter any column, e.g. overtime, Medi-Cal, landing",
                                label_visibility="collapsed")
        det = R["items"]
        det = det.assign(now=det["now"] * F[year], base=det["base"] * F[base])
        if search:
            mask = det.select_dtypes("object").apply(lambda c: c.str.contains(search, case=False, na=False)).any(axis=1)
            det = det[mask]
        det = det.assign(change=det["now"] - det["base"]).rename(columns={
            "org_group": "Service area", "dept": "Department", "program": "Program", "bucket": "Category",
            "character": "Type" if side == "Spending" else "Source", "object": "Object", "sub_object": "Sub-object",
            "fund_type": "Fund type", "fund": "Fund", "base": f"FY{base}", "now": f"FY{year}", "change": "Change"})
        sc2.download_button("Download CSV", det.to_csv(index=False).encode(), width="stretch",
                            file_name=f"sf_budget_{exp_page}_FY{base}_FY{year}.csv")
        mf = st.column_config.NumberColumn(format="$%,.0f")
        st.dataframe(det, width="stretch", height=640, hide_index=True,
                     column_config={f"FY{base}": mf, f"FY{year}": mf, "Change": mf})
        st.caption(f"{len(det):,} {side.lower()} line items (largest 5,000) for the selection in "
                   f"“{spec['title']}”. Change the selection there; this table follows it.")

    # ================================================================ payees
    elif page == "payees":
        sel_txt = " › ".join(path) if path else "all City spending"
        if "payees" not in R or R["payees"].empty:
            st.info("Payee detail covers spending only. Pick a spending selection in one of the spending views, "
                    "then come back here.")
        else:
            pw_ = R["payees"].assign(paid=lambda x: x["paid"] * x["fiscal_year"].map(F).fillna(1.0))
            wide = pw_.pivot_table(index=["vendor"], columns="fiscal_year", values="paid", aggfunc="sum").fillna(0.0)
            gov = pw_.groupby("vendor")["govt_unit"].any()
            yrs = [y for y in sorted(wide.columns) if y <= LAST_ACTUAL] or sorted(wide.columns)
            ylast = pay_year if pay_year in yrs else yrs[-1]
            wide = wide[yrs].sort_values(ylast, ascending=False)
            vals = wide.copy()                                   # numeric, by year (for cards)
            wide.columns = [f"FY{y}" for y in yrs]
            wide.insert(0, "Government unit", gov.reindex(wide.index).map({True: "Yes", False: ""}))
            wide.insert(1, "Controller oversight (FY25)", [oversight_badge(v) for v in wide.index])
            wide = wide.reset_index().rename(columns={"vendor": "Payee"})
            if "_pending_payee" in ss:
                ss.payee_search = ss.pop("_pending_payee")
            sc1, sc2 = st.columns([4, 1])
            search = sc1.text_input("Filter payees", placeholder="Search payees by name, e.g. Tenderloin, Kaiser, Shelter",
                                    key="payee_search", label_visibility="collapsed")
            if search:
                wide = wide[wide["Payee"].str.contains(search, case=False, na=False, regex=False)]
            sc2.download_button("Download CSV", wide.to_csv(index=False).encode(), width="stretch",
                                file_name="sf_payees.csv")
            exact = [v for v in wide["Payee"] if search and v.lower() == search.strip().lower()]
            one = exact[0] if exact else (wide["Payee"].iloc[0] if len(wide) == 1 else None)
            if one:
                st.button("‹ All payees", key="back-to-grid", type="tertiary",
                          on_click=lambda: ss.__setitem__("_pending_payee", ""))
                render_payee_profile(one)
            else:
                render_payee_grid(vals.loc[wide["Payee"]], gov, yrs, ylast, sel_txt)
            with st.expander("Full table: every payee, every year" if not one else "Payment history by year",
                             expanded=bool(one)):
                mf = st.column_config.NumberColumn(format="$%,.0f")
                ev = st.dataframe(wide.style.apply(_tint_oversight, subset=["Controller oversight (FY25)"]).format(
                                      {c: "${:,.0f}" for c in wide.columns if c.startswith("FY")}),
                                  width="stretch", height=200 if one else 520, hide_index=True,
                                  column_config={c: mf for c in wide.columns if c.startswith("FY")},
                                  on_select="rerun", selection_mode="single-row", key=f"payee-table-{search}")
                rows = getattr(getattr(ev, "selection", None), "rows", None) or []
                if rows and wide["Payee"].iloc[rows[0]] != one:
                    ss._pending_payee = wide["Payee"].iloc[rows[0]]
                    st.rerun()
            st.caption(f"Payees for {sel_txt}"
                       + (f" ({fund})" if fund != "All funds" else "")
                       + f". Actual payments FY{PAY_START}–FY{LAST_ACTUAL} from the Controller's vendor payments "
                         "(DataSF n9pm-xkyq). Payments between City departments (work orders) and payroll "
                         "aren't vendor payments, so totals are lower than spending. ⚑ / 'Controller oversight' = the payee had a "
                         "Controller corrective-action tier or unresolved findings in FY25 citywide nonprofit monitoring "
                         f"([report]({FLAG_SRC})). Change the selection in "
                         f"“{spec['title']}”; this page follows it.")

    # ================================================================ about / queries
    else:
        a1, a2 = st.columns([2, 3])
        with a1:
            st.markdown(("""
**Source:** DataSF *Budget* (xdgd-c79v), adopted budget FY2010–FY2028, plus actuals.
This public copy runs on a snapshot of that data (refreshed each budget cycle); the queries
below run in DuckDB against it.

**Who was paid** comes from the Controller's *Vendor Payments* (DataSF n9pm-xkyq), FY2019 onward:
actual payments to vendors, nonprofits and other governments, matched to the same departments and accounts.
""" if SNAPSHOT else """
**Source:** DataSF *Budget* (xdgd-c79v), adopted budget FY2010–FY2028, in `workspace.sf_budget`.
Every view queries the SQL warehouse live; repeats within 5 minutes reuse results.
""") + (f"\n**Questions, errors or feature requests:** [open an issue or discussion]({FEEDBACK_URL}).\n" if FEEDBACK_URL else "") + """

**How to read it**
- Columns show **direct** amounts: transfers between funds are excluded because they were booked
  inconsistently across years. The citywide spending headline is the **official net** total.
- **Program** detail exists only through FY2018; since FY2019 it's just Operating/Capital/etc.,
  so it isn't a drill level here (it's in the line items).
- The FY2019 financial-system migration renamed many types/objects and fund types. Names are
  standardized where they match; a few older lines still appear separately.
- Department-level revenue is only revenue booked to that department; General Fund taxes
  aren't allocated to departments.
""")
        with a2:
            st.markdown(f"**Queries behind the last {PAGES[ss.last_explorer]['title'].lower()} view**")
            with st.container(height=600, border=False):
                for label, stmt, p, secs, cached in ss.query_log:
                    st.markdown(f"`{label}` · {secs:.2f}s" + (" · cache" if cached else ""))
                    st.code(stmt + (f"\n-- params: {p}" if p else ""), language="sql")
