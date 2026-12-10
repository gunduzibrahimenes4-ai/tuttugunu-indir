'use strict';

const $ = id => document.getElementById(id);
const urlInput = $('url');
const formatInput = $('format');
const qualityInput = $('quality');
const permittedInput = $('permitted');
const submit = $('submit');
const jobRows = new Map();
const knownStates = new Map();

const examples = [
  'https://commons.wikimedia.org/wiki/File:Big_Buck_Bunny_8_seconds_bird_clip.ogv',
  'https://interactive-examples.mdn.mozilla.net/media/cc0-videos/flower.mp4'
];
let exampleURL;
const audioFormats = new Set(['mp3', 'm4a']);
const running = new Set(['queued', 'resolving', 'fetching', 'processing', 'verifying', 'cancelling', 'running']);
const terminal = new Set(['ready', 'failed', 'cancelled', 'expired']);
const labels = {
  queued: 'Sıraya alındı',
  resolving: 'Kaynak aranıyor',
  awaiting_selection: 'Kaynak seçimi bekleniyor',
  fetching: 'Medya alınıyor',
  processing: 'Dosya hazırlanıyor',
  verifying: 'Çıktı doğrulanıyor',
  ready: 'Dosya hazır',
  failed: 'İşlem tamamlanamadı',
  cancelling: 'İptal ediliyor',
  cancelled: 'İptal edildi',
  expired: 'Dosyanın süresi doldu',
  running: 'Medya hazırlanıyor'
};
const previewTypes = {
  mp4: 'video/mp4',
  webm: 'video/webm; codecs="vp9"',
  mp3: 'audio/mpeg',
  m4a: 'audio/mp4; codecs="mp4a.40.2"'
};
const groups = {
  active: $('active-jobs'),
  ready: $('ready-jobs'),
  past: $('past-jobs')
};
const numbers = new Intl.NumberFormat('tr-TR', { maximumFractionDigits: 1 });

let refreshTimer;
let activeRefresh;
let refreshGeneration = 0;
let refreshFailures = 0;
let connected = false;
let submission;

function write(node, value) {
  if (node.textContent !== value) node.textContent = value;
}

function feedback(id, value = '', isError = false) {
  const node = $(id);
  node.dataset.error = String(isError);
  write(node, value);
}

async function api(path, { body, headers = {}, signal } = {}) {
  const options = { credentials: 'same-origin', signal };
  if (body !== undefined) {
    options.method = 'POST';
    options.headers = { 'Content-Type': 'application/json', ...headers };
    options.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch(path, options);
  } catch {
    throw new Error('Sunucuya ulaşılamadı. Bağlantını kontrol edip yeniden dene.');
  }
  const data = await response.json().catch(() => null);
  if (response.ok && data !== null) return data;
  const error = data?.detail ?? data;
  const fallback = {
    401: 'Oturum doğrulanamadı. Sayfayı yeniden aç ve giriş yap.',
    403: 'Bu işlem için yetki doğrulanamadı. Sayfayı yenile.',
    404: 'İşlem bulunamadı. Dosya silinmiş veya oturum sona ermiş olabilir.',
    409: 'İşlemin durumu değişti. Listeyi yenileyip tekrar dene.',
    410: 'Dosyanın saklama süresi doldu. Bağlantıyı yeniden hazırla.',
    422: 'Gönderilen bilgiler geçersiz. Bağlantıyı ve seçili biçimi kontrol et.',
    429: 'İşlem sınırına ulaşıldı. Biraz bekleyip yeniden dene.'
  };
  const explanation = typeof error === 'string'
    ? error
    : error?.safe_message ?? error?.message ?? fallback[response.status] ?? 'Sunucu geçerli bir yanıt vermedi. Yeniden dene.';
  const trace = error?.trace_id ?? data?.trace_id;
  throw new Error(trace ? explanation + ' İşlem kodu ' + trace : explanation);
}

function size(value) {
  if (value >= 1048576) return numbers.format(value / 1048576) + ' MiB';
  if (value >= 1024) return numbers.format(value / 1024) + ' KiB';
  return numbers.format(value) + ' B';
}

function duration(seconds) {
  if (seconds < 60) return numbers.format(seconds) + ' sn';
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor(seconds / 60) % 60;
  const remainder = Math.floor(seconds % 60);
  return hours ? hours + ' sa' + (minutes ? ' ' + minutes + ' dk' : '')
    : minutes + ' dk' + (remainder ? ' ' + remainder + ' sn' : '');
}

function formatOf(job) {
  return (job.output_format ?? job.format ?? '').toLowerCase();
}

function jobPath(job, action) {
  return '/api/jobs/' + encodeURIComponent(job.id) + '/' + action;
}

function previewSupported(format) {
  return Boolean(previewTypes[format] &&
    document.createElement(audioFormats.has(format) ? 'audio' : 'video').canPlayType(previewTypes[format]));
}

function transferDetails(job) {
  const received = job.bytes_received ?? job.bytes;
  const parts = [];
  if (received > 0) {
    parts.push(job.bytes_total > 0 ? size(received) + ' / ' + size(job.bytes_total) : size(received) + ' alındı');
  }
  if (job.state === 'fetching' && job.speed > 0) parts.push(size(job.speed) + '/sn');
  if (job.state === 'fetching' && job.eta > 0) parts.push('Yaklaşık ' + duration(job.eta) + ' kaldı');
  if (job.elapsed_seconds >= 0) parts.push(duration(job.elapsed_seconds) + ' geçti');
  return parts;
}

function updateVoyage(jobs) {
  const active = jobs.filter(job => running.has(job.state));
  const job = active.find(entry => entry.state !== 'queued') ?? active[0];
  if (jobs.length) document.documentElement.dataset.voyage = job?.state ?? jobs[0].state;
  else delete document.documentElement.dataset.voyage;
  $('active-voyage').hidden = !job;
  if (!job) return;
  write($('voyage-title'), labels[job.state] ?? 'İşlem sürüyor');
  const parts = transferDetails(job);
  if (job.stage && job.stage !== labels[job.state]) parts.unshift(job.stage);
  if (active.length > 1) parts.push(active.length + ' işlem');
  write($('voyage-detail'), parts.join(' · '));
  const bar = $('voyage-progress');
  const progress = job.progress;
  if (Number.isFinite(progress) && progress >= 0 && progress <= 100) {
    bar.value = progress;
    write($('voyage-percent'), '%' + numbers.format(progress));
  } else {
    bar.removeAttribute('value');
    write($('voyage-percent'), '');
  }
}

function moveRows(container, rows) {
  const target = container.querySelector('[data-rows]');
  container.hidden = rows.length === 0;
  rows.forEach((row, index) => {
    if (target.children[index] !== row) target.insertBefore(row, target.children[index] ?? null);
  });
}

function renderJobs(jobs) {
  const grouped = { active: [], ready: [], past: [] };
  const current = new Set();
  const announcements = [];
  for (const job of jobs) {
    const previous = knownStates.get(job.id);
    if (previous !== job.state && (previous !== undefined || job.state === 'awaiting_selection')) {
      const label = labels[job.state];
      if (label) announcements.push(label);
    }
    knownStates.set(job.id, job.state);
    current.add(job.id);
    const row = jobRows.get(job.id) ?? createJobRow(job.id);
    updateJobRow(row, job);
    grouped[job.state === 'ready' ? 'ready' : terminal.has(job.state) ? 'past' : 'active'].push(row.element);
  }
  for (const [id, row] of jobRows) {
    if (current.has(id)) continue;
    row.element.remove();
    jobRows.delete(id);
    knownStates.delete(id);
  }
  for (const name of Object.keys(groups)) moveRows(groups[name], grouped[name]);
  if (announcements.length) write($('job-announcement'), announcements.join('. ') + '.');
  $('empty-jobs').hidden = jobs.length > 0;
  write($('status'), jobs.length === 0 ? 'Bu oturumdaki dosyalar' : jobs.length + ' işlem · Bu oturum');
  updateVoyage(jobs);
}

function createJobRow(id) {
  const element = $('job-template').content.firstElementChild.cloneNode(true);
  const find = name => element.querySelector('[data-' + name + ']');
  const row = {
    element, title: find('title'), label: find('state-label'), details: find('details'), error: find('error'), trace: find('trace'),
    download: find('download'), preview: find('preview'), cancel: find('cancel'), retry: find('retry'),
    remove: find('delete'), diagnostics: find('diagnostics'), candidates: find('select'), candidateKey: ''
  };
  element.dataset.jobId = id;
  jobRows.set(id, row);
  row.download.addEventListener('click', () => {
    feedback('jobs-message');
    setTimeout(async () => {
      try {
        const current = await api('/api/jobs/' + id);
        if (current.state === 'expired') {
          feedback('jobs-message', current.safe_message || 'Dosyanın saklama süresi doldu. Bağlantıyı yeniden hazırla.', true);
        }
      } catch (error) {
        feedback('jobs-message', error.message, true);
      }
      refresh();
    }, 800);
  });
  row.preview.addEventListener('click', () => preview(row.job));
  row.cancel.addEventListener('click', () => changeJob(row, row.cancel, 'cancel'));
  row.retry.addEventListener('click', () => changeJob(row, row.retry, 'retry'));
  row.remove.addEventListener('click', () => changeJob(row, row.remove, 'delete'));
  return row;
}

function updateJobRow(row, job) {
  row.job = job;
  row.element.dataset.state = job.state;
  const ready = job.state === 'ready';
  const format = formatOf(job);
  const sourceLabel = [job.host, format.toUpperCase()].filter(Boolean).join(' · ');
  write(row.title, (ready && job.output_filename) || sourceLabel || 'Medya dosyası');
  write(row.label, labels[job.state] ?? 'İşlem bilgisi alınıyor');
  let details = [];
  if (ready) {
    const outputSize = job.output_size ?? job.meta?.size;
    const outputDuration = job.output_duration ?? job.meta?.duration;
    if (Number.isFinite(outputSize)) details.push(size(outputSize));
    if (Number.isFinite(outputDuration)) details.push(duration(outputDuration));
    if (job.meta?.width && job.meta?.height) details.push(job.meta.width + ' × ' + job.meta.height);
    else if (Number.isFinite(job.actual_quality) && job.actual_quality > 0) details.push(job.actual_quality + 'p');
    else if (typeof job.actual_quality === 'string' && /^\d+p$/.test(job.actual_quality)) details.push(job.actual_quality);
    if (Number(job.requested_quality) > 0 && Number(job.actual_quality) > 0 &&
        Number(job.requested_quality) > Number(job.actual_quality)) {
      details.push('İstenen ' + job.requested_quality + 'p');
    }
  } else if (running.has(job.state)) {
    details = transferDetails(job);
  }
  write(row.details, details.join(' · '));

  const error = ['failed', 'expired'].includes(job.state) ? job.safe_message ?? job.error ?? 'Kaynak işlenemedi.' : '';
  row.error.hidden = !error;
  write(row.error, error);
  const trace = job.trace_id && job.state === 'failed' ? 'İşlem kodu ' + job.trace_id : '';
  row.trace.hidden = !trace;
  write(row.trace, trace);

  row.download.hidden = !ready;
  if (ready) row.download.href = jobPath(job, 'file');
  else row.download.removeAttribute('href');
  row.preview.hidden = !ready || job.playable === false || !previewSupported(format);
  row.diagnostics.hidden = !terminal.has(job.state);
  row.diagnostics.href = jobPath(job, 'diagnostics');
  row.cancel.hidden = (job.state !== 'awaiting_selection' && !running.has(job.state)) || job.state === 'cancelling';
  row.retry.hidden = !['cancelled', 'failed', 'expired'].includes(job.state) || job.can_retry === false;
  row.remove.hidden = !terminal.has(job.state);
  updateCandidates(row, job);
}

function updateCandidates(row, job) {
  row.candidates.hidden = job.state !== 'awaiting_selection';
  if (row.candidates.hidden) return;
  const candidates = job.candidates ?? job.choices ?? [];
  const key = JSON.stringify(candidates);
  if (row.candidateKey === key) return;
  row.candidateKey = key;

  const label = document.createElement('label');
  label.textContent = 'Hazırlanacak kaynağı seç';
  const select = document.createElement('select');
  if (candidates.length > 1) {
    const prompt = new Option('Bir kaynak seç', '', true, true);
    prompt.disabled = true;
    select.append(prompt);
  }
  select.required = true;
  for (const [index, item] of candidates.entries()) {
    const title = item.title || 'Kaynak ' + (index + 1);
    const protocol = item.protocol ? ' · ' + item.protocol.toUpperCase() : '';
    const high = (item.variants || []).find(variant => variant.height && variant.protocol === 'direct');
    const detail = high?.height ? ' · ' + high.height + 'p' : '';
    select.add(new Option(title + protocol + detail, item.source_id));
  }
  label.append(select);
  const variantLabel = document.createElement('label');
  variantLabel.textContent = 'Akış biçimi ve ses';
  const variantSelect = document.createElement('select');
  variantLabel.append(variantSelect);
  const button = document.createElement('button');
  button.className = 'primary';
  button.type = 'submit';
  button.textContent = 'Seçimi onayla';
  function refreshVariants() {
    const variants = candidates.find(item => item.source_id === select.value)?.variants ?? [];
    variantSelect.replaceChildren(new Option('Otomatik seçim', ''));
    for (const variant of variants) {
      const details = [];
      if (variant.height) details.push(variant.height + 'p');
      if (variant.container) details.push(variant.container.toUpperCase());
      if (variant.audio_track) details.push('Ses ' + variant.audio_track);
      else if (variant.audio_available === true) details.push('Ses var');
      if (variant.video_available === false) details.push('Yalnız ses');
      if (variant.estimated_size > 0) {
        details.push((variant.size_is_estimate ? 'Yaklaşık ' : '') + size(variant.estimated_size));
      } else if (variant.bitrate > 0) {
        details.push(numbers.format(variant.protocol === 'direct' ? variant.bitrate : variant.bitrate / 1000) + ' kb/sn');
      }
      if (variant.format_id && variants.length > 1) details.push(variant.format_id);
      variantSelect.add(new Option(details.join(' · ') || 'Kaynak akışı', variant.variant_id));
    }
    variantLabel.hidden = variants.length === 0;
    button.disabled = !select.value;
  }
  select.addEventListener('change', refreshVariants);
  row.candidates.onsubmit = event => {
    event.preventDefault();
    if (select.value) {
      const selection = { source_id: select.value };
      if (variantSelect.value) selection.variant_id = variantSelect.value;
      changeJob(row, button, 'select', selection);
    }
  };
  row.candidates.replaceChildren(label, variantLabel, button);
  refreshVariants();
}

async function changeJob(row, control, action, body = {}) {
  if (control.disabled) return;
  const id = row.job.id;
  control.disabled = true;
  feedback('jobs-message');
  try {
    await api(jobPath(row.job, action), { body });
    const messages = {
      cancel: 'İptal isteği alındı.',
      retry: 'Dosya yeniden hazırlanmak üzere sıraya alındı.',
      delete: 'Dosya silindi.',
      select: 'Kaynak seçildi.'
    };
    feedback('jobs-message', messages[action]);
    await refresh(true);
    if (action === 'delete' && !jobRows.has(id)) $('refresh').focus({ preventScroll: true });
  } catch (error) {
    feedback('jobs-message', error.message, true);
    await refresh(true);
  } finally {
    control.disabled = false;
  }
}

function refresh(force = false) {
  clearTimeout(refreshTimer);
  if (activeRefresh && !force) return activeRefresh.promise;
  if (activeRefresh) activeRefresh.controller.abort();
  const generation = ++refreshGeneration;
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 12000);
  const promise = (async () => {
    let workPending = false;
    try {
      const jobs = await api('/api/jobs', { signal: controller.signal });
      if (generation !== refreshGeneration) return;
      refreshFailures = 0;
      connected = true;
      renderJobs(jobs);
      workPending = jobs.some(job => running.has(job.state));
    } catch {
      if (generation !== refreshGeneration) return;
      refreshFailures++;
      write($('status'), connected
        ? 'Güncel durum alınamadı. Yeniden bağlanmayı bekliyoruz.'
        : 'İşlemler yüklenemedi. Bağlantını kontrol et veya yenile.');
    } finally {
      clearTimeout(timeout);
      if (generation === refreshGeneration) {
        activeRefresh = null;
        const interval = refreshFailures ? Math.min(30000, 2000 * 2 ** refreshFailures) : workPending ? 1200 : 8000;
        refreshTimer = setTimeout(refresh, document.hidden ? Math.max(15000, interval) : interval);
      }
    }
  })();
  activeRefresh = { controller, promise };
  return promise;
}

const player = $('player');
let previewTrigger;

function preview(job) {
  const format = formatOf(job);
  if (job.playable === false || !previewSupported(format)) return;
  previewTrigger = document.activeElement;
  feedback('player-error');
  const media = document.createElement(audioFormats.has(format) ? 'audio' : 'video');
  media.controls = true;
  media.preload = 'metadata';
  media.playsInline = true;
  media.addEventListener('error', () => {
    feedback('player-error', 'Tarayıcı bu dosyayı oynatamadı. Dosya hâlâ hazırsa cihazına indirebilirsin.', true);
    refresh();
  }, { once: true });
  media.src = jobPath(job, 'play');
  $('media').replaceChildren(media);
  player.showModal();
}

$('close-player').addEventListener('click', () => player.close());
player.addEventListener('close', () => {
  const media = $('media').firstElementChild;
  if (media) {
    media.pause();
    media.removeAttribute('src');
    media.load();
  }
  $('media').replaceChildren();
  feedback('player-error');
  if (previewTrigger && previewTrigger.isConnected) previewTrigger.focus();
});

function validate() {
  urlInput.removeAttribute('aria-invalid');
  permittedInput.removeAttribute('aria-invalid');
  const link = urlInput.value.trim();
  let error = '';
  if (!link) error = 'İndirmek istediğin medyanın bağlantısını ekle.';
  else if (link.length > 4096) error = 'Bağlantı 4096 karakteri aşamaz.';
  else {
    try {
      const parsed = new URL(link);
      if (!/^https:\/\//i.test(link) || parsed.protocol !== 'https:' || parsed.username || parsed.password) {
        error = 'Giriş bilgisi içermeyen bir HTTPS bağlantısı ekle.';
      }
    } catch {
      error = 'Geçerli bir HTTPS bağlantısı ekle.';
    }
  }
  if (error) {
    urlInput.setAttribute('aria-invalid', 'true');
    urlInput.focus();
    feedback('message', error, true);
    return null;
  }
  if (!permittedInput.checked) {
    permittedInput.setAttribute('aria-invalid', 'true');
    permittedInput.focus();
    feedback('message', 'Bu kaynağı indirme yetkin olduğunu onayla.', true);
    return null;
  }
  return {
    url: link,
    format: formatInput.value,
    quality: qualityInput.disabled ? 0 : Number(qualityInput.value),
    permitted: true,
    show_options: $('show-options').checked
  };
}

$('form').addEventListener('submit', async event => {
  event.preventDefault();
  if (submit.disabled) return;
  feedback('message');
  const body = validate();
  if (!body) return;
  const key = JSON.stringify(body);
  if (submission?.key !== key) submission = { key, token: globalThis.crypto?.randomUUID?.() };
  submit.disabled = true;
  write($('submit-label'), 'Gönderiliyor…');
  try {
    const headers = submission.token ? { 'Idempotency-Key': submission.token } : {};
    await api('/api/jobs', { body, headers });
    submission = null;
    feedback('message', 'İşlem oluşturuldu. Durumunu Dosyalarım bölümünden takip edebilirsin.');
    await refresh(true);
    $('dosyalar').scrollIntoView({ behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth' });
  } catch (error) {
    feedback('message', error.message, true);
  } finally {
    submit.disabled = false;
    write($('submit-label'), 'Dosyayı hazırla');
  }
});

urlInput.addEventListener('input', () => urlInput.removeAttribute('aria-invalid'));
permittedInput.addEventListener('change', () => permittedInput.removeAttribute('aria-invalid'));
formatInput.addEventListener('change', () => { qualityInput.disabled = audioFormats.has(formatInput.value); });
qualityInput.disabled = audioFormats.has(formatInput.value);

$('paste').addEventListener('click', async () => {
  try {
    const clipboard = (await navigator.clipboard.readText()).trim();
    if (!clipboard) {
      feedback('message', 'Panoda bir bağlantı bulunamadı.', true);
    } else if (clipboard.length > 4096) {
      feedback('message', 'Panodaki bağlantı 4096 karakteri aşıyor.', true);
    } else {
      urlInput.value = clipboard;
      urlInput.removeAttribute('aria-invalid');
      feedback('message');
    }
  } catch {
    feedback('message', 'Bağlantıyı klavyeden veya cihazının yapıştır menüsünden ekle.', true);
  }
  urlInput.focus();
});

$('example').addEventListener('click', () => {
  if (!exampleURL) return;
  urlInput.value = exampleURL;
  urlInput.removeAttribute('aria-invalid');
  feedback('message', 'Örnek bağlantı eklendi.');
  urlInput.focus();
});

$('refresh').addEventListener('click', () => refresh(true));
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) refresh(true);
});

const theme = $('theme');
function setTheme(dark) {
  document.documentElement.dataset.theme = dark ? 'dark' : 'light';
  theme.setAttribute('aria-pressed', String(dark));
  theme.setAttribute('aria-label', dark ? 'Açık temaya geç' : 'Koyu temaya geç');
  write($('theme-label'), dark ? 'Açık tema' : 'Koyu tema');
  theme.querySelector('use').setAttribute('href', dark ? '#icon-sun' : '#icon-moon');
}

let savedTheme;
try { savedTheme = localStorage.getItem('ti-theme'); } catch {}
setTheme(savedTheme === 'dark' || (!savedTheme && matchMedia('(prefers-color-scheme: dark)').matches));
theme.addEventListener('click', () => {
  const dark = document.documentElement.dataset.theme !== 'dark';
  setTheme(dark);
  try { localStorage.setItem('ti-theme', dark ? 'dark' : 'light'); } catch {}
});

const boatStage = $('boat-stage');
const prefersReducedMotion = matchMedia('(prefers-reduced-motion: reduce)');
let surfTimer;
boatStage.addEventListener('click', () => {
  if (prefersReducedMotion.matches) return;
  clearTimeout(surfTimer);
  boatStage.classList.remove('is-surfing');
  void boatStage.offsetWidth;
  boatStage.classList.add('is-surfing');
  surfTimer = setTimeout(() => boatStage.classList.remove('is-surfing'), 1000);
});

(async function initialize() {
  try {
    const config = await api('/api/config');
    const hosts = config.hosts ?? [];
    const list = $('hosts');
    for (const host of hosts) {
      const item = document.createElement('li');
      item.textContent = host;
      list.append(item);
    }
    write($('hosts-status'), hosts.length ? '' : 'Bu kurulumda izin verilen alan adı bulunamadı.');
    if (config.limit && config.ttl) {
      write($('limit'), config.limit + ' MiB sınır · ' + config.ttl + ' dk saklama');
    }
    const engines = config.engines ?? {};
    const available = ['Statik HTML', ...(engines['yt-dlp'] ? ['yt-dlp'] : []), ...(engines.playwright ? ['Chromium'] : [])];
    write($('engine-summary'), available.join(' · ') + ' · HLS · DASH');
    write($('platform-summary'), 'Etkin motorlar: ' + available.join(', ') + '. Sonuç, sayfadaki indirme iznine ve erişilebilir akışlara bağlıdır.');
    const platformList = $('platform-list');
    for (const platform of config.platforms ?? []) {
      const item = document.createElement('li');
      const name = document.createElement('strong');
      const state = document.createElement('span');
      name.textContent = platform.name;
      state.textContent = platform.policy === 'subscription' ? 'Abonelik veya resmî erişim'
        : platform.configured ? (platform.methods ?? []).join(' · ') : 'Alan adı izin listesinde değil';
      if (platform.configured && platform.state === 'ornek_indirme_dogrulandi') state.textContent += ' · Örnek doğrulandı';
      item.append(name, state);
      platformList.append(item);
    }
    exampleURL = examples.find(address => hosts.includes(new URL(address).hostname)
      && (!address.includes('wikimedia.org') || hosts.includes('upload.wikimedia.org')));
    $('example').hidden = !exampleURL;
  } catch {
    write($('hosts-status'), 'İzin verilen alan adları yüklenemedi.');
  }
  refresh();
})();
