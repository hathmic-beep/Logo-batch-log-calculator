import math, os, sys, io, zipfile, pandas as pd, streamlit as st
from pathlib import Path
from datetime import datetime

st.set_page_config(page_title="Alcamine – BOM & Batch Calculator", page_icon="🧪", layout="wide")

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
LOGO_PATH = DATA_DIR / "logo.png"

if LOGO_PATH.exists():
    st.image(str(LOGO_PATH), width=160)
st.title("Alcamine – BOM & Batch Calculator")

with st.expander("🔧 Debug Info"):
    st.write("Python:", sys.version)
    st.write("App dir:", str(BASE_DIR))
    st.write("Files in data/:", sorted([p.name for p in DATA_DIR.glob("*")]))

SKU_MASTER = DATA_DIR / "sku_master.csv"
FORM_LIB   = DATA_DIR / "formulation_library.csv"
PACK_LIB   = DATA_DIR / "packaging_library.csv"
ROUND_LIB  = DATA_DIR / "supplier_rounding.csv"

def read_csv_strict(path: Path, required_cols: list[str]) -> pd.DataFrame:
    if not path.exists():
        st.error(f"Missing file: `{path.name}` in /data.")
        return pd.DataFrame()
    try:
        df = pd.read_csv(path)
    except Exception as e:
        st.error(f"Failed to read `{path.name}` → {e}")
        return pd.DataFrame()
    missing = [c for c in required_cols if c not in df.columns]
    if missing:
        st.error(f"`{path.name}` missing columns: {missing}. Present: {list(df.columns)}")
        return pd.DataFrame()
    return df

def to_base(qty, uom):
    u = (str(uom) if uom is not None else "").lower()
    if u == "mg": return qty/1000.0, "g"
    if u == "g":  return qty, "g"
    if u == "kg": return qty*1000.0, "g"
    if u == "ml": return qty, "ml"
    if u == "l":  return qty*1000.0, "ml"
    return qty, u

def cost_to_base(cost, cuom, base_uom):
    cu = (str(cuom) if cuom is not None else "").lower()
    if base_uom == "g":
        if cu == "mg": return cost*1000.0
        if cu == "g":  return cost
        if cu == "kg": return cost/1000.0
    if base_uom == "ml":
        if cu == "ml": return cost
        if cu == "l":  return cost/1000.0
    return cost

def apply_rounding(comp, qty_base, base_uom, round_df):
    if round_df is None or round_df.empty: return qty_base
    r = round_df[round_df["Component"].astype(str)==str(comp)]
    if r.empty: return qty_base
    r = r.iloc[0]
    try:
        step = float(r.get("Rounding_Step", 0.0) or 0.0)
    except Exception:
        step = 0.0
    ru = str(r.get("Rounding_UoM","None")).lower()
    if step<=0 or ru=="none": return qty_base
    mass = {"mg":1/1000.0,"g":1.0,"kg":1000.0}
    vol  = {"ml":1.0,"l":1000.0}
    if base_uom=="g" and ru in mass:
        units = qty_base / mass[ru]
        import math as _m
        return (_m.ceil(units/step)*step) * mass[ru]
    if base_uom=="ml" and ru in vol:
        units = qty_base / vol[ru]
        import math as _m
        return (_m.ceil(units/step)*step) * vol[ru]
    return qty_base

def try_log_to_google_sheets(batch_name, run_dt, summary_dict):
    try:
        import gspread
        from google.oauth2.service_account import Credentials
        svc_info = st.secrets["gcp_service_account"]
        sheet_id = st.secrets["SHEET_ID"]
        scopes = ["https://www.googleapis.com/auth/spreadsheets"]
        creds = Credentials.from_service_account_info(svc_info, scopes=scopes)
        gc = gspread.authorize(creds)
        sh = gc.open_by_key(sheet_id)
        ws = sh.sheet1
        ws.append_row([
            run_dt.isoformat(timespec="seconds"),
            batch_name,
            summary_dict.get("sku",""),
            summary_dict.get("packs",0),
            summary_dict.get("units_per_pack",0),
            summary_dict.get("total_units",0),
            summary_dict.get("rm_cost",0.0),
            summary_dict.get("pk_cost",0.0),
            summary_dict.get("total",0.0),
        ], value_input_option="USER_ENTERED")
        return True, "Logged to Google Sheets."
    except Exception as e:
        return False, f"Google Sheets logging not configured or failed: {e}"

sku_df  = read_csv_strict(SKU_MASTER,  ["SKU","Product_Name","Units_Per_Pack","Dosage_Form"])
form_df = read_csv_strict(FORM_LIB,    ["SKU","Component","Per_Unit_Qty","Per_Unit_UoM","Cost_Per_UoM","Cost_UoM"])
pack_df = read_csv_strict(PACK_LIB,    ["SKU","Component","Per_Pack_Qty","Cost_Per_Unit"])
round_df= read_csv_strict(ROUND_LIB,   ["Component","BaseUoM","Rounding_UoM","Rounding_Step"])

st.sidebar.header("Batch Parameters")
batch_name = st.sidebar.text_input("Batch Name", placeholder="e.g., ALC-REBOOT-01 / Lot 2411-A")
sku_sel = st.sidebar.selectbox("Select SKU", sku_df["SKU"].dropna().astype(str).tolist() if not sku_df.empty else [])
packs = st.sidebar.number_input("Packs to Produce", min_value=1, value=100, step=10)
default_pack = int(sku_df.loc[sku_df["SKU"].astype(str)==str(sku_sel),"Units_Per_Pack"].iloc[0]) if not sku_df.empty and sku_sel else 60
override = st.sidebar.checkbox("Override pack size?", value=False)
units_per_pack = st.sidebar.number_input("Units per Pack", min_value=1, value=default_pack, step=1, disabled=not override)
loss = st.sidebar.number_input("Process Loss %", min_value=0.0, value=2.0, step=0.1)
over = st.sidebar.number_input("Overage %", min_value=0.0, value=1.0, step=0.1)
yield_pct = st.sidebar.number_input("Process Yield % (recovery)", min_value=1.0, value=98.0, step=0.1)

if sku_sel:
    prod_name = sku_df.loc[sku_df["SKU"].astype(str)==str(sku_sel),"Product_Name"].iloc[0]
    dosage = sku_df.loc[sku_df["SKU"].astype(str)==str(sku_sel),"Dosage_Form"].iloc[0]
    st.caption(f"{prod_name} · {dosage}")

units_eff = units_per_pack if override else default_pack
total_units = packs * units_eff
st.markdown(f"**SKU:** `{sku_sel}` · **Batch:** `{batch_name or '(unnamed)'}` · **Packs:** {packs} · **Units/Pack:** {units_eff} → **Total Units:** {total_units}")

f = form_df[form_df["SKU"].astype(str)==str(sku_sel)].copy() if sku_sel else pd.DataFrame()
p = pack_df[pack_df["SKU"].astype(str)==str(sku_sel)].copy() if sku_sel else pd.DataFrame()

rm = pd.DataFrame()
rm_cost = pk_cost = total = 0.0

if not f.empty:
    gross = (1+loss/100.0)*(1+over/100.0)
    yf = 1/(yield_pct/100.0)
    mult = total_units * gross * yf
    rows_rm = []
    for _, r in f.iterrows():
        per_unit_qty = float(r["Per_Unit_Qty"])
        per_unit_uom = r["Per_Unit_UoM"]
        per_base, base_uom = to_base(per_unit_qty, per_unit_uom)
        total_base = per_base * mult
        procure = apply_rounding(r["Component"], total_base, base_uom, round_df)
        cost_per = float(cost_to_base(float(r["Cost_Per_UoM"]), r["Cost_UoM"], base_uom))
        rows_rm.append({
            "Component": r["Component"],
            "BaseUoM": base_uom,
            "PerUnit_Base": per_base,
            "Total_Base": total_base,
            "Procure_Base": procure,
            "Cost_per_BaseUoM": cost_per,
            "Material_Cost": procure * cost_per
        })
    rm = pd.DataFrame(rows_rm)
    rm_cost = float(pd.to_numeric(rm["Material_Cost"], errors="coerce").fillna(0).sum())

if not p.empty:
    p["Total_Qty"] = pd.to_numeric(p["Per_Pack_Qty"], errors="coerce").fillna(0) * packs
    p["Packaging_Cost"] = pd.to_numeric(p["Total_Qty"], errors="coerce").fillna(0) * pd.to_numeric(p["Cost_Per_Unit"], errors="coerce").fillna(0)
    pk_cost = float(pd.to_numeric(p["Packaging_Cost"], errors="coerce").fillna(0).sum())

total = rm_cost + pk_cost

st.subheader("📦 Raw Materials (BOM)")
st.dataframe(rm, use_container_width=True)
st.subheader("🧰 Packaging (BOM)")
st.dataframe(p[["Component","Per_Pack_Qty","Total_Qty","Cost_Per_Unit","Packaging_Cost"]] if not p.empty else p, use_container_width=True)
st.subheader("💰 Summary")
summary_df = pd.DataFrame([{
    "Batch Name": batch_name,
    "SKU": sku_sel,
    "Packs": packs,
    "Units per Pack": units_eff,
    "Total Units": total_units,
    "RM Cost": rm_cost,
    "PK Cost": pk_cost,
    "Total": total
}])
st.dataframe(summary_df, use_container_width=True)

def make_zip_packet():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        meta = f"Batch: {batch_name or ''}\nSKU: {sku_sel}\nDate: {datetime.now().isoformat(timespec='seconds')}\nPacks: {packs}\nUnits/Pack: {units_eff}\nTotal Units: {total_units}\nRM Cost: {rm_cost}\nPK Cost: {pk_cost}\nTotal: {total}\n"
        z.writestr("README_BATCH.txt", meta)
        if not rm.empty: z.writestr(f"{sku_sel}_RM_BOM.csv", rm.to_csv(index=False))
        if not p.empty:  z.writestr(f"{sku_sel}_PK_BOM.csv", p.to_csv(index=False))
        z.writestr(f"{sku_sel}_SUMMARY.csv", summary_df.to_csv(index=False))
    buf.seek(0)
    return buf

zip_bytes = make_zip_packet()
st.download_button("⬇️ Download Batch Packet (ZIP)", data=zip_bytes, file_name=f"{sku_sel}_{(batch_name or 'batch').replace(' ','_')}.zip", mime="application/zip")

from datetime import datetime
if st.button("🗂 Log Batch Name + Date Online"):
    run_dt = datetime.now()
    ok, msg = try_log_to_google_sheets(batch_name or "", run_dt, {
        "sku": sku_sel, "packs": packs, "units_per_pack": units_eff, "total_units": total_units,
        "rm_cost": rm_cost, "pk_cost": pk_cost, "total": total
    })
    if ok: st.success(msg)
    else:  st.warning(msg)

# View/Replace & Logo tabs
st.markdown("---")
tabs = st.tabs(["📚 View Library", "♻️ Replace Library", "🖼 Logo"])
with tabs[0]:
    st.subheader("SKU Master")
    st.dataframe(pd.read_csv(SKU_MASTER), use_container_width=True)
    st.subheader("Formulation Library (per unit)")
    st.dataframe(pd.read_csv(FORM_LIB), use_container_width=True)
    st.subheader("Packaging Library (per pack)")
    st.dataframe(pd.read_csv(PACK_LIB), use_container_width=True)
    st.subheader("Supplier Rounding")
    st.dataframe(pd.read_csv(ROUND_LIB), use_container_width=True)

with tabs[1]:
    st.write("Upload CSVs to overwrite files in `data/`.")
    up_sku  = st.file_uploader("sku_master.csv", type=["csv"], key="sku_up")
    up_form = st.file_uploader("formulation_library.csv", type=["csv"], key="form_up")
    up_pack = st.file_uploader("packaging_library.csv", type=["csv"], key="pack_up")
    up_round= st.file_uploader("supplier_rounding.csv", type=["csv"], key="round_up")
    if st.button("Replace Selected CSVs", key="replace_btn"):
        msgs = []
        def save(uploaded, dest):
            if uploaded:
                dest.write_bytes(uploaded.read())
                return f"Replaced {dest.name}"
        for pair in [(up_sku,SKU_MASTER),(up_form,FORM_LIB),(up_pack,PACK_LIB),(up_round,ROUND_LIB)]:
            m = save(*pair)
            if m: msgs.append(m)
        if msgs: st.success("; ".join(msgs))
        else: st.info("No files selected.")
        st.warning("Click 'Rerun' to reload data.")

with tabs[2]:
    st.write("Upload a PNG logo. It will be stored at `data/logo.png`.")
    up_logo = st.file_uploader("logo.png", type=["png"], key="logo_up")
    if st.button("Save Logo", key="logo_btn"):
        if up_logo:
            (DATA_DIR / "logo.png").write_bytes(up_logo.read())
            st.success("Logo saved. Rerun to display it.")
        else:
            st.info("No file selected.")
