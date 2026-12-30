#!/usr/bin/env python3
"""Automated CI & local verifier for U60 Pro LuCI frontend accuracy and chart readability."""

import os
import re
import shutil
import subprocess
import sys
import tempfile


def fail(msg: str) -> None:
    print(f"[FAIL] {msg}", file=sys.stderr)
    raise SystemExit(1)


def ok(msg: str) -> None:
    print(f"[ OK ] {msg}")


def extract_script_from_htm(htm_path: str) -> str:
    txt = open(htm_path, "r", encoding="utf-8").read()
    # Strip LuCI template tags like <%=...%>
    scripts = re.findall(r"<script[^>]*>(.*?)</script>", txt, flags=re.S | re.I)
    if not scripts:
        fail(f"No <script> block found in {htm_path}")
    return re.sub(r"<%.*?%>", "''", scripts[-1], flags=re.S)


def main() -> int:
    src_root = sys.argv[1] if len(sys.argv) > 1 else os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    # Locate target files (supports both repo root and CI src/ layout)
    iperf_js = os.path.join(src_root, "rootfs-overlay/www/luci-static/resources/view/u60/iperf.js")
    if not os.path.isfile(iperf_js):
        iperf_js = os.path.join(src_root, "tools/u60-iperf/iperf.js")

    cellopt_js = os.path.join(src_root, "rootfs-overlay/www/luci-static/resources/view/u60/cellopt.js")
    if not os.path.isfile(cellopt_js):
        cellopt_js = os.path.join(src_root, "tools/u60-cell-opt/cellopt.js")

    pcap_js = os.path.join(src_root, "rootfs-overlay/www/luci-static/resources/view/u60/pcap.js")
    if not os.path.isfile(pcap_js):
        pcap_js = os.path.join(src_root, "tools/u60-pcap/pcap.js")

    iperf_runner = os.path.join(src_root, "rootfs-overlay/usr/sbin/u60-iperf-runner")
    if not os.path.isfile(iperf_runner):
        iperf_runner = os.path.join(src_root, "tools/u60-iperf/u60-iperf-runner")

    speedtest_htm = os.path.join(src_root, "rootfs-overlay/usr/lib/lua/luci/view/speedtest/index.htm")
    if not os.path.isfile(speedtest_htm) and len(sys.argv) > 2:
        speedtest_htm = sys.argv[2]

    for p in (iperf_js, cellopt_js, pcap_js, iperf_runner):
        if not os.path.isfile(p):
            fail(f"Missing required file: {p}")

    # 1) Static readability & accuracy checks
    iperf_txt = open(iperf_js, "r", encoding="utf-8").read()
    for token in ("niceYMax", "start_time", "end_time", "min-width: 0", "flex-wrap: wrap", "overflow-x: hidden", "overflow-x:auto"):
        if token not in iperf_txt:
            fail(f"iperf.js missing required rule/token: {token}")
    ok("iperf.js static readability & time-axis checks passed")

    for name, path in (("cellopt.js", cellopt_js), ("pcap.js", pcap_js)):
        txt = open(path, "r", encoding="utf-8").read()
        if "overflow-x:auto" not in txt:
            fail(f"{name} missing overflow-x:auto table wrapper")
        if name == "cellopt.js" and "cooldown_min : 60" not in txt:
            fail("cellopt.js cooldown_min fallback should be 60")
    ok("cellopt.js & pcap.js responsive table checks passed")

    runner_txt = open(iperf_runner, "r", encoding="utf-8").read()
    for token in ("start_time", "end_time", "overlay_ul", "duration * 2", "clock_str"):
        if token not in runner_txt:
            fail(f"u60-iperf-runner missing required token: {token}")
    ok("u60-iperf-runner both-mode time/duration/overlay checks passed")

    if os.path.isfile(speedtest_htm):
        st_txt = open(speedtest_htm, "r", encoding="utf-8").read()
        if "u60-speedtest-autoscale" not in st_txt:
            fail("speedtest/index.htm missing u60-speedtest-autoscale marker")
        if "[0, 500, 1000]" in st_txt:
            fail("speedtest/index.htm still contains hardcoded [0, 500, 1000]")
        ok("speedtest/index.htm dynamic Y-axis marker checks passed")

    # 2) Node.js syntax check & real unit tests (if node is available)
    node = shutil.which("node")
    if not node:
        print("[WARN] node not found; skipping JS syntax & unit tests")
        return 0

    for path in (iperf_js, cellopt_js, pcap_js):
        r = subprocess.run([node, "--check", path], capture_output=True, text=True)
        if r.returncode != 0:
            fail(f"node --check failed for {path}:\n{r.stderr}")
    ok("node --check passed for iperf.js, cellopt.js, pcap.js")

    if os.path.isfile(speedtest_htm):
        js_body = extract_script_from_htm(speedtest_htm)
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as tf:
            tf.write(js_body)
            tmp_js = tf.name
        try:
            r = subprocess.run([node, "--check", tmp_js], capture_output=True, text=True)
            if r.returncode != 0:
                fail(f"node --check failed for extracted speedtest <script>:\n{r.stderr}")
        finally:
            os.unlink(tmp_js)
        ok("node --check passed for speedtest/index.htm inline <script>")

    # Extract pure helper functions from iperf.js and run unit assertions
    m_fn = re.search(
        r"(function fmtRate\(.*?\nfunction buildSparklineSvg\(samples, live\).*?\n\})",
        iperf_txt,
        flags=re.S,
    )
    if not m_fn:
        fail("Could not extract fmtRate/fmtDur/niceYMax/buildSparklineSvg from iperf.js")

    test_code = m_fn.group(1) + r"""
function assert(cond, msg) { if (!cond) { console.error("ASSERT FAIL:", msg); process.exit(1); } }
assert(niceYMax(0) === 100, "niceYMax(0)");
assert(niceYMax(42) === 50, "niceYMax(42)");
assert(niceYMax(86.7) === 100, "niceYMax(86.7)");
assert(niceYMax(101.4) === 150, "niceYMax(101.4)");
assert(niceYMax(688) === 800, "niceYMax(688)");
assert(niceYMax(1250) === 1500, "niceYMax(1250)");

const svgBoth = buildSparklineSvg(
  [[1, 746.8, 648.7], [2, 795.0, 509.6]],
  { start_time: "18:56:46", end_time: "18:57:02", elapsed_s: 16.0, active: false }
);
assert(svgBoth.includes("#0ea5e9") && svgBoth.includes("#10b981"), "both mode draws DL & UL");
assert(svgBoth.includes("18:56:46") && svgBoth.includes("18:57:02"), "both mode shows start/end timestamps");
assert(!svgBoth.includes("NaN") && !svgBoth.includes("undefined"), "no NaN/undefined in both SVG");

const svgUlOnly = buildSparklineSvg([[1, null, 600], [2, null, 650]], {});
assert(svgUlOnly.includes("#10b981"), "UL-only draws green");
assert(!svgUlOnly.includes("#0ea5e9"), "UL-only must NOT draw fake 0 DL line");

const svgLow = buildSparklineSvg([[1, 68.5, 42.1], [2, 86.7, 69.0]], {});
assert(svgLow.includes(">100</text>") && svgLow.includes(">50</text>"), "low-speed auto-scales Y-axis to 100");
console.log("[ OK ] iperf.js unit tests passed (niceYMax, both-mode, null-skip, timestamps, low-speed scale)");
"""
    r = subprocess.run([node, "-e", test_code], capture_output=True, text=True)
    if r.returncode != 0:
        fail(f"iperf.js unit tests failed:\n{r.stderr}\n{r.stdout}")
    print(r.stdout.strip())

    if os.path.isfile(speedtest_htm):
        m_ns = re.search(r"(const niceScale = v => \{.*?\n  \};)", st_txt, flags=re.S)
        if not m_ns:
            fail("Could not extract niceScale from speedtest/index.htm")
        st_test = m_ns.group(1) + r"""
function assert(cond, msg) { if (!cond) { console.error("ASSERT FAIL:", msg); process.exit(1); } }
assert(niceScale(0) === 100, "niceScale(0)");
assert(niceScale(42) === 50, "niceScale(42)");
assert(niceScale(86.7) === 100, "niceScale(86.7)");
assert(niceScale(101.4) === 150, "niceScale(101.4)");
assert(niceScale(688) === 800, "niceScale(688)");
assert(niceScale(1250) === 1500, "niceScale(1250)");
console.log("[ OK ] speedtest/index.htm niceScale unit tests passed");
"""
        r = subprocess.run([node, "-e", st_test], capture_output=True, text=True)
        if r.returncode != 0:
            fail(f"speedtest niceScale unit tests failed:\n{r.stderr}\n{r.stdout}")
        print(r.stdout.strip())

    # 3) Optional overlay view checks (wifi.js & neighbors.js when run against CI src/ tree)
    wifi_js = os.path.join(src_root, "rootfs-overlay/www/luci-static/resources/view/u60/wifi.js")
    if os.path.isfile(wifi_js):
        w_txt = open(wifi_js, "r", encoding="utf-8").read()
        for token in ("u60-wifi-idle-ui-fix", "idlePendUntil", "wakePendUntil", "max-width:100%"):
            if token not in w_txt:
                fail(f"wifi.js missing required token: {token}")
        r = subprocess.run([node, "--check", wifi_js], capture_output=True, text=True)
        if r.returncode != 0:
            fail(f"node --check failed for {wifi_js}:\n{r.stderr}")
        ok("wifi.js idle-sleep UI sync & syntax checks passed")

    nbr_js = os.path.join(src_root, "rootfs-overlay/www/luci-static/resources/view/u60/neighbors.js")
    if os.path.isfile(nbr_js):
        n_txt = open(nbr_js, "r", encoding="utf-8").read()
        if "!document.hidden" not in n_txt:
            fail("neighbors.js missing !document.hidden guard")
        r = subprocess.run([node, "--check", nbr_js], capture_output=True, text=True)
        if r.returncode != 0:
            fail(f"node --check failed for {nbr_js}:\n{r.stderr}")
        ok("neighbors.js visibility guard & syntax checks passed")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
