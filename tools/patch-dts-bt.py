#!/usr/bin/env python3
"""Patch kernel-7.3.9/sdx75-zte-mu5250.dts to enable WCN7850 Bluetooth 5.4
over QUPv3 SE3 4-wire HS-UART (serial@98c000, GPIO52-55, GIC_SPI 340)
as confirmed from the stock MU5250 (0x2010022) DTB.
"""
import sys
from pathlib import Path

p = Path(sys.argv[1])
s = p.read_text("utf-8")

if "qcom,wcn7850-bt" in s:
    print("DTS already patched for WCN7850 Bluetooth, skipping.")
    sys.exit(0)

# 1. Add QUPv3 SE3 4-wire BT HS-UART pinctrl + serial@98c000 with qcom,wcn7850-bt serdev child
anchor = "&uart1 {\n\tstatus = \"okay\";\n};"
assert anchor in s, "missing &uart1 anchor in sdx75-zte-mu5250.dts"

bt_dts = """&uart1 {
\tstatus = "okay";
};

&qupv3_id_0 {
\tuart3_bt: serial@98c000 {
\t\tcompatible = "qcom,geni-uart";
\t\treg = <0x0 0x0098c000 0x0 0x4000>;
\t\tclock-names = "se";
\t\tclocks = <&gcc GCC_QUPV3_WRAP0_S3_CLK>;
\t\tinterrupts-extended = <&intc GIC_SPI 340 IRQ_TYPE_LEVEL_HIGH>,
\t\t\t\t      <&tlmm 55 IRQ_TYPE_EDGE_FALLING>;
\t\tinterrupt-names = "core", "wakeup";
\t\tpinctrl-names = "default", "sleep";
\t\tpinctrl-0 = <&qupv3_se3_bt_active>;
\t\tpinctrl-1 = <&qupv3_se3_bt_sleep>;
\t\tstatus = "okay";

\t\tbluetooth {
\t\t\tcompatible = "qcom,wcn7850-bt";
\t\t\tmax-speed = <3200000>;
\t\t\tvddrfacmn-supply = <&vreg_pmu_rfa_cmn>;
\t\t\tvddaon-supply = <&vreg_pmu_aon_0p59>;
\t\t\tvddbtcmx-supply = <&vreg_pmu_btcmx_0p85>;
\t\t\tvddrfa0p8-supply = <&vreg_pmu_rfa_0p8>;
\t\t\tvddrfa1p2-supply = <&vreg_pmu_rfa_1p2>;
\t\t\tvddrfa1p8-supply = <&vreg_pmu_rfa_1p8>;
\t\t};
\t};
};"""

s = s.replace(anchor, bt_dts, 1)

# 2. Add qupv3_se3_bt_active / qupv3_se3_bt_sleep pinctrl states under &tlmm
tlmm_anchor = "&tlmm {\n"
assert tlmm_anchor in s, "missing &tlmm anchor in sdx75-zte-mu5250.dts"

bt_pins = """&tlmm {
\tqupv3_se3_bt_active: qupv3-se3-bt-active-state {
\t\tcts-pins {
\t\t\tpins = "gpio52";
\t\t\tfunction = "qup_se3_l0";
\t\t\tdrive-strength = <2>;
\t\t\tbias-disable;
\t\t};
\t\trts-pins {
\t\t\tpins = "gpio53";
\t\t\tfunction = "qup_se3_l1";
\t\t\tdrive-strength = <2>;
\t\t\tbias-pull-down;
\t\t};
\t\ttx-pins {
\t\t\tpins = "gpio54";
\t\t\tfunction = "qup_se3_l2";
\t\t\tdrive-strength = <2>;
\t\t\tbias-pull-up;
\t\t};
\t\trx-pins {
\t\t\tpins = "gpio55";
\t\t\tfunction = "qup_se3_l3";
\t\t\tdrive-strength = <2>;
\t\t\tbias-disable;
\t\t};
\t};

\tqupv3_se3_bt_sleep: qupv3-se3-bt-sleep-state {
\t\tcts-pins {
\t\t\tpins = "gpio52";
\t\t\tfunction = "qup_se3_l0";
\t\t\tdrive-strength = <2>;
\t\t\tbias-disable;
\t\t};
\t\trts-pins {
\t\t\tpins = "gpio53";
\t\t\tfunction = "qup_se3_l1";
\t\t\tdrive-strength = <2>;
\t\t\tbias-pull-down;
\t\t};
\t\ttx-pins {
\t\t\tpins = "gpio54";
\t\t\tfunction = "qup_se3_l2";
\t\t\tdrive-strength = <2>;
\t\t\tbias-pull-up;
\t\t};
\t\trx-pins {
\t\t\tpins = "gpio55";
\t\t\tfunction = "gpio";
\t\t\tdrive-strength = <2>;
\t\t\tbias-pull-down;
\t\t};
\t};

"""

s = s.replace(tlmm_anchor, bt_pins, 1)

# 3. Also add serial1 alias for uart3_bt so geni-serial assigns deterministic port index
alias_anchor = "\t\tserial0 = &uart1;\n"
if alias_anchor in s:
    s = s.replace(alias_anchor, "\t\tserial0 = &uart1;\n\t\tserial1 = &uart3_bt;\n", 1)

p.write_text(s, "utf-8")
print("Successfully patched WCN7850 Bluetooth into", p)
