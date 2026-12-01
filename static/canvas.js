/* High-DPI Canvas renderers for room floor plans, auth blueprint, and analytics charts. */

// Redraw only when a visible canvas changes width or pixel density.
const canvasRenderers = new Map();
function repaintCanvas(canvas) {
  const renderer = canvasRenderers.get(canvas);
  const width = canvas.clientWidth;
  const density = window.devicePixelRatio || 1;
  if (!renderer || !width || (width === renderer.width && density === renderer.density)) return;
  Object.assign(renderer, { width, density });
  renderer.draw();
}

const canvasObserver = new ResizeObserver(entries => {
  for (const { target } of entries) repaintCanvas(target);
});
window.addEventListener('resize', () => {
  for (const canvas of canvasRenderers.keys()) repaintCanvas(canvas);
});

function observeCanvas(canvas, draw) {
  canvasRenderers.set(canvas, { draw });
  canvasObserver.observe(canvas);
}

function releaseCanvases(container) {
  for (const canvas of container.querySelectorAll('canvas')) {
    canvasObserver.unobserve(canvas);
    canvasRenderers.delete(canvas);
  }
}

function seatPalette(st, isSelected = false) {
  if (isSelected) return { fill: '#171717', stroke: '#171717', deskFill: '#e5e5e5', deskStroke: '#171717', dot: '#ffffff' };
  if (st === 'yours') return { fill: '#166534', stroke: '#14532d', deskFill: '#dcfce7', deskStroke: '#166534', dot: '#ffffff' };
  if (st === 'occupied' || st === 'queued') return { fill: '#dc2626', stroke: '#991b1b', deskFill: '#fee2e2', deskStroke: '#dc2626', dot: '#ffffff' };
  if (st === 'pending') return { fill: '#d97706', stroke: '#b45309', deskFill: '#fef3c7', deskStroke: '#d97706', dot: '#ffffff' };
  if (st === 'maintenance' || st === 'past') return { fill: '#d4d4d4', stroke: '#a3a3a3', deskFill: '#f5f5f5', deskStroke: '#a3a3a3', dot: null };
  return { fill: '#ffffff', stroke: '#404040', deskFill: '#f5f5f5', deskStroke: '#525252', dot: null };
}

function drawSeatsCanvas(canvas, room, heightPx, compact = false, activeSeatNo = null) {
  const dpr = window.devicePixelRatio || 1;
  const w = canvas.clientWidth || (compact ? 160 : 320);
  const quiet = room?.room_type === 'quiet';
  const seats = Number(room?.seats) || 4;
  const cols = Math.min(8, Math.max(1, Math.floor((w - 44) / (compact ? 15 : 45))),
    Math.ceil(seats / 2));
  const rowsCount = Math.ceil(seats / cols);
  const h = quiet && !compact ? Math.max(heightPx, 60 + rowsCount * 42) : heightPx;
  canvas.style.height = (h + 2 * canvas.clientTop) + 'px';
  canvas.width = Math.round(w * dpr);
  canvas.height = Math.round(h * dpr);
  const ctx = canvas.getContext('2d');
  ctx.scale(dpr, dpr);
  const hitboxes = [];

  ctx.clearRect(0, 0, w, h);
  ctx.fillStyle = '#fafafa';
  ctx.fillRect(0, 0, w, h);

  if (!room) {
    ctx.fillStyle = '#737373';
    ctx.font = '12px system-ui, sans-serif';
    ctx.textAlign = 'center';
    ctx.fillText('Select a room to inspect seating', w / 2, h / 2);
    return hitboxes;
  }

  const state = room.state || 'available';
  const isQuiet = room.room_type === 'quiet';
  const padX = compact ? 10 : 22;
  const padY = compact ? 10 : 24;
  const rw = w - padX * 2;
  const rh = h - padY * 2;

  let roomBg = '#ffffff';
  let roomBorder = '#171717';
  if (state === 'maintenance' || state === 'past') {
    roomBg = '#f5f5f5'; roomBorder = '#a3a3a3';
  } else if (!isQuiet) {
    if (state === 'yours') { roomBg = '#f0fdf4'; roomBorder = '#166534'; }
    else if (state === 'pending') { roomBg = '#fffbeb'; roomBorder = '#d97706'; }
    else if (state === 'occupied' || state === 'queued') { roomBg = '#fef2f2'; roomBorder = '#dc2626'; }
  }
  ctx.fillStyle = roomBg;
  ctx.strokeStyle = roomBorder;
  ctx.lineWidth = compact ? 1.5 : 2;
  ctx.fillRect(padX, padY, rw, rh);
  ctx.strokeRect(padX, padY, rw, rh);

  if (!compact) {
    ctx.strokeStyle = '#f0f0f0';
    ctx.lineWidth = 1;
    for (let gx = padX + 20; gx < padX + rw; gx += 20) {
      ctx.beginPath(); ctx.moveTo(gx, padY + 1); ctx.lineTo(gx, padY + rh - 1); ctx.stroke();
    }
    for (let gy = padY + 20; gy < padY + rh; gy += 20) {
      ctx.beginPath(); ctx.moveTo(padX + 1, gy); ctx.lineTo(padX + rw - 1, gy); ctx.stroke();
    }
    ctx.strokeStyle = '#fafafa';
    ctx.lineWidth = 3;
    ctx.beginPath(); ctx.moveTo(padX + 12, padY + rh); ctx.lineTo(padX + 34, padY + rh); ctx.stroke();
    ctx.strokeStyle = '#737373';
    ctx.lineWidth = 1.2;
    ctx.beginPath(); ctx.moveTo(padX + 12, padY + rh); ctx.lineTo(padX + 12, padY + rh - 20); ctx.stroke();
    ctx.beginPath(); ctx.arc(padX + 12, padY + rh, 20, -Math.PI / 2, 0); ctx.stroke();

    ctx.font = '10px system-ui, sans-serif';
    ctx.textAlign = 'center';
    if (room.has_whiteboard) {
      ctx.fillStyle = '#171717';
      ctx.fillRect(padX + 24, padY - 3, 66, 5);
      ctx.fillStyle = '#525252';
      ctx.fillText('Whiteboard', padX + 57, padY - 7);
    }
    if (room.has_display) {
      ctx.fillStyle = '#171717';
      ctx.fillRect(padX + rw - 82, padY - 3, 58, 5);
      ctx.fillStyle = '#525252';
      ctx.fillText('Display', padX + rw - 53, padY - 7);
    }
  }

  if (state === 'maintenance') {
    ctx.strokeStyle = '#d4d4d4';
    ctx.lineWidth = 1;
    for (let d = -rh; d < rw + rh; d += 12) {
      ctx.beginPath();
      ctx.moveTo(padX + Math.max(0, d), padY + Math.max(0, -d));
      ctx.lineTo(padX + Math.min(rw, d + rh), padY + Math.min(rh, rh - d));
      ctx.stroke();
    }
  }

  const drawChair = (cx, cy, angle, pal, scale = 1) => {
    const s = (compact ? 0.62 : 1) * scale;
    ctx.save();
    ctx.translate(cx, cy);
    ctx.rotate(angle);
    ctx.fillStyle = pal.fill;
    ctx.strokeStyle = pal.stroke;
    ctx.lineWidth = compact ? 1 : 1.2;
    ctx.beginPath();
    ctx.roundRect(-6 * s, -5 * s, 12 * s, 10 * s, 2 * s);
    ctx.fill();
    ctx.stroke();
    ctx.fillStyle = pal.stroke;
    ctx.fillRect(-6 * s, -7 * s, 12 * s, 2.2 * s);
    if (pal.dot) {
      ctx.fillStyle = pal.dot;
      ctx.beginPath();
      ctx.arc(0, 0, 2.2 * s, 0, Math.PI * 2);
      ctx.fill();
    }
    ctx.restore();
  };

  if (isQuiet) {
    const seatStates = room.seat_states && room.seat_states.length
      ? room.seat_states
      : Array.from({ length: seats }, (_, i) => ({ seat_no: i + 1, state }));
    const marginX = compact ? 8 : 16;
    const marginY = compact ? 8 : 18;
    const cellW = (rw - marginX * 2) / cols;
    const cellH = (rh - marginY * 1.5) / Math.max(rowsCount, 1);
    let idx = 0;
    for (let r = 0; r < rowsCount && idx < seats; r++) {
      for (let c = 0; c < cols && idx < seats; c++) {
        const sObj = seatStates[idx] || { seat_no: idx + 1, state: 'available' };
        const isSel = !compact && activeSeatNo === sObj.seat_no && sObj.state === 'available';
        const pal = seatPalette(sObj.state, isSel);
        const dx = padX + marginX + c * cellW;
        const dy = padY + marginY + r * cellH;
        const dw = Math.min(compact ? 22 : 42, cellW - (compact ? 4 : 10));
        const dh = compact ? Math.min(10, cellH * 0.52) : 20;

        ctx.fillStyle = pal.deskFill;
        ctx.strokeStyle = pal.deskStroke;
        ctx.lineWidth = isSel ? 2 : 1.1;
        ctx.fillRect(dx, dy, dw, dh);
        ctx.strokeRect(dx, dy, dw, dh);

        if (!compact) {
          ctx.fillStyle = isSel ? '#171717' : '#525252';
          ctx.font = 'bold 10px system-ui, sans-serif';
          ctx.textAlign = 'center';
          ctx.fillText(String(sObj.seat_no), dx + dw / 2, dy + dh / 2 + 3.5);
          hitboxes.push({
            seat_no: sObj.seat_no,
            state: sObj.state,
            x: dx - 3, y: dy - 3, w: dw + 6, h: dh + 22
          });
        }
        drawChair(dx + dw / 2, dy + dh + (compact ? Math.min(6, cellH * 0.3) : 10),
          Math.PI, pal, compact ? Math.min(1, cellH / 18) : 1);
        idx++;
      }
    }
  } else {
    const pal = seatPalette(state, false);
    const emptyGroupPal = { fill: '#ffffff', stroke: pal.stroke, dot: null };
    const partySize = Number(room.party_size) || 0;
    const tables = seats > 10 ? 2 : 1;
    const seatsPerTable = Math.ceil(seats / tables);
    let remaining = seats;
    let chairIndex = 0;
    for (let t = 0; t < tables; t++) {
      const count = Math.min(seatsPerTable, remaining);
      remaining -= count;
      const tw = tables === 1
        ? Math.min(rw - (compact ? 28 : 76), compact ? 105 : 175)
        : Math.min((rw - (compact ? 26 : 70)) / 2, compact ? 54 : 108);
      const th = compact ? 22 : 42;
      const gap = compact ? 10 : 26;
      const tx = tables === 1
        ? padX + (rw - tw) / 2
        : padX + (rw - tw * 2 - gap) / 2 + t * (tw + gap);
      const ty = padY + (rh - th) / 2;

      ctx.fillStyle = pal.deskFill;
      ctx.strokeStyle = pal.deskStroke;
      ctx.lineWidth = compact ? 1.2 : 1.5;
      ctx.beginPath();
      ctx.roundRect(tx, ty, tw, th, compact ? 4 : 6);
      ctx.fill();
      ctx.stroke();

      const topCount = Math.ceil(count / 2);
      const botCount = count - topCount;
      const chairOffset = compact ? 6.5 : 11;
      for (let i = 0; i < topCount; i++) {
        const cx = tx + ((i + 0.5) / topCount) * tw;
        const cPal = (partySize > 0 && chairIndex >= partySize) ? emptyGroupPal : pal;
        drawChair(cx, ty - chairOffset, 0, cPal, Math.min(1, tw / (topCount * 14)));
        chairIndex++;
      }
      for (let i = 0; i < botCount; i++) {
        const cx = tx + ((i + 0.5) / botCount) * tw;
        const cPal = (partySize > 0 && chairIndex >= partySize) ? emptyGroupPal : pal;
        drawChair(cx, ty + th + chairOffset, Math.PI, cPal, Math.min(1, tw / (botCount * 14)));
        chairIndex++;
      }
    }
  }
  return hitboxes;
}

function drawRoomBarChart(canvas, rooms) {
  const dpr = window.devicePixelRatio || 1;
  const w = canvas.clientWidth || 300;
  const h = Math.max(180, rooms.length * 24 + 28);
  canvas.style.height = (h + 2 * canvas.clientTop) + 'px';
  canvas.width = Math.round(w * dpr);
  canvas.height = Math.round(h * dpr);
  const ctx = canvas.getContext('2d');
  ctx.scale(dpr, dpr);
  ctx.clearRect(0, 0, w, h);

  const labelW = 64, rightPad = 48;
  const barArea = Math.max(40, w - labelW - rightPad);
  const maxVal = Math.max(10, ...rooms.map(r => Number(r.utilization) || 0));

  ctx.font = '12px system-ui, sans-serif';
  rooms.forEach((r, idx) => {
    const y = 14 + idx * 24;
    ctx.fillStyle = '#171717';
    ctx.textAlign = 'right';
    ctx.fillText(r.name, labelW - 8, y + 11);
    ctx.fillStyle = '#f0f0f0';
    ctx.fillRect(labelW, y + 1, barArea, 12);
    const bw = (Number(r.utilization) / maxVal) * barArea;
    ctx.fillStyle = '#171717';
    ctx.fillRect(labelW, y + 1, Math.max(bw, r.occupied > 0 ? 3 : 0), 12);
    ctx.fillStyle = '#525252';
    ctx.textAlign = 'left';
    ctx.fillText(r.utilization + '%', labelW + barArea + 6, y + 11);
  });
}

function drawHourlyChart(canvas, hours) {
  const dpr = window.devicePixelRatio || 1;
  const w = canvas.clientWidth || 300;
  const h = 196;
  canvas.style.height = (h + 2 * canvas.clientTop) + 'px';
  canvas.width = Math.round(w * dpr);
  canvas.height = Math.round(h * dpr);
  const ctx = canvas.getContext('2d');
  ctx.scale(dpr, dpr);
  ctx.clearRect(0, 0, w, h);

  const padL = 28, padR = 12, padT = 18, padB = 28;
  const chartW = w - padL - padR;
  const chartH = h - padT - padB;
  const maxY = Math.max(4, ...hours.map(d => Math.max(d.occupied, d.waiting)));

  ctx.strokeStyle = '#e5e5e5';
  ctx.lineWidth = 1;
  ctx.font = '11px system-ui, sans-serif';
  ctx.fillStyle = '#737373';
  ctx.textAlign = 'right';
  for (let i = 0; i <= 4; i++) {
    const val = Math.round((maxY * i) / 4);
    const y = padT + chartH - (chartH * i) / 4;
    ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(w - padR, y); ctx.stroke();
    ctx.fillText(String(val), padL - 6, y + 4);
  }

  const step = chartW / Math.max(hours.length, 1);
  const barW = Math.max(8, step * 0.52);
  hours.forEach((d, idx) => {
    const cx = padL + (idx + 0.5) * step;
    const bh = (d.occupied / maxY) * chartH;
    ctx.fillStyle = '#171717';
    ctx.fillRect(cx - barW / 2, padT + chartH - bh, barW, bh);
    if (idx % 2 === 0 || hours.length <= 8) {
      ctx.fillStyle = '#525252';
      ctx.textAlign = 'center';
      ctx.fillText(String(d.hour).padStart(2, '0'), cx, h - 10);
    }
  });

  ctx.strokeStyle = '#737373';
  ctx.lineWidth = 1.8;
  ctx.beginPath();
  hours.forEach((d, idx) => {
    const cx = padL + (idx + 0.5) * step;
    const wy = padT + chartH - (d.waiting / maxY) * chartH;
    if (idx === 0) ctx.moveTo(cx, wy);
    else ctx.lineTo(cx, wy);
  });
  ctx.stroke();
  hours.forEach((d, idx) => {
    const cx = padL + (idx + 0.5) * step;
    const wy = padT + chartH - (d.waiting / maxY) * chartH;
    ctx.fillStyle = '#ffffff';
    ctx.strokeStyle = '#171717';
    ctx.lineWidth = 1.5;
    ctx.beginPath();
    ctx.arc(cx, wy, 3, 0, Math.PI * 2);
    ctx.fill();
    ctx.stroke();
  });

  ctx.textAlign = 'left';
  ctx.fillStyle = '#171717';
  ctx.fillRect(padL, 4, 8, 8);
  ctx.fillStyle = '#525252';
  ctx.fillText('Booked units', padL + 12, 12);
  ctx.strokeStyle = '#171717';
  ctx.beginPath(); ctx.arc(padL + 96, 8, 3, 0, Math.PI * 2); ctx.stroke();
  ctx.fillText('Waiting', padL + 103, 12);
}

function drawAuthBlueprint() {
  const cv = $('#authBlueprint');
  if (!cv) return;
  const dpr = window.devicePixelRatio || 1;
  const w = cv.clientWidth || 340;
  const h = 164;
  cv.width = Math.round(w * dpr);
  cv.height = Math.round(h * dpr);
  const ctx = cv.getContext('2d');
  ctx.scale(dpr, dpr);
  ctx.clearRect(0, 0, w, h);

  const pad = 14, mid = w / 2 - 4;
  ctx.strokeStyle = '#171717';
  ctx.lineWidth = 1.4;
  ctx.strokeRect(pad, pad + 12, mid - pad - 6, h - pad * 2 - 14);
  ctx.fillStyle = '#525252';
  ctx.font = '600 10px system-ui, sans-serif';
  ctx.fillText('QUIET · PER SEAT', pad, pad + 6);
  const qSeats = [
    [0, 0, '#166534', '#dcfce7'],
    [1, 0, '#dc2626', '#fee2e2'],
    [0, 1, '#404040', '#f5f5f5'],
    [1, 1, '#404040', '#f5f5f5']
  ];
  qSeats.forEach(([c, r, st, bg]) => {
    const dx = pad + 14 + c * 62;
    const dy = pad + 28 + r * 52;
    ctx.fillStyle = bg;
    ctx.strokeStyle = st;
    ctx.lineWidth = 1.2;
    ctx.fillRect(dx, dy, 38, 16);
    ctx.strokeRect(dx, dy, 38, 16);
    ctx.fillStyle = st === '#404040' ? '#ffffff' : st;
    ctx.beginPath();
    ctx.roundRect(dx + 13, dy + 21, 12, 9, 2);
    ctx.fill();
    ctx.stroke();
  });

  const rx = mid + 8;
  const rw = w - rx - pad;
  ctx.fillStyle = '#f0fdf4';
  ctx.strokeStyle = '#166534';
  ctx.lineWidth = 1.4;
  ctx.fillRect(rx, pad + 12, rw, h - pad * 2 - 14);
  ctx.strokeRect(rx, pad + 12, rw, h - pad * 2 - 14);
  ctx.fillStyle = '#166534';
  ctx.fillText('GROUP · 4/6 CONFIRMED', rx, pad + 6);

  const tx = rx + 22, ty = pad + 56, tw = rw - 44, th = 36;
  ctx.fillStyle = '#dcfce7';
  ctx.strokeStyle = '#166534';
  ctx.beginPath();
  ctx.roundRect(tx, ty, tw, th, 5);
  ctx.fill();
  ctx.stroke();
  for (let i = 0; i < 6; i++) {
    const top = i < 3;
    const idx = i % 3;
    const cx = tx + ((idx + 0.5) / 3) * tw;
    const cy = top ? ty - 11 : ty + th + 3;
    const filled = i < 4;
    ctx.fillStyle = filled ? '#166534' : '#ffffff';
    ctx.strokeStyle = '#166534';
    ctx.beginPath();
    ctx.roundRect(cx - 6, cy, 12, 8, 2);
    ctx.fill();
    ctx.stroke();
  }
}
