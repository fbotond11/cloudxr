/* SPDX-License-Identifier: MIT */
'use strict';
const { Recorder, IndexedDbPersistence, MemoryPersistence, installPeerCapture, installXrCapture } = require('./recorder.cjs');

// This entry executes before the SDK. Only the public native constructor is wrapped.
const recorder = new Recorder();
const captured = installPeerCapture(window, recorder);
recorder.peerCaptureAvailable = captured;
window.cloudxrMeasurements = recorder;
installXrCapture(navigator.xr, recorder);
if (navigator.xr?.isSessionSupported) {
  const nativeXr = navigator.xr;
  Promise.all(['inline', 'immersive-vr', 'immersive-ar'].map(async mode => {
    try { recorder.nativeCapabilities[mode] = await nativeXr.isSessionSupported(mode); }
    catch (error) { recorder.nativeCapabilities[mode] = { error: String(error) }; }
  })).catch(() => {});
}
// IWER may replace navigator.xr after startup; observe that public XRSystem too.
setInterval(() => installXrCapture(navigator.xr, recorder), 1000);
let statusElement;
let profileControls;

/** Add a labelled form control without injecting profile values as HTML. */
function field(parent, title, control) {
  const label = document.createElement('label');
  label.textContent = title;
  label.appendChild(control);
  parent.appendChild(label);
  return control;
}

/** Build a compact settings panel that stays outside the XR render loop. */
function mountPanel() {
  const style = document.createElement('style');
  style.textContent = '#cxr-measurements{position:fixed;right:12px;top:12px;z-index:99999;width:min(350px,calc(100vw - 24px));max-height:85vh;overflow:auto;background:#101b2b;color:#f4f7fb;border:1px solid #72849d;border-radius:10px;padding:12px;font:14px/1.5 system-ui;box-shadow:0 8px 30px #0006}#cxr-measurements summary{cursor:pointer;font-weight:bold}#cxr-measurements label{display:block;margin-top:8px}#cxr-measurements input,#cxr-measurements select,#cxr-measurements textarea{box-sizing:border-box;display:block;width:100%;margin-top:3px;padding:6px;border:1px solid #8999ae;border-radius:4px;background:#fff;color:#101b2b;font:inherit}#cxr-measurements button{margin-top:10px;padding:8px;cursor:pointer}#cxr-measurements a{color:#9bd3ff}#cxr-measurements p{margin:8px 0;overflow-wrap:anywhere}#cxr-measurements .muted{font-size:12px;color:#c3cedd}';
  document.head.appendChild(style);
  const panel = document.createElement('details');
  panel.id = 'cxr-measurements';
  const summary = document.createElement('summary');
  summary.textContent = 'CloudXR mérés · hálózati profil';
  panel.appendChild(summary);
  const note = document.createElement('p');
  note.className = 'muted';
  note.textContent = 'A mérés minden CONNECT után automatikus. A profil deklaráció; a tényleges útvonalat külön ellenőrizd.';
  panel.appendChild(note);
  const makeInput = () => document.createElement('input');
  const makeSelect = entries => {
    const select = document.createElement('select');
    for (const [value, text] of entries) select.add(new Option(text, value));
    return select;
  };
  const controls = {
    label: field(panel, 'Mérés / konfiguráció neve', makeInput()),
    access: field(panel, 'Kliens hozzáférési hálózata', makeSelect([
      ['unknown', 'Nincs megadva'], ['ethernet', 'Ethernet'], ['wifi', 'Wi-Fi'],
      ['private-5g', 'Privát 5G'], ['public-5g', 'Nyilvános 5G'], ['other', 'Egyéb'],
    ])),
    vpn: field(panel, 'VPN', makeSelect([['unknown', 'Nincs megadva'], ['none', 'Nincs VPN'], ['tailscale', 'Tailscale'], ['other', 'Egyéb VPN']])),
    serverLocation: field(panel, 'Szerver elhelyezése', makeSelect([['unknown', 'Nincs megadva'], ['local-lab', 'Helyi laborhálózat'], ['remote', 'Távoli szerver']])),
    pathDescription: field(panel, 'Teljes adatút (pl. headset → Wi-Fi → 5G CPE → labor)', makeInput()),
    clientLabel: field(panel, 'Kliens / headset / modem', makeInput()),
    deviceKind: field(panel, 'Kliens típusa', makeSelect([['unknown', 'Nincs megadva'],
      ['desktop-emulated', 'Asztali kliens + emuláció'], ['headset', 'Valódi headset'], ['phone', 'Telefon'], ['other', 'Egyéb']])),
    manufacturer: field(panel, 'Készülék gyártója', makeInput()),
    model: field(panel, 'Készülék pontos modellje', makeInput()),
    osVersion: field(panel, 'Kliens operációs rendszere / verziója', makeInput()),
    browserLabel: field(panel, 'Böngésző neve / verziója', makeInput()),
    notes: field(panel, 'Jelenet, mozgássorozat, pozíció, egyéb körülmények', document.createElement('textarea')),
    radio: field(panel, 'Rádiós adatok (opcionális JSON)', document.createElement('textarea')),
    warmup: field(panel, 'Bemelegítési idő (másodperc)', makeInput()),
  };
  controls.warmup.type = 'number'; controls.warmup.min = '0'; controls.warmup.max = '300';
  controls.radio.placeholder = '{"band":"5 GHz","channel":44}';
  const apply = document.createElement('button');
  apply.type = 'button';
  apply.textContent = 'Profil alkalmazása a következő kapcsolatra';
  apply.onclick = () => {
    try {
      const radio = JSON.parse(controls.radio.value || '{}');
      if (!radio || typeof radio !== 'object' || Array.isArray(radio)) throw new Error('A rádiós JSON objektum legyen.');
      const warmup = Number(controls.warmup.value);
      if (!Number.isFinite(warmup) || warmup < 0 || warmup > 300) throw new Error('A bemelegítés 0–300 másodperc lehet.');
      recorder.profile = { label: controls.label.value, access: controls.access.value, vpn: controls.vpn.value,
        serverLocation: controls.serverLocation.value, clientLabel: controls.clientLabel.value,
        pathDescription: controls.pathDescription.value, notes: controls.notes.value, radio };
      recorder.warmupSeconds = warmup;
      recorder.deviceProfile = { kind: controls.deviceKind.value, manufacturer: controls.manufacturer.value,
        model: controls.model.value, osVersion: controls.osVersion.value, browserLabel: controls.browserLabel.value };
      if (JSON.stringify(recorder.profile).length > 16000) throw new Error('A profil legfeljebb 16 kB lehet.');
      try { localStorage.setItem('cloudxr-measurement-profile-v1', JSON.stringify({ profile: recorder.profile,
        deviceProfile: recorder.deviceProfile, warmup,
        serverDefaults: recorder.serverProfileFingerprint })); } catch (_) { /* Session metadata still receives the selected profile. */ }
      recorder.notify({ error: null, notice: 'Profil alkalmazva; az aktív mérés profilja változatlan.' });
    } catch (error) { recorder.notify({ error: String(error) }); }
  };
  panel.appendChild(apply);
  const attachment = document.createElement('input'); attachment.type = 'file'; attachment.accept = '.json,application/json';
  field(panel, 'Előzetes hálózati próba JSON csatolása a következő méréshez', attachment);
  attachment.onchange = async () => {
    try {
      const file = attachment.files[0];
      if (!file || file.size > 100000) throw new Error('Legfeljebb 100 kB-os JSON csatolható.');
      const data = JSON.parse(await file.text());
      recorder.observations = [{ source: 'attached-network-baseline', filename: file.name, data }];
      recorder.notify({ error: null, notice: 'Hálózati próba csatolva a következő kapcsolathoz.' });
    } catch (error) { recorder.notify({ error: String(error) }); }
  };
  statusElement = document.createElement('p');
  statusElement.setAttribute('role', 'status');
  panel.appendChild(statusElement);
  const links = document.createElement('p'); links.id = 'cxr-measurement-links'; panel.appendChild(links);
  const capabilityLink = document.createElement('a'); capabilityLink.href = '/measurements/capabilities.html';
  capabilityLink.textContent = 'Natív kliensképességek ellenőrzése'; capabilityLink.target = '_blank';
  capabilityLink.rel = 'noopener'; panel.appendChild(capabilityLink);
  document.body.appendChild(panel);
  profileControls = controls;
  fillProfile();
  recorder.notify();
}

/** Reflect the effective profile, including server-side profile defaults. */
function fillProfile() {
  if (!profileControls) return;
  for (const key of ['label', 'access', 'vpn', 'serverLocation', 'pathDescription', 'clientLabel', 'notes']) {
    profileControls[key].value = recorder.profile[key] || '';
  }
  profileControls.radio.value = JSON.stringify(recorder.profile.radio || {});
  profileControls.warmup.value = String(recorder.warmupSeconds);
  profileControls.deviceKind.value = recorder.deviceProfile.kind || 'unknown';
  for (const key of ['manufacturer', 'model', 'osVersion', 'browserLabel']) profileControls[key].value = recorder.deviceProfile[key] || '';
}

/** Render availability and links without counting upload delay as stream latency. */
recorder.onStatus = status => {
  if (!statusElement) return;
  document.querySelector('#cxr-measurements summary').textContent = 'CloudXR mérés · ' +
    recorder.profile.access + ' · VPN: ' + recorder.profile.vpn + (status.active ? ' · AKTÍV' : '');
  statusElement.textContent = (status.active ? 'Mérés aktív. ' : 'Mérésre kész. ') +
    'Feltöltésre váró csomagok: ' + status.pending + '. ' +
    (status.persistentOutbox ? 'Tartós böngészőpuffer. ' : 'Memóriapuffer; lapbezáráskor elveszhet. ') +
    (status.error || status.notice || '');
  const links = document.getElementById('cxr-measurement-links');
  links.replaceChildren();
  for (const [url, label] of [[status.reportUrl, 'Utolsó jelentés'], [status.exportUrl, 'Teljes mérés ZIP']]) {
    if (!url) continue;
    const anchor = document.createElement('a'); anchor.href = url; anchor.textContent = label;
    anchor.target = '_blank'; anchor.rel = 'noopener'; links.appendChild(anchor); links.appendChild(document.createTextNode(' · '));
  }
};

/** Initialize persistence/configuration while leaving the sample's own UI responsive. */
async function initialize() {
  try { recorder.persistence = await IndexedDbPersistence.open(indexedDB); }
  catch (_) { recorder.persistence = new MemoryPersistence(); }
  try {
    const response = await fetch('/measurements/api/config', { signal: AbortSignal.timeout(5000) });
    if (!response.ok) throw new Error('HTTP ' + response.status);
    const config = await response.json();
    recorder.profile = config.networkProfile;
    recorder.deviceProfile = config.deviceProfile || { kind: 'unknown', model: '' };
    recorder.serverProfileFingerprint = JSON.stringify([config.networkProfile, config.deviceProfile]);
    recorder.warmupSeconds = config.warmupSeconds;
    recorder.notify({ collectorAvailable: true });
  } catch (error) { recorder.notify({ error: 'A mérésgyűjtő még nem érhető el: ' + String(error) }); }
  try {
    const saved = JSON.parse(localStorage.getItem('cloudxr-measurement-profile-v1'));
    if (saved?.profile && saved.serverDefaults === recorder.serverProfileFingerprint) {
      recorder.profile = saved.profile; recorder.warmupSeconds = saved.warmup;
      recorder.deviceProfile = saved.deviceProfile || recorder.deviceProfile;
    }
  } catch (_) { /* A browser storage restriction does not disable stream metrics. */ }
  fillProfile();
  recorder.startTimer();
  await recorder.restore();
}

document.addEventListener('visibilitychange', () => recorder.record(recorder.active,
  { type: 'event', name: 'visibility_changed', visibility: document.visibilityState }));
window.addEventListener('pagehide', () => recorder.end(recorder.active,
  { status: 'interrupted', reason: 'page_hidden_or_closed' }));
window.addEventListener('online', () => recorder.tick().catch(() => {}));
if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', mountPanel);
else mountPanel();
initialize().catch(error => recorder.notify({ error: String(error) }));

module.exports = recorder;
