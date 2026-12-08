// Direct download: pick a folder under DEBRID_HUB_DOWNLOAD_DIR, then
// "Download here" queues server-side downloads into it.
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
  let jobs = [];

  function fakeFetch(reqPath, opts = {}) {
    let body = {};
    const url = new URL(reqPath, 'http://localhost');
    if (url.pathname === '/api/providers') body = { auth_required: false, providers: [{ name: 'mock', healthy: true, capabilities: [] }] };
    else if (url.pathname === '/api/links') body = data;
    else if (url.pathname === '/api/watchfolder') body = { enabled: false, cleanup_minutes: 0 };
    else if (url.pathname === '/api/download-folders' && opts.method === 'POST') {
      const req = JSON.parse(opts.body);
      const full = req.path ? req.path + '/' + req.name : req.name;
      tree[req.path].push(req.name); tree[full] = [];
      created.push(full);
      body = { ok: true, path: full };
    } else if (url.pathname === '/api/download-folders') {
      const p = url.searchParams.get('path') || '';
      if (!(p in tree)) return Promise.resolve({ ok: false, status: 400, json: () => Promise.resolve({}) });
      const parent = p ? (p.includes('/') ? p.slice(0, p.lastIndexOf('/')) : '') : null;
      body = { enabled: true, path: p, parent, folders: tree[p] };
    } else if (url.pathname === '/api/downloads' && opts.method === 'POST') {
      const req = JSON.parse(opts.body);
      downloadCalls.push(req);
      jobs = req.ids.map((id, i) => ({ id: 'dl' + i, name: 'file' + i + '.mkv', folder: req.folder, status: 'downloading',
        size: 1000, downloaded: 250, speed: 100, error: null }));
      body = { ok: true, queued: jobs.length, jobs, errors: null };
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
  suite.assert('defaults to the root folder', q('#dlFolderLabel').textContent === '/');

  // Open the picker, navigate into Movies, create a subfolder, use it.
  q('#dlFolderBtn').click();
  await waitFor(() => !q('#folderModal').hidden);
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
  suite.assert('picker closes on use', q('#folderModal').hidden);
  suite.assert('tray shows the chosen folder', q('#dlFolderLabel').textContent === '/Movies/Nouveau');
  suite.assert('chosen folder is remembered', window.localStorage.getItem('debridhub_dl_folder') === 'Movies/Nouveau');

  // Select a row and download it.
  const cbox = q('.row .rsel');
  cbox.checked = true;
  cbox.dispatchEvent(new window.Event('change', { bubbles: true }));
  await waitFor(() => q('#tray').classList.contains('show'));
  q('#dlStart').click();
  await waitFor(() => downloadCalls.length === 1);
  suite.assert('Download here posts the selection + folder', downloadCalls[0].folder === 'Movies/Nouveau' && downloadCalls[0].ids.length === 1);
  await waitFor(() => !q('#dlCount').hidden);
  suite.assert('header badge counts active downloads', q('#dlCount').textContent === '1');

  q('#downloadsBtn').click();
  await waitFor(() => q('#dlList .dl-job'));
  suite.assert('downloads panel shows the job with progress', q('#dlList').textContent.includes('file0.mkv') && q('#dlList').textContent.includes('25%'));
  suite.assert('active job offers Cancel', !!q('#dlList [data-cancel="dl0"]'));

  q('#downloadsClose').click();
  window.close();
  return suite.report();
}

module.exports = { run };
if (require.main === module) {
  run().then(r => process.exit(r.ok ? 0 : 1)).catch(e => { console.error(e); process.exit(2); });
}
