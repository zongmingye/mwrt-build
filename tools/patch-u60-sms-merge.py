#!/usr/bin/env python3
"""Idempotent patcher for U60 Pro long SMS merging & full-group deletion.

Fixes:
  1. Non-UDH carrier-paginated long SMS: (1/5)..(5/5), （1/3）, [1/3], 【1/3】
     (leading or trailing, with matching bracket pair validation).
  2. Non-UDH unnumbered burst-split long SMS (same sender within 20s at
     single-SMS split boundary, avoiding merges of distinct signatures/OTPs).
  3. UDH multipart sender normalization (+86/86) & 600s time clustering to
     avoid 8-bit ref_id collisions across days.
  4. u60-modemd silent refresh of /tmp/u60-scr-sms.json when late fragments
     merge into an existing message without changing total_cnt/sms_latest_time.
  5. Full-group deletion (ids_csv) & larger C buffers in state.h / state.c.

Usage:
    python3 tools/patch-u60-sms-merge.py <target-root>
"""
from __future__ import annotations

from pathlib import Path
import sys

MARKER = "/* u60-sms-merge-v1 */"

SHARED_UCODE_HELPERS = r"""/* u60-sms-merge-v1 */
function sms_abs(v) {
	return (v < 0) ? -v : v;
}

function norm_sms_sender(s) {
	let t = replace(trim('' + (s || '')), /[ \t\r\n]+/g, '');
	let mp = match(t, /^\+86([0-9]{5,})$/);
	if (mp) return mp[1];
	let m = match(t, /^86([0-9]{11,})$/);
	if (m) return m[1];
	return t;
}

function sms_time_sec(ts) {
	let m = match('' + (ts || ''), /^([0-9]{4})-([0-9]{2})-([0-9]{2})[ T]([0-9]{2}):([0-9]{2}):([0-9]{2})/);
	if (!m) return -1;
	let y = int(m[1], 10), mo = int(m[2], 10), d = int(m[3], 10);
	let hh = int(m[4], 10), mm = int(m[5], 10), ss = int(m[6], 10);
	if (y < 1970 || mo < 1 || mo > 12 || d < 1 || d > 31) return -1;
	let y0 = y - 1970;
	let mdays = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334];
	let leap_days = int((y - 1969) / 4) - int((y - 1901) / 100) + int((y - 1601) / 400);
	let is_leap = ((y % 4 == 0 && y % 100 != 0) || (y % 400 == 0)) ? 1 : 0;
	let days = y0 * 365 + leap_days + mdays[mo - 1] + (d - 1) + (mo > 2 ? is_leap : 0);
	return days * 86400 + hh * 3600 + mm * 60 + ss;
}

function utf8_char_len(s) {
	let t = '' + (s || '');
	let n = 0;
	for (let i = 0; i < length(t); i++) {
		if ((ord(t, i) & 0xC0) != 0x80) n++;
	}
	return n;
}

function is_pure_ascii(s) {
	let t = '' + (s || '');
	for (let i = 0; i < length(t); i++) {
		if (ord(t, i) >= 0x80) return false;
	}
	return true;
}

function sms_bracket_match(op, cl) {
	return (op == '(' && cl == ')') ||
	       (op == '[' && cl == ']') ||
	       (op == '（' && cl == '）') ||
	       (op == '【' && cl == '】');
}

function parse_sms_page_tag(txt) {
	let s = '' + (txt || '');
	let ml = match(s, /^[ \t\r\n]*(\(|\[|（|【)[ \t]*([0-9]{1,2})[ \t]*\/[ \t]*([0-9]{1,2})[ \t]*(\)|\]|）|】)[ \t]*/);
	if (ml && sms_bracket_match(ml[1], ml[4])) {
		let seq = int(ml[2], 10), total = int(ml[3], 10);
		if (total >= 2 && total <= 20 && seq >= 1 && seq <= total) {
			return { seq, total, body: substr(s, length(ml[0])) };
		}
	}
	let mt = match(s, /[ \t]*(\(|\[|（|【)[ \t]*([0-9]{1,2})[ \t]*\/[ \t]*([0-9]{1,2})[ \t]*(\)|\]|）|】)[ \t\r\n]*$/);
	if (mt && sms_bracket_match(mt[1], mt[4])) {
		let seq = int(mt[2], 10), total = int(mt[3], 10);
		if (total >= 2 && total <= 20 && seq >= 1 && seq <= total) {
			return { seq, total, body: substr(s, 0, length(s) - length(mt[0])) };
		}
	}
	return null;
}

function starts_new_msg_sig(txt) {
	let t = trim('' + (txt || ''));
	if (length(t) == 0) return false;
	if (index(t, '【') == 0 || index(t, '尊敬的') == 0 || index(t, '温馨提示') == 0 || index(t, '您好') == 0)
		return true;
	if (substr(t, 0, 1) == '[') {
		let ci = index(t, ']');
		if (ci > 1 && ci <= 32 && !parse_sms_page_tag(t))
			return true;
	}
	return false;
}

function ends_sentence_punct(txt) {
	let t = trim('' + (txt || ''));
	let l = length(t);
	if (l == 0) return false;
	let c1 = substr(t, l - 1, 1);
	if (c1 == '!' || c1 == '?') return true;
	if (l >= 3) {
		let c3 = substr(t, l - 3, 3);
		if (c3 == '。' || c3 == '！' || c3 == '？') return true;
	}
	return false;
}

function sms_has_otp_code(text) {
	if (!text) return false;
	if (index(text, '码') >= 0 || index(text, '驗證') >= 0 || match(text, /code|otp|pin|pass|verify|auth/i)) {
		if (match(text, /(^|[^0-9])([0-9]{4,8})([^0-9]|$)/)) return true;
	}
	return false;
}

function merge_ids_union(a, b) {
	let out = [];
	let seen = {};
	for (let x in (a || [])) {
		let k = '' + x;
		if (length(k) > 0 && !seen[k]) { seen[k] = true; push(out, k); }
	}
	for (let x in (b || [])) {
		let k = '' + x;
		if (length(k) > 0 && !seen[k]) { seen[k] = true; push(out, k); }
	}
	return out;
}

function merge_udh_parts(raw_parts) {
	let arr = [];
	for (let p in (raw_parts || [])) {
		if (p) push(arr, p);
	}
	sort(arr, (a, b) => {
		let ta = sms_time_sec(a.time), tb = sms_time_sec(b.time);
		if (ta != tb) return ta - tb;
		return int(a.index || 0, 10) - int(b.index || 0, 10);
	});
	let clusters = [];
	let live_msgs = [];
	for (let pt in arr) {
		if (pt.part_total > 1 && pt.ref_id >= 0) {
			let ns = norm_sms_sender(pt.sender);
			let ts = sms_time_sec(pt.time);
			let grp = null;
			for (let i = length(clusters) - 1; i >= 0; i--) {
				let c = clusters[i];
				if (c.ns == ns && c.ref_id == pt.ref_id && c.part_total == pt.part_total &&
				    !c.parts['' + pt.part_seq] &&
				    (ts < 0 || c.last_ts < 0 || sms_abs(ts - c.last_ts) <= 600)) {
					grp = c;
					break;
				}
			}
			if (!grp) {
				grp = { ns, ref_id: pt.ref_id, part_total: pt.part_total, last_ts: ts, base: pt, parts: {}, ids: [] };
				push(clusters, grp);
			}
			if (pt.part_seq == 1) grp.base = pt;
			if (ts >= 0 && (grp.last_ts < 0 || ts > grp.last_ts)) grp.last_ts = ts;
			grp.parts['' + pt.part_seq] = pt.text || '';
			grp.ids = merge_ids_union(grp.ids, [pt.id]);
		} else {
			pt.ids = [pt.id];
			pt.complete = true;
			push(live_msgs, pt);
		}
	}
	for (let g in clusters) {
		let full_txt = '';
		for (let s = 1; s <= g.part_total; s++)
			full_txt += (g.parts['' + s] || '');
		g.base.text = full_txt;
		g.base.ids = g.ids;
		g.base.complete = (length(keys(g.parts)) >= g.part_total);
		push(live_msgs, g.base);
	}
	return live_msgs;
}

function merge_split_sms(msgs, with_code) {
	let src = [];
	for (let m in (msgs || [])) {
		if (!m) continue;
		let copy = {};
		for (let k in keys(m)) copy[k] = m[k];
		if (type(copy.ids) != 'array' || length(copy.ids) == 0)
			copy.ids = copy.id ? [copy.id] : [];
		push(src, copy);
	}
	sort(src, (a, b) => {
		let ta = sms_time_sec(a.time), tb = sms_time_sec(b.time);
		if (ta != tb) return ta - tb;
		return int(a.index || 0, 10) - int(b.index || 0, 10);
	});

	/* Pass 1: Explicit (seq/total) pagination tags */
	let p1_clusters = [];
	let items = [];
	for (let m in src) {
		let tag = parse_sms_page_tag(m.text || '');
		if (!tag) {
			push(items, { msg: m, tagged_single: false, merged_p1: false });
			continue;
		}
		let ns = norm_sms_sender(m.sender);
		let ts = sms_time_sec(m.time);
		let cl = null;
		for (let i = length(p1_clusters) - 1; i >= 0; i--) {
			let c = p1_clusters[i];
			if (c.ns == ns && c.total == tag.total &&
			    !c.parts['' + tag.seq] &&
			    (ts < 0 || c.last_ts < 0 || sms_abs(ts - c.last_ts) <= 300)) {
				cl = c;
				break;
			}
		}
		if (!cl) {
			cl = { ns, total: tag.total, last_ts: ts, base: m, base_seq: tag.seq, parts: {}, ids: [], orig: [m] };
			push(p1_clusters, cl);
		}
		if (tag.seq < cl.base_seq) {
			cl.base = m;
			cl.base_seq = tag.seq;
		}
		if (ts >= 0 && (cl.last_ts < 0 || ts > cl.last_ts)) cl.last_ts = ts;
		cl.parts['' + tag.seq] = tag.body;
		cl.ids = merge_ids_union(cl.ids, m.ids);
		push(cl.orig, m);
	}
	for (let c in p1_clusters) {
		let pcnt = length(keys(c.parts));
		if (pcnt >= 2) {
			let full_txt = '';
			for (let s = 1; s <= c.total; s++)
				full_txt += (c.parts['' + s] || '');
			let out = {};
			for (let k in keys(c.base)) out[k] = c.base[k];
			out.text = full_txt;
			out.ids = c.ids;
			out.complete = (pcnt >= c.total);
			if (with_code) out.code = extract_otp_code(full_txt);
			push(items, { msg: out, tagged_single: false, merged_p1: true });
		} else {
			push(items, { msg: c.orig[0], tagged_single: true, merged_p1: false });
		}
	}

	sort(items, (a, b) => {
		let ta = sms_time_sec(a.msg.time), tb = sms_time_sec(b.msg.time);
		if (ta != tb) return ta - tb;
		return int(a.msg.index || 0, 10) - int(b.msg.index || 0, 10);
	});

	/* Pass 2: Conservative unnumbered split-burst merge */
	let result = [];
	let metas = [];
	for (let it in items) {
		let cur = it.msg;
		if (it.merged_p1 || it.tagged_single) {
			if (with_code && cur.code == null) cur.code = extract_otp_code(cur.text || '');
			push(result, cur);
			push(metas, { ns: norm_sms_sender(cur.sender), first_ts: -1, last_ts: -1, last_frag: '', parts: 1, locked: true });
			continue;
		}
		let ns = norm_sms_sender(cur.sender);
		let cur_ts = sms_time_sec(cur.time);
		let cur_txt = '' + (cur.text || '');
		let merged = false;
		if (length(ns) > 0 && cur_ts >= 0 && length(cur_txt) > 0 && !starts_new_msg_sig(cur_txt)) {
			for (let i = length(result) - 1; i >= 0; i--) {
				let pm = metas[i];
				if (pm.locked || pm.ns != ns || pm.last_ts < 0) continue;
				let gap = cur_ts - pm.last_ts;
				let span = cur_ts - pm.first_ts;
				if (gap < 0 || gap > 20) break;
				if (span > 90 || pm.parts >= 10) continue;
				let prev = result[i];
				let lf = pm.last_frag;
				let near_limit = is_pure_ascii(lf) ? (length(lf) >= 135) : (utf8_char_len(lf) >= 58);
				if (!near_limit || cur_txt == lf) continue;
				if (length(prev.text || '') + length(cur_txt) > 3600) continue;
				if (sms_has_otp_code(prev.text || '') && sms_has_otp_code(cur_txt) && ends_sentence_punct(lf))
					continue;
				prev.text = (prev.text || '') + cur_txt;
				prev.ids = merge_ids_union(prev.ids, cur.ids);
				if (with_code) prev.code = extract_otp_code(prev.text);
				pm.last_ts = cur_ts;
				pm.last_frag = cur_txt;
				pm.parts += 1;
				merged = true;
				break;
			}
		}
		if (!merged) {
			if (with_code && cur.code == null) cur.code = extract_otp_code(cur.text || '');
			push(result, cur);
			push(metas, { ns, first_ts: cur_ts, last_ts: cur_ts, last_frag: cur_txt, parts: 1, locked: false });
		}
	}
	return result;
}
"""


def resolve(root: Path, rel_overlay: str, rel_live: str) -> Path:
    p = root / rel_overlay
    if p.is_file():
        return p
    return root / rel_live


def patch_u60_ctl(root: Path) -> None:
    p = resolve(root, "rootfs-overlay/usr/bin/u60-ctl", "usr/bin/u60-ctl")
    if not p.is_file():
        raise AssertionError(f"missing u60-ctl under {root}")
    s = p.read_text("utf-8")
    if MARKER in s:
        print(f"[patch-u60-sms-merge] Already patched: {p}")
        return

    # 1. Inject shared helpers right before collect_sms_list()
    anchor_fn = "function collect_sms_list(readonly, skip_lock) {"
    assert anchor_fn in s, f"missing collect_sms_list anchor in {p}"
    s = s.replace(anchor_fn, SHARED_UCODE_HELPERS + "\n" + anchor_fn, 1)

    # 2. Populate ids_csv in save_scr_sms_cache()
    anchor_save = (
        "function save_scr_sms_cache(obj) {\n"
        "\t// Publish here only. Callers may refresh concurrently and must not re-publish stdout.\n"
        "\treturn writeJsonAtomic(SCR_SMS_CACHE, obj);\n"
        "}"
    )
    repl_save = (
        "function save_scr_sms_cache(obj) {\n"
        "\t// Publish here only. Callers may refresh concurrently and must not re-publish stdout.\n"
        "\tif (obj && type(obj.messages) == 'array') {\n"
        "\t\tfor (let m in obj.messages) {\n"
        "\t\t\tif (!m) continue;\n"
        "\t\t\tlet ids_a = (type(m.ids) == 'array' && length(m.ids) > 0) ? m.ids : (m.id ? [m.id] : []);\n"
        "\t\t\tm.ids_csv = join(',', ids_a);\n"
        "\t\t}\n"
        "\t}\n"
        "\treturn writeJsonAtomic(SCR_SMS_CACHE, obj);\n"
        "}"
    )
    assert anchor_save in s, f"missing save_scr_sms_cache anchor in {p}"
    s = s.replace(anchor_save, repl_save, 1)

    # 3. Replace old UDH grouping loop with merge_udh_parts + merge_split_sms
    old_grp = (
        "\tlet groups = {};\n"
        "\tlet live_msgs = [];\n"
        "\tfor (let pt in raw_parts) {\n"
        "\t\tif (pt.part_total > 1 && pt.ref_id >= 0) {\n"
        "\t\t\tlet gk = `${pt.sender}_${pt.ref_id}_${pt.part_total}`;\n"
        "\t\t\tif (!groups[gk]) groups[gk] = { base: pt, parts: {}, ids: [] };\n"
        "\t\t\telse if (pt.part_seq == 1) groups[gk].base = pt;\n"
        "\t\t\tgroups[gk].parts['' + pt.part_seq] = pt.text;\n"
        "\t\t\tpush(groups[gk].ids, pt.id);\n"
        "\t\t} else {\n"
        "\t\t\tpt.ids = [pt.id];\n"
        "\t\t\tpt.complete = true;\n"
        "\t\t\tpt.code = extract_otp_code(pt.text);\n"
        "\t\t\tpush(live_msgs, pt);\n"
        "\t\t}\n"
        "\t}\n"
        "\tfor (let gk in keys(groups)) {\n"
        "\t\tlet g = groups[gk];\n"
        "\t\tlet full_txt = '';\n"
        "\t\tfor (let s = 1; s <= g.base.part_total; s++)\n"
        "\t\t\tfull_txt += (g.parts['' + s] || '');\n"
        "\t\tg.base.text = full_txt;\n"
        "\t\tg.base.ids = g.ids;\n"
        "\t\tg.base.complete = (length(keys(g.parts)) >= g.base.part_total);\n"
        "\t\tg.base.code = extract_otp_code(full_txt);\n"
        "\t\tpush(live_msgs, g.base);\n"
        "\t}"
    )
    new_grp = (
        "\tlet live_msgs = merge_split_sms(merge_udh_parts(raw_parts), true);"
    )
    assert old_grp in s, f"missing UDH groups loop anchor in {p}"
    s = s.replace(old_grp, new_grp, 1)

    # 4. Also merge previously-archived split messages after combining live + arch
    old_sort = "\tsort(singles, (a, b) => (b.time > a.time) ? 1 : ((b.time < a.time) ? -1 : (b.index - a.index)));"
    new_sort = "\tsingles = merge_split_sms(singles, true);\n" + old_sort
    assert old_sort in s, f"missing singles sort anchor in {p}"
    s = s.replace(old_sort, new_sort, 1)

    # 5. Expand primary id to all fragment ids in sms-delete when expected_fp is empty
    old_del = (
        "\t} else {\n"
        "\t\tlet ids = split(target, ',');\n"
        "\t\tlet requested_any = false;"
    )
    new_del = (
        "\t} else {\n"
        "\t\tlet ids = split(target, ',');\n"
        "\t\tif (length(expected_fp) == 0 && length(ids) > 0) {\n"
        "\t\t\tlet exp_sms = collect_sms_list(true, true);\n"
        "\t\t\tlet grp_map = {};\n"
        "\t\t\tfor (let cm in (exp_sms.messages || [])) {\n"
        "\t\t\t\tif (!cm) continue;\n"
        "\t\t\t\tlet cids = (type(cm.ids) == 'array' && length(cm.ids) > 0) ? cm.ids : (cm.id ? [cm.id] : []);\n"
        "\t\t\t\tif (cm.id) grp_map[cm.id] = cids;\n"
        "\t\t\t\tfor (let cid in cids) grp_map[cid] = cids;\n"
        "\t\t\t}\n"
        "\t\t\tlet expanded = [];\n"
        "\t\t\tfor (let item in ids) {\n"
        "\t\t\t\tlet tk = trim(item);\n"
        "\t\t\t\tif (!length(tk)) continue;\n"
        "\t\t\t\tif (grp_map[tk]) expanded = merge_ids_union(expanded, grp_map[tk]);\n"
        "\t\t\t\telse expanded = merge_ids_union(expanded, [tk]);\n"
        "\t\t\t}\n"
        "\t\t\tids = expanded;\n"
        "\t\t}\n"
        "\t\tlet requested_any = false;"
    )
    assert old_del in s, f"missing sms-delete ids anchor in {p}"
    s = s.replace(old_del, new_del, 1)

    p.write_text(s, "utf-8")
    print(f"[patch-u60-sms-merge] Patched {p}")


def patch_u60_modemd(root: Path) -> None:
    p = resolve(root, "rootfs-overlay/usr/sbin/u60-modemd", "usr/sbin/u60-modemd")
    if not p.is_file():
        raise AssertionError(f"missing u60-modemd under {root}")
    s = p.read_text("utf-8")
    if MARKER in s:
        print(f"[patch-u60-sms-merge] Already patched: {p}")
        return

    anchor_fn = "function poll_sms_summary() {"
    assert anchor_fn in s, f"missing poll_sms_summary anchor in {p}"
    s = s.replace(
        anchor_fn,
        SHARED_UCODE_HELPERS
        + "\nlet prev_sms_raw_cnt = -1;\nlet prev_sms_latest_len = -1;\n\n"
        + anchor_fn,
        1,
    )

    old_loop = (
        "\tlet groups = {};\n"
        "\tlet singles = [];\n"
        "\tlet live_fps = {};\n"
        "\tfor (let it in items) {\n"
        "\t\tif (!it || !it.pdu) continue;\n"
        "\t\tlet dec = decode_sms_pdu_summary(it.pdu);\n"
        "\t\tif (!dec) continue;\n"
        "\t\tdec.id = `${it.storage || 'nv'}:${int(it.index || 0)}`;\n"
        "\t\tif (dec.part_total > 1 && dec.ref_id >= 0) {\n"
        "\t\t\tlet gk = `${dec.sender}_${dec.ref_id}_${dec.part_total}`;\n"
        "\t\t\tif (!groups[gk]) groups[gk] = { base: dec, parts: {}, ids: [] };\n"
        "\t\t\tgroups[gk].parts['' + dec.part_seq] = dec.text || '';\n"
        "\t\t\tpush(groups[gk].ids, dec.id);\n"
        "\t\t\tif (dec.part_seq == 1) {\n"
        "\t\t\t\tgroups[gk].base.id = dec.id;\n"
        "\t\t\t\tgroups[gk].base.time = dec.time;\n"
        "\t\t\t\tgroups[gk].base.sender = dec.sender;\n"
        "\t\t\t}\n"
        "\t\t} else if (dec.text) {\n"
        "\t\t\tdec.ids = [ dec.id ];\n"
        "\t\t\tlive_fps[`${dec.sender || ''}|${dec.time || ''}|${dec.text || ''}`] = true;\n"
        "\t\t\tpush(singles, dec);\n"
        "\t\t}\n"
        "\t}\n"
        "\tfor (let gk in keys(groups)) {\n"
        "\t\tlet g = groups[gk];\n"
        "\t\tlet full_txt = '';\n"
        "\t\tfor (let s = 1; s <= g.base.part_total; s++)\n"
        "\t\t\tfull_txt += (g.parts['' + s] || '');\n"
        "\t\tif (full_txt) {\n"
        "\t\t\tg.base.text = full_txt;\n"
        "\t\t\tg.base.ids = g.ids;\n"
        "\t\t\tlive_fps[`${g.base.sender || ''}|${g.base.time || ''}|${full_txt}`] = true;\n"
        "\t\t\tpush(singles, g.base);\n"
        "\t\t}\n"
        "\t}"
    )
    new_loop = (
        "\tlet raw_parts = [];\n"
        "\tlet singles = [];\n"
        "\tlet live_fps = {};\n"
        "\tfor (let it in items) {\n"
        "\t\tif (!it || !it.pdu) continue;\n"
        "\t\tlet dec = decode_sms_pdu_summary(it.pdu);\n"
        "\t\tif (!dec) continue;\n"
        "\t\tdec.index = int(it.index || 0);\n"
        "\t\tdec.id = `${it.storage || 'nv'}:${dec.index}`;\n"
        "\t\tpush(raw_parts, dec);\n"
        "\t}\n"
        "\tlet live_msgs = merge_split_sms(merge_udh_parts(raw_parts), false);\n"
        "\tfor (let m in live_msgs) {\n"
        "\t\tif (!m || !m.text) continue;\n"
        "\t\tlive_fps[`${m.sender || ''}|${m.time || ''}|${m.text || ''}`] = true;\n"
        "\t\tpush(singles, m);\n"
        "\t}"
    )
    assert old_loop in s, f"missing poll_sms_summary UDH loop anchor in {p}"
    s = s.replace(old_loop, new_loop, 1)

    old_best = (
        "\tlet best_sms = null;\n"
        "\tfor (let m in singles) {"
    )
    new_best = (
        "\tsingles = merge_split_sms(singles, false);\n"
        "\tlet best_sms = null;\n"
        "\tfor (let m in singles) {"
    )
    assert old_best in s, f"missing best_sms anchor in {p}"
    s = s.replace(old_best, new_best, 1)

    old_sig = (
        "\t\t\tfs.writefile('/tmp/u60-wake-sms', wake_tok + '\\n');\n"
        "\t\t\tsystem('kill -USR1 $(pidof u60-screen-ui) >/dev/null 2>&1 || true');\n"
        "\t\t\tif (fs.access(BARK_CFG))\n"
        "\t\t\t\tsystem('flock -n /tmp/u60-bark.lock /usr/sbin/u60-bark check >/dev/null 2>&1 &');\n"
        "\t\t}\n"
        "\t}\n"
        "\tprev_sms_sig = cur_sig;\n"
        "\tprev_sms_cnt = total_cnt;\n"
        "\tprev_sms_time = cached_slow.sms_latest_time;"
    )
    new_sig = (
        "\t\t\tif (!fs.access('/tmp/.u60-usage-querying')) {\n"
        "\t\t\t\tfs.writefile('/tmp/u60-wake-sms', wake_tok + '\\n');\n"
        "\t\t\t\tsystem('kill -USR1 $(pidof u60-screen-ui) >/dev/null 2>&1 || true');\n"
        "\t\t\t\tif (fs.access(BARK_CFG))\n"
        "\t\t\t\t\tsystem('flock -n /tmp/u60-bark.lock /usr/sbin/u60-bark check >/dev/null 2>&1 &');\n"
        "\t\t\t}\n"
        "\t\t} else if (length(items) != prev_sms_raw_cnt || length(cached_slow.sms_latest_text) != prev_sms_latest_len) {\n"
        "\t\t\tsystem('/usr/bin/u60-ctl sms-list >/dev/null 2>&1');\n"
        "\t\t}\n"
        "\t}\n"
        "\tprev_sms_sig = cur_sig;\n"
        "\tprev_sms_cnt = total_cnt;\n"
        "\tprev_sms_time = cached_slow.sms_latest_time;\n"
        "\tprev_sms_raw_cnt = length(items);\n"
        "\tprev_sms_latest_len = length(cached_slow.sms_latest_text);"
    )
    assert old_sig in s, f"missing prev_sms_sig anchor in {p}"
    s = s.replace(old_sig, new_sig, 1)

    old_sms_now = (
        "\tif (cached_slow.sms_count > 0) {\n"
        "\t\tlet sig = `${cached_slow.sms_count}|${cached_slow.sms_latest_time}|${cached_slow.sms_latest_sender}`;\n"
        "\t\tlet wake_tok = (cached_slow.sms_latest_time != '') ? `ts:${cached_slow.sms_latest_time}` : sig;\n"
        "\t\tfs.writefile('/tmp/u60-wake-sms', wake_tok + '\\n');\n"
        "\t\tsystem('kill -USR1 $(pidof u60-screen-ui) >/dev/null 2>&1 || true');\n"
        "\t}\n"
        "\tif (fs.access(BARK_CFG))\n"
        "\t\tsystem('flock -n /tmp/u60-bark.lock /usr/sbin/u60-bark check >/dev/null 2>&1 &');"
    )
    new_sms_now = (
        "\tif (cached_slow.sms_count > 0 && !fs.access('/tmp/.u60-usage-querying')) {\n"
        "\t\tlet sig = `${cached_slow.sms_count}|${cached_slow.sms_latest_time}|${cached_slow.sms_latest_sender}`;\n"
        "\t\tlet wake_tok = (cached_slow.sms_latest_time != '') ? `ts:${cached_slow.sms_latest_time}` : sig;\n"
        "\t\tfs.writefile('/tmp/u60-wake-sms', wake_tok + '\\n');\n"
        "\t\tsystem('kill -USR1 $(pidof u60-screen-ui) >/dev/null 2>&1 || true');\n"
        "\t}\n"
        "\tif (fs.access(BARK_CFG) && !fs.access('/tmp/.u60-usage-querying'))\n"
        "\t\tsystem('flock -n /tmp/u60-bark.lock /usr/sbin/u60-bark check >/dev/null 2>&1 &');"
    )
    assert old_sms_now in s, f"missing --sms-now anchor in {p}"
    s = s.replace(old_sms_now, new_sms_now, 1)

    old_bark_poll = "if (fs.access('/data/openwrt-custom/state/bark.json'))\n"
    new_bark_poll = "if (fs.access('/data/openwrt-custom/state/bark.json') && !fs.access('/tmp/.u60-usage-querying'))\n"
    if old_bark_poll in s:
        s = s.replace(old_bark_poll, new_bark_poll)

    p.write_text(s, "utf-8")
    print(f"[patch-u60-sms-merge] Patched {p}")


def patch_u60_bark(root: Path) -> None:
    p = resolve(root, "rootfs-overlay/usr/sbin/u60-bark", "usr/sbin/u60-bark")
    if not p.is_file():
        return
    s = p.read_text("utf-8")
    if MARKER in s:
        print(f"[patch-u60-sms-merge] Already patched: {p}")
        return
    old = "} else if (cmd == 'check') {\n"
    new = (
        "} else if (cmd == 'check') {\n"
        "\tif (fs.access('/tmp/.u60-usage-querying')) exit(0); /* u60-sms-merge-v1 */\n"
    )
    assert old in s, f"missing cmd == 'check' anchor in {p}"
    p.write_text(s.replace(old, new, 1), "utf-8")
    print(f"[patch-u60-sms-merge] Patched {p}")


def patch_state_h(root: Path) -> None:
    p = root / "native-screen" / "include" / "state.h"
    if not p.is_file():
        return
    s = p.read_text("utf-8")
    if MARKER in s:
        print(f"[patch-u60-sms-merge] Already patched: {p}")
        return
    old = (
        "typedef struct {\n"
        "    char id[16];\n"
        "    char sender[32];\n"
        "    char time[24];\n"
        "    char code[12];\n"
        "    char text[2048];\n"
        "} u60_sms_t;"
    )
    new = (
        "typedef struct {\n"
        "    char id[16];\n"
        "    char ids[128]; /* u60-sms-merge-v1 */\n"
        "    char sender[32];\n"
        "    char time[24];\n"
        "    char code[12];\n"
        "    char text[4096];\n"
        "} u60_sms_t;"
    )
    assert old in s, f"missing u60_sms_t anchor in {p}"
    p.write_text(s.replace(old, new, 1), "utf-8")
    print(f"[patch-u60-sms-merge] Patched {p}")


def patch_state_c(root: Path) -> None:
    p = root / "native-screen" / "src" / "state.c"
    if not p.is_file():
        return
    s = p.read_text("utf-8")
    if MARKER in s:
        print(f"[patch-u60-sms-merge] Already patched: {p}")
        return
    old = (
        "static void parse_sms_cache(u60_state_t *s)\n"
        "{\n"
        "    static char buf[65536];\n"
        "    if (read_file_buf(SMS_CACHE, buf, sizeof(buf)) <= 10) return;\n"
        "    static char arr[61440];\n"
        "    if (!json_get(buf, \"messages\", arr, sizeof(arr))) return;\n"
        "    s->sms_n = 0;\n"
        "    const char *p = arr;\n"
        "    const char *lim = arr + strlen(arr);\n"
        "    while (s->sms_n < MAX_SMS_ITEMS && (p = next_obj(p, lim)) != NULL) {\n"
        "        const char *e = find_obj_end(p);\n"
        "        if (!e) break;\n"
        "        char item[4096];\n"
        "        size_t l = (size_t)(e - p + 1);\n"
        "        if (l >= sizeof(item)) l = sizeof(item) - 1;\n"
        "        memcpy(item, p, l);\n"
        "        item[l] = 0;\n"
        "        u60_sms_t *m = &s->sms[s->sms_n++];\n"
        "        memset(m, 0, sizeof(*m));\n"
        "        json_get(item, \"id\", m->id, sizeof(m->id));"
    )
    new = (
        "static void parse_sms_cache(u60_state_t *s)\n"
        "{\n"
        "    static char buf[131072];\n"
        "    if (read_file_buf(SMS_CACHE, buf, sizeof(buf)) <= 10) return;\n"
        "    static char arr[126976];\n"
        "    if (!json_get(buf, \"messages\", arr, sizeof(arr))) return;\n"
        "    s->sms_n = 0;\n"
        "    const char *p = arr;\n"
        "    const char *lim = arr + strlen(arr);\n"
        "    while (s->sms_n < MAX_SMS_ITEMS && (p = next_obj(p, lim)) != NULL) {\n"
        "        const char *e = find_obj_end(p);\n"
        "        if (!e) break;\n"
        "        char item[8192];\n"
        "        size_t l = (size_t)(e - p + 1);\n"
        "        if (l >= sizeof(item)) l = sizeof(item) - 1;\n"
        "        memcpy(item, p, l);\n"
        "        item[l] = 0;\n"
        "        u60_sms_t *m = &s->sms[s->sms_n++];\n"
        "        memset(m, 0, sizeof(*m));\n"
        "        json_get(item, \"id\", m->id, sizeof(m->id));\n"
        "        json_get(item, \"ids_csv\", m->ids, sizeof(m->ids)); /* u60-sms-merge-v1 */"
    )
    assert old in s, f"missing parse_sms_cache anchor in {p}"
    p.write_text(s.replace(old, new, 1), "utf-8")
    print(f"[patch-u60-sms-merge] Patched {p}")


def main() -> int:
    if len(sys.argv) != 2:
        print(f"Usage: {sys.argv[0]} <target-root>", file=sys.stderr)
        return 2
    root = Path(sys.argv[1])
    patch_u60_ctl(root)
    patch_u60_modemd(root)
    patch_u60_bark(root)
    patch_state_h(root)
    patch_state_c(root)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
