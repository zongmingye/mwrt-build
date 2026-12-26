#!/usr/bin/ucode
'use strict';
/*
 * patch-system-zram.uc:
 *   1. Calibrates /etc/config/system zram_size_mb & zram_comp_algo to actual kernel zram0 values
 *      if unset or set to an unsupported algorithm (e.g. OpenWrt default 'lzo').
 *   2. Idempotently patches LuCI /www/luci-static/resources/view/system/system.js to display
 *      live kernel ZRam size, active compression algorithm, supported algorithms, memory usage,
 *      and swappiness.
 */

import * as fs from 'fs';

const SYS_JS = '/www/luci-static/resources/view/system/system.js';
const MARKER = '/* u60-zram-live */';

function sh_out(cmd) {
	let p = fs.popen(cmd, 'r');
	if (!p) return '';
	let d = p.read('all') ?? '';
	p.close();
	return trim(d);
}

function parse_int(s, defval) {
	let t = trim('' + (s ?? ''));
	if (!match(t, /^[0-9]+$/)) return defval;
	try { return int(json(t)); } catch (e) { return defval; }
}

function calibrate_uci() {
	let disk_raw = trim(fs.readfile('/sys/block/zram0/disksize') ?? '');
	let algo_raw = trim(fs.readfile('/sys/block/zram0/comp_algorithm') ?? '');
	if (disk_raw == '' && algo_raw == '') return;

	let disk_bytes = parse_int(disk_raw, 0);
	let live_mb = (disk_bytes > 0) ? int((disk_bytes + 524288) / 1048576) : 0;

	let algos = [];
	let live_algo = '';
	let parts = split(algo_raw, /[ \t\r\n]+/);
	for (let p in parts) {
		if (!p || p == '') continue;
		let m = match(p, /^\[(.+)\]$/);
		if (m) {
			live_algo = m[1];
			push(algos, m[1]);
		} else {
			push(algos, p);
		}
	}

	let changed = false;
	let cur_sz = sh_out('uci -q get system.@system[0].zram_size_mb 2>/dev/null');
	if (cur_sz == '' && live_mb > 0) {
		system(sprintf('uci set system.@system[0].zram_size_mb=%d', live_mb));
		changed = true;
	}

	let cur_algo = sh_out('uci -q get system.@system[0].zram_comp_algo 2>/dev/null');
	let supported = false;
	for (let a in algos) {
		if (a == cur_algo) { supported = true; break; }
	}
	if (live_algo != '' && (cur_algo == '' || !supported)) {
		system(sprintf("uci set system.@system[0].zram_comp_algo='%s'", live_algo));
		changed = true;
	}

	if (changed) {
		system('uci commit system');
		print(sprintf('calibrated uci: zram_size_mb=%d zram_comp_algo=%s\n', live_mb, live_algo));
	}
}

function patch_system_js() {
	let src = fs.readfile(SYS_JS);
	if (!src) {
		warn('missing ' + SYS_JS + '\n');
		return;
	}
	if (index(src, MARKER) >= 0) {
		print('already patched: ' + SYS_JS + '\n');
		return;
	}

	let a1 = "'use strict';'require view';";
	let r1 = "'use strict';'require view';'require fs';";
	if (index(src, a1) < 0) die('anchor1 not found in system.js');
	src = replace(src, a1, r1);

	let a2 = "load(){return Promise.all([callRcList('sysntpd'),callTimezone(),callGetUnixtime(),uci.load('luci'),uci.load('system')]);},render([ntpd_enabled,timezones,unixtime]){";
	let r2 = "load(){return Promise.all([callRcList('sysntpd'),callTimezone(),callGetUnixtime(),uci.load('luci'),uci.load('system'),fs.trimmed('/sys/block/zram0/disksize').catch(()=>''),fs.trimmed('/sys/block/zram0/comp_algorithm').catch(()=>''),fs.trimmed('/sys/block/zram0/mm_stat').catch(()=>''),fs.trimmed('/proc/sys/vm/swappiness').catch(()=>'')]);},render([ntpd_enabled,timezones,unixtime,,,zDisk,zAlgoRaw,zMmStat,zSwap]){";
	if (index(src, a2) < 0) die('anchor2 not found in system.js');
	src = replace(src, a2, r2);

	let a3 = "if(L.hasSystemFeature('zram')){s.tab('zram',_('ZRam Settings'));o=s.taboption('zram',form.Value,'zram_size_mb',_('ZRam Size'),_('Size of the ZRam device in megabytes'));o.optional=true;o.placeholder=16;o.datatype='uinteger';o=s.taboption('zram',form.ListValue,'zram_comp_algo',_('ZRam Compression Algorithm'));o.optional=true;o.default='lzo';o.value('lzo','lzo');o.value('lz4','lz4');o.value('zstd','zstd');}";
	let r3 = MARKER + "if(L.hasSystemFeature('zram')){const _zBytes=Number(zDisk)||0;const _zLiveMb=_zBytes>0?Math.round(_zBytes/1048576):0;const _zTokens=(zAlgoRaw||'').trim().split(/\\s+/).filter(Boolean);const _zAlgos=[];let _zLiveAlgo='';for(const _t of _zTokens){const _m=_t.match(/^\\[(.+)\\]$/);if(_m){_zLiveAlgo=_m[1];_zAlgos.push(_m[1]);}else{_zAlgos.push(_t);}}if(!_zAlgos.length){_zAlgos.push('lz4','zstd');}if(!_zLiveAlgo){_zLiveAlgo=_zAlgos[_zAlgos.length-1];}const _zMm=(zMmStat||'').trim().split(/\\s+/);const _zOrigMb=((Number(_zMm[0])||0)/1048576).toFixed(1);const _zCompMb=((Number(_zMm[2])||0)/1048576).toFixed(1);const _zSw=(zSwap||'').trim()||'--';const _zStatusText=_zLiveMb>0?('实际容量: '+_zLiveMb+' MB · 当前算法: '+_zLiveAlgo+' (支持: '+_zAlgos.join(', ')+') · 已用: '+_zOrigMb+' MB (物理占用 '+_zCompMb+' MB) · Swappiness: '+_zSw):'ZRam 未激活';s.tab('zram',_('ZRam Settings'));o=s.taboption('zram',form.DummyValue,'_zram_live','当前运行状态');o.rawhtml=false;o.cfgvalue=()=>_zStatusText;o=s.taboption('zram',form.Value,'zram_size_mb',_('ZRam Size'),_zLiveMb>0?('ZRam 设备的上限容量（MB）；当前内核实际生效: '+_zLiveMb+' MB（按需占用，不预扣物理内存）'):_('Size of the ZRam device in megabytes'));o.optional=true;o.placeholder=_zLiveMb||256;o.datatype='uinteger';o.cfgvalue=function(section_id){const v=uci.get('system',section_id,'zram_size_mb');return(v!=null&&v!=='')?String(v):(_zLiveMb>0?String(_zLiveMb):'');};o=s.taboption('zram',form.ListValue,'zram_comp_algo',_('ZRam Compression Algorithm'),'仅显示当前内核支持的算法（当前生效: '+_zLiveAlgo+'）');o.optional=true;o.default=_zLiveAlgo||'zstd';for(const _a of _zAlgos){o.value(_a,_a===_zLiveAlgo?(_a+' (当前生效)'):_a);}o.cfgvalue=function(section_id){const v=uci.get('system',section_id,'zram_comp_algo');return(v&&_zAlgos.includes(v))?v:(_zLiveAlgo||_zAlgos[0]);};}";
	if (index(src, a3) < 0) die('anchor3 not found in system.js');
	src = replace(src, a3, r3);

	let tmp = SYS_JS + '.tmp';
	fs.writefile(tmp, src);
	fs.rename(tmp, SYS_JS);
	print('patched: ' + SYS_JS + '\n');
}

calibrate_uci();
patch_system_js();
