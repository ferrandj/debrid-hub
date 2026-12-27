// Downloads tab (full view, not a modal) + New UI switch: the tab lists
// jobs with pause/resume/retry/move actions and an ETA; the header switch
// toggles body.new-ui and persists in localStorage, off by default.
const fs = require('fs');
const path = require('path');
const { loadPage, waitFor, Suite } = require('./_harness.cjs');

const FIXTURE = path.join(__dirname, 'fixtures', 'mock_links.json');

async function run() {
  const suite = new Suite('Downloads tab + New UI switch');
  const data = JSON.parse(fs.readFileSync(FIXTURE, 'utf8'));
  const calls = [];
  const jobs = [
    { id: 'dl7', name: 'Show.S01E02.mkv', folder: 'SeriesLib/Show/Season 01', status: 'paused',
      size: 1000, downloaded: 500, speed: 0, eta_seconds: null, resumable: true, error: null },
    { id: 'dl8', name: 'Film.mkv', folder: 'FilmsLib/Film (2024)', status: 'downloading',
      size: 2000, downloaded: 1000, speed: 100, eta_seconds: 10, resumable: true, error: null },
    { id: 'dl9', name: 'Broken.mkv', folder: 'FilmsLib', status: 'error',
      size: null, downloaded: 0, speed: 0, eta_seconds: null, resumable: true, error: 'HTTP 403' },
  ];

  function fakeFetch(reqPath, opts = {}) {
    let body = {};
    const url = new URL(reqPath, 'http://localhost');
    if (url.pathname === '/api/providers') body = { auth_required: false, providers: [{ name: 'mock', healthy: true, capabilities: [] }] };
    else if (url.pathname === '/api/links') body = data;
    else if (url.pathname === '/api/watchfolder') body = { enabled: false, cleanup_minutes: 0 };
    else if (url.pathname === '/api/download-folder') body = { enabled: true, locked: false, folder: 'downloads', persistent: true,
      organize: true, movies_dir: 'Films', series_dir: 'Series', films_folder: null, series_folder: null, music_folder: null, concurrency: 3 };
    else if (url.pathname === '/api/downloads' && opts.method === 'POST') { calls.push(url.pathname); body = { ok: true, queued: 0, jobs: [], errors: null }; }
    else if (url.pathname.startsWith('/api/downloads/')) { calls.push(url.pathname); body = { ok: true }; }
    else if (url.pathname === '/api/downloads') body = { enabled: true, jobs };
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(body) });
  }

  const dom = loadPage({ fetchImpl: fakeFetch });
  const { window } = dom;
  const { document } = window;
  const q = s => document.querySelector(s);

  await waitFor(() => q('.row .rsel'));

  // New UI switch: present, off by default, toggling persists.
  suite.assert('New UI switch exists in the header', !!q('#newUiToggle'));
  suite.assert('New UI is off by default', !document.body.classList.contains('new-ui') && !q('#newUiToggle').checked);
  q('#newUiToggle').click();
  await waitFor(() => document.body.classList.contains('new-ui'));
  suite.assert('switching on adds body.new-ui', true);
  suite.assert('switch state persisted in localStorage', window.localStorage.getItem('debridhub_new_ui') === '1');
  q('#newUiToggle').click();
  await waitFor(() => !document.body.classList.contains('new-ui'));
  suite.assert('switching off removes body.new-ui and persists 0',
    window.localStorage.getItem('debridhub_new_ui') === '0');

  // Downloads tab.
  suite.assert('Downloads is a main view tab', !!q('#tabDownloads'));
  q('#tabDownloads').click();
  await waitFor(() => !q('#downloadsView').hidden);
  suite.assert('tab shows the downloads view, hides the library', q('#libraryView').hidden);
  await waitFor(() => q('#dlList .dl-job'));
  suite.assert('paused job offers Resume', !!q('#dlList [data-resume="dl7"]'));
  suite.assert('paused job is labelled paused', q('#dlList').textContent.includes('paused'));
  suite.assert('downloading job offers Pause', !!q('#dlList [data-pause="dl8"]'));
  suite.assert('downloading job shows its ETA', q('#dlList').textContent.includes('10s'));
  suite.assert('failed job offers Retry', !!q('#dlList [data-retry="dl9"]'));
  suite.assert('concurrency input reflects the server setting', q('#dlConcurrency').value === '3');

  q('#dlList [data-resume="dl7"]').click();
  await waitFor(() => calls.includes('/api/downloads/dl7/resume'));
  suite.assert('Resume posts to the resume route', true);

  q('#dlPauseAll').click();
  await waitFor(() => calls.includes('/api/downloads/pause-all'));
  suite.assert('Pause all posts to pause-all', true);

  q('#downloadsBtn').click();
  suite.assert('header Downloads button also lands on the tab', !q('#downloadsView').hidden);

  // Stop the polling timer before closing: mark everything done, leave
  // the tab, and let the last scheduled poll fire with nothing to renew.
  jobs.forEach(j => { j.status = 'done'; j.speed = 0; j.eta_seconds = null; });
  q('#tabLibrary').click();
  await new Promise(r => setTimeout(r, 1800));
  window.close();
  return suite.report();
}

module.exports = { run };
if (require.main === module) {
  run().then(r => process.exit(r.ok ? 0 : 1)).catch(e => { console.error(e); process.exit(2); });
}
