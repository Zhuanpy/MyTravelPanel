/**
 * 产品包的导出和导入（产品中心各分类；旅游线路的导入用 product_package.js）
 * 导入分两步：选文件后先向服务器要清单，确认后再带 confirm 上传一次。
 */
(function () {
    'use strict';

    const $ = id => document.getElementById(id);
    const modal = $('packageModal');
    const fileInput = $('packageFile');
    const confirmBtn = $('packageConfirm');
    const preview = $('packagePreview');
    let imported = false;
    let requestNo = 0;  // 重新选文件后，丢弃上一次还没返回的清单

    $('packageExport').addEventListener('click', event => {
        const checked = [...document.querySelectorAll('.product-checkbox:checked')];
        const params = checked.length
            ? new URLSearchParams(checked.map(box => ['ids', box.value]))
            : new URLSearchParams(location.search);
        params.set('category', event.currentTarget.dataset.category);
        location.href = event.currentTarget.dataset.url + '?' + params;
    });

    if (!fileInput) return;  // 旅游线路用自己的导入弹窗

    function showMessage(lines, type) {
        const box = $('packageMessage');
        box.replaceChildren();
        if (!lines.length) return;
        const alertBox = document.createElement('div');
        alertBox.className = 'alert mb-0 alert-' + type;
        lines.forEach(text => alertBox.appendChild(document.createElement('div')).textContent = text);
        box.appendChild(alertBox);
    }

    async function send(extra) {
        const body = new FormData();
        body.append('file', fileInput.files[0]);
        body.append('category', modal.dataset.category);
        Object.entries(extra).forEach(([key, value]) => body.append(key, value));
        const response = await fetch(modal.dataset.url, {
            method: 'POST',
            body,
            headers: {'X-CSRFToken': document.querySelector('meta[name="csrf-token"]')?.content || ''}
        });
        if (response.status === 413) throw new Error('文件太大，服务器拒收，请勾选部分产品分批导出');
        const data = await response.json().catch(() => null);
        if (!data) throw new Error('服务器没有正常返回（' + response.status + '），请刷新页面后重试');
        if (!data.success) throw new Error(data.message);
        return data;
    }

    fileInput.addEventListener('change', async () => {
        const current = ++requestNo;
        preview.hidden = true;
        confirmBtn.disabled = true;
        showMessage([], 'info');
        if (!fileInput.files.length) return;
        showMessage(['正在读取…'], 'light');
        try {
            const data = await send({});
            if (current !== requestNo) return;
            showMessage(data.warnings, 'warning');
            preview.querySelector('tbody').replaceChildren(...data.products.map(p => {
                const row = document.createElement('tr');
                const how = p.target ? '更新 ' + p.target + (p.target_name !== p.name ? '（现名：' + p.target_name + '）' : '') : '新建';
                [p.name, p.content, p.images + (p.images_lost ? '（部分已丢失）' : ''), how]
                    .forEach(text => row.appendChild(document.createElement('td')).textContent = text);
                return row;
            }));
            preview.hidden = false;
            confirmBtn.disabled = false;
        } catch (error) {
            if (current === requestNo) showMessage([error.message], 'danger');
        }
    });

    confirmBtn.addEventListener('click', async () => {
        confirmBtn.disabled = fileInput.disabled = true;
        showMessage(['正在导入…'], 'light');
        try {
            const data = await send({confirm: '1', sync_status: $('packageStatus').checked ? '1' : '0'});
            imported = true;
            preview.hidden = true;
            showMessage([`导入完成：更新 ${data.updated} 个，新建 ${data.created} 个。关闭后刷新列表`, ...data.warnings], 'success');
        } catch (error) {
            showMessage([error.message], 'danger');
            confirmBtn.disabled = false;
        }
        fileInput.disabled = false;
        fileInput.value = '';
        if (!imported) { preview.hidden = true; confirmBtn.disabled = true; }
    });

    modal.addEventListener('hidden.bs.modal', () => {
        if (imported) location.reload();
    });
})();
