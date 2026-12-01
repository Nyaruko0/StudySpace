/* Application state, API client, navigation, and event bindings. */

const $ = s => document.querySelector(s);
const authSection = $('#authSection');
const appSection = $('#appSection');
const dayEl = $('#day');
const seatsEl = $('#seats');
const hoursEl = $('#hours');
const typeEl = $('#roomType');
const wbEl = $('#whiteboard');
const dispEl = $('#display');
const msgEl = $('#message');
const adminTab = $('#adminTab');

let currentUser = null;
let authMode = 'login';
let view = 'floorplan';
let selectedHour = 10;
let refreshController = null;
let selectedRoom = null;
let selectedSeatNo = null;
let detailHitboxes = [];
let dismissedPastKeys = new Set();
let lastPastRows = [];
let dailyQuota = 3;
let serverDay = '';
let serverHour = new Date().getHours();

const pastRecordKey = r => `${r.kind}:${r.id}:${r.status}`;

function localIso(offsetDays = 0) {
  const d = new Date();
  d.setDate(d.getDate() + offsetDays);
  return [d.getFullYear(), String(d.getMonth() + 1).padStart(2, '0'), String(d.getDate()).padStart(2, '0')].join('-');
}

const todayIso = localIso(0);
serverDay = todayIso;
dayEl.value = localIso(1);
dayEl.min = todayIso;

function setStatus(text, isError = false) {
  msgEl.textContent = text;
  msgEl.classList.toggle('error', isError);
}

function fmtHour(hour, span = 1) {
  const start = String(hour).padStart(2, '0') + ':00';
  const end = String(hour + span).padStart(2, '0') + ':00';
  return start + ' - ' + end;
}

async function api(url, method = 'GET', body = null, signal) {
  const opts = { method, signal, headers: {}, credentials: 'same-origin' };
  if (body !== null) {
    opts.headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(body);
  }
  const res = await fetch(url, opts);
  let data = {};
  try {
    data = await res.json();
  } catch {
    data = { error: 'Unexpected server response.' };
  }
  signal?.throwIfAborted();
  if (res.status === 401 && !url.startsWith('/api/auth/')) {
    showAuth('Session expired. Please sign in again.');
    throw new Error(data.error || 'Please sign in.');
  }
  if (!res.ok) throw new Error(data.error || 'Request failed.');
  return data;
}

function makeButton(label, primary, handler) {
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.textContent = label;
  if (primary) btn.className = 'primary';
  btn.onclick = async () => {
    const startUserId = currentUser ? currentUser.id : null;
    const startView = view;
    btn.disabled = true;
    try {
      const msg = await handler();
      if (msg && currentUser && currentUser.id === startUserId && view === startView) {
        setStatus(msg, false);
      }
    } catch (err) {
      if (currentUser && currentUser.id === startUserId && view === startView) {
        setStatus(err.message, true);
      }
    } finally {
      if (currentUser && currentUser.id === startUserId) {
        await refresh();
      }
      btn.disabled = false;
    }
  };
  return btn;
}

async function refresh() {
  if (!currentUser) return;
  refreshController?.abort();
  const controller = new AbortController();
  refreshController = controller;
  const { signal } = controller;
  const isAdmin = currentUser.role === 'admin';
  adminTab.classList.toggle('hidden', !isAdmin);
  if (view === 'admin' && !isAdmin) {
    view = 'floorplan';
    syncNav();
  }

  const params = new URLSearchParams({
    day: dayEl.value,
    seats: seatsEl.value,
    hours: hoursEl.value,
    room_type: typeEl.value,
    whiteboard: wbEl.checked ? '1' : '0',
    display: dispEl.checked ? '1' : '0'
  });

  try {
    const fpParams = new URLSearchParams({
      day: dayEl.value,
      hour: String(selectedHour),
      hours: hoursEl.value,
      seats: seatsEl.value,
      room_type: typeEl.value,
      whiteboard: wbEl.checked ? '1' : '0',
      display: dispEl.checked ? '1' : '0'
    });
    const endpoint = view === 'admin'
      ? '/api/admin/overview'
      : view === 'floorplan'
        ? '/api/floorplan?' + fpParams
        : '/api/' + view + '?' + params;
    const [mainData, history] = await Promise.all([
      api(endpoint, 'GET', null, signal),
      api('/api/bookings', 'GET', null, signal)
    ]);
    if (signal.aborted) return;

    const heading = $('#viewHeading');
    const content = $('#content');
    releaseCanvases(content);
    if (view === 'floorplan') {
      heading.textContent = 'Live floor map · ' + mainData.day + ' · ' + fmtHour(mainData.hour, 1);
      renderFloorplan(content, mainData);
    } else if (view === 'slots') {
      heading.textContent = 'Available slots (' + mainData.length + ')';
      renderList(content, mainData, 'slots');
    } else if (view === 'occupied') {
      heading.textContent = 'Waitlist — full slots (' + mainData.length + ')';
      renderList(content, mainData, 'occupied');
    } else if (view === 'analytics') {
      heading.textContent = '7-day utilization from ' + dayEl.value;
      renderAnalytics(content, mainData);
    } else {
      heading.textContent = 'Facilities management';
      renderAdmin(content, mainData);
    }
    renderList($('#bookings'), history, 'history');
  } catch (err) {
    if (!signal.aborted) setStatus(err.message, true);
  } finally {
    controller.abort();
    if (refreshController === controller) refreshController = null;
  }
}

function syncNav() {
  for (const btn of document.querySelectorAll('nav button')) {
    btn.setAttribute('aria-pressed', String(btn.dataset.view === view));
  }
}

function showAuth(errorMsg = '') {
  refreshController?.abort();
  releaseCanvases($('#content'));
  currentUser = null;
  selectedRoom = null;
  selectedSeatNo = null;
  editingRoomId = null;
  dismissedPastKeys.clear();
  lastPastRows = [];
  $('#appHeader').classList.add('hidden');
  authSection.classList.remove('hidden');
  appSection.classList.add('hidden');
  $('#authError').textContent = errorMsg;
}

function showApp(user) {
  currentUser = user;
  selectedRoom = null;
  selectedSeatNo = null;
  editingRoomId = null;
  dismissedPastKeys.clear();
  lastPastRows = [];
  $('#userName').textContent = user.name;
  $('#userMeta').textContent = user.role === 'admin' ? user.student_no + ' (Staff)' : user.student_no;
  $('#appHeader').classList.remove('hidden');
  authSection.classList.add('hidden');
  appSection.classList.remove('hidden');
  view = user.role === 'admin' ? 'admin' : 'floorplan';
  syncNav();
  setStatus('');
  drawRoomPlan(null);
  refresh();
}

function setAuthMode(mode) {
  authMode = mode;
  $('#tabLogin').setAttribute('aria-pressed', String(mode === 'login'));
  $('#tabRegister').setAttribute('aria-pressed', String(mode === 'register'));
  $('#authTitle').textContent = mode === 'login' ? 'Sign in' : 'Create student account';
  $('#authSubmit').textContent = mode === 'login' ? 'Sign in' : 'Create account';
  $('#authNameWrap').classList.toggle('hidden', mode !== 'register');
  $('#authName').required = mode === 'register';
  $('#authError').textContent = '';
}

function applySessionMeta(res) {
  if (res.server_day) {
    serverDay = res.server_day;
    dayEl.min = serverDay;
  }
  if (typeof res.server_hour === 'number') serverHour = res.server_hour;
  if (typeof res.daily_quota === 'number') dailyQuota = res.daily_quota;
}

const floorCanvas = $('#floorCanvas');
observeCanvas(floorCanvas, () => {
  detailHitboxes = drawSeatsCanvas(floorCanvas, selectedRoom, 216, false, selectedSeatNo);
});
observeCanvas($('#authBlueprint'), drawAuthBlueprint);

floorCanvas.onclick = e => {
  if (!selectedRoom || selectedRoom.room_type !== 'quiet' || !detailHitboxes.length) return;
  const rect = e.target.getBoundingClientRect();
  const x = e.clientX - rect.left - floorCanvas.clientLeft;
  const y = e.clientY - rect.top - floorCanvas.clientTop;
  const hit = detailHitboxes.find(h => x >= h.x && x <= h.x + h.w && y >= h.y && y <= h.y + h.h);
  if (!hit || hit.state !== 'available') return;
  const span = Number(hoursEl.value);
  const sObj = (selectedRoom.seat_states || []).find(s => s.seat_no === hit.seat_no);
  if (span > 1 && sObj && sObj.span_bookable === false) return;
  selectedSeatNo = hit.seat_no;
  drawRoomPlan(selectedRoom);
};

$('#pwToggle').onclick = () => {
  const inp = $('#authPassword');
  const show = inp.type === 'password';
  inp.type = show ? 'text' : 'password';
  $('#pwToggle').textContent = show ? 'Hide' : 'Show';
};

$('#tabLogin').onclick = () => setAuthMode('login');
$('#tabRegister').onclick = () => setAuthMode('register');

for (const btn of document.querySelectorAll('[data-fill-id]')) {
  btn.onclick = () => {
    setAuthMode('login');
    $('#authId').value = btn.dataset.fillId;
    $('#authPassword').value = btn.dataset.fillPw;
  };
}

$('#authForm').onsubmit = async e => {
  e.preventDefault();
  $('#authError').textContent = '';
  const payload = {
    student_no: $('#authId').value.trim(),
    password: $('#authPassword').value
  };
  if (authMode === 'register') payload.name = $('#authName').value.trim();
  try {
    const res = await api('/api/auth/' + authMode, 'POST', payload);
    $('#authPassword').value = '';
    applySessionMeta(res);
    showApp(res.user);
  } catch (err) {
    $('#authError').textContent = err.message;
  }
};

$('#refreshActivityBtn').onclick = async () => {
  setStatus('Activity refreshed.');
  await refresh();
};

$('#clearClosedBtn').onclick = () => {
  const hasVisible = lastPastRows.some(r => !dismissedPastKeys.has(pastRecordKey(r)));
  if (hasVisible) {
    for (const r of lastPastRows) dismissedPastKeys.add(pastRecordKey(r));
    setStatus('Closed records hidden from view (audit history preserved).');
  } else {
    dismissedPastKeys.clear();
    setStatus('Showing all closed records.');
  }
  refresh();
};

$('#logoutBtn').onclick = async () => {
  try { await api('/api/auth/logout', 'POST'); } catch {}
  showAuth();
};

document.querySelector('nav').onclick = e => {
  const btn = e.target.closest('button[data-view]');
  if (!btn) return;
  view = btn.dataset.view;
  syncNav();
  setStatus('');
  refresh();
};

dayEl.onchange = () => {
  if (dayEl.value === serverDay && selectedHour <= serverHour) {
    selectedHour = Math.min(19, Math.max(9, serverHour + 1));
  }
  setStatus('');
  refresh();
};

for (const el of [seatsEl, hoursEl, typeEl, wbEl, dispEl]) {
  el.onchange = () => {
    setStatus('');
    refresh();
  };
}

$('#filters').onsubmit = e => {
  e.preventDefault();
  setStatus('');
  refresh();
};

(async () => {
  try {
    const res = await api('/api/auth/me');
    applySessionMeta(res);
    showApp(res.user);
  } catch {
    showAuth();
  }
})();
