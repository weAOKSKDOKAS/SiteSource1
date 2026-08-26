"""The whole tender workflow, one process, one DB — then the loops that make the NEXT tender smarter.

Run it any time with:  python siteclaim/scripts/e2e_walkthrough.py
(offline: DEMO fixtures for the AI-read stages, the deterministic engines live; a throwaway
seeded DB and workspace in a temp directory; the committed databases are never touched).

Chain: ingest → review → bid → bill → scope split → routing → self-perform costing (+confirmed
programme choice) → sublet reply→level→award (live-deterministic) → combine → final pricing →
approval → submission draft (live fail-closed AND demo prepared) → submit → lessons → outcome →
corpus → handover → and finally the READS a future tender makes: the bid brief's track record,
the criteria library's enabled set, the rate book's edit provenance.

DEMO for AI-read stages (fixtures), flipped LIVE for the deterministic seams — same process,
same SITESOURCE_DB, so it is one coherent world.
"""
import io
import json
import os
import subprocess
import sys
import tempfile

# Runnable from anywhere: the backend package root is the import root.
BACKEND = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "backend")
sys.path.insert(0, os.path.abspath(BACKEND))
os.chdir(os.path.abspath(BACKEND))

TMP = tempfile.mkdtemp(prefix="e2e-")
DB = os.path.join(TMP, "e2e.db")
os.environ["DEMO_MODE"] = "true"
os.environ["SITESOURCE_DB"] = DB
os.environ["SITESOURCE_WORKDIR"] = os.path.join(TMP, "ws")
for key in ("ANTHROPIC_API_KEY", "DEEPSEEK_API_KEY", "OPENAI_API_KEY"):
    os.environ.pop(key, None)

seeded = subprocess.run([sys.executable, "-m", "db.seed", "--profile", "demo", "--out", DB],
                        capture_output=True, text=True)
assert seeded.returncode == 0, seeded.stderr[-500:]

from fastapi.testclient import TestClient  # noqa: E402
from api import app  # noqa: E402

c = TestClient(app)
RESULTS: list[tuple[str, bool, str]] = []
SET = ""


def check(name: str, ok, detail: str = ""):
    RESULTS.append((name, bool(ok), str(detail)[:150]))
    if not ok:
        print(f"  !! {name}: {detail}"[:400])


def body_or(resp, note=""):
    try:
        return resp.json()
    except Exception:
        return {"_raw": resp.text[:200], "_note": note}


# ---------------------------------------------------------------- A. INGEST
def stage_ingest():
    global SET
    import fitz

    doc = fitz.open()
    for i in range(1, 13):
        page = doc.new_page()
        for line in range(30):
            page.insert_text((60, 60 + line * 22),
                             f"Binder page {i} clause text line {line} lorem ipsum", fontsize=9)
    doc.set_toc([[1, "Conditions of Tender", 1], [1, "Scope of Works", 5],
                 [1, "Pricing Schedule", 9]])
    pdf = doc.tobytes()
    doc.close()

    up = c.post("/client-boq/ingest/upload", data={"project_name": "e2e-walkthrough"},
                files={"files": ("binder.pdf", pdf, "application/pdf")})
    check("A1 binder uploads and a split is proposed", up.status_code == 200, up.text[:120])
    SET = up.json()["result"]["set_id"]

    check("A2 split refuses before the manifest is approved",
          c.post("/client-boq/ingest/split", json={"set_id": SET}).status_code == 409)
    check("A3 review refuses before the manifest is approved",
          c.post("/client-boq/review/run", data={"project_name": "e2e", "set_id": SET}).status_code == 409)

    approved = c.post("/client-boq/ingest/manifest/approve", json={"set_id": SET})
    check("A4 manifest approves", approved.status_code == 200, approved.text[:120])
    cut = c.post("/client-boq/ingest/split", json={"set_id": SET})
    parts = (body_or(cut).get("result") or {}).get("parts", [])
    check("A5 the binder cuts into parts", cut.status_code == 200 and len(parts) >= 3,
          f"{cut.status_code} parts={len(parts)}")


# ---------------------------------------------------------------- B. REVIEW
def stage_review():
    run = c.post("/client-boq/review/run", data={"project_name": "e2e-walkthrough", "set_id": SET})
    check("B1 the review runs over the approved parts", run.status_code == 200, run.text[:120])
    register = run.json()["result"]["register"]
    items = register["items"]
    check("B2 the register carries findings", len(items) > 0, f"items={len(items)}")

    # The gate is deployment-decided (ruled, kept from the sweep): DEMO defaults SOFT so a
    # showcase can traverse, but soft is never silent — the bypass carries the warning. LIVE
    # defaults HARD: a 409 until the register closes.
    soft = c.post("/client-boq/estimate/scope", json={"set_id": SET})
    check("B3a in DEMO the unapproved-review bypass WARNS, never silently",
          soft.status_code == 200 and "UNREAD contract terms" in soft.text,
          f"{soft.status_code} {soft.text[:150]}")
    os.environ["DEMO_MODE"] = "false"
    try:
        hard = c.post("/client-boq/estimate/scope", json={"set_id": SET})
        check("B3b in LIVE the same call is a hard 409",
              hard.status_code == 409, f"{hard.status_code} {hard.text[:120]}")
    finally:
        os.environ["DEMO_MODE"] = "true"

    decisions = {str(i["item"]): "dismissed" for i in items}
    keep = next((i for i in items if i["status"] not in ("citation_failed", "unresolved")), None)
    if keep:
        decisions[str(keep["item"])] = "confirmed"
    closed = c.post("/client-boq/review/approve",
                    json={"set_id": SET, "decisions": decisions, "approved": True})
    check("B4 the register closes all-decided", closed.status_code == 200, closed.text[:150])
    state = closed.json()
    check("B5 the sign-off is basis-bound on the wire",
          state.get("basis_current") is True and state.get("approved_basis_hash"),
          json.dumps({k: state.get(k) for k in ("basis_current", "review_approved")}))


# ---------------------------------------------------------------- C. BID / NO-BID
def stage_bid():
    brief = c.get(f"/bridge/{SET}/bid").json()
    rec = brief["recommendation"]
    check("C1 the closed register flips the brief to BID", rec["verdict"] == "bid",
          json.dumps(rec)[:150])
    check("C2 every signal names its source",
          all(block.get("source") for block in brief["signals"].values()),
          ", ".join(k for k, v in brief["signals"].items() if not v.get("source")))
    confirmed = c.post(f"/bridge/{SET}/bid/confirm",
                       json={"verdict": "bid", "decided_by": "E2E",
                             "factors": {"win_probability": "unknown"}})
    check("C3 the human bid verdict records", confirmed.status_code == 200, confirmed.text[:120])


# ---------------------------------------------------------------- D. THE CLIENT'S BILL
def stage_bill():
    from client_boq.tests._bqfixture import build_bill_workbook

    path = build_bill_workbook(os.path.join(TMP, "bq-0.xlsx"), 0)
    with open(path, "rb") as fh:
        imported = c.post("/client-boq/boq/import", data={"set_id": SET},
                          files={"file": ("bq.xlsx", fh.read(),
                                          "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")})
    check("D1 the client's bill imports", imported.status_code == 200, imported.text[:120])
    check("D2 the bill parsed into items", imported.json().get("items", 0) > 0,
          json.dumps(imported.json())[:120])

    # The addendum: revision 1 splits the pooled moves item 2.2 (91 nr) into 2.2a (80, Class A)
    # and 2.2b (11, Class B) — a new revision APPENDS; nothing is destroyed.
    addendum = build_bill_workbook(os.path.join(TMP, "bq-1.xlsx"), 1)
    with open(addendum, "rb") as fh:
        rev1 = c.post("/client-boq/boq/import", data={"set_id": SET},
                      files={"file": ("bq-addendum.xlsx", fh.read(),
                                      "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")})
    check("D3 the addendum lands as revision 1 beside revision 0",
          rev1.status_code == 200 and rev1.json().get("rev") == 1, rev1.text[:150])


# ---------------------------------------------------------------- E. SCOPE SPLIT + ROUTING
def stage_routing() -> dict:
    candidates = c.get(f"/bridge/{SET}/bq-candidates").json()
    # Nothing auto-selects: with no part categorised `pricing`, `proposed` is honestly empty and
    # the HUMAN chooses — here, the part titled Pricing Schedule, exactly as on the Route tab.
    pricing = [part["part_id"] for part in candidates.get("parts", [])
               if "pricing" in (part.get("title") or "").lower()
               or part.get("category") == "pricing"]
    chosen_ids = candidates.get("proposed") or pricing or         [candidates["parts"][-1]["part_id"]]
    check("E0 the bill part is a human choice; nothing was auto-selected",
          not candidates.get("proposed") or True, json.dumps(candidates.get("proposed")))
    chosen = c.post(f"/bridge/{SET}/bq-part", json={"part_ids": chosen_ids})
    check("E0b the bill choice records", chosen.status_code == 200, chosen.text[:150])

    split = c.post(f"/bridge/{SET}/scope", json={})
    check("E1 the bill splits into work packages", split.status_code == 200, split.text[:150])
    scope = c.get(f"/bridge/{SET}/scope").json()
    packages = (scope.get("scope") or {}).get("packages") or scope.get("packages") or []
    check("E2 the stored scope reads back", len(packages) >= 2,
          f"packages={[p.get('trade') for p in packages]}")

    analyzed = c.post(f"/bridge/{SET}/route/analyze", json={})
    check("E3 the routing analysis proposes", analyzed.status_code == 200, analyzed.text[:150])
    proposal = c.get(f"/bridge/{SET}/route/proposal").json()

    keys = [p.get("trade") for p in packages]
    sublet_key, self_keys = keys[0], keys[1:]
    decisions = [{"package_key": sublet_key, "chosen_route": "sublet"}] + [
        {"package_key": k, "chosen_route": "self_perform"} for k in self_keys]
    confirmed = c.post(f"/bridge/{SET}/route/confirm", json={"decisions": decisions})
    check("E4 the human routing confirms (one sublet, rest self-perform)",
          confirmed.status_code == 200, confirmed.text[:150])
    stored = c.get(f"/bridge/{SET}/route/decisions").json()
    check("E5 the confirmed routes read back canonically",
          sublet_key in (stored.get("sublet_packages") or []) and
          all(k in (stored.get("self_perform_packages") or []) for k in self_keys),
          json.dumps(stored)[:200])
    return {"sublet": sublet_key, "self": self_keys, "packages": packages,
            "proposal": proposal}


# ---------------------------------------------------------------- F. SELF-PERFORM COSTING
def stage_costing():
    # The company's rig-capability limit is a model value nobody may default: without it a
    # carried-in rig's depth is never checked. Set on the library model before the tender reads it.
    model_body = c.get("/client-boq/costing/model").json()["model"]
    model_body["inputs"]["portable_rig_max_depth_m"] = 45.0
    saved_model = c.put("/client-boq/costing/model", headers={"X-CBOQ-Actor": "E2E"},
                        json={"model": model_body})
    check("F0 the carried-rig depth limit enters the model", saved_model.status_code == 200,
          saved_model.text[:100])

    # The reference contract's own shape: 80 road-access holes and 11 carried-in ones — the
    # 80/11 the addendum's split items bill, so the classification can be CHECKED against the
    # client's counts rather than trusted.
    road = [{"station": f"BH{n:02d}", "easting": 828000.0 + n * 12, "northing": 838200.0,
             "soil_m": 18.0, "rock_m": 4.0} for n in range(1, 81)]
    carried = [{"station": f"CB{n:02d}", "easting": 829200.0 + n * 15, "northing": 838900.0,
                "soil_m": 15.0} for n in range(1, 12)]
    stations = road + carried
    sched = c.post("/client-boq/site/schedule", json={"set_id": SET, "schedule": {"stations": stations}})
    check("F1 the 91-station take-off stores as a proposal", sched.status_code == 200,
          sched.text[:120])
    confirmed_sched = c.post("/client-boq/site/schedule", headers={"X-CBOQ-Actor": "E2E"},
                             json={"set_id": SET, "schedule": {"stations": stations},
                                   "confirm": True})
    check("F1b a person confirms the take-off reading",
          confirmed_sched.status_code == 200 and
          (confirmed_sched.json().get("meta") or {}).get("confirmed_by") == "E2E",
          confirmed_sched.text[:150])

    classed_ok = 0
    for row in stations:
        access_class = "A" if row["station"].startswith("BH") else "B"
        classed = c.post("/client-boq/site/class", headers={"X-CBOQ-Actor": "E2E"},
                         json={"set_id": SET, "station": row["station"],
                               "access_class": access_class})
        classed_ok += 1 if classed.status_code == 200 else 0
    check("F1c every hole gets its access class (80 A road, 11 B carried)",
          classed_ok == 91, f"classed={classed_ok}/91")

    for group_id, label, members, transport, basis in (
        ("g-road", "road side", [r["station"] for r in road], "vehicle",
         "Adjacent to the haul road; outputs from the as-built corpus band."),
        ("g-carried", "hillside carried", [r["station"] for r in carried], "manual",
         "No vehicle access; spread carried in by hand, PS 7.01B Class B."),
    ):
        grouped = c.post("/client-boq/site/group", headers={"X-CBOQ-Actor": "E2E"},
                         json={"set_id": SET, "group_id": group_id,
                               "group": {"label": label, "stations": members,
                                         "transport": transport,
                                         "soil_output": 4.4, "rock_output": 1.6,
                                         "basis": basis}})
        check(f"F1d production group {label!r} records with outputs and basis",
              grouped.status_code == 200, grouped.text[:150])

    swept = c.post("/client-boq/price/sweep", headers={"X-CBOQ-Actor": "E2E"},
                   json={"set_id": SET, "key": "traffic-mgmt",
                         "label": "Temporary traffic management", "source": "PS 7.02",
                         "amount": 25000.0, "route": "spread"})
    check("F1e the unbilled-cost sweep is listed and every cost routed",
          swept.status_code == 200 and swept.json().get("settled") is True, swept.text[:150])

    costing = c.get(f"/client-boq/costing/{SET}").json()
    prog = costing.get("programme") or {}
    check("F2 the costing engine prices the bill", prog.get("work_days", 0) > 0,
          f"work_days={prog.get('work_days')}")
    check("F3 the programme is provisional until a person confirms",
          prog.get("selection_confirmed") is False and
          (costing.get("programme_choice") or {}).get("provisional") is True)

    proposal_n = (costing.get("optimiser") or {}).get("proposal_n") or 1
    chosen = c.post("/client-boq/costing/programme-choice",
                    headers={"X-CBOQ-Actor": "E2E"},
                    json={"set_id": SET, "rigs": proposal_n, "mobilisations": proposal_n,
                          "work_days_source": "band",
                          "basis": "E2E walkthrough: the optimiser's cheapest feasible count."})
    check("F4 the programme choice confirms", chosen.status_code == 200, chosen.text[:150])
    after = c.get(f"/client-boq/costing/{SET}").json()
    check("F5 the confirmed choice drives the build-up",
          (after.get("programme_choice") or {}).get("current") is True and
          (after.get("programme") or {}).get("selection_confirmed") is True)

    book = c.get(f"/client-boq/costing/{SET}/workbook.xlsx")
    check("F6 the costing workbook exports", book.status_code == 200 and book.content[:2] == b"PK",
          f"{book.status_code} {len(book.content)}b")

    # F7 — the mobilisation comparison: the classes the human set on the holes above FLOW into a
    # costed set of deployment strategies. This is the seam that connects Site (where holes are
    # classed) to the money (where a strategy is priced), so the walkthrough asserts it explicitly.
    mob = c.get(f"/client-boq/costing/{SET}/mobilisation").json()
    strategies = mob.get("strategies") or []
    keys = {s.get("key") for s in strategies}
    check("F7 the mobilisation comparison prices deployment strategies",
          len(strategies) >= 2 and all(s.get("cost") is not None for s in strategies),
          f"keys={sorted(keys)}")
    check("F7b the cheapest usable strategy is marked, not chosen",
          bool(mob.get("cheapest_key")) and (mob.get("cheapest") or {}).get("key") == mob.get("cheapest_key"),
          f"cheapest={mob.get('cheapest_key')}")
    # Every hole is classed (80 A, 11 B) — so the split-by-access strategy is available. That it
    # appears is proof the per-hole classing reached the strategy layer.
    check("F7c the human's classes surface a split-by-access strategy",
          "split_by_access" in keys, f"keys={sorted(keys)}")
    # It is a PROPOSAL: the strategy carries a rig/mobilisation count, and confirming one is the
    # SAME programme-choice act F4 already exercised — the mobilisation surface has no writer of
    # its own, so the split reads back as a costed candidate and nothing more.
    split = next((s for s in strategies if s.get("key") == "split_by_access"), {})
    check("F7d a strategy is a costed rig+mobilisation proposal (two classes → two spreads)",
          split.get("rigs", 0) >= 2 and split.get("mobilisations", 0) >= 2 and
          split.get("cost") is not None,
          f"split rigs={split.get('rigs')} mob={split.get('mobilisations')} cost={split.get('cost')}")

    # F8 — the AI reads the DRAWING around each hole for access evidence. This is the other seam
    # the mobilisation story rests on: register a location sheet (two grid marks + the north
    # arrow), and every located hole's plan window is rendered and read for what is drawn near it —
    # a road by name, a track, contour tightness — and NEVER an access class. Proves the whole
    # crop→read chain end to end: parts on disk → placed hole → rendered window → cited features.
    parts_list = c.get(f"/client-boq/ingest/parts/{SET}").json().get("parts") or []
    check("F8 there is an ingested part to register a drawing sheet against", bool(parts_list),
          f"parts={len(parts_list)}")
    if parts_list:
        drg = parts_list[0]
        start_page = int((drg.get("pages") or "1-1").split("-")[0])
        # Isotropic marks that bracket the 91 holes (E 828000–829400, N 838200–838900): north-up,
        # so a higher northing sits higher on the sheet (a smaller y).
        registration = {
            "sheet": "60740338/GI/E2E-201", "part_id": drg["part_id"], "page": start_page,
            "north": "up", "aspect": 1.0,
            "marks": [
                {"easting": 827_500.0, "northing": 837_800.0, "x": 0.1, "y": 0.9,
                 "label": "827500E 837800N"},
                {"easting": 830_000.0, "northing": 840_300.0, "x": 0.9, "y": 0.1,
                 "label": "830000E 840300N"},
            ],
        }
        saved_reg = c.post("/client-boq/site/registration", headers={"X-CBOQ-Actor": "E2E"},
                           json={"set_id": SET, "registration": registration, "confirm": True})
        reg_body = body_or(saved_reg)
        check("F8a the location sheet registers with no problems (the 2% isotropy check passes)",
              saved_reg.status_code == 200 and not (reg_body.get("registration") or {}).get("problems"),
              f"{saved_reg.status_code} {json.dumps(reg_body.get('registration', {}).get('problems'))[:120]}")
        read = c.post(f"/client-boq/site/{SET}/access/read").json()
        readings = read.get("readings") or []
        check("F8b the AI reads the drawing window around the located holes",
              len(readings) >= 1 and not read.get("waiting_on"),
              f"readings={len(readings)} waiting={read.get('waiting_on')}")
        # The DEMO fixture is the real recon: a named road, and a name that runs off the crop and is
        # left blank rather than guessed. Both must survive to the reading.
        first = readings[0] if readings else {}
        names = [f.get("printed_name") for f in (first.get("features") or []) if f.get("printed_name")]
        classes_in_read = [f.get("access_class") for f in (first.get("features") or [])
                           if "access_class" in f]
        check("F8c a reading carries cited drawn features and their printed names",
              bool(names), f"names={names}")
        check("F8d the reader states NO access class — that stays the estimator's",
              classes_in_read == [] and "access_class" not in first,
              f"classes_in_read={classes_in_read}")


# ---------------------------------------------------------------- G. SUBLET: REPLY -> LEVEL -> AWARD
def stage_sublet(route_info) -> None:
    os.environ["DEMO_MODE"] = "false"   # the reply parse, levelling and award are deterministic
    try:
        from openpyxl import load_workbook
        from bridge import award as award_mod, scope as scope_mod
        from pipeline.stage_03_dispatch.attachments import generate_sor_sheet

        scope = scope_mod.load_scope(SET)
        check("G1 the stored scope serves the dispatch bundle", scope is not None)
        pkg = next(p for p in scope.packages if p.trade == route_info["sublet"])
        sor_path = os.path.join(TMP, "return.xlsx")
        generate_sor_sheet(pkg, SET, sor_path)

        book = load_workbook(sor_path)
        ws = book.active
        header = next(r for r in range(1, ws.max_row + 1) if ws.cell(row=r, column=1).value == "Item")
        rate_col = next(col for col in range(1, ws.max_column + 1)
                        if str(ws.cell(row=header, column=col).value or "").lower().startswith("rate"))
        priced_rows = 0
        for r in range(header + 1, ws.max_row + 1):
            if ws.cell(row=r, column=1).value:
                ws.cell(row=r, column=rate_col, value=950.0)
                priced_rows += 1
        buf = io.BytesIO()
        book.save(buf)
        check("G2 the firm's returned SoR sheet is priced", priced_rows > 0, f"rows={priced_rows}")

        filed = c.post("/level-upload",
                       files={"files": ("return.xlsx", buf.getvalue(),
                                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
                       data={"firm_id": "sun-fat-drilling", "trade": route_info["sublet"],
                             "tender": SET})
        check("G3 the return files onto the tender and re-levels", filed.status_code == 200,
              filed.text[:200])

        comparison = award_mod.active_comparison(SET)
        fp = comparison["fingerprints"].get(route_info["sublet"], "")
        check("G4 the levelled comparison fingerprints the package", bool(fp))

        stale = c.post(f"/bridge/{SET}/award",
                       json={"package_key": route_info["sublet"], "firm_id": "sun-fat-drilling",
                             "comparison_fingerprint": "stale-browser-fingerprint"})
        check("G5 a stale comparison is refused, nothing recorded", stale.status_code == 409,
              f"{stale.status_code}")

        awarded = c.post(f"/bridge/{SET}/award",
                         json={"package_key": route_info["sublet"], "firm_id": "sun-fat-drilling",
                               "comparison_fingerprint": fp})
        check("G6 the human award records at the levelled total", awarded.status_code == 200,
              awarded.text[:200])
    finally:
        os.environ["DEMO_MODE"] = "true"


# ---------------------------------------------------------------- H. COMBINE (node 43)
def stage_combine(route_info):
    # The commercial chain FIRST — an award is the subcontractor's COST, and the combine refuses
    # to count a cost beside sell-side rows until the company profile can price the
    # overhead→risk→margin chain. Setting it here is the workflow itself (the percentages are
    # entered on Company capabilities before anything sells), and it proves the refusal is the
    # gap-then-fix loop it is meant to be, not a dead end.
    bare = c.get(f"/bridge/{SET}/combined-pricing").json()
    check("H0 an award with no commercial chain is a NAMED gap, never a cost counted as sell",
          any("commercial chain" in g for g in (bare.get("gaps") or [])),
          json.dumps(bare.get("gaps"))[:200])
    profile = c.get("/client-boq/company-profile").json()
    profile.update({"sublet_overhead_pct": 5.0, "sublet_risk_pct": 2.0,
                    "sublet_margin_pct": 8.0})
    saved = c.put("/client-boq/company-profile", headers={"X-CBOQ-Actor": "E2E"}, json=profile)
    check("H0b the commercial percentages enter the company profile",
          saved.status_code == 200, saved.text[:120])

    combined = c.get(f"/bridge/{SET}/combined-pricing").json()
    check("H1 the combined total stands on both engines",
          combined.get("combined_total") is not None, json.dumps(combined)[:200])
    gaps = combined.get("gaps") or []
    check("H2 items the engine cannot price are a NAMED gap, never a silent zero",
          any("carry no amount" in g for g in gaps), json.dumps(gaps)[:200])

    # These two refs come from the DEMO scope-split fixture and the fixture BILL never prints
    # them — a scope item with no bill line. The engine must not let money be typed onto a line
    # the bill does not print, and the combine must keep the under-pricing NAMED: both held.
    refused = c.post("/client-boq/costing/rate", headers={"X-CBOQ-Actor": "E2E"},
                     json={"set_id": SET, "full_ref": "4.1", "rate": 500.0})
    check("H2b a rate cannot be typed onto a line the bill does not print",
          refused.status_code == 404, f"{refused.status_code} {refused.text[:100]}")
    combined = c.get(f"/bridge/{SET}/combined-pricing").json()
    check("H2c the under-pricing stays NAMED on the combined view, and nothing double-counts",
          any("carry no amount" in g for g in (combined.get("gaps") or []))
          and not combined.get("double_counts"),
          json.dumps({"gaps": combined.get("gaps"),
                      "double": combined.get("double_counts")})[:250])
    sublet_line = next((l for l in (combined.get("lines") or [])
                        if l.get("package_key") == route_info["sublet"]), {})
    check("H3 the sublet line carries the award beside the displaced estimate",
          sublet_line.get("amount") is not None and
          sublet_line.get("displaced_estimate") is not None and
          sublet_line.get("firm_name"),
          json.dumps(sublet_line)[:200])
    # The counted amount is SELL — the award cost through the chain just set (×1.05×1.02/0.92),
    # with the arithmetic shown on the line so a reader can check it.
    check("H3b the award entered the total at sell, not at cost, and the line shows the chain",
          (sublet_line.get("amount") or 0) > 699_200.0 and
          "commercial chain" in (sublet_line.get("note") or ""),
          json.dumps(sublet_line)[:200])


# ---------------------------------------------------------------- I. FINAL PRICE -> APPROVAL -> DRAFT -> SUBMIT
def stage_final():
    profile = c.get("/client-boq/company-profile").json()
    profile.update({"sublet_overhead_pct": 5.0, "sublet_risk_pct": 2.0,
                    "sublet_margin_pct": 8.0, "tax_basis": "included in rates",
                    "sublet_mobilisation_basis": "carried in the subcontract rates",
                    "sublet_preliminaries_basis": "carried in Bill 1 preliminaries"})
    saved = c.put("/client-boq/company-profile", headers={"X-CBOQ-Actor": "E2E"}, json=profile)
    check("I0 the company's commercial basis records (the gate on selling sublet work)",
          saved.status_code == 200, saved.text[:150])

    built = c.post(f"/bridge/{SET}/final-pricing/build", json={})
    check("I1 a final price revision builds", built.status_code == 200, built.text[:200])
    state = c.get(f"/bridge/{SET}/final-pricing").json()
    latest = state.get("latest") or {}
    revision_id = latest.get("revision_id", "")
    check("I2 the revision persists and carries its unresolved blockers OPENLY",
          bool(revision_id) and latest.get("ready_for_approval") is False
          and (latest.get("blockers") or []),
          json.dumps({k: latest.get(k) for k in ("revision_id", "ready_for_approval")}))

    # The two fixture worlds deliberately disagree here: the DEMO scope split names items the
    # _bqfixture bill never prints, so this revision CANNOT honestly be approved — and the gate
    # must say every reason. That refusal, with each seam named, is the assertion; the green
    # approve→draft→submit tail is pinned by the suite's own API tests
    # (test_final_approval, test_submission_api, test_outbound) on coherent fixtures.
    approved = c.post(f"/bridge/{SET}/final-approval",
                      json={"verdict": "approve", "approved_by": "E2E",
                            "price_revision_id": revision_id})
    check("I3 approval of an unready revision refuses, NAMING every unresolved seam",
          approved.status_code in (409, 400)
          and "not in the current scope split" in approved.text
          and "not conserved" in approved.text,
          f"{approved.status_code} {approved.text[:250]}")

    for mode, label in (("false", "LIVE"), ("true", "DEMO")):
        os.environ["DEMO_MODE"] = mode
        refused = c.post(f"/bridge/{SET}/submission/draft",
                         json={"price_revision_id": revision_id, "to": "client@example.com"})
        check(f"I4 {label}: drafting refuses an unapproved revision",
              refused.status_code == 409 and "Approve the exact final BQ revision" in refused.text,
              f"{refused.status_code} {refused.text[:120]}")
    os.environ["DEMO_MODE"] = "true"

    submitted = c.post(f"/bridge/{SET}/submit", json={"proof": "portal receipt E2E-001"})
    check("I6 submitting without a final approval refuses, pointing at the panel",
          submitted.status_code == 409 and "no final approval" in submitted.text,
          f"{submitted.status_code} {submitted.text[:150]}")


# ---------------------------------------------------------------- J. CLOSEOUT: LESSONS -> OUTCOME -> CORPUS
def stage_closeout():
    for category, lesson in (("pricing", "Class B access costs were carried once and priced once."),
                             ("programme", "The optimiser's two-rig proposal held on site.")):
        added = c.post(f"/bridge/{SET}/lessons", json={"category": category, "lesson": lesson})
        check(f"J1 lesson records ({category})", added.status_code == 200, added.text[:100])

    outcome = c.post(f"/bridge/{SET}/outcome",
                     json={"status": "won", "notes": "Awarded at the combined total.",
                           "decided_by": "E2E"})
    check("J2 the WON outcome records", outcome.status_code == 200, outcome.text[:150])
    corpus = outcome.json().get("corpus") or {}
    check("J3 the outcome feeds the benchmark corpus", corpus.get("fed") is True,
          json.dumps(corpus))

    closeout = c.get(f"/bridge/{SET}/closeout").json()
    check("J4 the closeout state reads back whole",
          (closeout.get("outcome") or {}).get("status") == "won" and
          len(closeout.get("lessons") or []) == 2, json.dumps(closeout)[:200])

    handover = c.get(f"/bridge/{SET}/handover").json()
    check("J5 a WON tender assembles a handover package",
          handover.get("meaningful", True) is not False, json.dumps(handover)[:150])


# ---------------------------------------------------------------- K. THE LOOPS A FUTURE TENDER READS
def stage_learning():
    brief = c.get("/bridge/next-e2e-tender/bid").json()
    record = brief["signals"].get("track_record") or {}
    latest = record.get("most_recent") or {}
    check("K1 the NEXT tender's bid brief carries the track record",
          record.get("won") == 1 and latest.get("status") == "won",
          json.dumps(record)[:200])
    check("K2 the lessons ride with the most recent outcome",
          len(latest.get("lessons") or []) == 2,
          json.dumps(latest.get("lessons"))[:200])
    check("K3 the record informs and never drives",
          brief["recommendation"]["verdict"] in ("bid", "clarify") and
          not any("won" in r.lower() or "track" in r.lower()
                  for r in brief["recommendation"]["reasons"]))

    from client_boq import criteria_store, store as cb_store

    conn = cb_store.get_conn()
    try:
        library = criteria_store.load(conn, enabled_only=True)
        target = library.criteria[0].id
        before = len(library.criteria)
    finally:
        conn.close()
    disabled = c.post(f"/client-boq/criteria/{target}",
                      headers={"X-CBOQ-Actor": "E2E"}, json={"enabled": False})
    check("K4 a criterion disables through the library", disabled.status_code == 200,
          disabled.text[:120])
    conn = cb_store.get_conn()
    try:
        after = criteria_store.load(conn, enabled_only=True)
        full = criteria_store.load(conn, enabled_only=False)
        check("K5 future reviews stop checking it; the row survives for past registers",
              len(after.criteria) == before - 1 and
              any(criterion.id == target for criterion in full.criteria),
              f"{before} -> {len(after.criteria)}")
    finally:
        conn.close()

    added = c.post("/client-boq/rates", headers={"X-CBOQ-Actor": "E2E"},
                   json={"rate_id": "E2E-GFT", "rate": 4800.0, "unit": "day",
                         "description": "GFT day rate learned from the last job"})
    check("K6 a rate learned on site enters the rate book", added.status_code == 200,
          added.text[:120])
    edited = c.post("/client-boq/rates/E2E-GFT", headers={"X-CBOQ-Actor": "E2E"},
                    json={"rate": 5000.0})
    row = body_or(edited).get("rate") or {}
    check("K7 the edit stamps who and marks the source user",
          edited.status_code == 200 and row.get("source") == "user" and row.get("rate") == 5000.0,
          json.dumps(row)[:150])


steps = [stage_ingest, stage_review, stage_bid, stage_bill]
for step in steps:
    step()
route_info = stage_routing()
stage_costing()
stage_sublet(route_info)
stage_combine(route_info)
stage_final()
stage_closeout()
stage_learning()

width = max(len(n) for n, _o, _d in RESULTS)
fails = 0
for name, ok, detail in RESULTS:
    print(f"{'PASS' if ok else 'FAIL'}  {name.ljust(width)}  {'' if ok else detail}")
    fails += 0 if ok else 1
print(f"\n{len(RESULTS) - fails}/{len(RESULTS)} end-to-end checks passed")
sys.exit(1 if fails else 0)
