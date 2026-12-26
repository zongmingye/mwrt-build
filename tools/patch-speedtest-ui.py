#!/usr/bin/env python3
"""Idempotent auto-scaling Y-axis / gauge / 1-decimal legend patcher for LuCI speedtest/index.htm."""

import os
import sys

MARKER = "/* u60-speedtest-autoscale */"


def patch_speedtest(path: str) -> bool:
    if not os.path.isfile(path):
        print(f"[patch-speedtest-ui] SKIP (missing): {path}")
        return False

    with open(path, "r", encoding="utf-8") as f:
        src = f.read()

    if MARKER in src:
        print(f"[patch-speedtest-ui] Already patched: {path}")
        return False

    updated = src

    # 1) Inject niceScale(v) and switch GA initial scale + buildGauge to dynamic scale
    old_scale = "  const SCALE = 1000;\n"
    new_scale = (
        f"  {MARKER}\n"
        "  const SCALE = 1000;\n"
        "  const niceScale = v => {\n"
        "    const n = Number(v) || 0;\n"
        "    if (n <= 0) return 100;\n"
        "    const steps = [10, 20, 50, 100, 150, 200, 300, 500, 800, 1000, 1500, 2000, 3000];\n"
        "    for (const s of steps) { if (n <= s) return s; }\n"
        "    return Math.ceil(n / 500) * 500;\n"
        "  };\n"
    )
    if old_scale not in updated:
        raise RuntimeError("SCALE anchor not found in speedtest/index.htm")
    updated = updated.replace(old_scale, new_scale, 1)

    old_gauge = """  function buildGauge(host) {
    const svg = svel('svg', { viewBox: '0 0 360 280' })
    const d = arcPath(GA.r, GA.start, GA.start + GA.sweep)
    const track = svel('path', { d, class: 'st-track', 'stroke-width': '9' })
    const prog = svel('path', { d, class: 'st-arc', 'stroke-width': '9' })
    svg.appendChild(track); svg.appendChild(prog)
    for (const mk of [0, GA.max]) { const dg = GA.start + (mk / GA.max) * GA.sweep, lp = pol(GA.r - 20, dg), tx = svel('text', { x: lp[0].toFixed(1), y: (lp[1] + 3).toFixed(1), class: 'st-ticklab', 'text-anchor': 'middle' }); tx.textContent = mk; svg.appendChild(tx) }
    host.appendChild(svg)
    const len = prog.getTotalLength(); prog.style.strokeDasharray = len; prog.style.strokeDashoffset = len
    return { set(v) { prog.style.strokeDashoffset = len * (1 - Math.max(0, Math.min(1, v / GA.max))) } }
  }"""

    new_gauge = """  function buildGauge(host) {
    const svg = svel('svg', { viewBox: '0 0 360 280' })
    const d = arcPath(GA.r, GA.start, GA.start + GA.sweep)
    const track = svel('path', { d, class: 'st-track', 'stroke-width': '9' })
    const prog = svel('path', { d, class: 'st-arc', 'stroke-width': '9' })
    svg.appendChild(track); svg.appendChild(prog)
    let curMax = 100
    const lp0 = pol(GA.r - 20, GA.start), tx0 = svel('text', { x: lp0[0].toFixed(1), y: (lp0[1] + 3).toFixed(1), class: 'st-ticklab', 'text-anchor': 'middle' }); tx0.textContent = '0'; svg.appendChild(tx0)
    const lp1 = pol(GA.r - 20, GA.start + GA.sweep), tx1 = svel('text', { x: lp1[0].toFixed(1), y: (lp1[1] + 3).toFixed(1), class: 'st-ticklab', 'text-anchor': 'middle' }); tx1.textContent = curMax; svg.appendChild(tx1)
    host.appendChild(svg)
    const len = prog.getTotalLength(); prog.style.strokeDasharray = len; prog.style.strokeDashoffset = len
    return {
      set(v) {
        const val = Math.max(0, Number(v) || 0)
        if (val <= 0) curMax = 100
        else if (val > curMax) curMax = niceScale(val)
        tx1.textContent = curMax
        prog.style.strokeDashoffset = len * (1 - Math.max(0, Math.min(1, val / curMax)))
      }
    }
  }"""
    if old_gauge not in updated:
        raise RuntimeError("buildGauge anchor not found in speedtest/index.htm")
    updated = updated.replace(old_gauge, new_gauge, 1)

    old_chart = """  function buildChart(host, durS) {
    const CW = Math.max(128, host.clientWidth || 640), CHV = Math.max(125, host.clientHeight || 190);
    const cx0 = 40, cx1 = CW - 24, cy0 = 10, cy1 = CHV - 23, plotW = cx1 - cx0, plotH = cy1 - cy0;
    const svg = svel('svg', { viewBox: `0 0 ${CW} ${CHV}` })
    const g = svel('g', {}); svg.appendChild(g)
    const yAt = v => cy1 - (Math.max(0, Math.min(SCALE, v)) / SCALE) * plotH
    const xAt = t => cx0 + (Math.max(0, Math.min(durS, t)) / durS) * plotW
    for (const yv of [0, 500, 1000]) { const yy = yAt(yv); g.appendChild(svel('line', { x1: cx0, y1: yy.toFixed(1), x2: cx1, y2: yy.toFixed(1), class: 'st-gline' })); const yl = svel('text', { x: cx0 - 7, y: (yy + 3).toFixed(1), class: 'st-glab', 'text-anchor': 'end' }); yl.textContent = yv; g.appendChild(yl) }
    const step = durS <= 8 ? 2 : durS <= 20 ? 5 : 10
    for (let xv = 0; xv <= durS; xv += step) { const xx = xAt(xv), xl = svel('text', { x: xx.toFixed(1), y: cy1 + 15, class: 'st-glab', 'text-anchor': 'middle' }); xl.textContent = xv + 's'; g.appendChild(xl) }
    const area = svel('path', { d: '', class: 'st-carea', fill: 'var(--acc)', opacity: '.06' })
    const lineUl = svel('path', { class: 'st-trace', d: '', stroke: 'var(--muted2)', 'stroke-width': '1.5', opacity: '.85' })
    const lineDl = svel('path', { class: 'st-trace', d: '', stroke: 'var(--acc)', 'stroke-width': '2.4' })
    svg.appendChild(area); svg.appendChild(lineUl); svg.appendChild(lineDl); host.appendChild(svg)
    const path = pts => pts.map((p, i) => (i ? 'L' : 'M') + xAt(p[0]).toFixed(1) + ' ' + yAt(p[1]).toFixed(1)).join(' ')
    return {
      update(dl, ul) {
        if (dl.length) { lineDl.setAttribute('d', path(dl)); area.setAttribute('d', path(dl) + ` L${xAt(dl[dl.length - 1][0]).toFixed(1)} ${cy1} L${cx0} ${cy1} Z`) }
        if (ul.length) lineUl.setAttribute('d', path(ul))
      }
    }
  }"""

    new_chart = """  function buildChart(host, durS) {
    const CW = Math.max(128, host.clientWidth || 640), CHV = Math.max(125, host.clientHeight || 190);
    const cx0 = 44, cx1 = CW - 20, cy0 = 18, cy1 = CHV - 23, plotW = cx1 - cx0, plotH = cy1 - cy0;
    const svg = svel('svg', { viewBox: `0 0 ${CW} ${CHV}` })
    const g = svel('g', {}); svg.appendChild(g)
    const gx = svel('g', {}); svg.appendChild(gx)
    const uLbl = svel('text', { x: cx0 - 7, y: 10, class: 'st-glab', 'text-anchor': 'end' }); uLbl.textContent = 'Mbps'; svg.appendChild(uLbl)
    const xAt = t => cx0 + (Math.max(0, Math.min(durS, t)) / durS) * plotW
    let yMax = 100
    const yAt = v => cy1 - (Math.max(0, Math.min(yMax, v)) / yMax) * plotH
    const drawYGrid = maxV => {
      g.replaceChildren()
      for (const f of [0, 0.5, 1]) {
        const yv = maxV * f, yy = cy1 - f * plotH
        g.appendChild(svel('line', { x1: cx0, y1: yy.toFixed(1), x2: cx1, y2: yy.toFixed(1), class: 'st-gline' }))
        const yl = svel('text', { x: cx0 - 7, y: (yy + 3).toFixed(1), class: 'st-glab', 'text-anchor': 'end' })
        yl.textContent = Number.isInteger(yv) ? String(yv) : yv.toFixed(1)
        g.appendChild(yl)
      }
    }
    drawYGrid(yMax)
    const step = durS <= 8 ? 2 : durS <= 20 ? 5 : 10
    for (let xv = 0; xv <= durS; xv += step) { const xx = xAt(xv), xl = svel('text', { x: xx.toFixed(1), y: cy1 + 15, class: 'st-glab', 'text-anchor': 'middle' }); xl.textContent = xv + 's'; gx.appendChild(xl) }
    const area = svel('path', { d: '', class: 'st-carea', fill: 'var(--acc)', opacity: '.06' })
    const lineUl = svel('path', { class: 'st-trace', d: '', stroke: 'var(--muted2)', 'stroke-width': '1.6', opacity: '.85' })
    const lineDl = svel('path', { class: 'st-trace', d: '', stroke: 'var(--acc)', 'stroke-width': '2.4' })
    svg.appendChild(area); svg.appendChild(lineUl); svg.appendChild(lineDl); host.appendChild(svg)
    const path = pts => pts.map((p, i) => (i ? 'L' : 'M') + xAt(p[0]).toFixed(1) + ' ' + yAt(p[1]).toFixed(1)).join(' ')
    return {
      update(dl, ul) {
        let peak = 0
        for (const p of dl) { if (p && p[1] > peak) peak = p[1] }
        for (const p of ul) { if (p && p[1] > peak) peak = p[1] }
        const nextMax = niceScale(peak)
        if (nextMax !== yMax) { yMax = nextMax; drawYGrid(yMax) }
        if (dl.length) { lineDl.setAttribute('d', path(dl)); area.setAttribute('d', path(dl) + ` L${xAt(dl[dl.length - 1][0]).toFixed(1)} ${cy1} L${xAt(dl[0][0]).toFixed(1)} ${cy1} Z`) }
        if (ul.length) lineUl.setAttribute('d', path(ul))
      }
    }
  }"""
    if old_chart not in updated:
        raise RuntimeError("buildChart anchor not found in speedtest/index.htm")
    updated = updated.replace(old_chart, new_chart, 1)

    # 4) Unify legend precision to 1 decimal matching stat cards
    updated = updated.replace(
        "$('lgd').textContent = dl > 0 ? String(Math.round(dl)) : '—';",
        "$('lgd').textContent = dl > 0 ? speedText(dl) : '—';",
        1,
    )
    updated = updated.replace(
        "$('lgu').textContent = ul > 0 ? String(Math.round(ul)) : '—';",
        "$('lgu').textContent = ul > 0 ? speedText(ul) : '—';",
        1,
    )
    updated = updated.replace(
        "$('lgd').textContent = String(Math.round(samples.at(-1)));",
        "$('lgd').textContent = speedText(samples.at(-1));",
        1,
    )
    updated = updated.replace(
        "$('lgu').textContent = String(Math.round(value));",
        "$('lgu').textContent = speedText(value);",
        1,
    )

    with open(path, "w", encoding="utf-8") as f:
        f.write(updated)
    print(f"[patch-speedtest-ui] Patched: {path}")
    return True


def main() -> int:
    target = sys.argv[1] if len(sys.argv) > 1 else "/usr/lib/lua/luci/view/speedtest/index.htm"
    patch_speedtest(target)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
