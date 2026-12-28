/**
 * 产品包导入（旅游产品列表页）
 *
 * 选择 zip 后在浏览器里读出每个产品的 product.json，先向服务器要一份预览，
 * 用户确认后把子包逐个上传到 /tour/products/import-package。
 * 单个产品包（product.json）和批量包（bundle.json + packages/*.zip）都能识别。
 */
(function () {
    'use strict';

    const utf8 = new TextDecoder('utf-8');
    let config = null;
    let rows = [];       // {blob, size, info, preview, choice, state, message}
    let busy = false;
    let imported = false; // 有产品导入成功，关闭弹窗时刷新列表
    let pickSeq = 0;      // 重新选文件时丢弃上一次未读完的结果

    const $ = id => document.getElementById(id);
    const esc = v => String(v == null ? '' : v).replace(/[&<>"']/g,
        c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));

    // ---------- 读取 zip（只读目录和需要的条目，不把整包载入内存） ----------

    async function view(blob, start, end) {
        return new DataView(await blob.slice(start, end).arrayBuffer());
    }

    async function readZip(blob) {
        const tailStart = Math.max(0, blob.size - 65557);
        const tail = await view(blob, tailStart, blob.size);
        let pos = tail.byteLength - 22;
        while (pos >= 0 && tail.getUint32(pos, true) !== 0x06054b50) pos--;
        if (pos < 0) throw new Error('不是有效的 zip 文件');
        const count = tail.getUint16(pos + 10, true);
        const dirSize = tail.getUint32(pos + 12, true);
        const dirStart = tail.getUint32(pos + 16, true);
        const dir = await view(blob, dirStart, dirStart + dirSize);

        const entries = new Map();
        let p = 0;
        for (let i = 0; i < count; i++) {
            if (dir.getUint32(p, true) !== 0x02014b50) throw new Error('zip 目录已损坏');
            const nameLen = dir.getUint16(p + 28, true);
            const name = utf8.decode(new Uint8Array(dir.buffer, p + 46, nameLen));
            entries.set(name, {
                method: dir.getUint16(p + 10, true),
                size: dir.getUint32(p + 20, true),
                offset: dir.getUint32(p + 42, true)
            });
            p += 46 + nameLen + dir.getUint16(p + 30, true) + dir.getUint16(p + 32, true);
        }
        return entries;
    }

    async function entryBlob(blob, entry) {
        const head = await view(blob, entry.offset, entry.offset + 30);
        if (head.getUint32(0, true) !== 0x04034b50) throw new Error('zip 条目已损坏');
        const start = entry.offset + 30 + head.getUint16(26, true) + head.getUint16(28, true);
        const data = blob.slice(start, start + entry.size);
        if (entry.method === 0) return data;
        if (entry.method !== 8) throw new Error('不支持的 zip 压缩方式');
        if (typeof DecompressionStream === 'undefined') throw new Error('浏览器版本过旧，请更新后再试');
        return new Response(data.stream().pipeThrough(new DecompressionStream('deflate-raw'))).blob();
    }

    async function readPackage(blob) {
        const entry = (await readZip(blob)).get('product.json');
        if (!entry) throw new Error('缺少 product.json');
        const manifest = JSON.parse(await (await entryBlob(blob, entry)).text());
        if (manifest.format !== 'joyesc-tour-product' || !manifest.product) throw new Error('不是本系统导出的产品包');
        return manifest;
    }

    async function splitPackages(file) {
        const entries = await readZip(file);
        if (entries.has('product.json')) return [file];
        if (!entries.has('bundle.json')) throw new Error('不是本系统导出的产品包');
        const names = [...entries.keys()].filter(n => /^packages\/[^/]+\.zip$/i.test(n)).sort();
        if (!names.length) throw new Error('批量包里没有产品');
        const blobs = [];
        for (const n of names) blobs.push(await entryBlob(file, entries.get(n)));
        return blobs;
    }

    // ---------- 请求 ----------

    async function send(url, options) {
        let resp;
        try {
            resp = await fetch(url, Object.assign({credentials: 'same-origin'}, options));
        } catch (e) {
            throw new Error('网络中断，请检查连接后重试');
        }
        if (resp.status === 413) throw new Error('文件太大，被服务器拒收（检查 nginx 的 client_max_body_size）');
        const text = await resp.text();
        let data;
        try {
            data = JSON.parse(text);
        } catch (e) {
            throw new Error(resp.redirected ? '登录已失效，请重新登录' : `服务器返回异常（${resp.status}）`);
        }
        if (!data.success) throw new Error(data.message || `请求失败（${resp.status}）`);
        return data;
    }

    // ---------- 界面 ----------

    const ACTIONS = {
        create: ['新建草稿', '#0369a1', '#e0f2fe'],
        update: ['覆盖更新', '#92400e', '#fef3c7'],
        renamed: ['编号相同，名称不同', '#9d174d', '#fce7f3']
    };
    const STATUS = {active: '上架', draft: '草稿', inactive: '下架', disabled: '停用'};
    const badge = (text, color, bg) =>
        `<span style="display:inline-block; padding:0.1rem 0.45rem; border-radius:4px; font-size:0.75rem; font-weight:600; color:${color}; background:${bg};">${esc(text)}</span>`;

    function notes(row) {
        const list = [];
        const p = row.preview, m = row.info;
        if (p && p.action === 'renamed') list.push(`服务器上的名称：${p.current_name}`);
        if (p && p.current_status && !$('packageStatus').checked) list.push(`保留服务器状态：${STATUS[p.current_status] || p.current_status}`);
        if (p && p.current_updated_at && m && m.source_updated_at && p.current_updated_at > m.source_updated_at) {
            list.push(`⚠ 服务器版本更新时间较晚（${p.current_updated_at.slice(0, 16)} UTC），覆盖会丢掉那边的修改`);
        }
        if (p) p.warnings.forEach(w => list.push('⚠ ' + w));
        if (m && m.missing_files && m.missing_files.length) list.push(`⚠ 打包时有 ${m.missing_files.length} 个文件已丢失`);
        return list;
    }

    function resultCell(row) {
        if (row.state === 'running') return '<i class="fas fa-spinner fa-spin" style="color:#3b82f6;"></i> 上传中';
        if (row.state === 'done') return `<span style="color:#059669;"><i class="fas fa-check"></i> ${esc(row.message)}</span>`;
        if (row.state === 'failed' || row.state === 'invalid') return `<span style="color:#dc2626;"><i class="fas fa-times"></i> ${esc(row.message)}</span>`;
        return '<span style="color:#9ca3af;">待导入</span>';
    }

    function render() {
        const box = $('packagePreview');
        box.style.display = rows.length ? 'block' : 'none';
        box.innerHTML = !rows.length ? '' : `
            <table style="width:100%; border-collapse:collapse; font-size:0.82rem;">
                <thead><tr style="background:#f8fafc; text-align:left; position:sticky; top:0;">
                    <th style="padding:0.4rem;"><input type="checkbox" id="packageCheckAll" title="全选"></th>
                    <th style="padding:0.4rem;">产品</th><th style="padding:0.4rem;">处理方式</th>
                    <th style="padding:0.4rem; white-space:nowrap;">大小</th><th style="padding:0.4rem;">结果</th>
                </tr></thead>
                <tbody>${rows.map((r, i) => {
                    const p = r.info ? r.info.product : null;
                    const locked = busy || r.state === 'done' || r.state === 'invalid';
                    let action = '';
                    if (r.preview) {
                        action = badge(...ACTIONS[r.preview.action]);
                        if (r.preview.action === 'renamed') action += `
                            <select data-choice="${i}" ${locked ? 'disabled' : ''} style="display:block; margin-top:0.25rem; font-size:0.78rem;">
                                <option value="code" ${r.choice === 'code' ? 'selected' : ''}>覆盖原产品</option>
                                <option value="new" ${r.choice === 'new' ? 'selected' : ''}>新建一个草稿</option>
                            </select>`;
                    }
                    return `<tr style="border-top:1px solid #f1f5f9; vertical-align:top;">
                        <td style="padding:0.4rem;"><input type="checkbox" data-pick="${i}" ${r.picked ? 'checked' : ''} ${locked ? 'disabled' : ''}></td>
                        <td style="padding:0.4rem;"><strong>${esc(p ? p.product_name : '无法读取')}</strong>
                            <div style="color:#64748b;">${esc(p ? p.product_code || '无编号' : '')}${p && p.supplier_name ? ' · ' + esc(p.supplier_name) : ''}</div>
                            ${notes(r).map(n => `<div style="color:${n[0] === '⚠' ? '#b45309' : '#64748b'}; font-size:0.76rem;">${esc(n)}</div>`).join('')}</td>
                        <td style="padding:0.4rem;">${action}</td>
                        <td style="padding:0.4rem; white-space:nowrap;">${(r.size / 1048576).toFixed(1)} MB</td>
                        <td style="padding:0.4rem; min-width:7rem;">${resultCell(r)}</td></tr>`;
                }).join('')}</tbody>
            </table>`;

        const selectable = rows.filter(r => r.state === 'ready' || r.state === 'failed');
        const picked = selectable.filter(r => r.picked);
        const all = $('packageCheckAll');
        if (all) {
            all.checked = selectable.length > 0 && picked.length === selectable.length;
            all.disabled = busy || !selectable.length;
        }
        const btn = $('packageSubmitBtn');
        btn.disabled = busy || !picked.length;
        const retry = picked.length && picked.every(r => r.state === 'failed');
        btn.innerHTML = busy ? '<i class="fas fa-spinner fa-spin"></i> 导入中...'
            : `<i class="fas fa-upload"></i> ${retry ? '重试失败的' : '确认导入'}${picked.length ? ` (${picked.length})` : ''}`;
        $('packageCloseBtn').textContent = imported ? '完成' : '取消';
        $('packageCloseBtn').disabled = busy;
        $('packageUpload').disabled = busy;
    }

    function setLabel(text) { $('packageLabel').textContent = text; }

    function reset() {
        rows = [];
        pickSeq++;
        $('packageUpload').value = '';
        setLabel('点击选择产品包（.zip），单个包和批量包都可以');
        $('packageSummary').textContent = '';
        render();
    }

    async function onFile(input) {
        const file = input.files[0];
        if (!file || busy) return;
        reset();
        const seq = pickSeq;
        setLabel(`正在读取 ${file.name} ...`);
        try {
            const blobs = await splitPackages(file);
            const list = [];
            for (const blob of blobs) {
                const row = {blob, size: blob.size, info: null, preview: null, choice: 'code', state: 'ready', message: '', picked: true};
                try {
                    row.info = await readPackage(blob);
                    // 预留 multipart 头部的少量开销
                    if (blob.size + 2048 > config.maxBytes) {
                        throw new Error(`超过单个上限 ${Math.floor(config.maxBytes / 1048576)}MB，请减少图片或压缩文件后重新打包`);
                    }
                } catch (e) {
                    Object.assign(row, {state: 'invalid', message: e.message, picked: false});
                }
                list.push(row);
            }
            const readable = list.filter(r => r.info);
            if (readable.length) {
                const data = await send(config.previewUrl, {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json', 'Accept': 'application/json'},
                    body: JSON.stringify({items: readable.map(r => ({
                        product_code: r.info.product.product_code,
                        product_name: r.info.product.product_name,
                        supplier_name: r.info.product.supplier_name
                    }))})
                });
                readable.forEach((r, i) => { r.preview = data.items[i]; });
            }
            if (seq !== pickSeq) return;
            rows = list;
            const n = a => rows.filter(r => r.preview && r.preview.action === a).length;
            setLabel(file.name);
            $('packageSummary').textContent =
                `共 ${rows.length} 个产品：新建 ${n('create')}，覆盖 ${n('update')}，编号相同但名称不同 ${n('renamed')}`;
        } catch (e) {
            if (seq !== pickSeq) return;
            setLabel('读取失败：' + e.message);
        }
        input.value = '';
        render();
    }

    async function submit() {
        const queue = rows.filter(r => r.picked && (r.state === 'ready' || r.state === 'failed'));
        if (busy || !queue.length) return;
        const overwrite = queue.filter(r => r.preview.action === 'update' || (r.preview.action === 'renamed' && r.choice === 'code')).length;
        if (overwrite && !confirm(`将覆盖 ${overwrite} 个已有产品，它们的文字、行程、价格方案和图片会换成包里的内容。确定导入吗？`)) return;

        busy = true;
        let ok = 0;
        for (const row of queue) {
            row.state = 'running';
            render();
            $('packageSummary').textContent = `正在导入 ${queue.indexOf(row) + 1} / ${queue.length} ...`;
            const form = new FormData();
            form.append('file', row.blob, 'package.zip');
            if (row.preview.action === 'renamed' && row.choice === 'code') form.append('match', 'code');
            if ($('packageStatus').checked) form.append('sync_status', '1');
            try {
                const data = await send(config.importUrl, {method: 'POST', headers: {'Accept': 'application/json'}, body: form});
                row.state = 'done';
                row.message = (data.action === 'updated' ? '已覆盖' : '已新建') + ` ${data.product_code}`;
                row.picked = false;
                imported = true;
                ok++;
            } catch (e) {
                row.state = 'failed';
                row.message = e.message;
            }
        }
        busy = false;
        $('packageSummary').textContent = `导入结束：成功 ${ok} 个，失败 ${queue.length - ok} 个`;
        render();
    }

    window.ProductPackage = {
        init(options) {
            config = options;
            $('packageUpload').addEventListener('change', e => onFile(e.target));
            $('packageSubmitBtn').addEventListener('click', submit);
            $('packagePreview').addEventListener('change', e => {
                const d = e.target.dataset;
                if (e.target.id === 'packageCheckAll') {
                    rows.forEach(r => { if (r.state === 'ready' || r.state === 'failed') r.picked = e.target.checked; });
                } else if (d.pick !== undefined) {
                    rows[d.pick].picked = e.target.checked;
                } else if (d.choice !== undefined) {
                    rows[d.choice].choice = e.target.value;
                }
                render();
            });
            $('packageStatus').addEventListener('change', render);
            window.addEventListener('beforeunload', e => { if (busy) e.preventDefault(); });
        },
        open() {
            imported = false;
            reset();
            $('packageModal').style.display = 'flex';
        },
        close() {
            if (busy) return;
            $('packageModal').style.display = 'none';
            if (imported) window.location.reload();
        }
    };
})();
