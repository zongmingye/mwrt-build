'use strict';
'require view';
'require rpc';
'require poll';
'require ui';

var callStatus = rpc.declare({
	object: 'u60.iperf',
	method: 'status'
});

var callServerStart = rpc.declare({
	object: 'u60.iperf',
	method: 'server_start',
	params: ['port']
});

var callServerStop = rpc.declare({
	object: 'u60.iperf',
	method: 'server_stop'
});

var callClientStart = rpc.declare({
	object: 'u60.iperf',
	method: 'client_start',
	params: ['target', 'port', 'duration', 'parallel', 'mode']
});

var callClientStop = rpc.declare({
	object: 'u60.iperf',
	method: 'client_stop'
});

var callClearHistory = rpc.declare({
	object: 'u60.iperf',
	method: 'clear_history'
});

function fmtRate(v) {
	var n = Number(v) || 0;
	return n.toFixed(1);
}

function fmtDur(sec) {
	var s = Math.floor(Number(sec) || 0);
	if (s < 60) return fmtRate(sec) + 's';
	var h = Math.floor(s / 3600);
	var m = Math.floor((s % 3600) / 60);
	var r = s % 60;
	var p = function(x) { return (x < 10 ? '0' : '') + x; };
	return h > 0 ? (h + ':' + p(m) + ':' + p(r)) : (p(m) + ':' + p(r));
}

function niceYMax(v) {
	var n = Number(v) || 0;
	if (n <= 0) return 100;
	var steps = [10, 20, 50, 100, 150, 200, 300, 500, 800, 1000, 1500, 2000, 2500];
	for (var i = 0; i < steps.length; i++) {
		if (n <= steps[i]) return steps[i];
	}
	return Math.ceil(n / 500) * 500;
}

function buildSparklineSvg(samples, live) {
	var W = 860, H = 156, PL = 48, PR = 18, PT = 18, PB = 24;
	var iw = W - PL - PR, ih = H - PT - PB;
	if (!samples || samples.length < 2) {
		return '<svg viewBox="0 0 ' + W + ' ' + H + '" style="width:100%;height:auto;max-height:176px;display:block;">' +
			'<text x="' + (W / 2) + '" y="' + (H / 2) + '" text-anchor="middle" fill="#94a3b8" font-size="13">开始打流后每秒实时绘制最近 60 秒无线速率连续性曲线</text></svg>';
	}
	var peakV = 0;
	for (var i = 0; i < samples.length; i++) {
		var vDl = samples[i][1], vUl = samples[i][2];
		if (vDl != null && vDl > peakV) peakV = vDl;
		if (vUl != null && vUl > peakV) peakV = vUl;
	}
	var maxV = niceYMax(peakV);
	var n = samples.length;
	function buildSeriesSvg(idx, color) {
		var segs = [];
		var cur = [];
		for (var i = 0; i < n; i++) {
			var v = samples[i][idx];
			if (v == null || isNaN(v)) {
				if (cur.length) { segs.push(cur); cur = []; }
				continue;
			}
			var x = PL + (i / (n - 1)) * iw;
			var y = PT + ih - (Math.min(Math.max(Number(v), 0), maxV) / maxV) * ih;
			cur.push([x, y]);
		}
		if (cur.length) segs.push(cur);
		var out = '';
		for (var s = 0; s < segs.length; s++) {
			var seg = segs[s];
			if (seg.length === 1) {
				out += '<circle cx="' + seg[0][0].toFixed(1) + '" cy="' + seg[0][1].toFixed(1) + '" r="3" fill="' + color + '"/>';
			} else {
				var pts = seg.map(function(p) { return p[0].toFixed(1) + ',' + p[1].toFixed(1); }).join(' ');
				out += '<polyline fill="none" stroke="' + color + '" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" points="' + pts + '"/>';
			}
		}
		return out;
	}
	var grid = '';
	[0, 0.5, 1].forEach(function(f) {
		var gy = PT + ih * (1 - f);
		var gv = Math.round(maxV * f);
		grid += '<line x1="' + PL + '" y1="' + gy.toFixed(1) + '" x2="' + (W - PR) + '" y2="' + gy.toFixed(1) + '" stroke="rgba(148,163,184,0.22)" stroke-dasharray="3,3"/>';
		grid += '<text x="' + (PL - 8) + '" y="' + (gy + 4).toFixed(1) + '" text-anchor="end" fill="#94a3b8" font-size="11">' + gv + '</text>';
	});
	var lv = live || {};
	var startLbl = lv.start_time ? String(lv.start_time) : ('-' + n + 's');
	var endLbl = lv.active ? ('进行中 ' + (lv.end_time || '')) : (lv.end_time ? String(lv.end_time) : '结束');
	var midLbl = '';
	if (n >= 4 && lv.elapsed_s > 0) {
		midLbl = '<text x="' + (PL + iw / 2).toFixed(1) + '" y="' + (H - 5) + '" text-anchor="middle" fill="#94a3b8" font-size="11">历时 ' + fmtDur(lv.elapsed_s) + '</text>';
	}
	return '<svg viewBox="0 0 ' + W + ' ' + H + '" style="width:100%;height:auto;max-height:176px;display:block;">' +
		'<text x="' + (PL - 8) + '" y="11" text-anchor="end" fill="#94a3b8" font-size="10">Mbps</text>' +
		grid +
		buildSeriesSvg(1, '#0ea5e9') +
		buildSeriesSvg(2, '#10b981') +
		'<text x="' + PL + '" y="' + (H - 5) + '" fill="#94a3b8" font-size="11">' + startLbl + '</text>' +
		midLbl +
		'<text x="' + (W - PR) + '" y="' + (H - 5) + '" text-anchor="end" fill="#94a3b8" font-size="11">' + endLbl + '</text>' +
		'</svg>';
}

function barPct(mbps) {
	var n = Number(mbps) || 0;
	if (n <= 0) return 0;
	/* Logarithmic-friendly scale up to 2500 Mbps (Wi-Fi 7 320MHz) */
	var pct = Math.min(100, Math.round((n / 2000) * 100));
	return Math.max(3, pct);
}

function dirLabel(d, peerName) {
	var name = (peerName && String(peerName).trim()) ? String(peerName).trim() : '终端';
	if (d === 'download') return '下行 (U60 → ' + name + ')';
	if (d === 'upload') return '上行 (' + name + ' → U60)';
	if (d === 'bidir') return '双向同时';
	if (d === 'both') return '上下行依次';
	return '空闲';
}

function copyText(txt, btn) {
	if (navigator.clipboard && navigator.clipboard.writeText) {
		navigator.clipboard.writeText(txt).then(function() {
			var old = btn.textContent;
			btn.textContent = '已复制';
			setTimeout(function() { btn.textContent = old; }, 1200);
		});
	} else {
		var ta = document.createElement('textarea');
		ta.value = txt;
		document.body.appendChild(ta);
		ta.select();
		try { document.execCommand('copy'); } catch (e) {}
		document.body.removeChild(ta);
		var old = btn.textContent;
		btn.textContent = '已复制';
		setTimeout(function() { btn.textContent = old; }, 1200);
	}
}

return view.extend({
	load: function() {
		return callStatus();
	},

	render: function(initial) {
		var self = this;
		var st = initial || {};
		var lanIp = st.lan_ip || '192.168.0.1';
		var srvPort = st.server_port || 5201;

		var style = E('style', {}, [
			'.u60-ipf-wrap { max-width: 100%; width: 100%; box-sizing: border-box; overflow-x: hidden; }',
			'.u60-ipf-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(280px, 100%), 1fr)); gap: 14px; margin-bottom: 16px; min-width: 0; }',
			'.u60-ipf-card { background: var(--background-color-high, #fff); border: 1px solid var(--border-color-medium, #e2e8f0); border-radius: 12px; padding: 16px 18px; box-shadow: 0 2px 8px rgba(0,0,0,0.04); min-width: 0; max-width: 100%; box-sizing: border-box; overflow: hidden; }',
			'.u60-ipf-gauge { position: relative; overflow: hidden; }',
			'.u60-ipf-label { font-size: 13px; font-weight: 600; opacity: 0.78; margin-bottom: 6px; display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 6px; min-width: 0; }',
			'.u60-ipf-val { font-size: 38px; font-weight: 700; line-height: 1.15; letter-spacing: -0.5px; font-variant-numeric: tabular-nums; }',
			'.u60-ipf-unit { font-size: 14px; font-weight: 500; opacity: 0.65; margin-left: 6px; }',
			'.u60-ipf-dl { color: #0ea5e9; }',
			'.u60-ipf-ul { color: #10b981; }',
			'.u60-ipf-bar-bg { height: 7px; border-radius: 99px; background: rgba(148,163,184,0.22); margin-top: 12px; overflow: hidden; }',
			'.u60-ipf-bar-dl { height: 100%; border-radius: 99px; background: linear-gradient(90deg, #38bdf8, #0284c7); transition: width 0.35s ease; }',
			'.u60-ipf-bar-ul { height: 100%; border-radius: 99px; background: linear-gradient(90deg, #34d399, #059669); transition: width 0.35s ease; }',
			'.u60-ipf-meta { display: flex; flex-wrap: wrap; gap: 14px; align-items: center; font-size: 13px; padding: 10px 14px; border-radius: 10px; background: rgba(148,163,184,0.1); margin-bottom: 16px; }',
			'.u60-ipf-badge { display: inline-block; padding: 2px 10px; border-radius: 99px; font-size: 12px; font-weight: 600; }',
			'.u60-ipf-badge-on { background: rgba(16,185,129,0.16); color: #059669; }',
			'.u60-ipf-badge-run { background: rgba(14,165,233,0.16); color: #0284c7; }',
			'.u60-ipf-badge-off { background: rgba(148,163,184,0.2); color: #64748b; }',
			'.u60-ipf-cmd { display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 8px 10px; border-radius: 8px; background: rgba(15,23,42,0.06); margin-top: 8px; font-family: monospace; font-size: 12.5px; word-break: break-all; }',
			'.u60-ipf-row { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; margin-top: 10px; }',
			'.u60-ipf-row label { font-size: 12.5px; opacity: 0.8; display: flex; flex-direction: column; gap: 4px; }',
			'.u60-ipf-row input, .u60-ipf-row select { min-width: 110px; height: 34px; padding: 0 10px; border-radius: 6px; }',
			'.u60-ipf-err { color: #ef4444; font-size: 13px; margin-top: 8px; font-weight: 500; }'
		].join('\n'));

		var elDlTitle = E('span', {}, '↓ 下行速率 (U60 → 终端)');
		var elDlVal = E('span', { 'class': 'u60-ipf-val u60-ipf-dl' }, '0.0');
		var elDlPeak = E('span', {}, '峰值: 0.0 Mbps');
		var elDlBar = E('div', { 'class': 'u60-ipf-bar-dl', 'style': 'width:0%' });

		var elUlTitle = E('span', {}, '↑ 上行速率 (终端 → U60)');
		var elUlVal = E('span', { 'class': 'u60-ipf-val u60-ipf-ul' }, '0.0');
		var elUlPeak = E('span', {}, '峰值: 0.0 Mbps');
		var elUlBar = E('div', { 'class': 'u60-ipf-bar-ul', 'style': 'width:0%' });

		var elStatusBadge = E('span', { 'class': 'u60-ipf-badge u60-ipf-badge-off' }, '空闲');
		var elMetaPeer = E('span', {}, '对端: --');
		var elMetaDir = E('span', {}, '方向: 空闲');
		var elMetaTime = E('span', {}, '耗时: 0.0s');
		var elMetaRetr = E('span', {}, '重传: 0');
		var elMetaDrop = E('span', {}, '断流(<1M): 0');
		var elContStats = E('span', { 'style': 'font-size:12px;opacity:0.8;' }, '下行 均/低: 0.0 / 0.0 · 上行 均/低: 0.0 / 0.0 Mbps');
		var elChartBox = E('div', { 'style': 'margin-top:8px;' });
		var elErr = E('div', { 'class': 'u60-ipf-err', 'style': 'display:none' }, '');

		/* Server controls */
		var elSrvBadge = E('span', { 'class': 'u60-ipf-badge u60-ipf-badge-off' }, '未启动');
		var inpSrvPort = E('input', { 'type': 'number', 'min': '1024', 'max': '65535', 'value': String(srvPort), 'style': 'width:96px' });
		var btnSrvToggle = E('button', { 'class': 'btn cbi-button cbi-button-apply' }, '启动服务端');
		var elCmdBox = E('div', {});

		function renderCmds(ip, port, peerName) {
			var name = (peerName && String(peerName).trim()) ? String(peerName).trim() : '终端';
			var cmds = [
				{ tag: '下行 (U60→' + name + ')', cmd: 'iperf3 -c ' + ip + ' -p ' + port + ' -R -P 4' },
				{ tag: '上行 (' + name + '→U60)', cmd: 'iperf3 -c ' + ip + ' -p ' + port + ' -P 4' },
				{ tag: '双向同时测速', cmd: 'iperf3 -c ' + ip + ' -p ' + port + ' --bidir -P 4' },
				{ tag: '持续双向打流 (无线连续性，Ctrl+C 停止)', cmd: 'iperf3 -c ' + ip + ' -p ' + port + ' --bidir -P 4 -t 0' }
			];
			elCmdBox.innerHTML = '';
			cmds.forEach(function(item) {
				var cbtn = E('button', {
					'class': 'btn cbi-button',
					'style': 'flex-shrink:0;padding:2px 10px;font-size:12px;',
					'click': function(ev) { copyText(item.cmd, ev.target); }
				}, '复制');
				elCmdBox.appendChild(E('div', { 'class': 'u60-ipf-cmd' }, [
					E('div', {}, [
						E('div', { 'style': 'font-family:sans-serif;font-size:11.5px;opacity:0.7;margin-bottom:2px;' }, item.tag),
						E('span', {}, item.cmd)
					]),
					cbtn
				]));
			});
		}
		renderCmds(lanIp, srvPort, '终端');

		/* Client controls */
		var selClient = E('select', { 'style': 'min-width:170px' });
		var inpTarget = E('input', { 'type': 'text', 'placeholder': '输入终端 IP (如 192.168.0.100)', 'style': 'min-width:175px' });
		var inpCliPort = E('input', { 'type': 'number', 'min': '1', 'max': '65535', 'value': '5201', 'style': 'width:86px' });
		var selDur = E('select', { 'style': 'min-width:138px' }, [
			E('option', { 'value': '5' }, '5 秒'),
			E('option', { 'value': '8', 'selected': 'selected' }, '8 秒'),
			E('option', { 'value': '15' }, '15 秒'),
			E('option', { 'value': '30' }, '30 秒'),
			E('option', { 'value': '60' }, '1 分钟 (60s)'),
			E('option', { 'value': '300' }, '5 分钟 (300s)'),
			E('option', { 'value': '600' }, '10 分钟 (600s)'),
			E('option', { 'value': '1800' }, '30 分钟 (1800s)'),
			E('option', { 'value': '3600' }, '1 小时 (3600s)'),
			E('option', { 'value': '0' }, '持续打流 (手动停止)')
		]);
		var selPar = E('select', { 'style': 'width:86px' }, [
			E('option', { 'value': '1' }, '1 线程'),
			E('option', { 'value': '4', 'selected': 'selected' }, '4 线程'),
			E('option', { 'value': '8' }, '8 线程')
		]);
		var optModeDl = E('option', { 'value': 'download' }, '仅下行 (U60→终端)');
		var optModeUl = E('option', { 'value': 'upload' }, '仅上行 (终端→U60)');
		var selMode = E('select', { 'style': 'width:128px' }, [
			E('option', { 'value': 'both', 'selected': 'selected' }, '上下行依次'),
			optModeDl,
			optModeUl,
			E('option', { 'value': 'bidir' }, '双向同时')
		]);
		var btnCliStart = E('button', { 'class': 'btn cbi-button cbi-button-action' }, '开始测速');
		var btnCliStop = E('button', { 'class': 'btn cbi-button cbi-button-reset', 'style': 'display:none' }, '停止测速');

		var curState = st;
		var clientNameMap = {};

		function resolveClientName(ip) {
			var k = (ip || '').trim();
			return (k && clientNameMap[k]) ? clientNameMap[k] : '';
		}

		function fmtPeerWithName(ip) {
			var k = (ip || '').trim();
			if (!k) return '--';
			var nm = resolveClientName(k);
			return nm ? (nm + ' (' + k + ')') : k;
		}

		function activeClientLabel(live) {
			if (live && live.active && live.peer_ip)
				return resolveClientName(live.peer_ip) || live.peer_ip;
			if (selClient.value)
				return resolveClientName(selClient.value) || selClient.value;
			var tip = (inpTarget.value || '').trim();
			if (tip)
				return resolveClientName(tip) || tip;
			if (live && live.peer_ip)
				return resolveClientName(live.peer_ip) || '终端';
			return '终端';
		}

		function updateClientTitles(live) {
			var cname = activeClientLabel(live);
			elDlTitle.textContent = '↓ 下行速率 (U60 → ' + cname + ')';
			elUlTitle.textContent = '↑ 上行速率 (' + cname + ' → U60)';
			optModeDl.textContent = '仅下行 (U60→' + cname + ')';
			optModeUl.textContent = '仅上行 (' + cname + '→U60)';
			if (live) {
				var peerLbl = live.peer_ip ? (resolveClientName(live.peer_ip) || '终端') : cname;
				elMetaDir.textContent = '方向: ' + dirLabel(live.direction, peerLbl) + (live.continuous ? ' · 持续打流' : '');
				elMetaPeer.textContent = '对端: ' + fmtPeerWithName(live.peer_ip);
			}
			var s = curState || {};
			renderCmds(s.lan_ip || '192.168.0.1', s.server_running ? s.server_port : (Number(inpSrvPort.value) || 5201), cname);
			return cname;
		}

		selClient.addEventListener('change', function() {
			if (selClient.value) inpTarget.value = selClient.value;
			updateClientTitles((curState && curState.live) || {});
		});

		inpTarget.addEventListener('input', function() {
			var tip = (inpTarget.value || '').trim();
			if (tip && clientNameMap[tip]) selClient.value = tip;
			else if (selClient.value && selClient.value !== tip) selClient.value = '';
			updateClientTitles((curState && curState.live) || {});
		});

		/* History table */
		var elHistBody = E('tbody', {});
		var btnClearHist = E('button', {
			'class': 'btn cbi-button cbi-button-neutral',
			'style': 'font-size:12px;padding:2px 10px;',
			'click': function() {
				callClearHistory().then(function() { self.refresh(); });
			}
		}, '清空记录');

		function updateClientsDropdown(clients) {
			var curVal = selClient.value;
			var tip = (inpTarget.value || '').trim();
			var newMap = {};
			selClient.innerHTML = '';
			selClient.appendChild(E('option', { 'value': '' }, '-- 选择在线终端 --'));
			(clients || []).forEach(function(c) {
				if (c.ip && c.name && c.name !== c.ip)
					newMap[c.ip] = c.name;
				var label = (c.name && c.name !== c.ip) ? (c.name + ' (' + c.ip + ')') : c.ip;
				selClient.appendChild(E('option', { 'value': c.ip }, label));
			});
			clientNameMap = newMap;
			if (curVal) selClient.value = curVal;
			else if (tip && newMap[tip]) selClient.value = tip;
		}

		function applyState(s) {
			if (!s) return;
			curState = s;
			var live = s.live || {};

			elDlVal.textContent = fmtRate(live.down_mbps);
			elDlPeak.textContent = '峰值: ' + fmtRate(live.down_peak) + ' Mbps';
			elDlBar.style.width = barPct(live.down_mbps) + '%';

			elUlVal.textContent = fmtRate(live.up_mbps);
			elUlPeak.textContent = '峰值: ' + fmtRate(live.up_peak) + ' Mbps';
			elUlBar.style.width = barPct(live.up_mbps) + '%';

			if (live.active) {
				elStatusBadge.className = 'u60-ipf-badge u60-ipf-badge-run';
				elStatusBadge.textContent = (live.mode === 'server') ? '服务端测速中...' : '主动测速中...';
			} else if (s.server_running) {
				elStatusBadge.className = 'u60-ipf-badge u60-ipf-badge-on';
				elStatusBadge.textContent = '服务端待命中 (:' + s.server_port + ')';
			} else {
				elStatusBadge.className = 'u60-ipf-badge u60-ipf-badge-off';
				elStatusBadge.textContent = '空闲';
			}

			updateClientTitles(live);
			elMetaTime.textContent = '耗时: ' + fmtDur(live.elapsed_s) + (live.duration > 0 ? (' / ' + fmtDur(live.duration)) : '');
			elMetaRetr.textContent = '重传: ' + (live.retrans || 0);
			elMetaDrop.textContent = '断流(<1M): ' + (live.drop_cnt || 0);
			elMetaDrop.style.color = (live.drop_cnt > 0) ? '#ef4444' : '';
			var dlStats = (live.down_avg > 0 || live.down_peak > 0)
				? (fmtRate(live.down_avg) + ' / ' + fmtRate(live.down_min))
				: '-- / --';
			var ulStats = (live.up_avg > 0 || live.up_peak > 0)
				? (fmtRate(live.up_avg) + ' / ' + fmtRate(live.up_min))
				: '-- / --';
			elContStats.textContent = '下行 均/低: ' + dlStats + ' · 上行 均/低: ' + ulStats + ' Mbps';
			elChartBox.innerHTML = buildSparklineSvg(live.samples || [], live);

			if (live.error) {
				elErr.textContent = '提示: ' + live.error;
				elErr.style.display = 'block';
			} else {
				elErr.style.display = 'none';
			}

			/* Server status */
			if (s.server_running) {
				elSrvBadge.className = 'u60-ipf-badge u60-ipf-badge-on';
				elSrvBadge.textContent = '运行中 :' + s.server_port;
				btnSrvToggle.textContent = '停止服务端';
				btnSrvToggle.className = 'btn cbi-button cbi-button-reset';
				inpSrvPort.disabled = true;
			} else {
				elSrvBadge.className = 'u60-ipf-badge u60-ipf-badge-off';
				elSrvBadge.textContent = '未启动';
				btnSrvToggle.textContent = '启动服务端';
				btnSrvToggle.className = 'btn cbi-button cbi-button-apply';
				inpSrvPort.disabled = false;
			}

			/* Client running status */
			btnCliStart.disabled = !!s.client_running;
			btnCliStart.textContent = s.client_running ? '测速进行中...' : '开始测速';
			btnCliStop.style.display = s.client_running ? '' : 'none';

			/* History */
			elHistBody.innerHTML = '';
			var hist = s.history || [];
			if (!hist.length) {
				elHistBody.appendChild(E('tr', { 'class': 'tr' }, [
					E('td', { 'class': 'td', 'colspan': '6', 'style': 'text-align:center;opacity:0.6;padding:16px;' }, '暂无测速记录')
				]));
			} else {
				hist.forEach(function(h) {
					elHistBody.appendChild(E('tr', { 'class': 'tr' }, [
						E('td', { 'class': 'td' }, h.time || '--'),
						E('td', { 'class': 'td' }, h.mode || '--'),
						E('td', { 'class': 'td' }, fmtPeerWithName(h.peer_ip)),
						E('td', { 'class': 'td', 'style': 'font-weight:600;color:#0ea5e9;' }, h.down_mbps > 0 ? (fmtRate(h.down_mbps) + ' Mbps') : '--'),
						E('td', { 'class': 'td', 'style': 'font-weight:600;color:#10b981;' }, h.up_mbps > 0 ? (fmtRate(h.up_mbps) + ' Mbps') : '--'),
						E('td', { 'class': 'td' }, fmtRate(h.duration_s) + 's')
					]));
				});
			}
		}

		btnSrvToggle.addEventListener('click', function() {
			btnSrvToggle.disabled = true;
			var p = curState.server_running
				? callServerStop()
				: callServerStart(Number(inpSrvPort.value) || 5201);
			p.then(function(res) {
				if (res && res.ok === false && res.error) ui.addNotification(null, E('p', res.error), 'warning');
				setTimeout(function() { btnSrvToggle.disabled = false; self.refresh(); }, 400);
			}, function() { btnSrvToggle.disabled = false; });
		});

		btnCliStart.addEventListener('click', function() {
			var target = (inpTarget.value || '').trim();
			if (!target) {
				ui.addNotification(null, E('p', '请先选择或输入目标终端 IP 地址（终端需已运行 iperf3 -s）'), 'warning');
				return;
			}
			var durVal = parseInt(selDur.value, 10);
			if (isNaN(durVal)) durVal = 8;
			btnCliStart.disabled = true;
			callClientStart(target, Number(inpCliPort.value) || 5201, durVal, Number(selPar.value) || 4, selMode.value)
				.then(function(res) {
					if (res && res.ok === false && res.error) {
						ui.addNotification(null, E('p', res.error), 'warning');
						btnCliStart.disabled = false;
					} else {
						setTimeout(function() { self.refresh(); }, 400);
					}
				}, function() { btnCliStart.disabled = false; });
		});

		btnCliStop.addEventListener('click', function() {
			callClientStop().then(function() {
				setTimeout(function() { self.refresh(); }, 300);
			});
		});

		updateClientsDropdown(st.clients);
		applyState(st);

		this.refresh = function() {
			return callStatus().then(function(s) {
				if (s) {
					if (!selClient.matches(':focus')) updateClientsDropdown(s.clients);
					applyState(s);
				}
			});
		};

		poll.add(L.bind(this.refresh, this), 1);

		return E('div', { 'class': 'u60-ipf-wrap' }, [
			style,
			E('h2', {}, '内网测速 (iPerf3)'),
			E('p', { 'style': 'opacity:0.75;margin-bottom:14px;' },
				'在手机/电脑终端与 U60 Pro 之间测试局域网（Wi-Fi 7 / USB NCM）真实吞吐速率，每秒实时刷新上下行速率。' +
				(st.version ? (' 当前引擎: ' + st.version) : '')),

			/* Live Downlink & Uplink Gauges */
			E('div', { 'class': 'u60-ipf-grid' }, [
				E('div', { 'class': 'u60-ipf-card u60-ipf-gauge' }, [
					E('div', { 'class': 'u60-ipf-label' }, [ elDlTitle, elDlPeak ]),
					E('div', {}, [ elDlVal, E('span', { 'class': 'u60-ipf-unit' }, 'Mbps') ]),
					E('div', { 'class': 'u60-ipf-bar-bg' }, [ elDlBar ])
				]),
				E('div', { 'class': 'u60-ipf-card u60-ipf-gauge' }, [
					E('div', { 'class': 'u60-ipf-label' }, [ elUlTitle, elUlPeak ]),
					E('div', {}, [ elUlVal, E('span', { 'class': 'u60-ipf-unit' }, 'Mbps') ]),
					E('div', { 'class': 'u60-ipf-bar-bg' }, [ elUlBar ])
				])
			]),

			/* Live Meta Bar */
			E('div', { 'class': 'u60-ipf-meta' }, [
				elStatusBadge, elMetaDir, elMetaPeer, elMetaTime, elMetaRetr, elMetaDrop
			]),
			elErr,

			/* Real-Time Wireless Continuity Chart */
			E('div', { 'class': 'u60-ipf-card', 'style': 'margin-bottom:16px;' }, [
				E('div', { 'class': 'u60-ipf-label' }, [
					E('span', {}, '无线连续性实时曲线（蓝=下行 · 绿=上行）'),
					elContStats
				]),
				elChartBox
			]),

			/* Mode 1: Server Mode + Mode 2: Client Mode */
			E('div', { 'class': 'u60-ipf-grid' }, [
				E('div', { 'class': 'u60-ipf-card' }, [
					E('div', { 'class': 'u60-ipf-label' }, [ E('span', {}, '模式一：U60 作为服务端（推荐：终端连 U60）'), elSrvBadge ]),
					E('div', { 'class': 'u60-ipf-row' }, [
						E('label', {}, [ '监听端口', inpSrvPort ]),
						E('div', { 'style': 'padding-top:18px;' }, [ btnSrvToggle ])
					]),
					E('div', { 'style': 'margin-top:12px;font-size:12.5px;opacity:0.75;' }, '在手机/电脑终端运行以下命令即可在本页实时看到上下行速率：'),
					elCmdBox
				]),
				E('div', { 'class': 'u60-ipf-card' }, [
					E('div', { 'class': 'u60-ipf-label' }, [ E('span', {}, '模式二：U60 主动测速（终端运行 iperf3 -s）') ]),
					E('div', { 'class': 'u60-ipf-row' }, [
						E('label', {}, [ '快捷选择在线终端', selClient ]),
						E('label', {}, [ '目标终端 IP', inpTarget ])
					]),
					E('div', { 'class': 'u60-ipf-row' }, [
						E('label', {}, [ '端口', inpCliPort ]),
						E('label', {}, [ '时长', selDur ]),
						E('label', {}, [ '并发', selPar ]),
						E('label', {}, [ '方向', selMode ])
					]),
					E('div', { 'class': 'u60-ipf-row', 'style': 'margin-top:14px;' }, [
						btnCliStart, btnCliStop
					])
				])
			]),

			/* History Table */
			E('div', { 'class': 'u60-ipf-card' }, [
				E('div', { 'class': 'u60-ipf-label', 'style': 'margin-bottom:10px;' }, [
					E('span', {}, '最近测速记录'),
					btnClearHist
				]),
				E('div', { 'style': 'width:100%;overflow-x:auto;' }, [
					E('table', { 'class': 'table' }, [
						E('thead', {}, [
							E('tr', { 'class': 'tr table-titles' }, [
								E('th', { 'class': 'th' }, '时间'),
								E('th', { 'class': 'th' }, '模式'),
								E('th', { 'class': 'th' }, '终端'),
								E('th', { 'class': 'th' }, '下行速率'),
								E('th', { 'class': 'th' }, '上行速率'),
								E('th', { 'class': 'th' }, '耗时')
							])
						]),
						elHistBody
					])
				])
			])
		]);
	},

	handleSaveApply: null,
	handleSave: null,
	handleReset: null
});
