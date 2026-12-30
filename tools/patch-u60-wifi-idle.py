#!/usr/bin/env python3
"""Idempotent patcher for U60 Pro Wi-Fi idle-sleep wake safety, u60-net-opt persistence & wifi.js UI sync.

Usage:
    python3 tools/patch-u60-wifi-idle.py <target-root>

Works on both the CI source tree (`src/` containing `rootfs-overlay/`) and a live rootfs (`/`).
"""
from pathlib import Path
import sys


def resolve(root: Path, rel_overlay: str, rel_live: str) -> Path:
    p = root / rel_overlay
    if p.is_file():
        return p
    return root / rel_live


def patch_wifi_mgr(root: Path) -> None:
    p = resolve(root, "rootfs-overlay/usr/sbin/u60-wifi-mgr", "usr/sbin/u60-wifi-mgr")
    if not p.is_file():
        raise AssertionError(f"missing u60-wifi-mgr under {root}")
    s = p.read_text("utf-8")
    changed = False

    # Fix 1: schedule_apply_bg() must also call resume_ext_if_paused()
    if "/* u60-wifi-idle-wake-fix */" not in s:
        anchor_bg = (
            "\tif (fs.access(IDLE_SLEEP_FILE))\n"
            "\t\tfs.writefile(IDLE_WAKING_FILE, '' + time());\n"
            "\tfs.unlink(IDLE_SLEEP_FILE);\n"
            "\tfs.writefile(IDLE_SINCE_FILE, '' + mono_uptime_sec());\n"
        )
        assert anchor_bg in s, f"schedule_apply_bg anchor not found in {p}"
        repl_bg = (
            anchor_bg
            + "\t/* u60-wifi-idle-wake-fix */\n"
            + "\tresume_ext_if_paused();\n"
        )
        s = s.replace(anchor_bg, repl_bg, 1)
        changed = True

    # Fix 2: re-apply u60-net-opt after u60-perf-tune.sh runtime so IRQ/RPS/tcp_rmem/txqueuelen stay tuned
    netopt_line = "\tsh_rc('[ -x /usr/sbin/u60-net-opt ] && /usr/sbin/u60-net-opt');"
    if netopt_line not in s:
        anchor_perf = "\tsh_rc('[ -x /usr/libexec/u60-perf-tune.sh ] && /usr/libexec/u60-perf-tune.sh runtime');"
        assert anchor_perf in s, f"u60-perf-tune.sh runtime anchor not found in {p}"
        s = s.replace(anchor_perf, anchor_perf + "\n" + netopt_line, 1)
        changed = True

    # Fix 3: apply_wifi_checked() retries once on pcie_wake_failed and never rolls back user UCI config
    if "st.error == 'pcie_wake_failed'" not in s:
        anchor_chk = (
            "\t\tlet cfg_snap = fs.readfile('/etc/config/u60_wifi') || '';\n"
            "\t\tst = apply_wifi();\n"
        )
        assert anchor_chk in s, f"apply_wifi_checked anchor not found in {p}"
        repl_chk = (
            anchor_chk
            + "\t\tif (st && st.error == 'pcie_wake_failed') {\n"
            + "\t\t\t// Never roll back user UCI radio config on transient PCIe wake failure; retry once after settling\n"
            + "\t\t\tsleep(2000);\n"
            + "\t\t\tst = apply_wifi();\n"
            + "\t\t\tif (st && st.error == 'pcie_wake_failed')\n"
            + "\t\t\t\tbreak;\n"
            + "\t\t}\n"
        )
        s = s.replace(anchor_chk, repl_chk, 1)
        changed = True

    # Fix 4: set-idle response includes _cfg_ts so wifi.js can reject stale status polls
    old_idle_resp = "\t\tprint(sprintf('%J\\n', { ok: true, idle_off_min: mins, idle_sleeping: !!fs.access(IDLE_SLEEP_FILE) }));"
    new_idle_resp = "\t\tprint(sprintf('%J\\n', { ok: true, _cfg_ts: read_cfg_stamp(), idle_off_min: mins, idle_sleeping: !!fs.access(IDLE_SLEEP_FILE) }));"
    if new_idle_resp not in s:
        assert old_idle_resp in s, f"set-idle response anchor not found in {p}"
        s = s.replace(old_idle_resp, new_idle_resp, 1)
        changed = True

    if changed:
        p.write_text(s, "utf-8")
        print(f"[patch-u60-wifi-idle] Patched {p} (wake resume + u60-net-opt + pcie_wake_failed guard + _cfg_ts)")
    else:
        print(f"[patch-u60-wifi-idle] Already patched: {p}")


def patch_wifi_js(root: Path) -> None:
    p = resolve(
        root,
        "rootfs-overlay/www/luci-static/resources/view/u60/wifi.js",
        "www/luci-static/resources/view/u60/wifi.js",
    )
    if not p.is_file():
        raise AssertionError(f"missing wifi.js under {root}")
    s = p.read_text("utf-8")
    changed = False

    # 1) Pending guard fields
    if "/* u60-wifi-idle-ui-fix */" not in s:
        anchor_fields = "\tlastShownRollbackTs: 0,\n"
        assert anchor_fields in s, f"lastShownRollbackTs anchor not found in {p}"
        repl_fields = (
            anchor_fields
            + "\t/* u60-wifi-idle-ui-fix */\n"
            + "\tidlePendUntil: 0,\n"
            + "\tidlePendVal: null,\n"
            + "\twakePendUntil: 0,\n"
        )
        s = s.replace(anchor_fields, repl_fields, 1)
        changed = True

    # 2) Guard idleSleeping & idleMin in refreshLiveUi()
    old_sleep = "\t\tvar idleSleeping = !!wf.idle_sleeping;\n"
    new_sleep = "\t\tvar idleSleeping = (Date.now() <= this.wakePendUntil) ? false : !!wf.idle_sleeping;\n"
    if new_sleep not in s:
        assert old_sleep in s, f"idleSleeping anchor not found in {p}"
        s = s.replace(old_sleep, new_sleep, 1)
        changed = True

    old_min = "\t\tvar idleMin = (wf.idle_off_min != null) ? Number(wf.idle_off_min) : 10;\n"
    new_min = (
        "\t\tvar idlePendActive = (this.idlePendVal != null && Date.now() <= this.idlePendUntil);\n"
        "\t\tvar idleMin = idlePendActive ? Number(this.idlePendVal) : ((wf.idle_off_min != null) ? Number(wf.idle_off_min) : 10);\n"
        "\t\tif (idlePendActive && wf.idle_off_min != null && Number(wf.idle_off_min) === Number(this.idlePendVal)) {\n"
        "\t\t\tthis.idlePendUntil = 0;\n"
        "\t\t\tthis.idlePendVal = null;\n"
        "\t\t}\n"
    )
    if "var idlePendActive =" not in s:
        assert old_min in s, f"idleMin anchor not found in {p}"
        s = s.replace(old_min, new_min, 1)
        changed = True

    old_sync_sel = "\t\tif (idleSel && canSyncChecks && document.activeElement !== idleSel && wf.idle_off_min != null) {"
    new_sync_sel = "\t\tif (idleSel && canSyncChecks && !idlePendActive && document.activeElement !== idleSel && wf.idle_off_min != null) {"
    if new_sync_sel not in s:
        assert old_sync_sel in s, f"idleSel sync anchor not found in {p}"
        s = s.replace(old_sync_sel, new_sync_sel, 1)
        changed = True

    # 3) wakeBtn click guard + immediate UI feedback
    old_wake = (
        "\t\t\t\t\t'click': function(ev) {\n"
        "\t\t\t\t\t\tvar btn = ev.currentTarget;\n"
        "\t\t\t\t\t\tbtn.disabled = true;\n"
        "\t\t\t\t\t\treturn fs.exec('/usr/sbin/u60-wifi-mgr', [ 'idle-wake', '--bg' ]).then(function(res) {\n"
        "\t\t\t\t\t\t\tvar j = {};\n"
        "\t\t\t\t\t\t\ttry { j = JSON.parse((res && res.stdout) || '{}'); } catch (e) {}\n"
        "\t\t\t\t\t\t\ttoastInfo('正在唤醒并恢复无线热点…');\n"
        "\t\t\t\t\t\t\tif (btn && btn.parentNode) btn.style.display = 'none';\n"
        "\t\t\t\t\t\t\tself.refreshLiveUi(j);\n"
        "\t\t\t\t\t\t});\n"
        "\t\t\t\t\t}"
    )
    new_wake = (
        "\t\t\t\t\t'click': function(ev) {\n"
        "\t\t\t\t\t\tvar btn = ev.currentTarget;\n"
        "\t\t\t\t\t\tbtn.disabled = true;\n"
        "\t\t\t\t\t\tself.wakePendUntil = Date.now() + 15000;\n"
        "\t\t\t\t\t\tself.dirtyToggleUntil = Date.now() + 8000;\n"
        "\t\t\t\t\t\tself.idleSleeping = false;\n"
        "\t\t\t\t\t\tvar _ic = document.getElementById('u60-wf-idle-card');\n"
        "\t\t\t\t\t\tif (_ic) _ic.style.border = '1px solid rgba(148,163,184,0.22)';\n"
        "\t\t\t\t\t\tvar _it = document.getElementById('u60-wf-idle-title');\n"
        "\t\t\t\t\t\tvar _is = document.getElementById('u60-wf-idle-min');\n"
        "\t\t\t\t\t\tvar _im = _is ? Number(_is.value) : 10;\n"
        "\t\t\t\t\t\tif (_it) _it.textContent = '空闲自动休眠：' + (_im > 0 ? ('已启用（' + _im + ' 分钟无无线终端接入自动休眠）') : '已关闭（保持常开）');\n"
        "\t\t\t\t\t\tif (btn && btn.parentNode) btn.style.display = 'none';\n"
        "\t\t\t\t\t\treturn fs.exec('/usr/sbin/u60-wifi-mgr', [ 'idle-wake', '--bg' ]).then(function(res) {\n"
        "\t\t\t\t\t\t\tvar j = {};\n"
        "\t\t\t\t\t\t\ttry { j = JSON.parse((res && res.stdout) || '{}'); } catch (e) {}\n"
        "\t\t\t\t\t\t\tif (j && j._cfg_ts) self.lastSavedCfgTs = Math.max(self.lastSavedCfgTs, Number(j._cfg_ts));\n"
        "\t\t\t\t\t\t\ttoastInfo('正在唤醒并恢复无线热点…');\n"
        "\t\t\t\t\t\t\tif (j && j.radios) self.refreshLiveUi(j);\n"
        "\t\t\t\t\t\t});\n"
        "\t\t\t\t\t}"
    )
    if "self.wakePendUntil = Date.now() + 15000;" not in s:
        assert old_wake in s, f"wakeBtn click anchor not found in {p}"
        s = s.replace(old_wake, new_wake, 1)
        changed = True

    # 4) Fix select width clipping & add idlePendVal/idlePendUntil guard on change
    old_sel = (
        "\t\t\t\t\t'style': 'min-width:230px;',\n"
        "\t\t\t\t\t'change': function(ev) {\n"
        "\t\t\t\t\t\tvar v = ev.target.value;\n"
        "\t\t\t\t\t\treturn fs.exec('/usr/sbin/u60-wifi-mgr', [ 'set-idle', v, '--bg' ]).then(function(res) {\n"
        "\t\t\t\t\t\t\tvar j = {};\n"
        "\t\t\t\t\t\t\ttry { j = JSON.parse((res && res.stdout) || '{}'); } catch (e) {}\n"
        "\t\t\t\t\t\t\tvar n = Number(v);\n"
        "\t\t\t\t\t\t\tvar tEl = document.getElementById('u60-wf-idle-title');\n"
        "\t\t\t\t\t\t\tif (tEl && (!self.idleSleeping || n === 0)) {\n"
        "\t\t\t\t\t\t\t\ttEl.textContent = '空闲自动休眠：' + (n > 0 ? ('已启用（' + n + ' 分钟无无线终端接入自动休眠）') : '已关闭（保持常开）');\n"
        "\t\t\t\t\t\t\t}\n"
        "\t\t\t\t\t\t\ttoastInfo(n > 0 ? ('已设置 ' + n + ' 分钟空闲自动休眠') : '已关闭无线热点空闲自动休眠');\n"
        "\t\t\t\t\t\t\tif (j && j.radios) self.refreshLiveUi(j);\n"
        "\t\t\t\t\t\t});\n"
        "\t\t\t\t\t}"
    )
    new_sel = (
        "\t\t\t\t\t'style': 'min-width:200px;max-width:100%;box-sizing:border-box;',\n"
        "\t\t\t\t\t'change': function(ev) {\n"
        "\t\t\t\t\t\tvar v = ev.target.value;\n"
        "\t\t\t\t\t\tvar n = Number(v);\n"
        "\t\t\t\t\t\tself.idlePendVal = n;\n"
        "\t\t\t\t\t\tself.idlePendUntil = Date.now() + 12000;\n"
        "\t\t\t\t\t\tself.dirtyToggleUntil = Date.now() + 6000;\n"
        "\t\t\t\t\t\tif (n === 0) {\n"
        "\t\t\t\t\t\t\tself.wakePendUntil = Date.now() + 15000;\n"
        "\t\t\t\t\t\t\tself.idleSleeping = false;\n"
        "\t\t\t\t\t\t\tvar wBtn = document.getElementById('u60-wf-wake-btn');\n"
        "\t\t\t\t\t\t\tif (wBtn) wBtn.style.display = 'none';\n"
        "\t\t\t\t\t\t\tvar cEl = document.getElementById('u60-wf-idle-card');\n"
        "\t\t\t\t\t\t\tif (cEl) cEl.style.border = '1px solid rgba(148,163,184,0.22)';\n"
        "\t\t\t\t\t\t}\n"
        "\t\t\t\t\t\tvar tEl0 = document.getElementById('u60-wf-idle-title');\n"
        "\t\t\t\t\t\tif (tEl0 && (!self.idleSleeping || n === 0)) {\n"
        "\t\t\t\t\t\t\ttEl0.textContent = '空闲自动休眠：' + (n > 0 ? ('已启用（' + n + ' 分钟无无线终端接入自动休眠）') : '已关闭（保持常开）');\n"
        "\t\t\t\t\t\t}\n"
        "\t\t\t\t\t\treturn fs.exec('/usr/sbin/u60-wifi-mgr', [ 'set-idle', v, '--bg' ]).then(function(res) {\n"
        "\t\t\t\t\t\t\tvar j = {};\n"
        "\t\t\t\t\t\t\ttry { j = JSON.parse((res && res.stdout) || '{}'); } catch (e) {}\n"
        "\t\t\t\t\t\t\tif (j && j._cfg_ts) self.lastSavedCfgTs = Math.max(self.lastSavedCfgTs, Number(j._cfg_ts));\n"
        "\t\t\t\t\t\t\ttoastInfo(n > 0 ? ('已设置 ' + n + ' 分钟空闲自动休眠') : '已关闭无线热点空闲自动休眠');\n"
        "\t\t\t\t\t\t\tif (j && j.radios) self.refreshLiveUi(j);\n"
        "\t\t\t\t\t\t});\n"
        "\t\t\t\t\t}"
    )
    if "max-width:100%;box-sizing:border-box;" not in s:
        assert old_sel in s, f"idle-min select anchor not found in {p}"
        s = s.replace(old_sel, new_sel, 1)
        changed = True

    if changed:
        p.write_text(s, "utf-8")
        print(f"[patch-u60-wifi-idle] Patched {p} (idlePendUntil + wakePendUntil + select width fix)")
    else:
        print(f"[patch-u60-wifi-idle] Already patched: {p}")


def patch_perf_tune(root: Path) -> None:
    p = resolve(root, "rootfs-overlay/usr/libexec/u60-perf-tune.sh", "usr/libexec/u60-perf-tune.sh")
    if not p.is_file():
        return
    s = p.read_text("utf-8")
    hook = '\t[ -x /usr/sbin/u60-net-opt ] && /usr/sbin/u60-net-opt >/dev/null 2>&1 || :\n'
    if hook in s:
        print(f"[patch-u60-wifi-idle] Already patched: {p}")
        return
    anchor = '\tsysctl -qw net.netfilter.nf_conntrack_tcp_be_liberal=1 2>/dev/null || :\n'
    assert anchor in s, f"tune_runtime tail anchor not found in {p}"
    p.write_text(s.replace(anchor, anchor + hook, 1), "utf-8")
    print(f"[patch-u60-wifi-idle] Patched {p} (preserve u60-net-opt after tune_runtime)")


def main() -> int:
    if len(sys.argv) != 2:
        print(f"Usage: {sys.argv[0]} <target-root>", file=sys.stderr)
        return 2
    root = Path(sys.argv[1])
    patch_wifi_mgr(root)
    patch_wifi_js(root)
    patch_perf_tune(root)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
