'use strict';
'require view';
'require rpc';
'require poll';
'require ui';

var callStatus = rpc.declare({
	object: 'u60.pcap',
	method: 'status',
	expect: {}
});

var callStart = rpc.declare({
	object: 'u60.pcap',
	method: 'start',
	params: ['iface', 'ip', 'port', 'proto', 'max_mb', 'max_sec', 'use_ims', 'custom'],
	expect: {}
});

var callStop = rpc.declare({
	object: 'u60.pcap',
	method: 'stop',
	expect: {}
});

var callDelete = rpc.declare({
	object: 'u60.pcap',
	method: 'delete',
	params: ['name'],
	expect: {}
});

var callDeleteAll = rpc.declare({
	object: 'u60.pcap',
	method: 'delete_all',
	expect: {}
});

function fmtBytes(b) {
	b = Number(b || 0);
	if (b >= 1048576) return (b / 1048576).toFixed(2) + ' MB';
	if (b >= 1024)    return (b / 1024).toFixed(1) + ' KB';
	return b + ' B';
}

function fmtTime(ts) {
	if (!ts) return '-';
	var d = new Date(ts * 1000);
	var p = function(n) { return (n < 10 ? '0' : '') + n; };
	return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' ' +
	       p(d.getHours()) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds());
}

return view.extend({
	load: function() {
		return callStatus();
	},

	render: function(initial) {
		var self = this;
		var ifaces = (initial && initial.ifaces) ? initial.ifaces : ['any', 'br-lan', 'rmnet_data0', 'wlan2', 'lo'];

		var ifaceSel = E('select', { 'class': 'cbi-input-select', 'style': 'min-width:140px;' },
			ifaces.map(function(i) { return E('option', { 'value': i }, i); }));
		var protoSel = E('select', { 'class': 'cbi-input-select' }, [
			E('option', { 'value': 'all' }, '全部协议'),
			E('option', { 'value': 'tcp' }, 'TCP'),
			E('option', { 'value': 'udp' }, 'UDP'),
			E('option', { 'value': 'icmp' }, 'ICMP / Ping'),
			E('option', { 'value': 'sip' }, 'SIP / VoNR / VoLTE (5060)'),
			E('option', { 'value': 'dns' }, 'DNS (53)')
		]);
		var ipInput = E('input', {
			'type': 'text', 'class': 'cbi-input-text',
			'placeholder': '如 192.168.0.100 或 10.0.0.0/8'
		});
		var portInput = E('input', {
			'type': 'text', 'class': 'cbi-input-text',
			'placeholder': '如 443 或 5060-5061'
		});
		var maxMbInput = E('input', {
			'type': 'number', 'class': 'cbi-input-text',
			'min': 1, 'max': 200, 'value': 20, 'style': 'width:90px;'
		});
		var maxSecInput = E('input', {
			'type': 'number', 'class': 'cbi-input-text',
			'min': 5, 'max': 3600, 'value': 120, 'style': 'width:90px;'
		});
		var imsCheck = E('input', { 'type': 'checkbox', 'checked': true });
		var customInput = E('input', {
			'type': 'text', 'class': 'cbi-input-text',
			'style': 'width:100%; max-width:460px;',
			'placeholder': '可选自定义 BPF，如: not port 22'
		});

		var startBtn = E('button', { 'class': 'btn cbi-button cbi-button-apply' }, '开始抓包');
		var stopBtn  = E('button', { 'class': 'btn cbi-button cbi-button-reset', 'disabled': true }, '停止抓包');
		var clearBtn = E('button', { 'class': 'btn cbi-button cbi-button-remove' }, '清空全部抓包文件');

		var statusBox = E('div', { 'style': 'padding:12px 14px; border-radius:8px; background:rgba(128,128,128,0.08); margin-bottom:14px;' });
		var filesBody = E('tbody', {});

		function updateUI(data) {
			var cap = (data && data.capture) ? data.capture : { running: false };
			var running = !!cap.running;
			startBtn.disabled = running;
			stopBtn.disabled  = !running;

			var pct = 0;
			if (cap.max_mb > 0 && cap.size_bytes > 0) {
				pct = Math.min(100, Math.round((cap.size_bytes / (cap.max_mb * 1024 * 1024)) * 100));
			}

			var stHtml = [];
			if (running) {
				stHtml.push(E('div', { 'style': 'font-weight:600; color:#10b981; margin-bottom:6px;' },
					'● 正在抓包：' + (cap.file || '') + ' （接口: ' + (cap.iface || 'any') +
					(cap.filter ? ' · 过滤: ' + cap.filter : '') + '）'));
				stHtml.push(E('div', { 'style': 'font-size:13px; margin-bottom:6px;' },
					'当前大小：' + fmtBytes(cap.size_bytes) + ' / ' + (cap.max_mb || 20) + ' MB (' + pct + '%) · ' +
					'已运行：' + (cap.elapsed || 0) + ' / ' + (cap.max_sec || 120) + ' 秒 · ' +
					'/tmp 剩余：' + (data.tmp_free_mb || 0) + ' MB'));
				stHtml.push(E('div', { 'style': 'height:8px; background:rgba(128,128,128,0.2); border-radius:4px; overflow:hidden;' }, [
					E('div', { 'style': 'height:100%; width:' + pct + '%; background:#10b981; transition:width .3s;' })
				]));
			} else {
				var msg = '○ 当前未抓包 · /tmp 可用空间：' + (data.tmp_free_mb || 0) + ' MB';
				if (cap.stop_reason) msg += ' · 上次停止原因：' + cap.stop_reason;
				stHtml.push(E('div', { 'style': 'font-weight:500;' }, msg));
				if (cap.error) {
					stHtml.push(E('div', { 'style': 'color:#ef4444; margin-top:4px; font-size:12px;' }, '错误：' + cap.error));
				}
			}
			statusBox.innerHTML = '';
			stHtml.forEach(function(el) { statusBox.appendChild(el); });

			var files = (data && data.files) ? data.files : [];
			filesBody.innerHTML = '';
			if (!files.length) {
				filesBody.appendChild(E('tr', { 'class': 'tr' }, [
					E('td', { 'class': 'td', 'colspan': 4, 'style': 'text-align:center; opacity:0.65;' }, '暂无保存的抓包文件')
				]));
			} else {
				var sid = rpc.getSessionID();
				files.forEach(function(f) {
					var isActive = running && cap.file === f.name;
					var dlUrl = '/cgi-bin/u60-pcap-dl?file=' + encodeURIComponent(f.name) + '&sid=' + encodeURIComponent(sid);
					var dlBtn = E('a', {
						'class': 'btn cbi-button cbi-button-action',
						'href': dlUrl,
						'download': f.name,
						'style': 'margin-right:6px;'
					}, '下载导出');
					var delBtn = E('button', {
						'class': 'btn cbi-button cbi-button-remove',
						'disabled': isActive ? true : null,
						'click': function() {
							callDelete(f.name).then(function(r) {
								if (r && r.ok === false) ui.addNotification(null, E('p', r.error || '删除失败'), 'warning');
								return callStatus().then(updateUI);
							});
						}
					}, '删除');

					filesBody.appendChild(E('tr', { 'class': 'tr' }, [
						E('td', { 'class': 'td' }, f.name + (isActive ? ' (写入中)' : '')),
						E('td', { 'class': 'td' }, fmtBytes(f.size)),
						E('td', { 'class': 'td' }, fmtTime(f.mtime)),
						E('td', { 'class': 'td' }, [dlBtn, delBtn])
					]));
				});
			}
		}

		startBtn.addEventListener('click', function() {
			var mb = parseInt(maxMbInput.value, 10) || 20;
			var sec = parseInt(maxSecInput.value, 10) || 120;
			callStart(
				ifaceSel.value,
				ipInput.value.trim(),
				portInput.value.trim(),
				protoSel.value,
				mb,
				sec,
				imsCheck.checked ? 1 : 0,
				customInput.value.trim()
			).then(function(r) {
				if (r && r.ok === false) {
					ui.addNotification(null, E('p', r.error || '启动失败'), 'warning');
				}
				return callStatus().then(updateUI);
			});
		});

		stopBtn.addEventListener('click', function() {
			callStop().then(function() { return callStatus().then(updateUI); });
		});

		clearBtn.addEventListener('click', function() {
			if (!confirm('确认删除所有已保存的抓包文件？')) return;
			callDeleteAll().then(function() { return callStatus().then(updateUI); });
		});

		updateUI(initial);
		poll.add(function() { return callStatus().then(updateUI); }, 1.5);

		return E('div', { 'class': 'cbi-map' }, [
			E('h2', {}, '抓包分析 (tcpdump-full)'),
			E('div', { 'class': 'cbi-map-descr' },
				'支持按接口、IP、端口、协议及自定义 BPF 过滤抓包；启用全量抓包会自动临时关闭 IPAv6.0/WDI3 硬件卸载并同步捕获蜂窝 VoNR/VoLTE IMS 信令，停止后自动恢复硬件加速。'),
			statusBox,
			E('div', { 'class': 'cbi-section' }, [
				E('h3', {}, '抓包参数设置'),
				E('div', { 'class': 'cbi-section-node' }, [
					E('div', { 'class': 'cbi-value' }, [
						E('label', { 'class': 'cbi-value-title' }, '监听接口'),
						E('div', { 'class': 'cbi-value-field' }, [ifaceSel])
					]),
					E('div', { 'class': 'cbi-value' }, [
						E('label', { 'class': 'cbi-value-title' }, '协议过滤'),
						E('div', { 'class': 'cbi-value-field' }, [protoSel])
					]),
					E('div', { 'class': 'cbi-value' }, [
						E('label', { 'class': 'cbi-value-title' }, 'IP / 网段过滤'),
						E('div', { 'class': 'cbi-value-field' }, [ipInput])
					]),
					E('div', { 'class': 'cbi-value' }, [
						E('label', { 'class': 'cbi-value-title' }, '端口 / 端口段过滤'),
						E('div', { 'class': 'cbi-value-field' }, [portInput])
					]),
					E('div', { 'class': 'cbi-value' }, [
						E('label', { 'class': 'cbi-value-title' }, '文件大小上限 (MB)'),
						E('div', { 'class': 'cbi-value-field' }, [
							maxMbInput,
							E('span', { 'style': 'margin-left:8px; opacity:0.75;' }, '达到上限后自动停止并保存（1–200 MB）')
						])
					]),
					E('div', { 'class': 'cbi-value' }, [
						E('label', { 'class': 'cbi-value-title' }, '最大抓包时长 (秒)'),
						E('div', { 'class': 'cbi-value-field' }, [
							maxSecInput,
							E('span', { 'style': 'margin-left:8px; opacity:0.75;' }, '超时后自动停止（5–3600 秒）')
						])
					]),
					E('div', { 'class': 'cbi-value' }, [
						E('label', { 'class': 'cbi-value-title' }, '全量模式 (tcpdump-full)'),
						E('div', { 'class': 'cbi-value-field' }, [
							E('label', { 'style': 'display:inline-flex; align-items:center; gap:6px;' }, [
								imsCheck,
								'自动临时关闭硬件卸载并抓取 VoNR/VoLTE IMS 信令'
							])
						])
					]),
					E('div', { 'class': 'cbi-value' }, [
						E('label', { 'class': 'cbi-value-title' }, '附加 BPF 表达式'),
						E('div', { 'class': 'cbi-value-field' }, [customInput])
					]),
					E('div', { 'class': 'cbi-value' }, [
						E('label', { 'class': 'cbi-value-title' }, '操作'),
						E('div', { 'class': 'cbi-value-field', 'style': 'display:flex; gap:10px;' }, [startBtn, stopBtn])
					])
				])
			]),
			E('div', { 'class': 'cbi-section' }, [
				E('div', { 'style': 'display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; margin-bottom:8px; padding-right:4px;' }, [
					E('h3', { 'style': 'margin:0;' }, '已保存的抓包文件 (/tmp/u60-pcap)'),
					clearBtn
				]),
				E('div', { 'style': 'width:100%;overflow-x:auto;' }, [
					E('table', { 'class': 'table' }, [
						E('thead', {}, [
							E('tr', { 'class': 'tr table-titles' }, [
								E('th', { 'class': 'th' }, '文件名'),
								E('th', { 'class': 'th' }, '大小'),
								E('th', { 'class': 'th' }, '修改时间'),
								E('th', { 'class': 'th' }, '操作')
							])
						]),
						filesBody
					])
				])
			])
		]);
	},

	handleSaveApply: null,
	handleSave: null,
	handleReset: null
});
