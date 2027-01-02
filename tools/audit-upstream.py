#!/usr/bin/env python3
"""Automated upstream regression audit gate for U60 Pro (Mwrt-Mu5250).

Runs in two modes:
  pre-patch  : Audits upstream diff against protected subsystem watchlist,
               dry-runs all custom patchers in an isolated temp copy, and
               verifies every historical bug-fix invariant without mutating --repo.
  post-patch : Verifies every invariant directly on the patched CI source tree.

Exits 0 when all checks pass, 1 on any regression or patch conflict.
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable, List, Tuple

WATCHLIST = {
    "poweroff": [
        "kernel-7.3.9/qcom_gunyah_failsafe.c",
        "kernel-7.3.9/sdx75-zte-mu5250.dts",
        "kernel-7.3.9/patches/linux-7.3.9-u60pro-core.patch",
        "rootfs-overlay/sbin/poweroff",
        "kernel-7.3.9/mk_openwrt_initramfs.py",
    ],
    "touchscreen": [
        "kernel-7.3.9/sitronix_mu5250_ts.c",
        "rootfs-overlay/etc/init.d/u60-screen",
        "native-screen/src/ui_main.c",
    ],
    "cpu-hygiene": [
        "rootfs-overlay/usr/bin/u60-ctl",
        "rootfs-overlay/usr/libexec/u60-voice-env.sh",
        "rootfs-overlay/www/luci-static/resources/view/u60/neighbors.js",
    ],
    "wifi-lowlat": [
        "rootfs-overlay/usr/sbin/u60-wifi-mgr",
        "rootfs-overlay/usr/libexec/u60-wifi-hapd.sh",
        "rootfs-overlay/www/luci-static/resources/view/u60/wifi.js",
    ],
    "audio-voice": [
        "src/u60-voiced.c",
        "kernel-7.3.9/kernel-7.3.9-u60pro.config",
    ],
    "build-system": [
        "scripts/build-from-source.sh",
        "scripts/package-mwrt-installer.py",
        "configs/u60-b31-stage5.config",
    ],
    "sms-merge": [
        "rootfs-overlay/usr/bin/u60-ctl",
        "rootfs-overlay/usr/sbin/u60-modemd",
        "rootfs-overlay/usr/sbin/u60-bark",
        "native-screen/include/state.h",
        "native-screen/src/state.c",
    ],
}

UI_CUSTOM_SYMBOLS = [
    "SUB_USAGE",
    "SUB_CELLOPT",
    "SUB_WEATHER",
    "SUB_STK",
    "SUB_DIALER",
    "ACT_USAGE_QUERY",
    "usage_draw_3col",
    "ACT_CELLOPT_RUN",
    "ACT_STK_MENU_SEL",
    "ACT_STK_PAGE",
    "ACT_WEATHER_CITY_SET",
    "ACT_SMS_BATCH_DEL",
    "ACT_SMS_REPLY_OPEN",
    "ACT_SMS_REPLY_SEND",
    "ACT_VOICE_DTMF_KEY",
]

COPY_FILES = [
    "kernel-7.3.9/qcom_gunyah_failsafe.c",
    "kernel-7.3.9/sdx75-zte-mu5250.dts",
    "kernel-7.3.9/patches/linux-7.3.9-u60pro-core.patch",
    "kernel-7.3.9/mk_openwrt_initramfs.py",
    "kernel-7.3.9/sitronix_mu5250_ts.c",
    "kernel-7.3.9/kernel-7.3.9-u60pro.config",
    "rootfs-overlay/sbin/poweroff",
    "rootfs-overlay/etc/init.d/u60-screen",
    "rootfs-overlay/usr/bin/u60-ctl",
    "rootfs-overlay/usr/libexec/u60-voice-env.sh",
    "rootfs-overlay/www/luci-static/resources/view/u60/neighbors.js",
    "rootfs-overlay/usr/sbin/u60-wifi-mgr",
    "rootfs-overlay/usr/libexec/u60-wifi-hapd.sh",
    "rootfs-overlay/www/luci-static/resources/view/u60/wifi.js",
    "native-screen/src/ui_main.c",
    "native-screen/include/state.h",
    "native-screen/src/state.c",
    "rootfs-overlay/usr/sbin/u60-modemd",
    "rootfs-overlay/usr/sbin/u60-bark",
    "src/u60-voiced.c",
    "scripts/build-from-source.sh",
    "configs/u60-b31-stage5.config",
]

BLOAT_TOKENS = ("openclash", "mihomo", "wireguard", "bluez", "sngrep")


class AuditResult:
    def __init__(self) -> None:
        self.checks: List[Tuple[str, bool, str]] = []
        self.commits: List[str] = []
        self.touched_subsystems: List[Tuple[str, List[str]]] = []
        self.patch_logs: List[Tuple[str, bool, str]] = []

    def ok(self, name: str, detail: str = "") -> None:
        self.checks.append((name, True, detail))
        print(f"[ OK ] {name}" + (f" ({detail})" if detail else ""))

    def fail(self, name: str, detail: str) -> None:
        self.checks.append((name, False, detail))
        print(f"[FAIL] {name}: {detail}", file=sys.stderr)

    @property
    def passed(self) -> bool:
        return all(ok for _, ok, _ in self.checks) and all(ok for _, ok, _ in self.patch_logs)


def run_cmd(cmd: List[str], cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True)


def check_sh_syntax(path: Path) -> Tuple[bool, str]:
    r = run_cmd(["sh", "-n", str(path)])
    if r.returncode == 0:
        return True, ""
    return False, (r.stderr or r.stdout).strip()


def check_js_syntax(path: Path) -> Tuple[bool, str]:
    node = shutil.which("node")
    if not node:
        return True, "node not installed (skipped)"
    r = run_cmd([node, "--check", str(path)])
    if r.returncode == 0:
        return True, "node --check OK"
    return False, (r.stderr or r.stdout).strip()


def collect_upstream_diff(repo: Path, old_sha: str, new_sha: str, res: AuditResult) -> None:
    if not old_sha or not new_sha or old_sha == "none" or old_sha == new_sha:
        return
    if not (repo / ".git").exists():
        return
    # Verify both commits exist locally
    if run_cmd(["git", "cat-file", "-e", f"{old_sha}^{{commit}}"], cwd=repo).returncode != 0:
        print(f"[WARN] old commit {old_sha} not available locally; skipping git diff watchlist")
        return
    if run_cmd(["git", "cat-file", "-e", f"{new_sha}^{{commit}}"], cwd=repo).returncode != 0:
        print(f"[WARN] new commit {new_sha} not available locally; skipping git diff watchlist")
        return

    log_r = run_cmd(["git", "log", "--oneline", f"{old_sha}..{new_sha}"], cwd=repo)
    if log_r.returncode == 0:
        res.commits = [line.strip() for line in log_r.stdout.splitlines() if line.strip()]

    diff_r = run_cmd(["git", "diff", "--name-only", old_sha, new_sha], cwd=repo)
    if diff_r.returncode != 0:
        return
    changed = {line.strip() for line in diff_r.stdout.splitlines() if line.strip()}
    for subsys, files in WATCHLIST.items():
        hits = [f for f in files if f in changed]
        if hits:
            res.touched_subsystems.append((subsys, hits))
            print(f"[INFO] Watchlist hit [{subsys}]: {', '.join(hits)}")


def copy_for_dryrun(src_repo: Path, dst_root: Path) -> None:
    for rel in COPY_FILES:
        src = src_repo / rel
        if src.is_file():
            dst = dst_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)


def apply_tz_env_patch(screen_init: Path) -> None:
    if not screen_init.is_file():
        return
    s = screen_init.read_text("utf-8")
    if "procd_set_param env TZ=" not in s and "procd_set_param command /usr/sbin/u60-screen-ui" in s:
        s = s.replace(
            "procd_set_param command /usr/sbin/u60-screen-ui",
            'local _tz; _tz="$(tr -d "\\r\\n" < /etc/TZ 2>/dev/null)"; [ -n "$_tz" ] || _tz="CST-8"\n\tprocd_set_param env TZ="$_tz"\n\tprocd_set_param command /usr/sbin/u60-screen-ui',
            1,
        )
        screen_init.write_text(s, "utf-8")


def run_dryrun_patches(tmp_root: Path, self_dir: Path, res: AuditResult) -> None:
    tools = self_dir / "tools"
    patch_jobs = [
        (
            "patch-native-screen.py",
            [sys.executable, str(tools / "patch-native-screen.py"), str(tmp_root / "native-screen/src/ui_main.c")],
        ),
        (
            "patch-u60-voiced.py",
            [sys.executable, str(tools / "patch-u60-voiced.py"), str(tmp_root / "src/u60-voiced.c")],
        ),
        (
            "patch-u60-touch-cpu.py",
            [sys.executable, str(tools / "patch-u60-touch-cpu.py"), str(tmp_root)],
        ),
        (
            "patch-u60-sms-merge.py",
            [sys.executable, str(tools / "patch-u60-sms-merge.py"), str(tmp_root)],
        ),
        (
            "patch-u60-wifi-lowlat.py",
            [
                sys.executable,
                str(tools / "patch-u60-wifi-lowlat.py"),
                str(tmp_root / "rootfs-overlay/usr/sbin/u60-wifi-mgr"),
                str(tmp_root / "rootfs-overlay/usr/libexec/u60-wifi-hapd.sh"),
            ],
        ),
        (
            "patch-u60-wifi-idle.py",
            [
                sys.executable,
                str(tools / "patch-u60-wifi-idle.py"),
                str(tmp_root),
            ],
        ),
    ]
    for name, cmd in patch_jobs:
        r = run_cmd(cmd)
        out = ((r.stdout or "") + "\n" + (r.stderr or "")).strip()
        if r.returncode == 0:
            res.patch_logs.append((name, True, out))
            print(f"[ OK ] dry-run {name}")
        else:
            res.patch_logs.append((name, False, out))
            print(f"[FAIL] dry-run {name}:\n{out}", file=sys.stderr)

    # build-from-source.sh anchor check
    bfs = tmp_root / "scripts/build-from-source.sh"
    anchor = 'python3 "$REPO_ROOT/scripts/package-mwrt-installer.py"'
    if bfs.is_file() and anchor in bfs.read_text("utf-8"):
        res.patch_logs.append(("build-from-source.sh anchor", True, "found package-mwrt-installer.py"))
        print("[ OK ] dry-run build-from-source.sh anchor")
    else:
        msg = f"missing anchor {anchor!r} in scripts/build-from-source.sh"
        res.patch_logs.append(("build-from-source.sh anchor", False, msg))
        print(f"[FAIL] dry-run build-from-source.sh anchor: {msg}", file=sys.stderr)

    # TZ env injection into u60-screen
    screen_init = tmp_root / "rootfs-overlay/etc/init.d/u60-screen"
    if screen_init.is_file() and "procd_set_param command /usr/sbin/u60-screen-ui" in screen_init.read_text("utf-8"):
        apply_tz_env_patch(screen_init)
        res.patch_logs.append(("u60-screen TZ env anchor", True, "OK"))
        print("[ OK ] dry-run u60-screen TZ env anchor")
    else:
        msg = "missing 'procd_set_param command /usr/sbin/u60-screen-ui' in rootfs-overlay/etc/init.d/u60-screen"
        res.patch_logs.append(("u60-screen TZ env anchor", False, msg))
        print(f"[FAIL] dry-run u60-screen TZ env anchor: {msg}", file=sys.stderr)


def check_invariants(root: Path, stage: str, res: AuditResult) -> None:
    def read(rel: str) -> str | None:
        p = root / rel
        return p.read_text("utf-8", errors="replace") if p.is_file() else None

    # 1. Hardware Poweroff
    failsafe = read("kernel-7.3.9/qcom_gunyah_failsafe.c")
    dts = read("kernel-7.3.9/sdx75-zte-mu5250.dts")
    core_patch = read("kernel-7.3.9/patches/linux-7.3.9-u60pro-core.patch")
    poweroff_p = root / "rootfs-overlay/sbin/poweroff"
    poweroff = read("rootfs-overlay/sbin/poweroff")
    mk_init = read("kernel-7.3.9/mk_openwrt_initramfs.py")

    errs: List[str] = []
    if not failsafe:
        errs.append("missing qcom_gunyah_failsafe.c")
    else:
        for tok in ("u60_syscore_shutdown", "gh_wdt_disable_for_suspend", "SYS_POWER_OFF"):
            if tok not in failsafe:
                errs.append(f"qcom_gunyah_failsafe.c missing {tok}")
    if not dts or "mode-poweroff = <0x20>;" not in dts:
        errs.append("sdx75-zte-mu5250.dts missing 'mode-poweroff = <0x20>;'")
    if not core_patch or "U60_REBOOT_MODE_POWEROFF_MAGIC" not in core_patch:
        errs.append("core patch missing U60_REBOOT_MODE_POWEROFF_MAGIC")
    if not poweroff:
        errs.append("missing rootfs-overlay/sbin/poweroff")
    else:
        ok_sh, sh_err = check_sh_syntax(poweroff_p)
        if not ok_sh:
            errs.append(f"sbin/poweroff sh -n failed: {sh_err}")
        for tok in ("otg_powerbank 0", '"[source]"', "exec /bin/busybox poweroff -f"):
            if tok not in poweroff:
                errs.append(f"sbin/poweroff missing {tok}")
        if 'printf "o" > /proc/sysrq-trigger' in poweroff:
            errs.append("sbin/poweroff contains racy sysrq 'o'")
    if not mk_init:
        errs.append("missing mk_openwrt_initramfs.py")
    else:
        m_unshare = re.search(r'"\$UNSHARE_BIN"[^\n]*', mk_init)
        if not m_unshare or "--mount" not in m_unshare.group(0):
            errs.append("mk_openwrt_initramfs.py missing '$UNSHARE_BIN --mount' launch line")
        elif "--pid" in m_unshare.group(0):
            errs.append("mk_openwrt_initramfs.py passes --pid to $UNSHARE_BIN (breaks root PID-ns poweroff)")
    if errs:
        res.fail("Invariant 1: Hardware Poweroff", "; ".join(errs))
    else:
        res.ok("Invariant 1: Hardware Poweroff", "WDT disarm + mode-poweroff=0x20 + clean poweroff -f + root PID-ns")

    # 2. Touchscreen Warm-Boot Recovery
    ts_c = read("kernel-7.3.9/sitronix_mu5250_ts.c")
    scr_p = root / "rootfs-overlay/etc/init.d/u60-screen"
    scr = read("rootfs-overlay/etc/init.d/u60-screen")
    errs = []
    if not ts_c:
        errs.append("missing sitronix_mu5250_ts.c")
    else:
        if "msleep(100);" not in ts_c:
            errs.append("sitronix_mu5250_ts.c missing msleep(100);")
        m_rst = re.search(r"static void sitronix_hw_reset\b.*?\n\}", ts_c, flags=re.S)
        if m_rst and ("msleep(55);" in m_rst.group(0) or "msleep(85);" in m_rst.group(0)):
            errs.append("sitronix_hw_reset still uses msleep(55)/msleep(85);")
        if "u60-touch-probe-retry" not in ts_c:
            errs.append("sitronix_mu5250_ts.c missing u60-touch-probe-retry")
    if not scr:
        errs.append("missing rootfs-overlay/etc/init.d/u60-screen")
    else:
        ok_sh, sh_err = check_sh_syntax(scr_p)
        if not ok_sh:
            errs.append(f"u60-screen sh -n failed: {sh_err}")
        for tok in ("u60-touch-rebind-guard", "procd_set_param env TZ="):
            if tok not in scr:
                errs.append(f"u60-screen missing {tok}")
    if errs:
        res.fail("Invariant 2: Touchscreen Warm-Boot", "; ".join(errs))
    else:
        res.ok("Invariant 2: Touchscreen Warm-Boot", "msleep(100) + probe retry + rebind guard + TZ env")

    # 3. CPU Hygiene (Diag/Neighbors)
    ctl = read("rootfs-overlay/usr/bin/u60-ctl")
    venv_p = root / "rootfs-overlay/usr/libexec/u60-voice-env.sh"
    venv = read("rootfs-overlay/usr/libexec/u60-voice-env.sh")
    nbr_p = root / "rootfs-overlay/www/luci-static/resources/view/u60/neighbors.js"
    nbr = read("rootfs-overlay/www/luci-static/resources/view/u60/neighbors.js")
    errs = []
    if not ctl or "/bin/nice -n 10 ${QMI_DIAG} stream-neighbors ${NBR_JSON} ${NBR_ACTIVE} 15" not in ctl:
        errs.append("u60-ctl missing nice -n 10 / 15s TTL on stream-neighbors")
    if not venv:
        errs.append("missing u60-voice-env.sh")
    else:
        ok_sh, sh_err = check_sh_syntax(venv_p)
        if not ok_sh:
            errs.append(f"u60-voice-env.sh sh -n failed: {sh_err}")
        for line in venv.splitlines():
            if "exec " in line and "diag-router" in line and "/bin/nice -n 10" not in line:
                errs.append(f"u60-voice-env.sh un-niced diag-router exec: {line.strip()}")
    if not nbr:
        errs.append("missing neighbors.js")
    else:
        m_csn = re.search(r"var canStreamNbr\s*=[^\n]+;", nbr)
        if not m_csn or "!document.hidden" not in m_csn.group(0):
            errs.append("neighbors.js canStreamNbr missing !document.hidden guard")
        ok_js, js_err = check_js_syntax(nbr_p)
        if not ok_js:
            errs.append(f"neighbors.js node --check failed: {js_err}")
    if errs:
        res.fail("Invariant 3: CPU Hygiene", "; ".join(errs))
    else:
        res.ok("Invariant 3: CPU Hygiene", "diag-router & stream-neighbors nice -n 10, TTL=15s, !document.hidden")

    # 4. Wi-Fi 7 Low-Latency v2
    wmgr = read("rootfs-overlay/usr/sbin/u60-wifi-mgr")
    hapd_p = root / "rootfs-overlay/usr/libexec/u60-wifi-hapd.sh"
    hapd = read("rootfs-overlay/usr/libexec/u60-wifi-hapd.sh")
    errs = []
    if not wmgr:
        errs.append("missing u60-wifi-mgr")
    else:
        for tok in (
            "u60-wifi-lowlat-v2",
            "he_twt_responder=0",
            "he_bss_color=1",
            "uapsd_advertisement_enabled=0",
            "tx_queue_data2_cwmin=7",
            "tx_queue_data2_cwmax=31",
        ):
            if tok not in wmgr:
                errs.append(f"u60-wifi-mgr missing {tok}")
        if "tx_queue_data2_cwmax=5" in wmgr:
            errs.append("u60-wifi-mgr contains invalid tx_queue_data2_cwmax=5")
    if not hapd:
        errs.append("missing u60-wifi-hapd.sh")
    else:
        ok_sh, sh_err = check_sh_syntax(hapd_p)
        if not ok_sh:
            errs.append(f"u60-wifi-hapd.sh sh -n failed: {sh_err}")
        if "u60-wifi-lowlat" not in hapd:
            errs.append("u60-wifi-hapd.sh missing u60-wifi-lowlat")
    if errs:
        res.fail("Invariant 4: Wi-Fi 7 Low-Latency v2", "; ".join(errs))
    else:
        res.ok("Invariant 4: Wi-Fi 7 Low-Latency v2", "TWT=0, BSS color=1, U-APSD=0, cwmin=7/cwmax=31, hapd hook")

    # 5. Screen UI Features & pollfd Bounds
    ui = read("native-screen/src/ui_main.c")
    errs = []
    if not ui:
        errs.append("missing native-screen/src/ui_main.c")
    else:
        missing_syms = [sym for sym in UI_CUSTOM_SYMBOLS if sym not in ui]
        if missing_syms:
            errs.append(f"ui_main.c missing symbols: {', '.join(missing_syms)}")
        m_main_poll = re.search(
            r"(struct pollfd pfds\[(\d+)\];\s*int nfds\s*=\s*0[^\n]*\n(?:.*?\n){0,25}?\s*int pr\s*=\s*poll\(pfds,)",
            ui,
            flags=re.S,
        )
        if not m_main_poll:
            errs.append("could not locate main() struct pollfd pfds[N] .. poll(pfds, ...) block")
        else:
            cap = int(m_main_poll.group(2))
            block = m_main_poll.group(1)
            slots = len(re.findall(r"pfds\[nfds(?:\+\+)?\]", block))
            # Count distinct fd assignments (each slot uses pfds[nfds].fd or pfds[nfds++])
            fd_slots = len(re.findall(r"pfds\[nfds(?:\+\+)?\](?:\.fd\s*=|\s*=\s*\(struct pollfd\))", block))
            if fd_slots > cap:
                errs.append(f"pollfd overflow risk: capacity={cap} < fd_slots={fd_slots}")
    if errs:
        res.fail("Invariant 5: Screen UI & pollfd Bounds", "; ".join(errs))
    else:
        res.ok("Invariant 5: Screen UI & pollfd Bounds", f"15/15 symbols, pollfd cap={cap} >= slots={fd_slots}")

    # 6. USB-C Audio & Voiced PCM Socket
    voiced = read("src/u60-voiced.c")
    kcfg = read("kernel-7.3.9/kernel-7.3.9-u60pro.config")
    errs = []
    if not voiced or "u60-voice-pcm.sock" not in voiced:
        errs.append("src/u60-voiced.c missing u60-voice-pcm.sock")
    if not kcfg:
        errs.append("missing kernel-7.3.9/kernel-7.3.9-u60pro.config")
    elif stage == "post-patch":
        if not re.search(r"^CONFIG_SND_USB_AUDIO=y$", kcfg, flags=re.M):
            errs.append("kernel config missing CONFIG_SND_USB_AUDIO=y")
        if re.search(r"^CONFIG_BT=", kcfg, flags=re.M):
            errs.append("kernel config unexpectedly enables CONFIG_BT=")
        if re.search(r"^CONFIG_WIREGUARD=", kcfg, flags=re.M):
            errs.append("kernel config unexpectedly enables CONFIG_WIREGUARD=")
    if errs:
        res.fail("Invariant 6: USB Audio & Voiced PCM", "; ".join(errs))
    else:
        detail = "u60-voice-pcm.sock + CONFIG_SND_USB_AUDIO=y, no BT/WG" if stage == "post-patch" else "u60-voice-pcm.sock + kernel config present"
        res.ok("Invariant 6: USB Audio & Voiced PCM", detail)

    # 7. Zero Bloat / Policy Guard
    owrt_cfg = read("configs/u60-b31-stage5.config")
    errs = []
    if not owrt_cfg:
        errs.append("missing configs/u60-b31-stage5.config")
    elif stage == "post-patch":
        for line in owrt_cfg.splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            low = s.lower()
            if any(tok in low for tok in BLOAT_TOKENS) and re.search(r"=(y|m)$", low):
                errs.append(f"forbidden package enabled in stage5 config: {s}")
    if errs:
        res.fail("Invariant 7: Zero Bloat Guard", "; ".join(errs))
    else:
        detail = "no openclash/mihomo/wireguard/bluez/sngrep enabled" if stage == "post-patch" else "stage5 config present"
        res.ok("Invariant 7: Zero Bloat Guard", detail)

    # 8. Wi-Fi Idle-Sleep & Wake Safety
    wifi_js_p = root / "rootfs-overlay/www/luci-static/resources/view/u60/wifi.js"
    wifi_js = read("rootfs-overlay/www/luci-static/resources/view/u60/wifi.js")
    errs = []
    if not core_patch or "SW_CLEAR_FLUSH_MODE" not in core_patch:
        errs.append("core patch missing SW_CLEAR_FLUSH_MODE")
    if not wmgr:
        errs.append("missing u60-wifi-mgr")
    else:
        for tok in ("IDLE_WAKING_FILE", "u60-wifi-idle-wake-fix", "pcie_wake_failed", "/usr/sbin/u60-net-opt"):
            if tok not in wmgr:
                errs.append(f"u60-wifi-mgr missing {tok}")
    if not wifi_js:
        errs.append("missing wifi.js")
    else:
        for tok in ("u60-wifi-idle-ui-fix", "idlePendUntil", "wakePendUntil", "max-width:100%"):
            if tok not in wifi_js:
                errs.append(f"wifi.js missing {tok}")
        ok_js, js_err = check_js_syntax(wifi_js_p)
        if not ok_js:
            errs.append(f"wifi.js node --check failed: {js_err}")
    if errs:
        res.fail("Invariant 8: Wi-Fi Idle-Sleep & Wake Safety", "; ".join(errs))
    else:
        res.ok("Invariant 8: Wi-Fi Idle-Sleep & Wake Safety", "SW_CLEAR_FLUSH_MODE + idle-wake-fix + u60-net-opt + wifi.js guards")

    # 9. Long SMS Concatenation & Merge + Usage Query Bark/Wake Suppression
    modemd = read("rootfs-overlay/usr/sbin/u60-modemd")
    bark = read("rootfs-overlay/usr/sbin/u60-bark")
    state_h = read("native-screen/include/state.h")
    state_c = read("native-screen/src/state.c")
    errs = []
    if not ctl:
        errs.append("missing u60-ctl")
    else:
        for tok in ("u60-sms-merge-v1", "merge_split_sms", "ids_csv"):
            if tok not in ctl:
                errs.append(f"u60-ctl missing {tok}")
    if not modemd:
        errs.append("missing u60-modemd")
    else:
        for tok in ("u60-sms-merge-v1", "prev_sms_raw_cnt", ".u60-usage-querying"):
            if tok not in modemd:
                errs.append(f"u60-modemd missing {tok}")
    if bark and ".u60-usage-querying" not in bark:
        errs.append("u60-bark missing .u60-usage-querying guard")
    if not state_h:
        errs.append("missing native-screen/include/state.h")
    else:
        for tok in ("char ids[128];", "char text[4096];"):
            if tok not in state_h:
                errs.append(f"state.h missing {tok}")
    if not state_c:
        errs.append("missing native-screen/src/state.c")
    elif "ids_csv" not in state_c:
        errs.append("state.c missing ids_csv")
    if not ui or "wlines[160][128]" not in ui:
        errs.append("ui_main.c missing wlines[160][128]")
    if errs:
        res.fail("Invariant 9: Long SMS Merge", "; ".join(errs))
    else:
        res.ok("Invariant 9: Long SMS Merge", "u60-ctl + u60-modemd/bark + state.h/c + wlines[160] active")


def render_report(
    stage: str,
    old_sha: str,
    new_sha: str,
    res: AuditResult,
) -> str:
    status = "PASS" if res.passed else "FAIL"
    lines = [
        f"## Upstream Regression Audit ({stage}) — {status}",
        "",
    ]
    if old_sha or new_sha:
        lines.append(f"- Range: `{old_sha or 'n/a'}` → `{new_sha or 'n/a'}`")
    if res.commits:
        lines.append(f"- Upstream commits ({len(res.commits)}):")
        for c in res.commits[:20]:
            lines.append(f"  - `{c}`")
    if res.touched_subsystems:
        lines.append("")
        lines.append("### Touched Protected Subsystems")
        for subsys, hits in res.touched_subsystems:
            lines.append(f"- **{subsys}**: " + ", ".join(f"`{h}`" for h in hits))
    if res.patch_logs:
        lines.append("")
        lines.append("### Dry-Run Patch Compatibility")
        lines.append("| Patch | Status | Detail |")
        lines.append("| :--- | :---: | :--- |")
        for name, ok, detail in res.patch_logs:
            short = detail.replace("\n", " ").replace("|", "\\|")[:140]
            lines.append(f"| `{name}` | {'PASS' if ok else '**FAIL**'} | {short} |")
    lines.append("")
    lines.append("### Regression Invariants")
    lines.append("| Check | Status | Detail |")
    lines.append("| :--- | :---: | :--- |")
    for name, ok, detail in res.checks:
        short = detail.replace("\n", " ").replace("|", "\\|")[:200]
        lines.append(f"| {name} | {'PASS' if ok else '**FAIL**'} | {short} |")
    if not res.passed:
        lines.append("")
        lines.append("### Action Required")
        lines.append("Upstream changes broke one or more custom patch anchors or historical bug-fix invariants. Build was blocked to prevent silently reintroducing regressions.")
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="Automated upstream regression audit gate for U60 Pro")
    ap.add_argument("--stage", choices=("pre-patch", "post-patch"), required=True)
    ap.add_argument("--repo", required=True, help="Path to upstream source tree")
    ap.add_argument("--self-dir", required=True, help="Path to mwrt-build repo")
    ap.add_argument("--old-sha", default="")
    ap.add_argument("--new-sha", default="")
    ap.add_argument("--report-file", default="")
    args = ap.parse_args()

    repo = Path(args.repo).resolve()
    self_dir = Path(args.self_dir).resolve()
    res = AuditResult()

    if args.stage == "pre-patch":
        collect_upstream_diff(repo, args.old_sha, args.new_sha, res)
        with tempfile.TemporaryDirectory(prefix="u60-audit-") as td:
            tmp_root = Path(td)
            copy_for_dryrun(repo, tmp_root)
            run_dryrun_patches(tmp_root, self_dir, res)
            check_invariants(tmp_root, args.stage, res)
    else:
        check_invariants(repo, args.stage, res)

    report = render_report(args.stage, args.old_sha, args.new_sha, res)
    if args.report_file:
        rp = Path(args.report_file)
        rp.parent.mkdir(parents=True, exist_ok=True)
        rp.write_text(report, "utf-8")

    return 0 if res.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
