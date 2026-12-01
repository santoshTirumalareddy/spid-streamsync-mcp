import csv
import io
import json
import re
import gradio as gr

CLASS_LIMITS_BAR = {
    "150#": 19.6,
    "300#": 51.1,
    "600#": 102.1,
    "900#": 153.2,
    "1500#": 255.3,
}

EQUIP_ALIASES = {
    "INLET_SEPARATOR_V101": "V-101",
    "HEAT_EXCHANGER_E101": "E-101",
    "GAS_COMPRESSOR_K101": "K-101",
    "OUTLET_SCRUBBER_V102": "V-102",
}


def _normalize_tag(raw: str) -> str:
    clean = raw.strip().upper()
    if clean in EQUIP_ALIASES:
        return EQUIP_ALIASES[clean]
    match = re.search(r"\b([A-Z]{1,3})[-_]?(\d{3,4}[A-Z]?)\b", clean)
    if match:
        return f"{match.group(1)}-{match.group(2)}"
    return clean


def _to_bar(val: float, unit: str) -> float:
    u = unit.strip().lower()
    if "psig" in u:
        return round((val + 14.696) * 0.0689476, 2)
    if "psi" in u:
        return round(val * 0.0689476, 2)
    if "kpa" in u:
        return round(val / 100.0, 2)
    if "mpa" in u:
        return round(val * 10.0, 2)
    return round(val, 2)


def _to_celsius(val: float, unit: str) -> float:
    u = unit.strip().lower()
    if "f" in u:
        return round((val - 32.0) * 5.0 / 9.0, 2)
    if "k" in u:
        return round(val - 273.15, 2)
    return round(val, 2)


def _to_kghr(val: float, unit: str) -> float:
    u = unit.strip().lower()
    if "lb" in u:
        return round(val * 0.453592, 1)
    if "t/h" in u or "ton" in u:
        return round(val * 1000.0, 1)
    return round(val, 1)


def _parse_delimited(text: str) -> list[dict]:
    lines = [line for line in text.strip().splitlines() if line.strip()]
    if not lines:
        return []
    sample = lines[0]
    delimiter = "\t" if "\t" in sample else ("|" if "|" in sample else ",")
    reader = csv.DictReader(io.StringIO("\n".join(lines)), delimiter=delimiter)
    return [row for row in reader]


def _resolve_topology_paths(piperuns: list[dict]) -> list[dict]:
    inline_prefixes = ("HV-", "FCV-", "FT-", "NRV-", "PCV-", "LCV-", "XV-", "PT-", "TT-")
    by_from = {}
    for pr in piperuns:
        fn = _normalize_tag(pr["From_Node"])
        by_from.setdefault(fn, []).append(pr)

    chains = []
    for pr in piperuns:
        start_node = _normalize_tag(pr["From_Node"])
        if start_node.startswith(inline_prefixes):
            continue

        path_runs = [pr]
        curr_node = _normalize_tag(pr["To_Node"])
        visited = {pr["PipeRun_ID"]}

        while curr_node.startswith(inline_prefixes) and curr_node in by_from:
            next_candidates = [r for r in by_from[curr_node] if r["PipeRun_ID"] not in visited]
            if not next_candidates:
                break
            nxt = next_candidates[0]
            path_runs.append(nxt)
            visited.add(nxt["PipeRun_ID"])
            curr_node = _normalize_tag(nxt["To_Node"])

        chains.append({
            "from_equip": start_node,
            "to_equip": curr_node,
            "piperuns": path_runs,
        })
    return chains


def reconcile_hysys_to_spid(
    hysys_csv_text: str,
    spid_piperuns_csv_text: str,
    baseline_csv_text: str = "",
    only_changed: bool = False,
) -> str:
    """
    Reconciles Aspen HYSYS/ABE process stream data against Smart P&ID PipeRuns across
    multi-segment paths. Normalizes units (bar, °C, kg/hr), detects revision deltas against
    an optional baseline, and validates ASME flange pressure limits.

    Args:
        hysys_csv_text: Current HYSYS/ABE stream export in CSV, TSV, or pipe-delimited format.
        spid_piperuns_csv_text: Smart P&ID PipeRuns export in CSV/TSV format.
        baseline_csv_text: Optional previous revision HYSYS/ABE stream export for delta filtering.
        only_changed: If True, returns only NEW or MODIFIED streams compared to baseline.

    Returns:
        JSON string containing engineering alerts, summary metrics, and bulk PipeRun assignments.
    """
    hysys_rows = _parse_delimited(hysys_csv_text)
    spid_rows = _parse_delimited(spid_piperuns_csv_text)
    baseline_map = {}

    if baseline_csv_text and baseline_csv_text.strip():
        for row in _parse_delimited(baseline_csv_text):
            sid = row["Stream_ID"].strip()
            baseline_map[sid] = {
                "temp_c": _to_celsius(float(row["Temp"]), row.get("Temp_Unit", "C")),
                "press_bar": _to_bar(float(row["Pressure"]), row.get("Pressure_Unit", "bar")),
                "flow_kghr": _to_kghr(float(row["Mass_Flow"]), row.get("Flow_Unit", "kg/hr")),
            }

    chains = _resolve_topology_paths(spid_rows)
    mapped_piperun_ids = set()
    assignments = []
    alerts = []

    for s in hysys_rows:
        sid = s["Stream_ID"].strip()
        from_eq = _normalize_tag(s["From_Equipment"])
        to_eq = _normalize_tag(s["To_Equipment"])
        temp_c = _to_celsius(float(s["Temp"]), s.get("Temp_Unit", "C"))
        press_bar = _to_bar(float(s["Pressure"]), s.get("Pressure_Unit", "bar"))
        flow_kghr = _to_kghr(float(s["Mass_Flow"]), s.get("Flow_Unit", "kg/hr"))

        rev_status = "UNCHANGED" if baseline_map else "CURRENT"
        if baseline_map:
            if sid not in baseline_map:
                rev_status = "NEW"
            else:
                b = baseline_map[sid]
                if (
                    abs(temp_c - b["temp_c"]) > 1.0
                    or abs(press_bar - b["press_bar"]) / max(b["press_bar"], 0.1) > 0.01
                    or abs(flow_kghr - b["flow_kghr"]) / max(b["flow_kghr"], 1.0) > 0.01
                ):
                    rev_status = "MODIFIED"

        if only_changed and rev_status == "UNCHANGED":
            continue

        matched_runs = []
        for chain in chains:
            if chain["from_equip"] == from_eq and chain["to_equip"] == to_eq:
                matched_runs.extend(chain["piperuns"])

        if not matched_runs:
            alerts.append(f"UNMAPPED_STREAM: Stream {sid} ({from_eq} -> {to_eq}) has no matching P&ID pipe path.")
            continue

        for pr in matched_runs:
            pr_id = pr["PipeRun_ID"].strip()
            mapped_piperun_ids.add(pr_id)
            p_class = pr.get("Piping_Class", "300#").strip()
            max_bar = CLASS_LIMITS_BAR.get(p_class, 51.1)
            spec_ok = press_bar <= max_bar

            if not spec_ok:
                alerts.append(
                    f"SPEC_BREAK_CRITICAL: {pr_id} ({pr.get('Line_Number', '')}) rated {p_class} "
                    f"(max {max_bar} bar) exposed to Stream {sid} at {press_bar} bar!"
                )

            assignments.append({
                "PipeRun_ID": pr_id,
                "Line_Number": pr.get("Line_Number", ""),
                "Assigned_Stream_ID": sid,
                "HYSYS_Name": s.get("HYSYS_Name", ""),
                "Topology": f"{from_eq} -> {to_eq}",
                "Revision_Status": rev_status,
                "Temp_C": temp_c,
                "Pressure_bar": press_bar,
                "Mass_Flow_kghr": flow_kghr,
                "Piping_Class": p_class,
                "Spec_Validation": "PASS" if spec_ok else f"FAIL_OVERPRESSURE (>{max_bar} bar)",
            })

    for pr in spid_rows:
        pr_id = pr["PipeRun_ID"].strip()
        if pr_id not in mapped_piperun_ids and not only_changed:
            alerts.append(
                f"ORPHAN_PIPERUN: {pr_id} ({pr.get('From_Node')} -> {pr.get('To_Node')}) not matched to any HYSYS stream."
            )

    return json.dumps(
        {
            "summary": {
                "total_assignments": len(assignments),
                "critical_spec_alerts": sum(1 for a in alerts if "SPEC_BREAK_CRITICAL" in a),
                "orphan_piperuns": sum(1 for a in alerts if "ORPHAN_PIPERUN" in a),
            },
            "engineering_alerts": alerts,
            "bulk_assignments": assignments,
        },
        indent=2,
    )


def generate_spid_import_xml(reconciliation_json: str) -> str:
    """
    Converts JSON output from reconcile_hysys_to_spid into a Smart P&ID bulk import XML payload.

    Args:
        reconciliation_json: JSON string returned by reconcile_hysys_to_spid.

    Returns:
        XML string formatted for Smart P&ID bulk PipeRun property import.
    """
    data = json.loads(reconciliation_json)
    lines = ['<?xml version="1.0" encoding="UTF-8"?>', "<SPIDBulkStreamImport>"]
    for item in data.get("bulk_assignments", []):
        lines.append(f'  <PipeRun ID="{item["PipeRun_ID"]}" LineNumber="{item["Line_Number"]}">')
        lines.append(f'    <Property Name="StreamNumber" Value="{item["Assigned_Stream_ID"]}" />')
        lines.append(f'    <Property Name="OperatingTemperature" Value="{item["Temp_C"]}" Unit="degC" />')
        lines.append(f'    <Property Name="OperatingPressure" Value="{item["Pressure_bar"]}" Unit="bar" />')
        lines.append(f'    <Property Name="MassFlowRate" Value="{item["Mass_Flow_kghr"]}" Unit="kg/hr" />')
        lines.append(f'    <Property Name="SpecValidationStatus" Value="{item["Spec_Validation"]}" />')
        lines.append("  </PipeRun>")
    lines.append("</SPIDBulkStreamImport>")
    return "\n".join(lines)


with gr.Blocks(title="SPID StreamSync MCP Server") as demo:
    gr.Markdown("# SPID StreamSync AI — Free Hosted MCP Server")
    gr.Markdown("Both functions below are automatically exposed as remote MCP tools at `/gradio_api/mcp/sse`.")
    with gr.Tab("1. Reconcile HYSYS to SPID"):
        h_in = gr.Textbox(label="HYSYS/ABE CSV", lines=6)
        s_in = gr.Textbox(label="SPID PipeRuns CSV", lines=6)
        b_in = gr.Textbox(label="Baseline CSV (Optional)", lines=4)
        chg = gr.Checkbox(label="Only Changed Streams", value=False)
        btn1 = gr.Button("Run Reconciliation")
        out1 = gr.Code(label="JSON Output", language="json")
        btn1.click(reconcile_hysys_to_spid, [h_in, s_in, b_in, chg], out1)
    with gr.Tab("2. Generate SPID XML"):
        j_in = gr.Textbox(label="Reconciliation JSON", lines=6)
        btn2 = gr.Button("Generate XML")
        out2 = gr.Code(label="SPID Bulk XML", language="html")
        btn2.click(generate_spid_import_xml, [j_in], out2)

# mcp_server=True automatically exposes all functions as MCP tools!
demo.launch(mcp_server=True)
