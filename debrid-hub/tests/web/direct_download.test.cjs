// Direct download: pick a folder in the app (no env var needed), saved
// server-side, then "Download here" queues server-side downloads into it.
const fs = require('fs');
const path = require('path');
const { loadPage, waitFor, Suite } = require('./_harness.cjs');

const FIXTURE = path.join(__dirname, 'fixtures', 'mock_links.json');

async function run() {
  const suite = new Suite('Direct download: folder picker + Download here');
  const data = JSON.parse(fs.readFileSync(FIXTURE, 'utf8'));

  const tree = { '': ['Movies', 'Series'], Movies: ['2026'], 'Movies/2026': [], Series: [] };
  const created = [];
  const downloadCalls = [];
  const deleteCalls = [];
  let jobs = [];
  let saved = null;           // server-side saved folder; null = never chosen
  const persistent = { Movies: true, 'Movies/Nouveau': true, Series: false };

  function fakeFetch(reqPath, opts = {}) {
    let body = {};
    const url = new URL(reqPath, 'http://localhost');
    if (url.pathname === '/api/providers') body = { auth_required: false, providers: [{ name: 'mock', healthy: true, capabilities: [] }] };
    else if (url.pathname === '/api/links') body = data;
    else if (url.pathname === '/api/watchfolder') body = { enabled: false, cleanup_minutes: 0 };
    else if (url.pathname === '/api/download-folder' && opts.method === 'PUT') {
      saved = JSON.parse(opts.body).folder;
      body = { ok: true, locked: false, folder: saved, persistent: persistent[saved] ?? null };
    } else if (url.pathname === '/api/download-folder') {
      body = { enabled: true, locked: false, folder: saved, persistent: saved === null ? null : (persistent[saved] ?? null) };
    } else if (url.pathname === '/api/download-folders' && opts.method === 'POST') {
      const req = JSON.parse(opts.body);
      const full = req.path ? req.path + '/' + req.name : req.name;
      tree[req.path].push(req.name); tree[full] = [];
      created.push(full);
      body = { ok: true, path: full };
    } else if (url.pathname === '/api/download-folders') {
      const p = url.searchParams.get('path') || '';
      if (!(p in tree)) return Promise.resolve({ ok: false, status: 400, json: () => Promise.resolve({}) });
      const parent = p ? (p.includes('/') ? p.slice(0, p.lastIndexOf('/')) : '') : null;
      body = { enabled: true, locked: false, path: p, parent, folders: tree[p], persistent: persistent[p] ?? null };
    } else if (url.pathname === '/api/downloads' && opts.method === 'POST') {
      const req = JSON.parse(opts.body);
      downloadCalls.push(req);
      jobs = req.ids.map((id, i) => ({ id: 'dl' + i, name: 'file' + i + '.mkv', folder: req.folder, status: 'downloading',
        size: 1000, downloaded: 250, speed: 100, error: null }));
      body = { ok: true, queued: jobs.length, jobs, errors: null };
    } else if (url.pathname.startsWith('/api/downloads/') && opts.method === 'DELETE') {
      deleteCalls.push(reqPath);
      jobs = [];
      body = { ok: true, file_deleted: url.searchParams.get('delete_file') === 'true' };
    } else if (url.pathname === '/api/downloads') body = { enabled: true, jobs };
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(body) });
  }

  const dom = loadPage({ fetchImpl: fakeFetch });
  const { window } = dom;
  const { document } = window;
  const q = s => document.querySelector(s);

  await waitFor(() => q('.row .rsel'));
  await waitFor(() => !q('#dlStart').hidden);
  suite.assert('Download here + folder buttons shown when a download dir is configured', !q('#dlStart').hidden && !q('#dlFolderBtn').hidden);
  suite.assert('Downloads header button shown', !q('#downloadsBtn').hidden);
  suite.assert('no folder chosen yet -> tray asks to choose one', q('#dlFolderLabel').textContent.includes('Choose a folder'));

  // Download with no folder chosen: opens the picker instead of downloading.
  const first = q('.row .rsel');
  first.checked = true;
  first.dispatchEvent(new window.Event('change', { bubbles: true }));
  await waitFor(() => q('#tray').classList.contains('show'));
  q('#dlStart').click();
  await waitFor(() => !q('#folderModal').hidden);
  suite.assert('Download here without a folder opens the picker, no download yet', downloadCalls.length === 0);
  suite.assert('free mode: root crumb is the server filesystem', q('#fpCrumbs').textContent.includes('Server'));
  [...document.querySelectorAll('#fpList .fp-item')].find(b => b.dataset.path === 'Series').click();
  await waitFor(() => !q('#fpWarn').hidden);
  suite.assert('picker warns when the folder is not on a mounted volume', q('#fpWarn').textContent.includes('lost when the container is recreated'));
  q('#folderUse').click();
  await waitFor(() => downloadCalls.length === 1);
  suite.assert('choosing a folder then runs the pending download into it', downloadCalls[0].folder === 'Series');
  suite.assert('folder saved server-side', saved === 'Series');
  suite.assert('tray flags the unmounted folder', q('#dlFolderBtn').classList.contains('warn'));
  first.checked = false;
  first.dispatchEvent(new window.Event('change', { bubbles: true }));

  // Open the picker, navigate into Movies, create a subfolder, use it.
  q('#dlFolderBtn').click();
  await waitFor(() => !q('#folderModal').hidden);
  suite.assert('picker reopens on the saved folder', q('#fpCrumbs').textContent.includes('Series'));
  q('#fpCrumbs button[data-path=""]').click();
  await waitFor(() => q('#fpList .fp-item[data-path="Movies"]'));
  suite.assert('picker lists root subfolders', [...document.querySelectorAll('#fpList .fp-item .nm')].map(e => e.textContent).join(',') === 'Movies,Series');
  [...document.querySelectorAll('#fpList .fp-item')].find(b => b.dataset.path === 'Movies').click();
  await waitFor(() => q('#fpList .fp-item[data-path="Movies/2026"]'));
  suite.assert('navigating shows a parent entry', !!q('#fpList .fp-item[data-path=""]'));
  q('#fpNewName').value = 'Nouveau';
  q('#fpCreate').click();
  await waitFor(() => created.length === 1);
  suite.assert('create folder posts relative to the current folder', created[0] === 'Movies/Nouveau');
  await waitFor(() => q('#fpCrumbs').textContent.includes('Nouveau'));
  q('#folderUse').click();
  await waitFor(() => q('#folderModal').hidden);
  suite.assert('picker closes on use', q('#folderModal').hidden);
  suite.assert('tray shows the chosen folder', q('#dlFolderLabel').textContent === '/Movies/Nouveau');
  suite.assert('chosen folder is saved server-side', saved === 'Movies/Nouveau');
  suite.assert('mounted folder clears the warning', !q('#dlFolderBtn').classList.contains('warn'));

  // Select a row and download it.
  const cbox = q('.row .rsel');
  cbox.checked = true;
  cbox.dispatchEvent(new window.Event('change', { bubbles: true }));
  await waitFor(() => q('#tray').classList.contains('show'));
  q('#dlStart').click();
  await waitFor(() => downloadCalls.length === 2);
  suite.assert('Download here posts the selection + folder', downloadCalls[1].folder === 'Movies/Nouveau' && downloadCalls[1].ids.length === 1);
  await waitFor(() => !q('#dlCount').hidden);
  suite.assert('header badge counts active downloads', q('#dlCount').textContent === '1');

  q('#downloadsBtn').click();
  await waitFor(() => q('#dlList .dl-job'));
  suite.assert('header Downloads button opens the downloads tab', !q('#downloadsView').hidden && q('#libraryView').hidden);
  suite.assert('downloads tab shows the job with progress', q('#dlList').textContent.includes('file0.mkv') && q('#dlList').textContent.includes('25%'));
  suite.assert('active job offers Cancel', !!q('#dlList [data-cancel="dl0"]'));
  suite.assert('active job offers Pause', !!q('#dlList [data-pause="dl0"]'));
  suite.assert('an active job has no Delete file button', !q('#dlList [data-delfile]'));

  // Once finished: "Delete file" removes it from disk (after a confirm).
  jobs = jobs.map(j => ({ ...j, status: 'done', downloaded: j.size, speed: 0 }));
  await waitFor(() => q('#dlList [data-delfile="dl0"]'), 7000);
  suite.assert('finished job offers Delete file + Remove', !!q('#dlList [data-remove="dl0"]'));
  q('#dlList [data-delfile="dl0"]').click();
  await waitFor(() => deleteCalls.length === 1);
  suite.assert('Delete file asks the server to delete the file', deleteCalls[0].includes('delete_file=true'));

  q('#tabLibrary').click();
  suite.assert('Library tab switches back', !q('#libraryView').hidden && q('#downloadsView').hidden);
  await new Promise(r => setTimeout(r, 400));   // let the library reload settle before closing
  window.close();
  return suite.report();
}

module.exports = { run };
if (require.main === module) {
  run().then(r => process.exit(r.ok ? 0 : 1)).catch(e => { console.error(e); process.exit(2); });
}
