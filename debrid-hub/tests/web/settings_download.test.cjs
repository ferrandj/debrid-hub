// Settings modal: direct-download folder + auto-sorting options live there.
const fs = require('fs');
const path = require('path');
const { loadPage, waitFor, Suite } = require('./_harness.cjs');

const FIXTURE = path.join(__dirname, 'fixtures', 'mock_links.json');

async function run() {
  const suite = new Suite('Settings: download folder + auto-sort');
  const data = JSON.parse(fs.readFileSync(FIXTURE, 'utf8'));
  const state = { enabled: true, locked: false, folder: 'downloads', persistent: true, organize: true, movies_dir: 'Films', series_dir: 'Series',
    films_folder: null, series_folder: null, music_folder: null, concurrency: 2 };
  const puts = [];

  function fakeFetch(reqPath, opts = {}) {
    const url = new URL(reqPath, 'http://localhost');
    let body = {};
    if (url.pathname === '/api/providers') body = { auth_required: false, providers: [{ name: 'mock', healthy: true, capabilities: [] }] };
    else if (url.pathname === '/api/links') body = data;
    else if (url.pathname === '/api/watchfolder') body = { enabled: false, cleanup_minutes: 0 };
    else if (url.pathname === '/api/config') body = { providers: [], encrypted: true, store_error: null };
    else if (url.pathname === '/api/download-folder' && opts.method === 'PUT') {
      const req = JSON.parse(opts.body);
      puts.push(req);
      Object.assign(state, req);
      body = { ok: true, ...state };
    } else if (url.pathname === '/api/download-folder') body = state;
    else if (url.pathname === '/api/downloads') body = { enabled: true, jobs: [] };
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(body) });
  }

  const dom = loadPage({ fetchImpl: fakeFetch });
  const { window } = dom;
  const { document } = window;
  const q = s => document.querySelector(s);

  await waitFor(() => q('.row .rsel'));
  await waitFor(() => !q('#dlStart').hidden);
  suite.assert('no folder button in the tray any more', !q('#tray #dlFolderBtn'));
  suite.assert('header button is Settings', q('#settings').textContent.includes('Settings'));

  q('#settings').click();
  await waitFor(() => !q('#cfgModal').hidden);
  suite.assert('settings show the download section', !q('#dlSettings').hidden);
  suite.assert('current folder shown in settings', q('#dlFolderLabel').textContent === '/downloads');
  suite.assert('auto-sort on by default', q('#dlOrganize').checked && !q('#dlOrganizeOpts').hidden);
  suite.assert('preview shows movie + series layout',
    q('#dlPreview').textContent.includes('/downloads/Films/Title (Year)/') && q('#dlPreview').textContent.includes('/downloads/Series/Show name/'));
  suite.assert('provider keys still in the same modal', !!q('#cfgFields') && !!q('#cfgSave'));

  q('#dlMoviesDir').value = 'Movies';
  q('#dlMoviesDir').dispatchEvent(new window.Event('change'));
  await waitFor(() => puts.length === 1);
  suite.assert('renaming the movies folder saves it', puts[0].movies_dir === 'Movies');
  await waitFor(() => q('#dlPreview').textContent.includes('/downloads/Movies/'));
  suite.assert('preview follows the new name', true);

  q('#dlOrganize').checked = false;
  q('#dlOrganize').dispatchEvent(new window.Event('change'));
  await waitFor(() => puts.length === 2);
  suite.assert('unticking auto-sort saves organize=false', puts[1].organize === false);
  await waitFor(() => q('#dlOrganizeOpts').hidden);
  suite.assert('sort options hidden when off', true);

  q('#dlFolderBtn').click();
  await waitFor(() => !q('#folderModal').hidden).catch(() => {});
  suite.assert('Change… opens the folder picker', !q('#folderModal').hidden);
  q('#folderCancel').click();
  await waitFor(() => q('#folderModal').hidden);

  // Per-type folders: one picker per type, unset by default.
  suite.assert('per-type folder buttons exist', !!q('#dlFilmsFolderBtn') && !!q('#dlSeriesFolderBtn') && !!q('#dlMusicFolderBtn'));
  suite.assert('per-type folders start unset', q('#dlSeriesFolderLabel').textContent === 'Not set'
    && q('#dlFilmsFolderLabel').textContent === 'Not set');
  q('#dlSeriesFolderBtn').click();
  await waitFor(() => !q('#folderModal').hidden).catch(() => {});
  suite.assert('series folder button opens the picker', !q('#folderModal').hidden);
  q('#folderUse').click();
  await waitFor(() => puts.some(p => 'series_folder' in p));
  suite.assert('using the picker saves series_folder (not the main folder)',
    puts.some(p => 'series_folder' in p) && !puts.slice(-1)[0].folder);
  await waitFor(() => !q('#dlSeriesFolderReset').hidden);
  q('#dlSeriesFolderReset').click();
  await waitFor(() => puts.some(p => p.series_folder === null));
  await waitFor(() => q('#dlSeriesFolderReset').hidden);
  suite.assert('✕ clears the dedicated folder', q('#dlSeriesFolderLabel').textContent === 'Not set' && q('#dlFilmsFolderReset').hidden);

  window.close();
  return suite.report();
}

module.exports = { run };
if (require.main === module) {
  run().then(r => process.exit(r.ok ? 0 : 1)).catch(e => { console.error(e); process.exit(2); });
}
