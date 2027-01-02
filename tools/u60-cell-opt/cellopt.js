'use strict';
'require view';
'require rpc';
'require poll';
'require ui';

var callStatus = rpc.declare({
	object: 'u60.cellopt',
	method: 'status',
	expect: {}
});

var callLogs = rpc.declare({
	object: 'u60.cellopt',
	method: 'logs',
	expect: {}
});

var callOptimize = rpc.declare({
	object: 'u60.cellopt',
	method: 'optimize',
	expect: {}
});

var callUnlock = rpc.declare({
	object: 'u60.cellopt',
	method: 'unlock',
	expect: {}
});

var callSetConfig = rpc.declare({
	object: 'u60.cellopt',
	method: 'set_config',
	params: ['enabled', 'auto_lock', 'min_gain_pct', 'rsrp_drop_db', 'sinr_drop_db', 'oos_unlock_sec', 'max_candidates', 'speedtest_sec', 'cooldown_min'],
	expect: {}
});

function fmtTime(ts) {
	if (!ts) return '-';
	var d = new Date(ts * 1000);
	var p = function(n) { return (n < 10 ? '0' : '') + n; };
	return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' ' +
	       p(d.getHours()) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds());
}

return view.extend({
	load: function() {
		return Promise.all([callStatus(), callLogs()]);
	},

	render: function(data) {
		var initial = data[0] || {};
		var initLogs = (data[1] && data[1].lines) ? data[1].lines : [];
		var cfg = initial.config || {};

		var bannerEl = E('div', { 'style': 'padding:14px 16px;border-radius:12px;margin-bottom:16px;background:rgba(59,130,246,0.08);border:1px solid rgba(59,130,246,0.25);' });
		var btnOpt = E('button', { 'class': 'btn cbi-button cbi-button-action' }, '立即择优测速并锁定');
		var btnUnlock = E('button', { 'class': 'btn cbi-button cbi-button-remove' }, '立即取消锁定');
		var btnRefresh = E('button', { 'class': 'btn cbi-button' }, '刷新状态');
		var candTableBody = E('tbody', {});
		var logBox = E('pre', {
			'style': 'max-height:240px;overflow-y:auto;padding:10px 12px;border-radius:8px;background:rgba(0,0,0,0.04);font-size:12px;line-height:1.5;margin:0;white-space:pre-wrap;'
		}, initLogs.length ? initLogs.join('\n') : '暂无日志');

		var chkEnabled = E('input', { 'type': 'checkbox', 'checked': cfg.enabled === true });
		var chkAutoLock = E('input', { 'type': 'checkbox', 'checked': cfg.auto_lock === true });
		var inpMinGain = E('input', { 'type': 'number', 'class': 'cbi-input-text', 'min': 0, 'max': 50, 'value': cfg.min_gain_pct != null ? cfg.min_gain_pct : 5, 'style': 'width:80px;' });
		var inpRsrpDrop = E('input', { 'type': 'number', 'class': 'cbi-input-text', 'min': 5, 'max': 30, 'value': cfg.rsrp_drop_db != null ? cfg.rsrp_drop_db : 12, 'style': 'width:80px;' });
		var inpSinrDrop = E('input', { 'type': 'number', 'class': 'cbi-input-text', 'min': 3, 'max': 25, 'value': cfg.sinr_drop_db != null ? cfg.sinr_drop_db : 8, 'style': 'width:80px;' });
		var inpOosSec = E('input', { 'type': 'number', 'class': 'cbi-input-text', 'min': 10, 'max': 120, 'value': cfg.oos_unlock_sec != null ? cfg.oos_unlock_sec : 20, 'style': 'width:80px;' });
		var inpMaxCand = E('input', { 'type': 'number', 'class': 'cbi-input-text', 'min': 1, 'max': 5, 'value': cfg.max_candidates != null ? cfg.max_candidates : 3, 'style': 'width:80px;' });
		var inpSpeedSec = E('input', { 'type': 'number', 'class': 'cbi-input-text', 'min': 5, 'max': 20, 'value': cfg.speedtest_sec != null ? cfg.speedtest_sec : 8, 'style': 'width:80px;' });
		var inpCooldown = E('input', { 'type': 'number', 'class': 'cbi-input-text', 'min': 1, 'max': 120, 'value': cfg.cooldown_min != null ? cfg.cooldown_min : 60, 'style': 'width:80px;' });
		var btnSave = E('button', { 'class': 'btn cbi-button cbi-button-apply' }, '保存配置');

		var statusMap = {
			'ok': '正常',
			'uncampable': '无法驻留',
			'lock_failed': '锁定失败'
		};

		function updateUI(res, logsRes) {
			if (!res) return;
			var st = res.state || {};
			var live = res.live || {};
			var running = !!st.optimizing;

			btnOpt.disabled = running ? true : null;
			btnUnlock.disabled = (!live.nr_locked && !running) ? true : null;

			var badgeColor = running ? '#d97706' : (live.nr_locked ? '#16a34a' : '#2563eb');
			var badgeText = running ? '正在寻优测速中...' : (live.nr_locked ? ('已择优锁定 PCI ' + live.locked_pci) : ((res.config && res.config.enabled && res.config.auto_lock) ? '自动选频（后台巡检已开启）' : '默认自动选频'));

			bannerEl.innerHTML = '';
			bannerEl.appendChild(E('div', { 'style': 'display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px;' }, [
				E('div', {}, [
					E('span', {
						'style': 'display:inline-block;padding:2px 10px;border-radius:999px;font-size:12px;font-weight:600;color:#fff;margin-right:10px;background:' + badgeColor + ';'
					}, badgeText),
					E('strong', {}, (live.rat || '-') + ' · ' + (live.band || '-') + ' (' + (live.bw || 0) + ' MHz)'),
					E('span', { 'style': 'margin-left:10px;opacity:0.85;' },
						'PCI ' + (live.pci || 0) + ' @ ' + (live.arfcn || 0) +
						' | RSRP ' + (live.rsrp != null ? live.rsrp : '-') + ' dBm' +
						' | SINR ' + (live.sinr != null ? live.sinr : '-') + ' dB')
				]),
				E('div', { 'style': 'font-size:12px;opacity:0.75;' }, '上次择优：' + fmtTime(st.last_opt_ts))
			]));
			bannerEl.appendChild(E('div', { 'style': 'margin-top:6px;font-size:12px;opacity:0.85;' },
				'状态说明：' + (st.last_reason || '就绪')));

			candTableBody.innerHTML = '';
			var cands = st.candidates || [];
			if (!cands.length) {
				candTableBody.appendChild(E('tr', { 'class': 'tr placeholder' }, [
					E('td', { 'class': 'td', 'colspan': '8', 'style': 'text-align:center;opacity:0.65;' },
						'尚未执行择优对比，点击「立即择优测速并锁定」开始')
				]));
			} else {
				cands.forEach(function(c) {
					var selBadge = c.selected
						? E('span', { 'style': 'padding:2px 8px;border-radius:999px;background:#16a34a;color:#fff;font-size:11px;font-weight:600;' }, '当前选中')
						: E('span', { 'style': 'opacity:0.55;font-size:11px;' }, '-');
					candTableBody.appendChild(E('tr', { 'class': 'tr' }, [
						E('td', { 'class': 'td' }, c.label || ('PCI ' + c.pci)),
						E('td', { 'class': 'td' }, statusMap[c.status] || c.status || '-'),
						E('td', { 'class': 'td' }, (c.bw || 0) + ' MHz'),
						E('td', { 'class': 'td' }, (c.rsrp != null ? c.rsrp : '-') + ' / ' + (c.sinr != null ? c.sinr : '-')),
						E('td', { 'class': 'td' }, Number(c.dl_mbps || 0).toFixed(1) + ' Mbps'),
						E('td', { 'class': 'td' }, Number(c.ping_ms || 0).toFixed(1) + ' ms'),
						E('td', { 'class': 'td' }, E('strong', {}, Number(c.score || 0).toFixed(1))),
						E('td', { 'class': 'td' }, selBadge)
					]));
				});
			}

			if (logsRes && logsRes.lines) {
				logBox.textContent = logsRes.lines.length ? logsRes.lines.join('\n') : '暂无日志';
				logBox.scrollTop = logBox.scrollHeight;
			}
		}

		function refresh() {
			return Promise.all([callStatus(), callLogs()]).then(function(arr) {
				updateUI(arr[0], arr[1]);
			});
		}

		btnOpt.addEventListener('click', function() {
			btnOpt.disabled = true;
			callOptimize().then(function(r) {
				if (r && r.ok) {
					ui.addNotification(null, E('p', '已启动后台 5G 择优测速任务（约需 40–75 秒），页面将自动刷新结果。'), 'info');
				} else {
					ui.addNotification(null, E('p', '启动失败：' + ((r && r.error) || '未知错误')), 'warning');
				}
				setTimeout(refresh, 1200);
			});
		});

		btnUnlock.addEventListener('click', function() {
			btnUnlock.disabled = true;
			callUnlock().then(function(r) {
				if (r && r.ok) {
					ui.addNotification(null, E('p', '已取消 5G 小区锁定，恢复默认自动选频。'), 'info');
				}
				refresh();
			});
		});

		btnRefresh.addEventListener('click', refresh);

		btnSave.addEventListener('click', function() {
			var payload = {
				enabled: chkEnabled.checked,
				auto_lock: chkAutoLock.checked,
				min_gain_pct: Number(inpMinGain.value),
				rsrp_drop_db: Number(inpRsrpDrop.value),
				sinr_drop_db: Number(inpSinrDrop.value),
				oos_unlock_sec: Number(inpOosSec.value),
				max_candidates: Number(inpMaxCand.value),
				speedtest_sec: Number(inpSpeedSec.value),
				cooldown_min: Number(inpCooldown.value)
			};
			callSetConfig(
				payload.enabled, payload.auto_lock, payload.min_gain_pct,
				payload.rsrp_drop_db, payload.sinr_drop_db, payload.oos_unlock_sec,
				payload.max_candidates, payload.speedtest_sec, payload.cooldown_min
			).then(function(r) {
				if (r && r.ok) {
					ui.addNotification(null, E('p', '智能择优与移动解锁策略已保存。'), 'info');
				}
				refresh();
			});
		});

		updateUI(initial, data[1]);
		poll.add(function() {
			return refresh();
		}, 5);

		return E('div', { 'class': 'cbi-map' }, [
			E('h2', {}, '智能择优锁小区'),
			E('div', { 'class': 'cbi-map-descr' },
				'默认由基带自动选频聚合，后台不主动切换小区；仅在您手动点击「立即择优测速并锁定」或在机身小屏选择候选小区时才执行切换与锁定。锁定状态下若持续脱网仍会自动解锁恢复网络（语音通话期间绝不打断）。'),
			bannerEl,
			E('div', { 'style': 'display:flex;gap:10px;flex-wrap:wrap;margin-bottom:18px;' }, [
				btnOpt, btnUnlock, btnRefresh
			]),
			E('div', { 'class': 'cbi-section' }, [
				E('h3', {}, '候选小区实测对比'),
				E('div', { 'style': 'width:100%;overflow-x:auto;' }, [
					E('table', { 'class': 'table' }, [
						E('thead', {}, E('tr', { 'class': 'tr table-titles' }, [
							E('th', { 'class': 'th' }, '候选小区'),
							E('th', { 'class': 'th' }, '状态'),
							E('th', { 'class': 'th' }, '带宽'),
							E('th', { 'class': 'th' }, 'RSRP / SINR'),
							E('th', { 'class': 'th' }, '实测下行'),
							E('th', { 'class': 'th' }, 'Ping'),
							E('th', { 'class': 'th' }, '综合评分'),
							E('th', { 'class': 'th' }, '结果')
						])),
						candTableBody
					])
				])
			]),
			E('div', { 'class': 'cbi-section' }, [
				E('h3', {}, '自动移动监测与解锁策略'),
				E('div', { 'class': 'cbi-section-node' }, [
					E('div', { 'class': 'cbi-value' }, [
						E('label', { 'class': 'cbi-value-title' }, '启用后台移动监测与自动解锁（默认关闭）'),
						E('div', { 'class': 'cbi-value-field' }, chkEnabled)
					]),
					E('div', { 'class': 'cbi-value' }, [
						E('label', { 'class': 'cbi-value-title' }, '允许后台自动巡检并锁定小区（默认关闭）'),
						E('div', { 'class': 'cbi-value-field' }, chkAutoLock)
					]),
					E('div', { 'class': 'cbi-value' }, [
						E('label', { 'class': 'cbi-value-title' }, '锁定最小增益阈值 (%)'),
						E('div', { 'class': 'cbi-value-field' }, inpMinGain)
					]),
					E('div', { 'class': 'cbi-value' }, [
						E('label', { 'class': 'cbi-value-title' }, 'RSRP 衰减解锁阈值 (dB)'),
						E('div', { 'class': 'cbi-value-field' }, inpRsrpDrop)
					]),
					E('div', { 'class': 'cbi-value' }, [
						E('label', { 'class': 'cbi-value-title' }, 'SINR 衰减解锁阈值 (dB)'),
						E('div', { 'class': 'cbi-value-field' }, inpSinrDrop)
					]),
					E('div', { 'class': 'cbi-value' }, [
						E('label', { 'class': 'cbi-value-title' }, '脱网保护解锁秒数 (s)'),
						E('div', { 'class': 'cbi-value-field' }, inpOosSec)
					]),
					E('div', { 'class': 'cbi-value' }, [
						E('label', { 'class': 'cbi-value-title' }, '最多测试候选小区数'),
						E('div', { 'class': 'cbi-value-field' }, inpMaxCand)
					]),
					E('div', { 'class': 'cbi-value' }, [
						E('label', { 'class': 'cbi-value-title' }, '每小区测速时长 (s)'),
						E('div', { 'class': 'cbi-value-field' }, inpSpeedSec)
					]),
					E('div', { 'class': 'cbi-value' }, [
						E('label', { 'class': 'cbi-value-title' }, 'AUTO 巡检重选冷却 (分钟)'),
						E('div', { 'class': 'cbi-value-field' }, inpCooldown)
					]),
					E('div', { 'class': 'cbi-value' }, [
						E('label', { 'class': 'cbi-value-title' }, ''),
						E('div', { 'class': 'cbi-value-field' }, btnSave)
					])
				])
			]),
			E('div', { 'class': 'cbi-section' }, [
				E('h3', {}, '运行日志 (/tmp/u60-cell-opt.log)'),
				logBox
			])
		]);
	},

	handleSaveApply: null,
	handleSave: null,
	handleReset: null
});
