#!/usr/bin/env python3
"""Idempotent Wi-Fi 7 low-latency patcher for ZTE U60 Pro (MU5250 / WCN7850).

Patches:
  A) u60-wifi-mgr:
     - Injects uapsd_advertisement_enabled=0, disassoc_low_ack=0,
       ap_max_inactivity=300 in build_hapd_conf() after bss_transition=1.
       (NOTE: Do NOT set beacon_int=50 globally — WCN7850 ath12k rejects
       beacon_int=50 after DFS-CAC-COMPLETED on ch36 EHT160 with
       "Failed to set beacon parameters".)
     - Injects he_twt_responder=0 and he_bss_color=1 after ieee80211ax=1 in
       the 2.4G / 5G / 6G band blocks.
     - Does NOT write multicast_to_unicast=1 into hostapd conf (unsupported key).
  B) u60-wifi-hapd.sh:
     - Enables bridge port multicast_to_unicast=1 and disables interface
       power_save after attaching wlan2 / $_ifn to br-lan.
"""

import os
import sys

MARKER_MGR = "/* u60-wifi-lowlat */"
MARKER_HAPD = "# u60-wifi-lowlat"


def patch_wifi_mgr(path: str) -> bool:
    if not os.path.isfile(path):
        print(f"[patch-u60-wifi-lowlat] SKIP (missing): {path}")
        return False

    with open(path, "r", encoding="utf-8") as f:
        src = f.read()

    if MARKER_MGR in src:
        print(f"[patch-u60-wifi-lowlat] Already patched: {path}")
        return False

    updated = src

    # 1) Common hostapd options after bss_transition=1
    common_targets = [
        "\t\t`bss_transition=1`);\n",
        "\t\t'bss_transition=1');\n",
    ]
    common_matched = False
    for target in common_targets:
        if target in updated:
            replacement = (
                target
                + "\t" + MARKER_MGR + "\n"
                + "\tpush(lines,\n"
                + "\t\t'uapsd_advertisement_enabled=0',\n"
                + "\t\t'disassoc_low_ack=0',\n"
                + "\t\t'ap_max_inactivity=300');\n"
            )
            updated = updated.replace(target, replacement, 1)
            common_matched = True
            break

    if not common_matched:
        raise RuntimeError(f"Anchor bss_transition=1 not found in {path}")

    # 2) Band-specific HE options (2g, 5g, 6g) after 'ieee80211ax=1',
    ax_target = "'ieee80211ax=1',"
    ax_count = updated.count(ax_target)
    if ax_count != 3:
        raise RuntimeError(
            f"Expected 3 occurrences of {ax_target!r} in {path}, found {ax_count}"
        )

    ax_replacement = (
        "'ieee80211ax=1',\n"
        "\t\t\t'he_twt_responder=0',\n"
        "\t\t\t'he_bss_color=1',"
    )
    updated = updated.replace(ax_target, ax_replacement)

    if updated != src:
        with open(path, "w", encoding="utf-8") as f:
            f.write(updated)
        print(f"[patch-u60-wifi-lowlat] Patched: {path} (common + {ax_count} bands)")
        return True
    return False


def patch_hapd_sh(path: str) -> bool:
    if not os.path.isfile(path):
        print(f"[patch-u60-wifi-lowlat] SKIP (missing): {path}")
        return False

    with open(path, "r", encoding="utf-8") as f:
        src = f.read()

    if MARKER_HAPD in src:
        print(f"[patch-u60-wifi-lowlat] Already patched: {path}")
        return False

    updated = src
    changes = 0

    # 1) MLO branch: wlan2
    mlo_target = "\t\t\t\t\t\t\t\tip link set dev wlan2 master br-lan 2>/dev/null || :\n"
    if mlo_target in updated:
        mlo_repl = (
            mlo_target
            + "\t\t\t\t\t\t\t\t" + MARKER_HAPD + "\n"
            + '\t\t\t\t\t\t\t\techo 1 > "/sys/class/net/wlan2/brport/multicast_to_unicast" 2>/dev/null || :\n'
            + "\t\t\t\t\t\t\t\tiw dev wlan2 set power_save off 2>/dev/null || :\n"
        )
        updated = updated.replace(mlo_target, mlo_repl, 1)
        changes += 1

    # 2) Single/dual AP branch: "$_ifn"
    ap_target = '\t\t\t\t\t\t\t\t\tip link set dev "$_ifn" master br-lan 2>/dev/null || :\n'
    if ap_target in updated:
        ap_repl = (
            ap_target
            + "\t\t\t\t\t\t\t\t\t" + MARKER_HAPD + "\n"
            + '\t\t\t\t\t\t\t\t\techo 1 > "/sys/class/net/${_ifn}/brport/multicast_to_unicast" 2>/dev/null || :\n'
            + '\t\t\t\t\t\t\t\t\tiw dev "${_ifn}" set power_save off 2>/dev/null || :\n'
        )
        updated = updated.replace(ap_target, ap_repl, 1)
        changes += 1

    if changes == 0:
        raise RuntimeError(f"No master br-lan anchors found in {path}")

    with open(path, "w", encoding="utf-8") as f:
        f.write(updated)
    print(f"[patch-u60-wifi-lowlat] Patched: {path} ({changes} hook(s))")
    return True


def main() -> int:
    wifi_mgr = sys.argv[1] if len(sys.argv) > 1 else "/usr/sbin/u60-wifi-mgr"
    hapd_sh = sys.argv[2] if len(sys.argv) > 2 else "/usr/libexec/u60-wifi-hapd.sh"
    patch_wifi_mgr(wifi_mgr)
    patch_hapd_sh(hapd_sh)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
