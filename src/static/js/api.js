export async function postAction(path, fields) {
    const formData = new FormData();
    for (const [key, value] of Object.entries(fields)) formData.append(key, value);
    formData.append('csrf_token', document.querySelector('meta[name="csrf-token"]').content);
    const response = await fetch(path, { method: 'POST', body: formData });
    if (response.status === 401) {
        window.location.href = '/login?redirect=' + encodeURIComponent(window.location.pathname);
        return null;
    }

    if (!response.ok) throw new Error(`HTTP ${response.status}`);

    return response.json();
}
