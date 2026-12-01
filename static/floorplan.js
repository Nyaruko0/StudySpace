/* Live floor map and interactive room detail panel (with multi-hour span availability checks). */

function drawRoomPlan(room) {
  const canvas = $('#floorCanvas');
  const heading = $('#layoutHeading');
  const meta = $('#layoutMeta');
  const actBox = $('#layoutActions');
  actBox.replaceChildren();

  if (!room) {
    selectedSeatNo = null;
    detailHitboxes = drawSeatsCanvas(canvas, null, 216, false, null);
    heading.textContent = 'Room floor plan';
    meta.textContent = 'Click any room on the map to inspect seats and book.';
    canvas.style.cursor = 'default';
    return;
  }

  const span = Number(hoursEl.value);
  const isQuiet = room.room_type === 'quiet';
  const availSeats = (room.seat_states || []).filter(s => s.state === 'available');
  const spanSeats = availSeats.filter(s => s.span_bookable !== false);
  const selectableSeats = span > 1 ? spanSeats : availSeats;

  if (isQuiet) {
    if (!selectableSeats.some(s => s.seat_no === selectedSeatNo)) {
      selectedSeatNo = selectableSeats.length ? selectableSeats[0].seat_no : null;
    }
  } else {
    selectedSeatNo = null;
  }

  detailHitboxes = drawSeatsCanvas(canvas, room, 216, false, selectedSeatNo);
  canvas.style.cursor = (isQuiet && selectableSeats.length) ? 'pointer' : 'default';

  const timePart = room.hour !== undefined ? ' · ' + fmtHour(room.hour, 1) : '';
  heading.textContent = room.name + timePart;

  let statusText = '';
  if (isQuiet) {
    if (room.state === 'maintenance') statusText = 'Under maintenance';
    else if (room.state === 'past') statusText = 'Slot ended';
    else if (room.seat_states && room.seat_states.length) {
      statusText = `${room.free_seats}/${room.seats} seats free`;
      if (room.state === 'yours') statusText += ' · You hold a seat';
    } else {
      statusText = 'Quiet · per-seat booking';
    }
  } else {
    const partyTxt = room.party_size ? ` (${room.party_size}/${room.seats} members)` : '';
    statusText = {
      available: 'Open (whole room)',
      pending: 'Pending co-booker' + partyTxt,
      occupied: (room.booking_status === 'checked_in' ? 'Checked in' : 'Occupied')
        + partyTxt + (room.waiting ? ' · ' + room.waiting + ' waiting' : ''),
      queued: 'Occupied' + partyTxt + ' · You are queued',
      yours: (room.booking_status === 'checked_in' ? 'Your group (checked in)' : 'Confirmed group') + partyTxt,
      maintenance: 'Under maintenance',
      past: 'Slot ended'
    }[room.state || 'available'];
  }

  const tags = [room.zone, isQuiet ? 'quiet (per seat)' : 'group (' + room.seats + ' seats)', statusText];
  if (room.has_whiteboard) tags.push('whiteboard');
  if (room.has_display) tags.push('display');
  meta.textContent = tags.join(' · ');

  if (room.members && room.members.length) {
    const mLine = document.createElement('div');
    mLine.className = 'row-meta';
    mLine.style.marginBottom = '8px';
    mLine.textContent = 'Co-bookers: ' + room.members.map(m => `${m.name} (${m.student_no}: ${m.status})`).join(', ');
    actBox.append(mLine);
  }

  const isAdmin = currentUser && currentUser.role === 'admin';
  if (isAdmin || !room.slot_id) return;

  if (!isQuiet && room.invited_me && room.booking_id) {
    const grp = document.createElement('div');
    grp.className = 'row-actions';
    grp.append(makeButton('Confirm group booking', true, async () => {
      const res = await api('/api/invitations/' + room.booking_id + '/confirm', 'POST');
      return res.activated ? 'Group booking confirmed and activated.' : 'Invitation confirmed (waiting for remaining peers).';
    }));
    grp.append(makeButton('Decline', false, async () => {
      const res = await api('/api/invitations/' + room.booking_id + '/decline', 'POST');
      return res.cancelled ? 'Invitation declined; slot released.' : 'Invitation declined.';
    }));
    actBox.append(grp);
    return;
  }

  const canBookSpan = room.span_bookable !== false;

  if (isQuiet && room.bookable) {
    if (span > 1 && !canBookSpan) {
      const warn = document.createElement('p');
      warn.className = 'empty';
      warn.textContent = `Open at ${fmtHour(room.hour, 1)}, but no single seat is free for ${span} consecutive hours. Switch Duration to 1h.`;
      actBox.append(warn);
      return;
    }
    if (selectableSeats.length) {
      const pills = document.createElement('div');
      pills.className = 'seat-pills';
      for (const s of selectableSeats) {
        const b = document.createElement('button');
        b.type = 'button';
        b.className = 'seat-pill';
        b.textContent = 'Seat ' + s.seat_no;
        b.setAttribute('aria-pressed', String(s.seat_no === selectedSeatNo));
        b.onclick = () => {
          selectedSeatNo = s.seat_no;
          const retainFocus = document.activeElement === b;
          drawRoomPlan(room);
          if (retainFocus) actBox.querySelector('.seat-pill[aria-pressed="true"]')?.focus();
        };
        pills.append(b);
      }
      actBox.append(pills);
    }
    const rowAct = document.createElement('div');
    rowAct.className = 'row-actions';
    rowAct.style.marginTop = '10px';
    const seatTxt = selectedSeatNo ? 'Seat #' + selectedSeatNo : 'Seat';
    const label = span > 1 ? `Reserve ${seatTxt} (${span}h)` : `Reserve ${seatTxt}`;
    rowAct.append(makeButton(label, true, async () => {
      const res = await api('/api/reserve/' + room.slot_id + '?hours=' + span, 'POST', { seat_no: selectedSeatNo });
      return `Reserved Seat #${res.seat_no}${span > 1 ? ' (' + span + 'h)' : ''}.`;
    }));
    actBox.append(rowAct);
  } else if (!isQuiet && room.bookable) {
    if (span > 1 && !canBookSpan) {
      const warn = document.createElement('p');
      warn.className = 'empty';
      warn.textContent = `Open at ${fmtHour(room.hour, 1)}, but unavailable for ${span} consecutive hours. Switch Duration to 1h.`;
      actBox.append(warn);
      return;
    }
    const minParty = Number(room.min_party);
    const reqMates = minParty - 1;
    const sampleIds = Array.from({ length: reqMates }, (_, i) => 'S20260' + String(i + 2).padStart(2, '0')).join(', ');
    const box = document.createElement('div');
    box.className = 'co-booker-box';
    const lbl = document.createElement('label');
    lbl.className = 'field';
    lbl.textContent = `Co-booker IDs (${reqMates} to ${room.seats - 1} peers)`;
    const inp = document.createElement('input');
    inp.type = 'text';
    inp.id = 'coBookerInput';
    inp.placeholder = sampleIds;
    lbl.append(inp);
    box.append(lbl);
    const label = span > 1 ? `Request group room (${span}h)` : 'Request group room';
    box.append(makeButton(label, true, async () => {
      const mates = inp.value.split(/[\s,;]+/).map(s => s.trim()).filter(Boolean);
      await api('/api/reserve/' + room.slot_id + '?hours=' + span, 'POST', { co_bookers: mates });
      return 'Group booking requested (pending co-booker confirmation).';
    }));
    actBox.append(box);
  } else if (room.can_join) {
    if (!isQuiet) {
      const minParty = Number(room.min_party);
      const reqMates = minParty - 1;
      const sampleIds = Array.from({ length: reqMates }, (_, i) => 'S20260' + String(i + 7).padStart(2, '0')).join(', ');
      const box = document.createElement('div');
      box.className = 'co-booker-box';
      const lbl = document.createElement('label');
      lbl.className = 'field';
      lbl.textContent = `Waitlist co-booker IDs (${reqMates} to ${room.seats - 1} peers)`;
      const inp = document.createElement('input');
      inp.type = 'text';
      inp.id = 'waitlistCoBookerInput';
      inp.placeholder = sampleIds;
      lbl.append(inp);
      box.append(lbl);
      box.append(makeButton('Join waitlist', true, async () => {
        const mates = inp.value.split(/[\s,;]+/).map(s => s.trim()).filter(Boolean);
        const res = await api('/api/waitlist/' + room.slot_id, 'POST', { co_bookers: mates });
        return res.already_queued ? 'Already in waitlist.' : 'Joined waitlist.';
      }));
      actBox.append(box);
    } else {
      actBox.append(makeButton('Join waitlist', true, async () => {
        const res = await api('/api/waitlist/' + room.slot_id, 'POST');
        return res.already_queued ? 'Already in waitlist.' : 'Joined waitlist.';
      }));
    }
  } else if (room.can_cancel && room.booking_id) {
    actBox.append(makeButton('Cancel reservation', false, async () => {
      const res = await api('/api/cancel/' + room.booking_id, 'POST');
      return res.promoted_student_id ? 'Cancelled. Next waiter promoted.' : 'Reservation cancelled.';
    }));
  }
}

function renderFloorplan(container, data) {
  container.replaceChildren();

  const strip = document.createElement('div');
  strip.className = 'slot-strip';
  for (const h of data.hourly) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'slot-pill';
    btn.setAttribute('aria-pressed', String(h.hour === data.hour));
    const t = document.createElement('span');
    t.textContent = String(h.hour).padStart(2, '0') + ':00';
    const occ = document.createElement('span');
    occ.textContent = h.occupied + '/' + h.total + ' used';
    btn.append(t, occ);
    btn.onclick = () => {
      selectedHour = h.hour;
      setStatus('');
      refresh();
    };
    strip.append(btn);
  }
  container.append(strip);

  const legend = document.createElement('div');
  legend.className = 'legend';
  legend.innerHTML = `
    <span class="legend-item"><span class="swatch avail"></span>Available</span>
    <span class="legend-item"><span class="swatch occ"></span>Occupied</span>
    <span class="legend-item"><span class="swatch yours"></span>Your seat / group</span>
    <span class="legend-item"><span class="swatch pend"></span>Pending co-booker</span>
    <span class="legend-item"><span class="swatch maint"></span>Maintenance / ended</span>
  `;
  container.append(legend);

  if (!data.rooms.length) {
    const p = document.createElement('p');
    p.className = 'empty';
    p.textContent = 'No rooms match these filters.';
    container.append(p);
    selectedRoom = null;
    drawRoomPlan(null);
    return;
  }

  if (selectedRoom) {
    const match = data.rooms.find(r => r.room_id === selectedRoom.room_id || r.name === selectedRoom.name);
    selectedRoom = match || data.rooms[0];
  } else {
    selectedRoom = data.rooms[0];
  }
  drawRoomPlan(selectedRoom);

  const grid = document.createElement('div');
  grid.className = 'map-grid';

  for (const r of data.rooms) {
    const tile = document.createElement('button');
    tile.type = 'button';
    tile.className = 'room-tile' + (selectedRoom && selectedRoom.room_id === r.room_id ? ' selected' : '');
    tile.setAttribute('aria-pressed', String(selectedRoom.room_id === r.room_id));
    const head = document.createElement('div');
    head.className = 'room-tile-head';
    const nameEl = document.createElement('span');
    nameEl.className = 'room-tile-name';
    nameEl.textContent = r.name;
    const stateEl = document.createElement('span');
    stateEl.className = 'room-tile-state state-' + r.state;
    if (r.room_type === 'quiet') {
      if (r.state === 'maintenance') stateEl.textContent = 'Maintenance';
      else if (r.state === 'past') stateEl.textContent = 'Ended';
      else if (data.hours > 1 && r.bookable && !r.span_bookable) stateEl.textContent = '1h only';
      else stateEl.textContent = `${r.free_seats}/${r.seats} free`;
    } else {
      if (data.hours > 1 && r.state === 'available' && !r.span_bookable) {
        stateEl.textContent = '1h only';
      } else {
        stateEl.textContent = {
          available: 'Open',
          pending: r.invited_me ? 'Invite!' : 'Pending',
          occupied: r.waiting ? 'Occupied (' + r.waiting + 'w)' : 'Occupied',
          queued: 'Queued',
          yours: 'Yours',
          maintenance: 'Maintenance',
          past: 'Ended'
        }[r.state];
      }
    }
    head.append(nameEl, stateEl);

    const cv = document.createElement('canvas');
    cv.setAttribute('aria-hidden', 'true');
    const metaEl = document.createElement('div');
    metaEl.className = 'room-tile-meta';
    metaEl.textContent = r.zone + ' · ' + (r.room_type === 'quiet' ? 'quiet · per seat' : 'group · ' + r.seats + ' seats');

    tile.append(head, cv, metaEl);
    tile.onclick = () => {
      selectedRoom = r;
      selectedSeatNo = null;
      for (const el of grid.querySelectorAll('.room-tile')) {
        el.classList.toggle('selected', el === tile);
        el.setAttribute('aria-pressed', String(el === tile));
      }
      drawRoomPlan(r);
    };
    grid.append(tile);
    observeCanvas(cv, () => drawSeatsCanvas(cv, r, 96, true));
  }
  container.append(grid);

}
