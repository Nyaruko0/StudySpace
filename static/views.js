/* List and analytics renderers: available slots, waitlist, personal activity, and 7-day charts. */

function renderList(container, rows, mode) {
  container.replaceChildren();
  const isAdmin = currentUser && currentUser.role === 'admin';
  if (!rows.length) {
    if (mode === 'history') {
      $('#quotaBar').textContent = isAdmin
        ? 'Staff account (booking disabled)'
        : `${dayEl.value} quota: 0 / ${dailyQuota} hours used`;
      $('#clearClosedBtn').classList.add('hidden');
      lastPastRows = [];
    }
    const p = document.createElement('p');
    p.className = 'empty';
    p.textContent = {
      slots: 'No open slots match these filters.',
      occupied: 'No full slots eligible for waitlisting.',
      history: isAdmin ? 'Sign in as a student to book rooms.' : 'No bookings or waitlist entries yet.'
    }[mode];
    container.append(p);
    return;
  }

  const span = Number(hoursEl.value);

  if (mode === 'history') {
    const usedOnDay = rows.filter(
      r => r.day === dayEl.value && (
        (r.kind === 'booking' && (r.status === 'pending' || r.status === 'active' || r.status === 'checked_in'))
        || (r.kind === 'invitation' && r.status === 'confirmed')
      )
    ).length;
    $('#quotaBar').textContent = isAdmin
      ? 'Staff account (booking disabled)'
      : `${dayEl.value} quota: ${usedOnDay} / ${dailyQuota} hours used`;

    const isEnded = r => r.day < serverDay || (r.day === serverDay && r.hour < serverHour);
    const inviteRows = rows.filter(r => r.kind === 'invitation' && r.status === 'invited' && !isEnded(r));
    const activeRows = rows.filter(
      r => !isEnded(r) && (
        (r.kind === 'booking' && (r.status === 'pending' || r.status === 'active' || r.status === 'checked_in'))
        || (r.kind === 'invitation' && r.status === 'confirmed')
        || (r.kind === 'queue' && r.status === 'waiting')
      )
    );
    const allPastRows = rows.filter(r => !inviteRows.includes(r) && !activeRows.includes(r));
    lastPastRows = allPastRows;
    const visiblePastRows = allPastRows.filter(r => !dismissedPastKeys.has(pastRecordKey(r)));

    const clearBtn = $('#clearClosedBtn');
    if (allPastRows.length === 0) {
      clearBtn.classList.add('hidden');
    } else {
      clearBtn.classList.remove('hidden');
      clearBtn.textContent = visiblePastRows.length ? 'Clear closed' : 'Show history';
    }

    const buildRowEl = row => {
      const item = document.createElement('div');
      item.className = 'row';
      const info = document.createElement('div');
      info.className = 'row-info';
      const title = document.createElement('div');
      title.className = 'row-title';
      const seatPart = row.seat_no ? ' · Seat #' + row.seat_no : '';
      title.textContent = row.name + seatPart + '  ' + fmtHour(row.hour, 1);
      const meta = document.createElement('div');
      meta.className = 'row-meta';
      if (row.kind === 'invitation') {
        meta.textContent = `${row.day} · Group invite from ${row.host_name} · ${row.status}`;
      } else {
        const pos = row.position ? ' · Queue #' + row.position : '';
        meta.textContent = row.day + ' · ' + row.status.replace('_', ' ') + pos;
      }
      const actions = document.createElement('div');
      actions.className = 'row-actions';
      const isFuture = row.day > serverDay || (row.day === serverDay && row.hour > serverHour);

      if (row.kind === 'invitation' && row.status === 'invited' && !isEnded(row)) {
        actions.append(makeButton('Confirm', true, async () => {
          const res = await api('/api/invitations/' + row.id + '/confirm', 'POST');
          return res.activated ? 'Group booking confirmed and activated.' : 'Invitation confirmed.';
        }));
        actions.append(makeButton('Decline', false, async () => {
          const res = await api('/api/invitations/' + row.id + '/decline', 'POST');
          return res.cancelled ? 'Invitation declined; slot released.' : 'Invitation declined.';
        }));
      }
      if (row.kind === 'booking' && (row.status === 'active' || row.status === 'pending') && isFuture) {
        actions.append(makeButton('Cancel', false, async () => {
          const res = await api('/api/cancel/' + row.id, 'POST');
          return res.promoted_student_id ? 'Cancelled. Next waiter promoted.' : 'Reservation cancelled.';
        }));
      }
      if (row.kind === 'queue' && row.status === 'waiting' && !isEnded(row)) {
        actions.append(makeButton('Withdraw', false, async () => {
          await api('/api/withdraw/' + row.id, 'POST');
          return 'Removed from waitlist.';
        }));
      }
      info.append(title, meta);
      item.append(info);
      if (actions.childNodes.length) item.append(actions);
      return item;
    };

    const appendGroup = (headingText, list) => {
      if (!list.length) return;
      if (headingText) {
        const h = document.createElement('h3');
        h.textContent = headingText;
        container.append(h);
      }
      for (const row of list) container.append(buildRowEl(row));
    };

    appendGroup('Group invitations', inviteRows);
    appendGroup(inviteRows.length ? 'Active bookings & queues' : '', activeRows);
    if (!inviteRows.length && !activeRows.length) {
      const p = document.createElement('p');
      p.className = 'empty';
      p.textContent = 'No active bookings or queues.';
      container.append(p);
    }
    if (visiblePastRows.length) {
      const drawer = document.createElement('details');
      drawer.className = 'past-drawer';
      const sum = document.createElement('summary');
      sum.textContent = `Past / closed (${visiblePastRows.length})`;
      drawer.append(sum);
      for (const row of visiblePastRows) drawer.append(buildRowEl(row));
      container.append(drawer);
    }
    return;
  }

  const toPreviewRoom = row => {
    if (mode === 'slots') {
      return { ...row, slot_id: row.id, state: 'available', bookable: true, span_bookable: true };
    }
    const st = row.action === 'held' ? 'yours' : row.action === 'queued' ? 'queued' : 'occupied';
    return { ...row, slot_id: row.id, state: st, can_join: row.action === 'join' };
  };

  for (const row of rows) {
    const item = document.createElement('div');
    item.className = 'row';
    const info = document.createElement('div');
    info.className = 'row-info';
    const title = document.createElement('div');
    title.className = 'row-title';
    title.textContent = row.name + '  ' + fmtHour(row.hour, mode === 'slots' ? span : 1);

    const meta = document.createElement('div');
    meta.className = 'row-meta';
    const actions = document.createElement('div');
    actions.className = 'row-actions';

    const previewBtn = document.createElement('button');
    previewBtn.type = 'button';
    previewBtn.textContent = 'Plan';
    previewBtn.onclick = () => {
      selectedRoom = toPreviewRoom(row);
      drawRoomPlan(selectedRoom);
    };
    actions.append(previewBtn);

    if (mode === 'slots') {
      const equip = [
        row.room_type === 'quiet' ? `${row.free_units}/${row.seats} seats free` : `group · ${row.seats} seats`
      ];
      if (row.has_whiteboard) equip.push('whiteboard');
      if (row.has_display) equip.push('display');
      meta.textContent = row.zone + ' · ' + equip.join(' · ');
      if (!isAdmin) {
        if (row.room_type === 'quiet') {
          const label = span > 1 ? `Reserve seat (${span}h)` : 'Reserve seat';
          actions.append(makeButton(label, false, async () => {
            const res = await api('/api/reserve/' + row.id + '?hours=' + span, 'POST');
            return `Reserved Seat #${res.seat_no}${span > 1 ? ' (' + span + 'h)' : ''}.`;
          }));
        } else {
          const btn = document.createElement('button');
          btn.type = 'button';
          btn.textContent = 'Book group';
          btn.onclick = () => {
            selectedRoom = toPreviewRoom(row);
            drawRoomPlan(selectedRoom);
            const inp = $('#coBookerInput');
            if (inp) inp.focus();
          };
          actions.append(btn);
        }
      }
    } else {
      meta.textContent = row.zone + ' · ' + row.seats + ' seats · ' + row.waiting + ' waiting';
      if (!isAdmin && row.action === 'join') {
        if (row.room_type === 'group') {
          const btn = document.createElement('button');
          btn.type = 'button';
          btn.textContent = 'Join waitlist';
          btn.onclick = () => {
            selectedRoom = toPreviewRoom(row);
            drawRoomPlan(selectedRoom);
            const inp = $('#waitlistCoBookerInput');
            if (inp) inp.focus();
          };
          actions.append(btn);
        } else {
          actions.append(makeButton('Join', false, async () => {
            const res = await api('/api/waitlist/' + row.id, 'POST');
            return res.already_queued ? 'Already in waitlist.' : 'Joined waitlist.';
          }));
        }
      } else if (row.action === 'held') {
        meta.textContent += ' · Yours';
      } else if (row.action === 'queued') {
        meta.textContent += ' · Queued';
      }
    }

    info.append(title, meta);
    item.append(info, actions);
    container.append(item);
  }
}

function renderAnalytics(container, data) {
  container.replaceChildren();
  if (!data.rooms.length) {
    const p = document.createElement('p');
    p.className = 'empty';
    p.textContent = 'No scheduled slots in this 7-day range.';
    container.append(p);
    return;
  }

  const grid = document.createElement('div');
  grid.className = 'charts-grid';
  const c1 = document.createElement('div');
  c1.className = 'chart-card';
  c1.innerHTML = '<div class="chart-title">Room utilization (%)</div>';
  const cv1 = document.createElement('canvas');
  cv1.className = 'canvas-box';
  c1.append(cv1);

  const c2 = document.createElement('div');
  c2.className = 'chart-card';
  c2.innerHTML = '<div class="chart-title">Hourly demand (09:00 – 20:00)</div>';
  const cv2 = document.createElement('canvas');
  cv2.className = 'canvas-box';
  c2.append(cv2);
  grid.append(c1, c2);
  container.append(grid);

  const wrap1 = document.createElement('div');
  wrap1.className = 'table-wrap';
  const t1 = document.createElement('table');
  t1.innerHTML = '<thead><tr><th>Room</th><th>Mode</th><th>Capacity units</th><th>Booked</th><th>Checked in</th><th>No-show</th><th>Waiting</th><th>Utilization</th></tr></thead>';
  const tb1 = document.createElement('tbody');
  for (const r of data.rooms) {
    const tr = tb1.insertRow();
    tr.insertCell().textContent = r.name;
    tr.insertCell().textContent = r.room_type === 'quiet' ? 'Per seat' : 'Whole room';
    tr.insertCell().textContent = r.slots;
    tr.insertCell().textContent = r.occupied;
    tr.insertCell().textContent = r.checked_in;
    tr.insertCell().textContent = r.no_shows;
    tr.insertCell().textContent = r.waiting;
    const util = tr.insertCell();
    util.innerHTML = '<span class="bar-track"><span class="bar-fill" style="width:' + Math.min(100, r.utilization) + '%"></span></span>' + r.utilization + '%';
  }
  t1.append(tb1);
  wrap1.append(t1);
  container.append(wrap1);

  observeCanvas(cv1, () => drawRoomBarChart(cv1, data.rooms));
  observeCanvas(cv2, () => drawHourlyChart(cv2, data.hours));
}
