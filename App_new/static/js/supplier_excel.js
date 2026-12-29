/**
 * 供应商列表：勾选导出、Excel 导入
 * 导入分两步：选文件后先向服务器要比对清单，勾选确认后再带 confirm 上传一次。
 */
(function () {
    'use strict';

    const $ = id => document.getElementById(id);
    const modal = $('supplierImportModal');
    const fileInput = $('supplierFile');
    const confirmBtn = $('supplierConfirm');
    const preview = $('supplierPreview');
    const exportBtn = $('supplierExport');
    const exportAllText = exportBtn.querySelector('span').textContent;
    const checks = [...document.querySelectorAll('.supplier-check')];
    const checked = () => checks.filter(box => box.checked);
    let imported = false;
    let requestNo = 0;  // 重新选文件后，丢弃上一次还没返回的清单

    // ---------- 导出 ----------
    function updateExport() {
        const count = checked().length;
        exportBtn.querySelector('span').textContent = count ? `导出选中 (${count})` : exportAllText;
        const all = $('supplierCheckAll');
        if (all) {
            all.checked = count > 0 && count === checks.length;
            all.indeterminate = count > 0 && count < checks.length;
        }
    }
    checks.forEach(box => box.addEventListener('change', updateExport));
    $('supplierCheckAll')?.addEventListener('change', event => {
        checks.forEach(box => box.checked = event.target.checked);
        updateExport();
    });
    exportBtn.addEventListener('click', () => {
        const boxes = checked();
        const params = boxes.length
            ? new URLSearchParams(boxes.map(box => ['ids', box.value]))
            : new URLSearchParams(location.search);
        location.href = exportBtn.dataset.url + '?' + params;
    });
    updateExport();  // 浏览器后退时会保留勾选

    // ---------- 导入 ----------
    const rowChecks = () => [...preview.querySelectorAll('tbody input:not(:disabled)')];

    function updateConfirm() {
        const boxes = rowChecks();
        const count = boxes.filter(box => box.checked).length;
        confirmBtn.disabled = !count;
        confirmBtn.textContent = count ? `确认导入 (${count})` : '确认导入';
        $('supplierImportAll').checked = count > 0 && count === boxes.length;
        $('supplierImportAll').disabled = !boxes.length;
    }

    function showMessage(lines, type) {
        const box = $('supplierMessage');
        box.replaceChildren();
        if (!lines.length) return;
        const alertBox = document.createElement('div');
        alertBox.className = 'alert mb-0 alert-' + type;
        lines.forEach(text => alertBox.appendChild(document.createElement('div')).textContent = text);
        box.appendChild(alertBox);
    }

    async function send(fields) {
        const body = new FormData();
        body.append('file', fileInput.files[0]);
        fields.forEach(([key, value]) => body.append(key, value));
        const response = await fetch(modal.dataset.url, {
            method: 'POST',
            body,
            headers: {'X-CSRFToken': document.querySelector('meta[name="csrf-token"]')?.content || ''}
        });
        const data = await response.json().catch(() => null);
        if (!data) throw new Error('服务器没有正常返回（' + response.status + '），请刷新页面后重试');
        if (!data.success) throw new Error(data.message);
        return data;
    }

    const ACTIONS = {create: ['新建', 'success'], update: ['更新', 'primary'], same: ['无变化', 'secondary'], error: ['有问题', 'danger']};

    function renderRow(item) {
        const row = document.createElement('tr');
        const box = document.createElement('input');
        box.type = 'checkbox';
        box.className = 'form-check-input';
        box.value = item.row;
        box.disabled = item.action === 'same' || item.action === 'error';
        box.checked = !box.disabled;
        box.setAttribute('aria-label', '导入 ' + item.name);
        box.addEventListener('change', updateConfirm);
        row.appendChild(document.createElement('td')).appendChild(box);
        row.appendChild(document.createElement('td')).textContent = item.name;
        const badge = row.appendChild(document.createElement('td')).appendChild(document.createElement('span'));
        badge.className = 'badge bg-' + ACTIONS[item.action][1];
        badge.textContent = ACTIONS[item.action][0];
        const detail = row.appendChild(document.createElement('td'));
        [[item.errors, 'text-danger'], [item.changes, ''], [item.warnings, 'text-warning-emphasis']].forEach(([lines, style]) =>
            lines.forEach(text => {
                const line = detail.appendChild(document.createElement('div'));
                line.className = style;
                line.textContent = text;
            }));
        return row;
    }

    fileInput.addEventListener('change', async () => {
        const current = ++requestNo;
        preview.hidden = true;
        confirmBtn.disabled = true;
        showMessage([], 'info');
        if (!fileInput.files.length) return;
        showMessage(['正在读取…'], 'light');
        try {
            const data = await send([]);
            if (current !== requestNo) return;
            showMessage(data.warnings, 'warning');
            preview.querySelector('tbody').replaceChildren(...data.suppliers.map(renderRow));
            preview.hidden = false;
            updateConfirm();
        } catch (error) {
            if (current === requestNo) showMessage([error.message], 'danger');
        }
    });

    $('supplierImportAll').addEventListener('change', event => {
        rowChecks().forEach(box => box.checked = event.target.checked);
        updateConfirm();
    });

    confirmBtn.addEventListener('click', async () => {
        const rows = rowChecks().filter(box => box.checked).map(box => ['rows', box.value]);
        confirmBtn.disabled = fileInput.disabled = true;
        showMessage(['正在导入…'], 'light');
        try {
            const data = await send([['confirm', '1'], ...rows]);
            imported = true;
            showMessage([`导入完成：新建 ${data.created} 家，更新 ${data.updated} 家。关闭后刷新列表`], 'success');
        } catch (error) {
            showMessage([error.message], 'danger');
        }
        // 清单已用过，要再导入就重新选文件
        preview.hidden = true;
        fileInput.disabled = false;
        fileInput.value = '';
        confirmBtn.textContent = '确认导入';
    });

    modal.addEventListener('hidden.bs.modal', () => {
        if (imported) location.reload();
    });
})();
