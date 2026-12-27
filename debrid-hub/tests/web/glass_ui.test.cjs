// Liquid glass UI (the default): Library grouped by series / movies / other
// files, one switch per service, JDownloader 2 switch, extensions that are
// kept while down, and the "Legacy UI" button.
const { loadPage, waitFor, Suite } = require('./_harness.cjs');

const link = (id, name, provider = 'torbox', size = 1e9) =>
  ({ id, name, provider, size, host: 'x', kind: 'torrent', added: '2026-01-02T00:00:00' });

function server() {
  const links = [
    link('p11', 'Pioneer.One.S01E01.1080p.mkv'), link('p12', 'Pioneer.One.S01E02.1080p.mkv'), link('p21', 'Pioneer.One.S02E01.1080p.mkv'),
    link('c11', 'Cosmos.Lab.S01E01.mkv', 'realdebrid'), link('c12', 'Cosmos.Lab.S01E02.mkv', 'realdebrid'),
    link('t1', 'Tears.of.Steel.2012.2160p.mkv'), link('s1', 'Sintel.2010.2160p.WEB-DL.mkv'), link('s2', 'Sintel (2010) 1080p BluRay.mkv'),
    link('b1', 'Big.Buck.Bunny.2008.1080p.mkv', 'alldebrid'), link('iso', 'ubuntu-24.04.2-desktop-amd64.iso'),
  ];
  const st = { prefs: { services: { realdebrid: true, alldebrid: true, torbox: true }, jd2: true }, puts: [], translations: [], trFails: false,
    addons: [{ id: 'a1', name: 'addon.example', resources: [], catalogs: [], pending: true, error: 'HTTP 500' }], storeError: null };
  st.fetch = (reqPath, opts = {}) => {
    const { pathname } = new URL(reqPath, 'http://localhost');
    const shown = p => st.prefs.services[p] !== false;
    let body = {};
    if (pathname === '/api/providers') body = { auth_required: false, providers: Object.keys(st.prefs.services).filter(shown).map(name => ({ name, healthy: true, capabilities: ['delete'] })) };
    else if (pathname === '/api/links') body = { errors: {}, links: links.filter(l => shown(l.provider)) };
    else if (pathname === '/api/ui-prefs') {
      if (opts.method === 'PUT') { const p = JSON.parse(opts.body); st.puts.push(p); Object.assign(st.prefs.services, p.services || {}); if ('jd2' in p) st.prefs.jd2 = p.jd2; }
      body = JSON.parse(JSON.stringify(st.prefs));
    } else if (pathname === '/api/config') body = { providers: [], store_error: null };
    else if (pathname === '/api/download-folder') body = { enabled: true, folder: 'd', persistent: true, organize: true, movies_dir: 'Films', series_dir: 'Series', concurrency: 2 };
    else if (pathname === '/api/downloads') body = { jobs: [{ id: 'j', name: 'x.mkv', folder: 'd', status: 'paused', size: 100, downloaded: 40 }] };
    else if (pathname.endsWith('/refresh')) { st.addons = [{ id: 'a1', name: 'Lumio', resources: ['stream'], catalogs: [] }]; body = { addon: st.addons[0] }; }
    else if (pathname === '/api/addons') body = opts.method === 'POST' ? { addon: { id: 'n', pending: true, error: 'HTTP 500' } } : { addons: st.addons, store_error: st.storeError };
    else if (pathname === '/api/discover/catalogs') body = { sections: [{ addon_id: 'a', addon_name: 'Cine', type: 'movie', catalog_id: 'top', name: 'Top' }] };
    else if (pathname === '/api/discover/catalog') body = { items: [{ id: 'tt1', type: 'movie', name: 'Sintel <b>', poster: '', year: '2010' }] };
    else if (pathname === '/api/discover/meta') body = { meta: { name: 'Sintel <b>', releaseInfo: '2010', runtime: '15 min', genres: ['Fantasy'], description: 'A dragon.', background: 'http://localhost/bg.jpg' } };
    else if (pathname === '/api/translate') { const b = JSON.parse(opts.body); st.translations.push(b); if (st.trFails) return Promise.reject(new Error('down')); body = { text: b.lang === 'fr' ? 'Un <i>dragon</i>.' : b.text }; }
    else if (pathname === '/api/discover/streams') body = { streams: [] };
    else if (pathname === '/api/favorites') body = { favorites: [{ type: 'series', id: 'tt9', name: 'Fav Show' }] };
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(body) });
  };
  return st;
}

async function run() {
  const suite = new Suite('Liquid glass UI: default look, library, services, JD2, extensions');
  const st = server();
  const dom = loadPage({ fetchImpl: st.fetch, ui: 'glass', storage: { debridhub_lang: 'fr' } });
  const { window } = dom, { document } = window;
  const q = s => document.querySelector(s), qa = s => [...document.querySelectorAll(s)];
  const titles = sel => qa(sel).map(e => e.textContent.trim());
  const top = i => [...qa('.g-sec')[i].querySelectorAll('.d0 .g-txt b')].map(e => e.textContent);

  suite.assert('glass is the default look', document.body.classList.contains('glass'));
  await waitFor(() => q('#hero h1') && q('#hero').textContent.includes('Un <i>dragon</i>.'));
  suite.assert('first visit opens Discover with a featured title, escaped', !q('#discoverView').hidden && q('#hero h1').textContent === 'Sintel <b>');
  suite.assert('its picture becomes the backdrop', q('#sceneImg').getAttribute('src') === 'http://localhost/bg.jpg');
  suite.assert('summary and genre are in the chosen language', q('#hero p').textContent === '2010, 15 min, Fantastique. Un <i>dragon</i>.');
  q('#heroOpen').click();
  await waitFor(() => q('.detail-desc'));
  suite.assert('the detail reuses the translation', q('.detail-desc').textContent === 'Un <i>dragon</i>.' && st.translations.length === 1);
  q('#detailClose').click();
  st.trFails = true;
  q('[data-lang="en"]').click();
  await waitFor(() => q('#hero').textContent.includes('A dragon.'));
  suite.assert('if translation fails the original is shown', q('#hero p').textContent === '2010, 15 min, Fantasy. A dragon.' && st.translations[1].lang === 'en');
  q('[data-lang="fr"]').click();
  await waitFor(() => q('#hero').textContent.includes('Un <i>dragon</i>.'));
  q('[data-seg="fav"]').click();
  suite.assert('Favorites segment shows favorites of every type, no hero', q('#discoverBody').textContent.includes('Fav Show') && q('#hero').hidden);
  q('[data-seg="movie"]').click();
  await waitFor(() => !q('#hero').hidden);
  q('#heroOpen').click();
  suite.assert('"See sources" opens the title', !q('#detailModal').hidden);
  q('#detailClose').click();

  q('#tabLibrary').click();
  await waitFor(() => qa('.g-sec').length === 3);
  suite.assert('sections in order', titles('.g-sec h2').join('|') === 'Séries 2|Films 3|Autres fichiers 1');
  suite.assert('series sorted by name', top(0).join('|') === 'Cosmos Lab|Pioneer One');
  suite.assert('movies sorted by name, versions merged', top(1).join('|') === 'Big Buck Bunny (2008)|Sintel (2010)|Tears of Steel (2012)');
  suite.assert('disk image is under other files', top(2)[0] === 'ubuntu-24.04.2-desktop-amd64.iso');

  const grp = name => qa('.grp').find(g => g.querySelector('b').textContent === name);
  grp('Pioneer One').querySelector('.gopen').click();
  suite.assert('a series unfolds into seasons', !!grp('Saison 1') && !!grp('Saison 2'));
  grp('Saison 1').querySelector('.gopen').click();
  suite.assert('a season unfolds into episodes', titles('.row.d2 b').join('|') === 'Épisode 1|Épisode 2');
  q('.rsel[data-id="p11"]').click();
  suite.assert('partial selection is written on the season and the series',
    grp('Saison 1').textContent.includes('1 sur 2 sélectionnés') && grp('Pioneer One').textContent.includes('1 sur 3 sélectionnés'));
  suite.assert('and its checkbox is half ticked', grp('Pioneer One').querySelector('.gsel').indeterminate);
  suite.assert('ticking does not fold anything', !!grp('Saison 1'));
  grp('Saison 1').querySelector('.gsel').click();
  suite.assert('ticking a season takes all its episodes', q('#selCount').textContent === '2');
  grp('Pioneer One').querySelector('.gopen').click();
  suite.assert('folding hides the seasons', !grp('Saison 1'));
  q('#expandAllGlass').click();
  suite.assert('"Unfold all" opens everything, movies with versions included', titles('.film ~ .row.d1 b').includes('4K WEB-DL') && q('#expandAllGlass').textContent === 'Tout replier');
  q('#expandAllGlass').click();
  suite.assert('"Fold all" closes everything', !q('.d1'));
  q('#topQ').value = 'sintel'; q('#topQ').oninput();
  await waitFor(() => qa('.g-sec').length === 1);
  suite.assert('header search filters the library', top(0).join() === 'Sintel (2010)');
  q('#topQ').value = ''; q('#topQ').oninput();
  await waitFor(() => qa('.g-sec').length === 3);

  // Services
  qa('.gsel').find(c => c.closest('.grp').textContent.includes('Cosmos')).click();
  suite.assert('4 selected before hiding', q('#selCount').textContent === '4');
  q('#settings').click();
  await waitFor(() => !q('#cfgModal').hidden);
  suite.assert('one switch per service, TorBox included', titles('#svcSwitches b').join('|') === 'Real-Debrid|AllDebrid|TorBox');
  const toggle = async name => { const n = st.puts.length; q(`[data-svc="${name}"]`).click(); await waitFor(() => st.puts.length > n && !q(`[data-svc="${name}"]`).disabled); };
  await toggle('realdebrid'); await toggle('alldebrid');
  await waitFor(() => qa('.grp.series').length === 1);
  suite.assert('hidden services leave the library and the selection', q('#selCount').textContent === '2' && top(1).length === 2);
  suite.assert('their key fields are hidden, TorBox stays', q('[data-prow="realdebrid"]').hidden && !q('[data-prow="torbox"]').hidden);
  suite.assert('no service filter with a single service', q('#provChips').hidden);
  await toggle('torbox');
  await waitFor(() => q('[data-open-settings]'));
  suite.assert('no service at all: explained, with a way back', q('#rows').textContent.includes('Aucun service affiché'));
  await toggle('torbox');
  await waitFor(() => qa('.g-sec h2').length === 3);

  // JD2
  suite.assert('JD2 button shown by default', !q('#copyJd').hidden);
  q('#jd2Switch').click();
  await waitFor(() => st.prefs.jd2 === false && !q('#jd2Switch').disabled);
  suite.assert('JD2 off: only Download is left', q('#copyJd').hidden && q('#copyJdClipboard').hidden && !q('#dlStart').hidden);
  q('#cfgClose').click();

  // Extensions
  q('#addonsBtn').click();
  await waitFor(() => q('.addon-row'));
  suite.assert('an extension that is down stays listed, with the reason', q('.addon-err').textContent.includes('HTTP 500'));
  q('.addon-retry').click();
  await waitFor(() => q('#addonsList').textContent.includes('Lumio'));
  suite.assert('Retry completes it', !q('.addon-err'));
  st.storeError = 'Cannot decrypt'; q('#addonsBtn').click();
  await waitFor(() => q('#addonsList .errbar'));
  suite.assert('an unreadable list is reported, not shown as empty', q('#addonsList').textContent.includes('Cannot decrypt'));
  q('#addonsClose').click();

  // Downloads + legacy
  q('#tabDownloads').click();
  await waitFor(() => q('.dl-job'));
  suite.assert('download shows its percentage', q('.dl-pct').textContent === '40%');
  suite.assert('last tab is remembered', window.localStorage.getItem('debridhub_view') === 'downloads');
  q('#tabLibrary').click();
  q('#uiToggle').click();
  suite.assert('"Legacy UI" gives the previous library back', !document.body.classList.contains('glass') && !!q('.gname') && !q('.g-sec'));
  suite.assert('and is remembered', window.localStorage.getItem('debridhub_ui') === 'legacy');
  q('#uiToggle').click();
  suite.assert('and back to glass', document.body.classList.contains('glass') && !!q('.g-sec'));

  const parse = n => { const m = window.eval('parseMovie')(n); return m && `${m.title}|${m.year}`; };
  for (const [name, want] of [['Blade.Runner.2049.2017.1080p.mkv', 'Blade Runner 2049|2017'], ['2001.A.Space.Odyssey.1968.mkv', '2001 A Space Odyssey|1968'],
    ['Blade Runner 2049.mkv', 'Blade Runner 2049|'], ['1917.2019.MULTi.2160p', '1917|2019'], ['Dune (2021) [1080p]', 'Dune|2021'],
    ['photos-backup-2025.tar', null], ['holiday notes', null], ['Some Clip.mp4', 'Some Clip|']])
    suite.assert(`title of "${name}"`, parse(name) === want);
  return suite.report();
}

module.exports = { run };
if (require.main === module) {
  run().then(r => process.exit(r.ok ? 0 : 1)).catch(e => { console.error(e); process.exit(2); });
}
