'use strict';
'require view';
'require rpc';
'require ui';

var callStatus = rpc.declare({
	object: 'u60.nfc',
	method: 'status',
	expect: {}
});

var callSave = rpc.declare({
	object: 'u60.nfc',
	method: 'save',
	params: [
		'active',
		'vcard_name', 'vcard_org', 'vcard_title', 'vcard_phone', 'vcard_email', 'vcard_url', 'vcard_note',
		'url_title', 'url_uri',
		'sc_platform', 'sc_name', 'sc_param', 'sc_custom_uri',
		'text_title', 'text_content',
		'write_now'
	],
	expect: {}
});

var callActivate = rpc.declare({
	object: 'u60.nfc',
	method: 'activate',
	params: ['mode'],
	expect: {}
});

/* Compact self-contained offline QR Code SVG renderer (ISO/IEC 18004, Byte mode, ECC-L, v1..v10) */
var MiniQR = (function() {
	var EXP = new Array(512), LOG = new Array(256);
	for (var i = 0, x = 1; i < 255; i++) {
		EXP[i] = x; LOG[x] = i;
		x <<= 1; if (x & 256) x ^= 285;
	}
	for (var i = 255; i < 512; i++) EXP[i] = EXP[i - 255];

	function rsPoly(ecLen) {
		var p = [1];
		for (var i = 0; i < ecLen; i++) {
			var np = new Array(p.length + 1).fill(0);
			for (var j = 0; j < p.length; j++) {
				np[j] ^= p[j];
				np[j + 1] ^= EXP[LOG[p[j]] + i];
			}
			p = np;
		}
		return p;
	}
	function rsEncode(data, ecLen) {
		var gen = rsPoly(ecLen);
		var buf = data.concat(new Array(ecLen).fill(0));
		for (var i = 0; i < data.length; i++) {
			var c = buf[i];
			if (c !== 0) {
				var lc = LOG[c];
				for (var j = 0; j < gen.length; j++) buf[i + j] ^= EXP[LOG[gen[j]] + lc];
			}
		}
		return buf.slice(data.length);
	}
	/* [version, totalCodewords, ecPerBlock, numBlocks, alignPos[]] for ECC-L */
	var VER = [
		null,
		[1, 26, 7, 1, []],
		[2, 44, 10, 1, [6, 18]],
		[3, 70, 15, 1, [6, 22]],
		[4, 100, 20, 1, [6, 26]],
		[5, 134, 26, 1, [6, 30]],
		[6, 172, 18, 2, [6, 34]],
		[7, 196, 20, 2, [6, 22, 38]],
		[8, 242, 24, 2, [6, 24, 42]],
		[9, 292, 30, 2, [6, 26, 46]],
		[10, 346, 18, 4, [6, 28, 50]]
	];
	function utf8Bytes(str) {
		var out = [];
		for (var i = 0; i < str.length; i++) {
			var c = str.charCodeAt(i);
			if (c < 0x80) out.push(c);
			else if (c < 0x800) out.push(0xC0 | (c >> 6), 0x80 | (c & 0x3F));
			else if (c >= 0xD800 && c <= 0xDBFF && i + 1 < str.length) {
				var c2 = str.charCodeAt(++i);
				var cp = 0x10000 + (((c & 0x3FF) << 10) | (c2 & 0x3FF));
				out.push(0xF0 | (cp >> 18), 0x80 | ((cp >> 12) & 0x3F), 0x80 | ((cp >> 6) & 0x3F), 0x80 | (cp & 0x3F));
			} else out.push(0xE0 | (c >> 12), 0x80 | ((c >> 6) & 0x3F), 0x80 | (c & 0x3F));
		}
		return out;
	}
	function toSvg(text, px) {
		if (!text) return '';
		var bytes = utf8Bytes(text);
		var v = 0;
		for (var i = 1; i < VER.length; i++) {
			var dataCap = VER[i][1] - VER[i][2] * VER[i][3];
			var hdrBytes = (i < 10) ? 2 : 3;
			if (bytes.length + hdrBytes <= dataCap) { v = i; break; }
		}
		if (!v) return '<div style="padding:16px;color:#ef4444;font-size:12px;">内容过长，超出二维码容量（上限约 270 字节）</div>';
		var spec = VER[v], total = spec[1], ecLen = spec[2], nb = spec[3], aligns = spec[4];
		var dataCap = total - ecLen * nb;
		var bits = [];
		function pushBits(val, len) { for (var k = len - 1; k >= 0; k--) bits.push((val >> k) & 1); }
		pushBits(4, 4); /* Byte mode */
		pushBits(bytes.length, v < 10 ? 8 : 16);
		for (var i = 0; i < bytes.length; i++) pushBits(bytes[i], 8);
		for (var i = 0; i < 4 && bits.length < dataCap * 8; i++) bits.push(0);
		while (bits.length % 8) bits.push(0);
		var cw = [];
		for (var i = 0; i < bits.length; i += 8) {
			var b = 0; for (var j = 0; j < 8; j++) b = (b << 1) | bits[i + j];
			cw.push(b);
		}
		for (var pad = 0; cw.length < dataCap; pad++) cw.push((pad & 1) ? 0x11 : 0xEC);

		var blocks = [], ecs = [];
		var baseLen = Math.floor(dataCap / nb), extra = dataCap % nb, off = 0;
		for (var b = 0; b < nb; b++) {
			var bl = baseLen + (b >= nb - extra ? 1 : 0);
			var blk = cw.slice(off, off + bl); off += bl;
			blocks.push(blk); ecs.push(rsEncode(blk, ecLen));
		}
		var finalCw = [];
		for (var i = 0; i < baseLen + (extra ? 1 : 0); i++)
			for (var b = 0; b < nb; b++) if (i < blocks[b].length) finalCw.push(blocks[b][i]);
		for (var i = 0; i < ecLen; i++)
			for (var b = 0; b < nb; b++) finalCw.push(ecs[b][i]);

		var sz = v * 4 + 17;
		var m = [], isFunc = [];
		for (var r = 0; r < sz; r++) { m.push(new Array(sz).fill(0)); isFunc.push(new Array(sz).fill(0)); }
		function setF(r, c, val) {
			if (r >= 0 && r < sz && c >= 0 && c < sz) { m[r][c] = val ? 1 : 0; isFunc[r][c] = 1; }
		}
		function finder(r0, c0) {
			for (var dr = -1; dr <= 7; dr++) for (var dc = -1; dc <= 7; dc++) {
				var dist = Math.max(Math.abs(dr - 3), Math.abs(dc - 3));
				setF(r0 + dr, c0 + dc, dist !== 2 && dist !== 4);
			}
		}
		finder(0, 0); finder(0, sz - 7); finder(sz - 7, 0);
		for (var i = 8; i < sz - 8; i++) { setF(6, i, (i & 1) === 0); setF(i, 6, (i & 1) === 0); }
		for (var a = 0; a < aligns.length; a++) for (var b = 0; b < aligns.length; b++) {
			var ar = aligns[a], ac = aligns[b];
			if ((ar < 9 && ac < 9) || (ar < 9 && ac > sz - 9) || (ar > sz - 9 && ac < 9)) continue;
			for (var dr = -2; dr <= 2; dr++) for (var dc = -2; dc <= 2; dc++)
				setF(ar + dr, ac + dc, Math.max(Math.abs(dr), Math.abs(dc)) !== 1);
		}
		setF(sz - 8, 8, 1);
		/* Reserve format bits (mask 0, ECC-L -> 0x77C4) */
		var fmt = 0x77C4;
		for (var i = 0; i < 15; i++) {
			var bit = (fmt >> i) & 1;
			if (i < 6) setF(i, 8, bit);
			else if (i < 8) setF(i + 1, 8, bit);
			else setF(sz - 15 + i, 8, bit);
			if (i < 8) setF(8, sz - 1 - i, bit);
			else if (i < 9) setF(8, 15 - i, bit);
			else setF(8, 14 - i, bit);
		}
		if (v >= 7) {
			var vi = v << 12, rem = vi;
			for (var i = 0; i < 6; i++) if (rem & (1 << (17 - i))) rem ^= 0x1F25 << (5 - i);
			var vbits = vi | rem;
			for (var i = 0; i < 18; i++) {
				var bit = (vbits >> i) & 1;
				setF(Math.floor(i / 3), sz - 11 + (i % 3), bit);
				setF(sz - 11 + (i % 3), Math.floor(i / 3), bit);
			}
		}
		/* Place data bits with mask 0 ((r + c) % 2 == 0) */
		var bitIdx = 0, totalBits = finalCw.length * 8;
		for (var col = sz - 1; col >= 1; col -= 2) {
			if (col === 6) col = 5;
			var upward = (((col + 1) & 2) === 0);
			for (var step = 0; step < sz; step++) {
				var r = upward ? (sz - 1 - step) : step;
				for (var j = 0; j < 2; j++) {
					var c = col - j;
					if (!isFunc[r][c]) {
						var b = (bitIdx < totalBits) ? ((finalCw[bitIdx >> 3] >> (7 - (bitIdx & 7))) & 1) : 0;
						bitIdx++;
						m[r][c] = b ^ (((r + c) & 1) === 0 ? 1 : 0);
					}
				}
			}
		}
		var q = 2, dim = sz + q * 2;
		var paths = [];
		for (var r = 0; r < sz; r++) for (var c = 0; c < sz; c++)
			if (m[r][c]) paths.push('M' + (c + q) + ',' + (r + q) + 'h1v1h-1z');
		return '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ' + dim + ' ' + dim + '" width="' + (px || 190) + '" height="' + (px || 190) + '" style="background:#fff;border-radius:10px;border:1px solid #e2e8f0;display:block;">' +
			'<path fill="#0f172a" d="' + paths.join('') + '"/></svg>';
	}
	return { toSvg: toSvg };
})();

var MODES = [
	{ id: 'wifi',     label: '一碰连 Wi-Fi',   desc: '自动同步当前热点 SSID/密码' },
	{ id: 'vcard',    label: '电子名片',       desc: '碰一碰直接保存联系人' },
	{ id: 'url',      label: '个人主页链接',   desc: '碰一碰打开网页 / 主页' },
	{ id: 'shortcut', label: '手机快捷指令',   desc: 'iOS 捷径 / Tasker 触发器' },
	{ id: 'text',     label: '自定义文本/码',  desc: '写入纯文本或自定义二维码' },
	{ id: 'off',      label: '关闭 NFC',       desc: '射频静默保护隐私' }
];

return view.extend({
	load: function() {
		return callStatus();
	},

	render: function(initial) {
		var st = initial || {};
		var cfg = st.config || {};
		var vc = cfg.vcard || {};
		var ur = cfg.url || {};
		var sc = cfg.shortcut || {};
		var tx = cfg.text || {};
		var activeMode = cfg.active || 'wifi';
		var wifiQr = st.wifi_qr || '';

		var style = E('style', {}, [
			'.u60-nfc-wrap { max-width: 1020px; }',
			'.u60-nfc-card { background: var(--background-color-high, #fff); border: 1px solid var(--border-color-medium, #e2e8f0); border-radius: 12px; padding: 16px 18px; margin-bottom: 16px; }',
			'.u60-nfc-pills { display: grid; grid-template-columns: repeat(auto-fit, minmax(145px, 1fr)); gap: 10px; margin-top: 12px; }',
			'.u60-nfc-pill { padding: 10px 12px; border-radius: 10px; border: 1.5px solid var(--border-color-medium, #cbd5e1); cursor: pointer; text-align: left; background: transparent; transition: all .15s; }',
			'.u60-nfc-pill.active { border-color: #0ea5e9; background: rgba(14,165,233,0.12); }',
			'.u60-nfc-pill .t { font-weight: 600; font-size: 13.5px; }',
			'.u60-nfc-pill .s { font-size: 11.5px; opacity: 0.72; margin-top: 2px; }',
			'.u60-nfc-flex { display: grid; grid-template-columns: 1fr 240px; gap: 18px; align-items: start; }',
			'@media (max-width: 780px) { .u60-nfc-flex { grid-template-columns: 1fr; } }',
			'.u60-nfc-qrbox { display: flex; flex-direction: column; align-items: center; gap: 10px; padding: 14px; border-radius: 12px; background: rgba(148,163,184,0.08); text-align: center; }',
			'.u60-nfc-form .cbi-value { margin-bottom: 10px; }'
		].join('\n'));

		var elBanner = E('div', { 'style': 'font-size:13px; display:flex; flex-wrap:wrap; gap:14px; align-items:center;' });
		var elPills = E('div', { 'class': 'u60-nfc-pills' });
		var elQrImg = E('div', {});
		var elQrDesc = E('div', { 'style': 'font-size:12px; opacity:0.75; word-break:break-all;' });
		var btnDlQr = E('button', { 'class': 'btn cbi-button' }, '下载二维码 (SVG)');

		/* Form inputs */
		var inpVcName  = E('input', { 'type': 'text', 'class': 'cbi-input-text', 'value': vc.name || '', 'placeholder': '姓名（必填）' });
		var inpVcOrg   = E('input', { 'type': 'text', 'class': 'cbi-input-text', 'value': vc.org || '', 'placeholder': '公司 / 单位' });
		var inpVcTitle = E('input', { 'type': 'text', 'class': 'cbi-input-text', 'value': vc.title || '', 'placeholder': '职位 / 头衔' });
		var inpVcPhone = E('input', { 'type': 'text', 'class': 'cbi-input-text', 'value': vc.phone || '', 'placeholder': '手机号' });
		var inpVcEmail = E('input', { 'type': 'text', 'class': 'cbi-input-text', 'value': vc.email || '', 'placeholder': '电子邮箱' });
		var inpVcUrl   = E('input', { 'type': 'text', 'class': 'cbi-input-text', 'value': vc.url || '', 'placeholder': 'https://...' });
		var inpVcNote  = E('input', { 'type': 'text', 'class': 'cbi-input-text', 'value': vc.note || '', 'placeholder': '微信号 / 备注' });

		var inpUrlTitle = E('input', { 'type': 'text', 'class': 'cbi-input-text', 'value': ur.title || '个人主页', 'placeholder': '卡片名称（显示在小屏）' });
		var inpUrlUri   = E('input', { 'type': 'text', 'class': 'cbi-input-text', 'value': ur.uri || '', 'placeholder': 'https://github.com/yourname' });

		var selScPlat = E('select', { 'class': 'cbi-input-select' }, [
			E('option', { 'value': 'ios' }, 'iOS 捷径 (shortcuts://)'),
			E('option', { 'value': 'tasker' }, 'Android Tasker (tasker://)'),
			E('option', { 'value': 'custom' }, '自定义 URI / Webhook 链接')
		]);
		selScPlat.value = sc.platform || 'ios';
		var inpScName   = E('input', { 'type': 'text', 'class': 'cbi-input-text', 'value': sc.name || '', 'placeholder': '如：到家模式 / 打开付款码' });
		var inpScParam  = E('input', { 'type': 'text', 'class': 'cbi-input-text', 'value': sc.param || '', 'placeholder': '可选传入文本参数' });
		var inpScCustom = E('input', { 'type': 'text', 'class': 'cbi-input-text', 'value': sc.custom_uri || '', 'placeholder': '如 https://... 或 myapp://trigger' });

		var inpTxTitle   = E('input', { 'type': 'text', 'class': 'cbi-input-text', 'value': tx.title || '自定义文本', 'placeholder': '卡片标题' });
		var inpTxContent = E('textarea', { 'class': 'cbi-input-textarea', 'rows': 4, 'style': 'width:100%;max-width:440px;', 'placeholder': '输入任意文本或二维码内容（支持中文 UTF-8）' }, tx.content || '');

		function field(label, el) {
			return E('div', { 'class': 'cbi-value' }, [
				E('label', { 'class': 'cbi-value-title' }, label),
				E('div', { 'class': 'cbi-value-field' }, [el])
			]);
		}

		var secWifi = E('div', { 'class': 'u60-nfc-form' }, [
			E('p', { 'style': 'opacity:0.85;' }, '自动同步 U60 Pro 当前 5G/2.4G Wi-Fi 热点名称与密码至内置 FM11NT082C 芯片，手机贴近机身 NFC 区域即可一碰连网。')
		]);
		var secVcard = E('div', { 'class': 'u60-nfc-form' }, [
			field('姓名', inpVcName),
			field('公司 / 组织', inpVcOrg),
			field('职位', inpVcTitle),
			field('手机号', inpVcPhone),
			field('邮箱', inpVcEmail),
			field('网址', inpVcUrl),
			field('备注', inpVcNote)
		]);
		var secUrl = E('div', { 'class': 'u60-nfc-form' }, [
			field('卡片名称', inpUrlTitle),
			field('目标链接 (URL)', inpUrlUri)
		]);
		var secShortcut = E('div', { 'class': 'u60-nfc-form' }, [
			field('触发平台', selScPlat),
			field('捷径 / 任务名', inpScName),
			field('附加参数', inpScParam),
			field('自定义 URI', inpScCustom),
			E('div', { 'style': 'font-size:12px;opacity:0.72;margin-top:6px;' },
				'提示：iOS 需在「快捷指令」App 中创建同名捷径，碰一碰即可唤起执行；也可在 iOS「自动化 → NFC」直接绑定本机固定 UID 触发无弹窗自动化。')
		]);
		var secText = E('div', { 'class': 'u60-nfc-form' }, [
			field('卡片标题', inpTxTitle),
			field('文本 / 二维码内容', inpTxContent)
		]);
		var secOff = E('div', { 'class': 'u60-nfc-form' }, [
			E('p', { 'style': 'opacity:0.85;' }, '将清空 NDEF 数据并令 FM11NT082C 进入射频静默模式，手机靠近无任何响应。')
		]);

		var sections = { wifi: secWifi, vcard: secVcard, url: secUrl, shortcut: secShortcut, text: secText, off: secOff };
		var elEditor = E('div', {});

		function buildQrPayload() {
			if (activeMode === 'wifi') return wifiQr || 'WIFI:T:WPA;S:hotspot;P:;;';
			if (activeMode === 'vcard') {
				var ls = ['BEGIN:VCARD', 'VERSION:3.0'];
				if (inpVcName.value.trim())  ls.push('FN:' + inpVcName.value.trim());
				if (inpVcOrg.value.trim())   ls.push('ORG:' + inpVcOrg.value.trim());
				if (inpVcTitle.value.trim()) ls.push('TITLE:' + inpVcTitle.value.trim());
				if (inpVcPhone.value.trim()) ls.push('TEL;TYPE=CELL:' + inpVcPhone.value.trim());
				if (inpVcEmail.value.trim()) ls.push('EMAIL:' + inpVcEmail.value.trim());
				if (inpVcUrl.value.trim())   ls.push('URL:' + inpVcUrl.value.trim());
				if (inpVcNote.value.trim())  ls.push('NOTE:' + inpVcNote.value.trim());
				ls.push('END:VCARD');
				return ls.join('\n');
			}
			if (activeMode === 'url') return inpUrlUri.value.trim() || 'https://github.com';
			if (activeMode === 'shortcut') {
				var p = selScPlat.value;
				if (p === 'custom' && inpScCustom.value.trim()) return inpScCustom.value.trim();
				if (p === 'ios') {
					var u = 'shortcuts://run-shortcut?name=' + encodeURIComponent(inpScName.value.trim() || '快捷指令');
					if (inpScParam.value.trim()) u += '&input=text&text=' + encodeURIComponent(inpScParam.value.trim());
					return u;
				}
				return 'tasker://secondary?text=' + encodeURIComponent((inpScName.value.trim() || 'u60') + (inpScParam.value.trim() ? ':' + inpScParam.value.trim() : ''));
			}
			if (activeMode === 'text') return inpTxContent.value || '';
			return '';
		}

		function refreshQr() {
			var payload = buildQrPayload();
			if (!payload) {
				elQrImg.innerHTML = '<div style="padding:28px 10px;opacity:0.6;font-size:12px;">NFC 已关闭</div>';
				elQrDesc.textContent = '';
				return;
			}
			elQrImg.innerHTML = MiniQR.toSvg(payload, 196);
			elQrDesc.textContent = payload.length > 90 ? (payload.slice(0, 90) + '...') : payload;
		}

		function renderBanner(hw) {
			hw = hw || {};
			elBanner.innerHTML = '';
			elBanner.appendChild(E('span', { 'style': 'font-weight:600;color:' + (hw.ok ? '#10b981' : '#ef4444') },
				hw.ok ? ('● 芯片在线: ' + (hw.chip || 'FM11NT082C')) : '● NFC 芯片未响应'));
			if (hw.uid) elBanner.appendChild(E('span', {}, '固定 UID: ' + hw.uid));
			elBanner.appendChild(E('span', {}, '已用 NDEF: ' + (hw.ndef_bytes || hw.ndef_len || 0) + ' / ' + (hw.capacity || 872) + ' 字节'));
		}

		function renderPills() {
			elPills.innerHTML = '';
			MODES.forEach(function(m) {
				var btn = E('button', {
					'type': 'button',
					'class': 'u60-nfc-pill' + (activeMode === m.id ? ' active' : ''),
					'click': function() {
						activeMode = m.id;
						renderPills();
						renderEditor();
						refreshQr();
					}
				}, [
					E('div', { 'class': 't' }, m.label),
					E('div', { 'class': 's' }, m.desc)
				]);
				elPills.appendChild(btn);
			});
		}

		function renderEditor() {
			elEditor.innerHTML = '';
			elEditor.appendChild(sections[activeMode] || secWifi);
		}

		[inpVcName, inpVcOrg, inpVcTitle, inpVcPhone, inpVcEmail, inpVcUrl, inpVcNote,
		 inpUrlTitle, inpUrlUri, selScPlat, inpScName, inpScParam, inpScCustom, inpTxTitle, inpTxContent]
		.forEach(function(el) { el.addEventListener('input', refreshQr); el.addEventListener('change', refreshQr); });

		var btnWrite = E('button', {
			'class': 'btn cbi-button cbi-button-apply',
			'click': function() {
				btnWrite.disabled = true;
				btnWrite.textContent = '正在写入 NFC 芯片...';
				callSave(
					activeMode,
					inpVcName.value, inpVcOrg.value, inpVcTitle.value, inpVcPhone.value, inpVcEmail.value, inpVcUrl.value, inpVcNote.value,
					inpUrlTitle.value, inpUrlUri.value,
					selScPlat.value, inpScName.value, inpScParam.value, inpScCustom.value,
					inpTxTitle.value, inpTxContent.value,
					1
				).then(function(r) {
					btnWrite.disabled = false;
					btnWrite.textContent = '保存并写入 NFC 芯片';
					if (r && r.ok) {
						ui.addNotification(null, E('p', '已成功写入 FM11NT082C 芯片（当前模式：' + activeMode + '），手机贴近即可生效！'), 'info');
						callStatus().then(function(ns) { if (ns && ns.hw) renderBanner(ns.hw); });
					} else {
						ui.addNotification(null, E('p', '写入失败：' + ((r && r.error) || '未知错误')), 'warning');
					}
				}, function() {
					btnWrite.disabled = false;
					btnWrite.textContent = '保存并写入 NFC 芯片';
				});
			}
		}, '保存并写入 NFC 芯片');

		btnDlQr.addEventListener('click', function() {
			var svgEl = elQrImg.querySelector('svg');
			if (!svgEl) return;
			var blob = new Blob([svgEl.outerHTML], { type: 'image/svg+xml;charset=utf-8' });
			var a = document.createElement('a');
			a.href = URL.createObjectURL(blob);
			a.download = 'u60-nfc-' + activeMode + '.svg';
			a.click();
		});

		renderBanner(st.hw);
		renderPills();
		renderEditor();
		refreshQr();

		return E('div', { 'class': 'u60-nfc-wrap' }, [
			style,
			E('h2', {}, 'NFC 智能卡片（自定义 NDEF & 二维码）'),
			E('div', { 'class': 'cbi-map-descr' },
				'通过 U60 Pro 内置 FM11NT082C 双接口 NFC 芯片，将设备动态切换为「一碰连 Wi-Fi」「电子名片」「个人主页」「手机快捷指令触发器」或「自定义文本/二维码」，同时支持在小屏「实用工具 → NFC 智能卡片」一键切换。'),
			E('div', { 'class': 'u60-nfc-card' }, [
				elBanner,
				elPills
			]),
			E('div', { 'class': 'u60-nfc-card' }, [
				E('div', { 'class': 'u60-nfc-flex' }, [
					E('div', {}, [
						elEditor,
						E('div', { 'style': 'margin-top:14px;' }, [btnWrite])
					]),
					E('div', { 'class': 'u60-nfc-qrbox' }, [
						E('div', { 'style': 'font-weight:600;font-size:13px;' }, '同步二维码预览（离线生成）'),
						elQrImg,
						elQrDesc,
						btnDlQr
					])
				])
			])
		]);
	},

	handleSaveApply: null,
	handleSave: null,
	handleReset: null
});
